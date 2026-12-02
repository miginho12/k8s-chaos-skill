#!/usr/bin/env python3
"""k8s-chaos engine: guards, inject, rollback, observe.

Safety lives here, not in the prompt: every command re-reads chaos.toml and
refuses anything outside it. Only stdlib + kubectl + curl.

Usage:
  chaos.py check                       validate config and cluster access
  chaos.py show <experiment-id>        blast radius (read-only)
  chaos.py run <experiment-id> --yes   inject, arm auto-rollback, observe until done
  chaos.py rollback <run-id>           undo now (idempotent)
  chaos.py status [<run-id>]           list runs / show one
  chaos.py rbac                        print read-only RBAC for the diagnosis agent
  chaos.py diagnose [<run-id>] [--blind] [--symptom TEXT]
                                       read-only agent investigates (needs `claude` CLI)

Common option: --config PATH (default ./chaos.toml). Run state goes to
<config dir>/.chaos/runs/<run-id>/.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

EXPERIMENT_TYPES = ("pod-delete", "network-partition", "scale-zero")
SELECTOR_RE = re.compile(r"^[A-Za-z0-9./_-]+=[A-Za-z0-9._-]+(,[A-Za-z0-9./_-]+=[A-Za-z0-9._-]+)*$")
TARGET_RE = re.compile(r"^(deployment|statefulset)/[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./:@_-]{0,250}$")
PROM_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+:[0-9]+$")
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
# Never readable by the diagnosis agent, even inside source_dirs
SECRET_GLOBS = ("**/.env*", "**/*secret*", "**/*.pem", "**/*.key", "**/id_rsa*", "**/.git/**")
DEFAULT_POST_OBSERVE_S = 90
# The observer rolls back exactly at duration_seconds; the detached timer is the backstop for a
# dead observer, so it fires this much later (never past max_duration_seconds).
TIMER_GRACE_S = 5
DEFAULT_PROBE_IMAGE = "busybox:1.36"  # multi-arch; `nc -z -w` works as non-root
PROBE_POD_TIMEOUT_S = 60  # image pull + run; longer means "inconclusive"
PROBE_TARGET_WAIT_S = 30
LABEL_RUN = "k8s-chaos/run-id"


class GuardError(Exception):
    """Config or request refused by a safety rule."""


# ─────────────────────────── config ───────────────────────────


@dataclass
class Experiment:
    id: str
    type: str
    duration_seconds: int
    hypothesis: str = ""
    selector: str = ""
    target: str = ""
    restart_targets: bool = False
    probe_port: int = 0  # network-partition: port to probe (default: the pod's first containerPort)


@dataclass
class Config:
    path: Path
    namespace: str
    context: str | None
    forbidden: list[str]
    max_duration: int
    abort_namespaces: list[str]
    interval: int
    http_checks: list[dict]
    restart_checks: list[dict]
    prometheus: str | None
    service_account: str
    token_ttl: str
    source_dirs: list[str] = field(default_factory=list)
    max_turns: int = 30
    model: str | None = None
    report_language: str = "English"
    probe_image: str = DEFAULT_PROBE_IMAGE
    experiments: dict[str, Experiment] = field(default_factory=dict)

    @property
    def state_root(self) -> Path:
        return self.path.parent / ".chaos" / "runs"


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise GuardError(f"config not found: {path} (copy examples/chaos.toml)")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    target = raw.get("target", {})
    safety = raw.get("safety", {})
    steady = raw.get("steady_state", {})
    diag = raw.get("diagnosis", {})
    ns = target.get("namespace", "")
    forbidden = list(safety.get("forbidden_namespaces", []))
    # always-on floor: system namespaces can never be targets, whatever the config says
    for ns_floor in ("kube-system", "kube-public", "kube-node-lease"):
        if ns_floor not in forbidden:
            forbidden.append(ns_floor)
    cfg = Config(
        path=path.resolve(),
        namespace=ns,
        context=target.get("kube_context") or None,
        forbidden=forbidden,
        max_duration=int(safety.get("max_duration_seconds", 900)),
        abort_namespaces=list(safety.get("abort_on_other_namespaces", [])),
        interval=int(steady.get("interval_seconds", 15)),
        http_checks=list(steady.get("http", [])),
        restart_checks=list(steady.get("restarts", [])),
        prometheus=raw.get("observability", {}).get("prometheus"),
        service_account=diag.get("service_account", "k8s-chaos-reader"),
        token_ttl=diag.get("token_ttl", "1h"),
        source_dirs=[str((path.parent / d).resolve()) for d in diag.get("source_dirs", [])],
        max_turns=int(diag.get("max_turns", 30)),
        model=diag.get("model") or None,
        report_language=diag.get("report_language", "English"),
        probe_image=raw.get("probe", {}).get("image", DEFAULT_PROBE_IMAGE),
    )
    for e in raw.get("experiments", []):
        exp = Experiment(
            id=e.get("id", ""),
            type=e.get("type", ""),
            duration_seconds=int(e.get("duration_seconds", 0)),
            hypothesis=e.get("hypothesis", ""),
            selector=e.get("selector", ""),
            target=e.get("target", ""),
            restart_targets=bool(e.get("restart_targets", False)),
            probe_port=int(e.get("probe_port", 0)),
        )
        if exp.id in cfg.experiments:
            raise GuardError(f"duplicate experiment id: {exp.id}")
        cfg.experiments[exp.id] = exp
    validate_config(cfg)
    return cfg


def validate_config(cfg: Config) -> None:
    """Static safety rules. Raises GuardError on the first violation."""
    if not cfg.namespace:
        raise GuardError("[target].namespace is required")
    if cfg.namespace in cfg.forbidden:
        raise GuardError(f"target namespace '{cfg.namespace}' is in forbidden_namespaces")
    if cfg.namespace in cfg.abort_namespaces:
        raise GuardError("target namespace cannot also be in abort_on_other_namespaces")
    if not 0 < cfg.max_duration <= 3600:
        raise GuardError("max_duration_seconds must be 1..3600")
    if cfg.interval < 5:
        raise GuardError("steady_state.interval_seconds must be >= 5")
    if cfg.prometheus and not PROM_RE.fullmatch(cfg.prometheus):
        raise GuardError("[observability].prometheus must be 'namespace/service:port'")
    if not IMAGE_RE.fullmatch(cfg.probe_image):
        raise GuardError("[probe].image is not a valid image reference")
    if not 1 <= cfg.max_turns <= 100:
        raise GuardError("[diagnosis].max_turns must be 1..100")
    for d in cfg.source_dirs:
        if not Path(d).is_dir():
            raise GuardError(f"[diagnosis].source_dirs: not a directory: {d}")
    for e in cfg.experiments.values():
        validate_experiment(cfg, e)


def validate_experiment(cfg: Config, e: Experiment) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", e.id):
        raise GuardError(f"experiment id '{e.id}' must be lowercase [a-z0-9-], max 41 chars")
    if e.type not in EXPERIMENT_TYPES:
        raise GuardError(f"{e.id}: unknown type '{e.type}' (allowed: {', '.join(EXPERIMENT_TYPES)})")
    if not 0 < e.duration_seconds <= cfg.max_duration:
        raise GuardError(f"{e.id}: duration_seconds must be 1..{cfg.max_duration}")
    if e.type in ("pod-delete", "network-partition"):
        if not SELECTOR_RE.fullmatch(e.selector):
            raise GuardError(f"{e.id}: selector must be 'key=value[,key=value]' (equality only)")
    if not 0 <= e.probe_port <= 65535:
        raise GuardError(f"{e.id}: probe_port must be 0..65535")
    if e.type == "scale-zero" and not TARGET_RE.fullmatch(e.target):
        raise GuardError(f"{e.id}: target must be deployment/<name> or statefulset/<name>")


# ─────────────────────────── kubectl ───────────────────────────


def kubectl(cfg: Config, *args: str, ns: str | None = None, check: bool = True) -> str:
    cmd = ["kubectl"]
    if cfg.context:
        cmd += ["--context", cfg.context]
    cmd += ["-n", ns or cfg.namespace, *args]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if check and r.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def kjson(cfg: Config, *args: str, ns: str | None = None) -> dict:
    return json.loads(kubectl(cfg, *args, "-o", "json", ns=ns))


def pods(cfg: Config, selector: str, ns: str | None = None) -> list[dict]:
    return kjson(cfg, "get", "pods", "-l", selector, ns=ns)["items"]


def pod_ready(p: dict) -> bool:
    for c in p.get("status", {}).get("conditions", []):
        if c.get("type") == "Ready":
            return c.get("status") == "True"
    return False


def not_ready_pods(cfg: Config, ns: str) -> set[str]:
    out = set()
    for p in kjson(cfg, "get", "pods", ns=ns)["items"]:
        if p.get("status", {}).get("phase") in ("Succeeded",):
            continue  # finished Jobs are not failures
        if not pod_ready(p):
            out.add(p["metadata"]["name"])
    return out


def current_context(cfg: Config) -> str:
    if cfg.context:
        return cfg.context
    r = subprocess.run(["kubectl", "config", "current-context"], capture_output=True, text=True)
    return r.stdout.strip() or "(unknown)"


# ─────────────────────────── run state ───────────────────────────


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(exp_id: str) -> str:
    return f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{exp_id}"


class RunState:
    def __init__(self, cfg: Config, run_id: str):
        self.dir = cfg.state_root / run_id
        self.file = self.dir / "state.json"
        self.lock = self.dir / ".lock"

    def read(self) -> dict:
        return json.loads(self.file.read_text())

    def write(self, data: dict) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        tmp.replace(self.file)

    def update(self, **kv: object) -> dict:
        d = self.read()
        d.update(kv)
        self.write(d)
        return d


@contextmanager
def run_lock(rs: RunState) -> Iterator[None]:
    """Serializes inject and rollback of one run (observer, timer and manual rollback)."""
    rs.lock.touch(exist_ok=True)
    with rs.lock.open("r") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        yield


def log(rs: RunState, line: str) -> None:
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    text = f"{stamp} {line}"
    print(text, flush=True)
    with (rs.dir / "observe.log").open("a") as f:
        f.write(text + "\n")


# ─────────────────────────── inject / rollback ───────────────────────────


def selector_dict(selector: str) -> dict[str, str]:
    return dict(kv.split("=", 1) for kv in selector.split(","))


def blast_radius(cfg: Config, e: Experiment) -> dict:
    info: dict = {"namespace": cfg.namespace, "context": current_context(cfg), "type": e.type}
    if e.type in ("pod-delete", "network-partition"):
        ps = pods(cfg, e.selector)
        info["pods"] = [p["metadata"]["name"] for p in ps]
        if e.type == "network-partition":
            info["probe"] = (f"creates 2 short-lived pods ({cfg.probe_image}, non-root) in {cfg.namespace} "
                             "to verify the NetworkPolicy is enforced")
        if not ps:
            raise GuardError(f"{e.id}: selector '{e.selector}' matches no pods in {cfg.namespace}")
    else:
        obj = kjson(cfg, "get", e.target)
        info["target"] = e.target
        info["replicas"] = obj["spec"].get("replicas", 1)
    return info


def inject(cfg: Config, e: Experiment, rs: RunState) -> dict:
    """Apply the fault and return the undo record.

    The rollback timer is armed before this is called, so it may fire at any moment. Holding
    the run lock makes that race safe: a rollback either ran first (we refuse to inject) or
    waits until the undo is recorded and the change applied (it then undoes it).
    """
    with run_lock(rs):
        if rs.read().get("rolled_back_at"):
            raise RuntimeError("run was rolled back before the fault was injected — nothing changed")
        return _inject_locked(cfg, e, rs)


def _inject_locked(cfg: Config, e: Experiment, rs: RunState) -> dict:
    """Writes the undo record BEFORE changing the cluster."""
    run_id = rs.dir.name
    if e.type == "network-partition":
        name = f"k8s-chaos-{e.id}"[:63]
        undo = {"kind": "networkpolicy", "name": name}
        rs.update(undo=undo)  # record first: a crash after apply must still be undoable
        policy = {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": name, "namespace": cfg.namespace, "labels": {LABEL_RUN: run_id}},
            "spec": {
                "podSelector": {"matchLabels": selector_dict(e.selector)},
                "policyTypes": ["Ingress"],
                "ingress": [],
            },
        }
        apply_stdin(cfg, policy)
        if e.restart_targets:
            # existing TCP connections survive a new NetworkPolicy (conntrack) → restart targets
            kubectl(cfg, "delete", "pods", "-l", e.selector, "--wait=false")
        return undo
    if e.type == "pod-delete":
        undo = {"kind": "wait-ready", "selector": e.selector}
        rs.update(undo=undo)
        kubectl(cfg, "delete", "pods", "-l", e.selector, "--wait=false")
        return undo
    # scale-zero
    replicas = kjson(cfg, "get", e.target)["spec"].get("replicas", 1)
    undo = {"kind": "scale", "target": e.target, "replicas": replicas}
    rs.update(undo=undo)
    kubectl(cfg, "scale", e.target, "--replicas=0")
    return undo


def apply_stdin(cfg: Config, obj: dict) -> None:
    cmd = ["kubectl"] + (["--context", cfg.context] if cfg.context else []) + ["apply", "-f", "-"]
    r = subprocess.run(cmd, input=json.dumps(obj), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"kubectl apply failed: {r.stderr.strip()[:300]}")


def probe_target(cfg: Config, e: Experiment) -> tuple[str, int] | None:
    """(pod IP, port) of a running target pod, or None if there is nothing to probe."""
    for p in pods(cfg, e.selector):
        ip = p.get("status", {}).get("podIP")
        if not ip or p.get("status", {}).get("phase") != "Running" or p["metadata"].get("deletionTimestamp"):
            continue
        port = e.probe_port
        if not port:
            for c in p.get("spec", {}).get("containers", []):
                for cp in c.get("ports", []):
                    if cp.get("protocol", "TCP") == "TCP" and cp.get("containerPort"):
                        port = cp["containerPort"]
                        break
                if port:
                    break
        return (ip, port) if port else None
    return None


def probe_connect(cfg: Config, rs: RunState, e: Experiment, tag: str) -> tuple[bool | None, str]:
    """Open a fresh TCP connection to a target pod from a throwaway pod in the namespace.

    Returns (True, detail) if it connected, (False, detail) if it did not, (None, detail) if
    the probe itself could not run (no port, image pull, admission, timeout) — inconclusive.
    A fresh connection matters: NetworkPolicy does not cut connections that already exist.
    """
    target = probe_target(cfg, e)
    for _ in range(PROBE_TARGET_WAIT_S):  # restart_targets: replacement pods may still be starting
        if target is not None:
            break
        time.sleep(1)
        target = probe_target(cfg, e)
    if target is None:
        return None, "no running target pod with a TCP port (set probe_port)"
    ip, port = target
    name = f"k8s-chaos-probe-{tag}-{os.getpid()}-{int(time.time()) % 100000}"
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": cfg.namespace, "labels": {LABEL_RUN: rs.dir.name}},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "probe",
                "image": cfg.probe_image,
                "command": ["nc", "-z", "-w", "3", ip, str(port)],
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "resources": {"requests": {"cpu": "10m", "memory": "8Mi"},
                              "limits": {"cpu": "100m", "memory": "16Mi"}},
            }],
        },
    }
    try:
        apply_stdin(cfg, pod)
        end = time.time() + PROBE_POD_TIMEOUT_S
        while time.time() < end:
            phase = kjson(cfg, "get", "pod", name).get("status", {}).get("phase")
            if phase == "Succeeded":
                return True, f"connected to {ip}:{port}"
            if phase == "Failed":
                return False, f"could not connect to {ip}:{port}"
            time.sleep(1)
        return None, f"probe pod did not finish in {PROBE_POD_TIMEOUT_S}s (image pull?)"
    except RuntimeError as ex:
        return None, f"probe pod failed to run: {str(ex)[:200]}"
    finally:
        kubectl(cfg, "delete", "pod", name, "--ignore-not-found", "--wait=false", check=False)


def verify_partition(cfg: Config, e: Experiment, rs: RunState) -> None:
    """After a network-partition inject: prove the CNI enforces it, or roll back and fail.

    Without this, a CNI that ignores NetworkPolicy (e.g. plain Flannel) makes the run look
    like "the app survived" when nothing was cut.
    """
    probe = rs.read().get("probe", {})
    after: bool | None = None
    if probe.get("before") is not True:
        verdict, detail = "inconclusive", f"baseline probe did not connect ({probe.get('before_detail')})"
    else:
        after, detail = probe_connect(cfg, rs, e, "after")
        if rs.read().get("rolled_back_at"):
            verdict, detail = "inconclusive", "rolled back before the probe finished"
        else:
            verdict = {True: "not-enforced", False: "enforced", None: "inconclusive"}[after]
    rs.update(probe={**probe, "after": after, "after_detail": detail, "verdict": verdict})
    log(rs, f"PROBE after inject: {verdict} — {detail}")
    if verdict == "not-enforced":
        rollback(cfg, rs, "not-enforced")
        log(rs, "ROLLBACK (NetworkPolicy not enforced)")
        raise RuntimeError(
            "the NetworkPolicy was created but NOT enforced — a fresh connection to the target still "
            "succeeded. This cluster's CNI probably does not implement NetworkPolicy, so the "
            "experiment would prove nothing. Rolled back.")


def rollback(cfg: Config, rs: RunState, reason: str) -> bool:
    """Undo the recorded change. Idempotent and safe to call concurrently (file lock)."""
    with run_lock(rs):
        st = rs.read()
        if st.get("rolled_back_at"):
            return False
        undo = st.get("undo")
        if undo:
            if undo["kind"] == "networkpolicy":
                kubectl(cfg, "delete", "networkpolicy", undo["name"], "--ignore-not-found")
            elif undo["kind"] == "scale":
                kubectl(cfg, "scale", undo["target"], f"--replicas={undo['replicas']}")
            # wait-ready: nothing to undo; the observer reports recovery time
        rs.update(rolled_back_at=now_iso(), rollback_reason=reason, status="rolled_back")
        return True


def timer_seconds(cfg: Config, e: Experiment) -> int:
    """Backstop delay: duration + grace, capped by max_duration_seconds (validated >= duration)."""
    return min(e.duration_seconds + TIMER_GRACE_S, cfg.max_duration)


def arm_timer(cfg: Config, run_id: str, seconds: int) -> int:
    """Detached process that rolls back after `seconds`, even if Claude/terminal dies."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--config", str(cfg.path),
           "rollback", run_id, "--after", str(seconds), "--reason", "timer"]
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    return p.pid


# ─────────────────────────── observe ───────────────────────────


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PortForwards:
    """One kubectl port-forward per (service, port); restarted when it dies (pod replaced)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.procs: dict[tuple[str, int], tuple[subprocess.Popen, int]] = {}

    def url(self, service: str, port: int) -> str:
        key = (service, port)
        entry = self.procs.get(key)
        if entry is None or entry[0].poll() is not None:
            local = free_port()
            cmd = ["kubectl"] + (["--context", self.cfg.context] if self.cfg.context else [])
            cmd += ["-n", self.cfg.namespace, "port-forward", f"svc/{service}", f"{local}:{port}"]
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.procs[key] = (p, local)
            time.sleep(2)
        return f"http://127.0.0.1:{self.procs[key][1]}"

    def drop(self, service: str, port: int) -> None:
        entry = self.procs.pop((service, port), None)
        if entry:
            entry[0].terminate()

    def reset(self) -> None:
        for p, _ in self.procs.values():
            p.terminate()
        self.procs.clear()

    def close(self) -> None:
        self.reset()


def http_sample(pf: PortForwards, check: dict) -> str:
    """One HTTP check. ERR means no HTTP response even through a fresh port-forward.

    kubectl port-forward pins one pod; when that pod is deleted the tunnel breaks while
    the Service may already route to a new pod — so retry once on a new tunnel before
    recording ERR, to measure the Service rather than the tunnel.
    """
    service, port = check["service"], int(check.get("port", 80))
    for attempt in (1, 2):
        url = pf.url(service, port) + check["path"]
        try:
            with urllib.request.urlopen(url, timeout=4) as resp:
                code, body = resp.status, resp.read(65536)
            break
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read(65536)
            break
        except Exception:
            pf.drop(service, port)
            if attempt == 2:
                return "ERR"
    out = str(code)
    field_name = check.get("record_json_field")
    if field_name:
        try:
            out += f"({json.loads(body).get(field_name)})"
        except Exception:
            out += "(-)"
    return out


def restart_sample(cfg: Config, check: dict) -> str:
    ps = pods(cfg, check["selector"])
    total = sum(c.get("restartCount", 0) for p in ps for c in p.get("status", {}).get("containerStatuses", []))
    ready = sum(pod_ready(p) for p in ps)
    return f"restarts={total} ready={ready}/{len(ps)}"


def sample_line(cfg: Config, pf: PortForwards, phase: str) -> tuple[str, bool]:
    parts, healthy = [], True
    for c in cfg.http_checks:
        v = http_sample(pf, c)
        healthy &= v.split("(")[0] == str(c.get("expect_status", 200))
        parts.append(f"{c['name']}={v}")
    for c in cfg.restart_checks:
        try:
            parts.append(f"{c['name']}:{restart_sample(cfg, c)}")
        except Exception:
            parts.append(f"{c['name']}:ERR")
    return f"{phase:<8} {'OK ' if healthy else 'BAD'} " + " ".join(parts), healthy


def _deadline_rollback(cfg: Config, rs: RunState, done: threading.Event) -> None:
    try:
        rollback(cfg, rs, "duration")
    except Exception as ex:  # the main loop retries; the detached timer is still armed
        log(rs, f"deadline rollback failed, retrying from the main loop: {ex}")
    finally:
        done.set()


def observe(cfg: Config, e: Experiment, rs: RunState, baseline_samples: int = 2) -> None:
    pf = PortForwards(cfg)
    abort_base = {ns: not_ready_pods(cfg, ns) for ns in cfg.abort_namespaces}
    done = threading.Event()
    deadline_timer: threading.Timer | None = None
    try:
        for _ in range(baseline_samples):
            line, _ok = sample_line(cfg, pf, "baseline")
            log(rs, line)
            time.sleep(cfg.interval)
        if e.type == "network-partition":
            # baseline: the probe must connect BEFORE the cut, or its "after" result means nothing
            ok, detail = probe_connect(cfg, rs, e, "before")
            rs.update(probe={"before": ok, "before_detail": detail})
            log(rs, f"PROBE before inject: {'connected' if ok else 'inconclusive'} — {detail}")
        # Arm the timer BEFORE touching the cluster: if this process dies at any point after
        # inject() starts, the detached timer is already running to undo it.
        rs.update(timer_pid=arm_timer(cfg, rs.dir.name, timer_seconds(cfg, e)), timer_armed_at=now_iso())
        # In-process deadline: rolls back on time even while a slow sample is in flight
        # (the run lock makes it safe against an inject still in progress).
        deadline_timer = threading.Timer(e.duration_seconds, _deadline_rollback, (cfg, rs, done))
        deadline_timer.daemon = True
        deadline_timer.start()
        log(rs, f"INJECT {e.type} ({e.id}) — auto-rollback in {e.duration_seconds}s")
        inject(cfg, e, rs)
        rs.update(status="injected", injected_at=now_iso())
        if e.type == "network-partition":
            verify_partition(cfg, e, rs)
        pf.reset()  # targets may be restarting; reconnect lazily
        while not done.is_set() and not rs.read().get("rolled_back_at"):
            for ns, base in abort_base.items():
                new_bad = not_ready_pods(cfg, ns) - base
                if new_bad:
                    log(rs, f"ABORT pods in protected namespace '{ns}' became NotReady: {sorted(new_bad)}")
                    rollback(cfg, rs, f"abort:{ns}")
                    break
            line, _ok = sample_line(cfg, pf, "chaos")
            log(rs, line)
            done.wait(cfg.interval)
        rollback(cfg, rs, "duration")  # no-op unless the deadline thread failed
        reason = rs.read().get("rollback_reason")
        log(rs, "ROLLBACK (duration reached)" if reason == "duration" else f"ROLLBACK already done ({reason})")
        pf.reset()
        end = time.time() + DEFAULT_POST_OBSERVE_S
        while time.time() < end:
            line, _ok = sample_line(cfg, pf, "after")
            log(rs, line)
            time.sleep(cfg.interval)
        rs.update(status="done", finished_at=now_iso())
        log(rs, f"DONE run={rs.dir.name}")
    finally:
        if deadline_timer:
            deadline_timer.cancel()
        pf.close()
        st = rs.read()
        # undo is recorded before the cluster changes, so this also covers an inject() that
        # failed halfway (status still "created")
        if st.get("undo") and not st.get("rolled_back_at"):
            rollback(cfg, rs, "observer-exit")
            log(rs, "ROLLBACK (observer exited early)")


# ─────────────────────────── commands ───────────────────────────


def cmd_check(cfg: Config, _args: argparse.Namespace) -> int:
    print(f"config:    {cfg.path}")
    print(f"context:   {current_context(cfg)}")
    print(f"namespace: {cfg.namespace} (forbidden: {', '.join(cfg.forbidden)})")
    for tool in ("kubectl",):
        if not shutil.which(tool):
            raise GuardError(f"{tool} not found in PATH")
    kubectl(cfg, "get", "namespace", cfg.namespace, ns="default")
    for verb, res in (("delete", "pods"), ("create", "networkpolicies"), ("patch", "deployments/scale"),
                     ("create", "pods")):  # create pods: network-partition enforcement probe
        ok = kubectl(cfg, "auth", "can-i", verb, res, check=False).strip() == "yes"
        print(f"can-i {verb} {res}: {'yes' if ok else 'NO'}")
    print(f"experiments: {', '.join(cfg.experiments) or '(none)'}")
    print("OK")
    return 0


def get_exp(cfg: Config, exp_id: str) -> Experiment:
    if exp_id not in cfg.experiments:
        raise GuardError(f"unknown experiment '{exp_id}' (defined: {', '.join(cfg.experiments)})")
    return cfg.experiments[exp_id]


def cmd_show(cfg: Config, args: argparse.Namespace) -> int:
    e = get_exp(cfg, args.experiment)
    info = blast_radius(cfg, e)
    info.update(experiment=e.id, duration_seconds=e.duration_seconds, hypothesis=e.hypothesis)
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def active_runs(cfg: Config) -> list[str]:
    out = []
    if cfg.state_root.is_dir():
        for d in sorted(cfg.state_root.iterdir()):
            f = d / "state.json"
            if f.is_file() and json.loads(f.read_text()).get("status") in ("created", "injected"):
                out.append(d.name)
    return out


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    e = get_exp(cfg, args.experiment)
    if not args.yes:
        raise GuardError("refusing to inject without --yes (show the blast radius to the user first)")
    busy = active_runs(cfg)
    if busy:
        raise GuardError(f"another run is active: {busy} — finish or roll it back first")
    radius = blast_radius(cfg, e)
    run_id = new_run_id(e.id)
    rs = RunState(cfg, run_id)
    rs.dir.mkdir(parents=True)
    rs.write({"run_id": run_id, "experiment": e.__dict__, "blast_radius": radius,
              "status": "created", "created_at": now_iso()})
    print(f"run_id={run_id}  state={rs.dir}", flush=True)

    def _term(_sig: int, _frm: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    try:
        observe(cfg, e, rs)
    except KeyboardInterrupt:
        rollback(cfg, rs, "interrupted")
        log(rs, "ROLLBACK (interrupted)")
        return 130
    return 0


def cmd_rollback(cfg: Config, args: argparse.Namespace) -> int:
    rs = RunState(cfg, args.run_id)
    if not rs.file.is_file():
        raise GuardError(f"no such run: {args.run_id}")
    if args.after:
        time.sleep(args.after)
    did = rollback(cfg, rs, args.reason)
    print("rolled back" if did else "already rolled back")
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    if args.run_id:
        print(RunState(cfg, args.run_id).file.read_text())
        return 0
    if not cfg.state_root.is_dir():
        print("(no runs)")
        return 0
    for d in sorted(cfg.state_root.iterdir()):
        f = d / "state.json"
        if f.is_file():
            s = json.loads(f.read_text())
            print(f"{d.name}  {s.get('status')}  {s.get('rollback_reason', '')}")
    return 0


def render_rbac(cfg: Config) -> str:
    if not cfg.prometheus:
        raise GuardError("[observability].prometheus is required to render RBAC")
    prom_ns, prom_svc = cfg.prometheus.split("/", 1)
    text = (PLUGIN_ROOT / "rbac" / "reader.yaml").read_text()
    # drop the template's explanatory header (it names the placeholders)
    text = "# Generated by k8s-chaos `chaos.py rbac` — read-only identity for the diagnosis agent.\n" \
        + text[text.index("apiVersion:"):]
    for k, v in (("__NS__", cfg.namespace), ("__SA__", cfg.service_account),
                 ("__PROM_NS__", prom_ns), ("__PROM_SVC__", prom_svc)):
        text = text.replace(k, v)
    return text


def cmd_rbac(cfg: Config, _args: argparse.Namespace) -> int:
    print(render_rbac(cfg), end="")
    return 0


def reader_kubeconfig(cfg: Config) -> str:
    """Kubeconfig with the cluster endpoint + CA only — no user credentials."""
    view = json.loads(subprocess.run(
        ["kubectl", "config", "view", "--minify", "--raw", "-o", "json"]
        + (["--context", cfg.context] if cfg.context else []),
        capture_output=True, text=True, check=True).stdout)
    cluster = dict(view["clusters"][0]["cluster"])
    if "certificate-authority" in cluster:  # file path → inline, so the file is self-contained
        import base64
        cluster["certificate-authority-data"] = base64.b64encode(
            Path(cluster.pop("certificate-authority")).read_bytes()).decode()
    cluster = {k: v for k, v in cluster.items()
               if k in ("server", "certificate-authority-data", "insecure-skip-tls-verify", "tls-server-name")}
    return json.dumps({
        "apiVersion": "v1", "kind": "Config",
        "clusters": [{"name": "target", "cluster": cluster}],
        "contexts": [{"name": "reader", "context": {"cluster": "target", "namespace": cfg.namespace}}],
        "current-context": "reader", "users": [],
    })


KC_WRAPPER = """#!/usr/bin/env bash
# read-only kubectl: reader kubeconfig (no credentials) + short-lived token from env only.
# Flags that change identity or target are refused, so the agent cannot swap in other
# credentials (e.g. --token= to fall back to an admin kubeconfig). File inputs (-f/-k) are
# refused too: kubectl echoes unparseable file content in its error message.
for a in "$@"; do
  case "$a" in
    --kubeconfig*|--token*|--as*|--context*|--cluster*|--user*|--server*|-s|-s=*|-s?*|\\
    --certificate-authority*|--client-*|--insecure-skip-tls-verify*|--tls-server-name*|\\
    --username*|--password*|--auth-*|--exec-*|--raw=*http*|\\
    -f|-f?*|--filename*|-k|-k?*|--kustomize*|-R|--recursive*)
      echo "kc: flag not allowed: ${a%%=*}" >&2; exit 2 ;;
  esac
done
exec kubectl --kubeconfig="$K8S_CHAOS_KUBECONFIG" --token="$K8S_CHAOS_TOKEN" "$@"
"""

FILT_WRAPPER = """#!/usr/bin/env bash
# Filter STDIN only (no file arguments): filt '<extended regex>' [max_lines]
# Replaces grep/head/tail, which could read arbitrary files such as ~/.kube/config.
set -euo pipefail
re=${1:?usage: filt REGEX [MAX_LINES]}; n=${2:-200}
[[ $n =~ ^[0-9]+$ ]] || { echo "filt: MAX_LINES must be a number" >&2; exit 2; }
[ $# -le 2 ] || { echo "filt: reads stdin only" >&2; exit 2; }
grep -E -e "$re" | head -n "$n" || true
"""

PROMQ_WRAPPER = """#!/usr/bin/env bash
# Prometheus instant query through the API-server service proxy. usage: promq '<PromQL>'
set -euo pipefail
q=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1]))' "$1")
exec "$(dirname "$0")/kc" get --raw "/api/v1/namespaces/__PROM_NS__/services/__PROM_SVC__/proxy/api/v1/query?query=$q"
"""


def diagnosis_task(cfg: Config, st: dict | None, symptom: str | None, blind: bool) -> str:
    lines = [f"Target namespace: {cfg.namespace}", f"Write the report in: {cfg.report_language}",
             f"Current time (UTC): {now_iso()}"]
    if cfg.source_dirs:
        lines.append("Source directories you may read: " + ", ".join(cfg.source_dirs))
    if st and not blind:
        e = st["experiment"]
        lines += [
            "",
            "A chaos experiment was run on purpose. Explain its impact and why the system behaved "
            "this way; judge whether the hypothesis held.",
            f"- experiment: {e['id']} ({e['type']}), selector/target: {e.get('selector') or e.get('target')}",
            f"- injected_at: {st.get('injected_at')}, rolled_back_at: {st.get('rolled_back_at')}",
            f"- hypothesis: {e.get('hypothesis')}",
        ]
        log_file = Path(st["_dir"]) / "observe.log"
        if log_file.is_file():
            lines += ["- steady-state samples (observer log):", "```", log_file.read_text()[-6000:], "```"]
    else:
        window = ""
        if st:
            window = f" between {st.get('injected_at')} and {st.get('rolled_back_at') or 'now'}"
        lines += ["", "[Incident report] " + (symptom or f"Users reported problems in {cfg.namespace}{window}.")
                  + " Diagnose the root cause."]
    return "\n".join(lines)


def cmd_diagnose(cfg: Config, args: argparse.Namespace) -> int:
    if not shutil.which("claude"):
        raise GuardError("the 'claude' CLI is required for diagnosis")
    if not cfg.prometheus:
        raise GuardError("[observability].prometheus is required for diagnosis")
    st = None
    if args.run_id:
        rs = RunState(cfg, args.run_id)
        if not rs.file.is_file():
            raise GuardError(f"no such run: {args.run_id}")
        st = rs.read() | {"_dir": str(rs.dir)}
        work = rs.dir / ("diagnosis-blind" if args.blind else "diagnosis")
    else:
        work = cfg.path.parent / ".chaos" / "diagnoses" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (work / "bin").mkdir(parents=True, exist_ok=True)
    (work / "reader.kubeconfig").write_text(reader_kubeconfig(cfg))
    prom_ns, prom_svc = cfg.prometheus.split("/", 1)
    for name, body in (("kc", KC_WRAPPER), ("filt", FILT_WRAPPER),
                       ("promq", PROMQ_WRAPPER.replace("__PROM_NS__", prom_ns).replace("__PROM_SVC__", prom_svc))):
        (work / "bin" / name).write_text(body)
        (work / "bin" / name).chmod(0o700)

    # short-lived token → environment only, never written to disk
    token = kubectl(cfg, "create", "token", cfg.service_account, f"--duration={cfg.token_ttl}").strip()
    env = dict(os.environ, K8S_CHAOS_TOKEN=token,
               K8S_CHAOS_KUBECONFIG=str(work / "reader.kubeconfig"),
               KUBECONFIG=str(work / "reader.kubeconfig"))  # a bare `kubectl` also lacks admin creds

    tools = ["Bash"]
    allowed = ["Bash(bin/kc get:*)", "Bash(bin/kc describe:*)", "Bash(bin/kc logs:*)", "Bash(bin/kc top:*)",
               "Bash(bin/promq:*)", "Bash(bin/filt:*)"]
    denied = [f"Read({g})" for g in SECRET_GLOBS] + [f"Grep({g})" for g in SECRET_GLOBS]
    cmd = ["claude", "-p", "--restricted", "--permission-mode", "dontAsk",
           "--append-system-prompt-file", str(PLUGIN_ROOT / "prompts" / "diagnoser.md"),
           "--max-turns", str(cfg.max_turns), "--output-format", "json"]
    if cfg.source_dirs:
        tools += ["Read", "Grep", "Glob"]
        cmd += ["--add-dir", *cfg.source_dirs]
        for d in cfg.source_dirs:
            allowed += [f"Read(/{d}/**)", f"Grep(/{d}/**)", f"Glob(/{d}/**)"]
    cmd += ["--tools", ",".join(tools), "--allowedTools", *allowed, "--disallowedTools", *denied]
    if cfg.model:
        cmd += ["--model", cfg.model]
    task = diagnosis_task(cfg, st, args.symptom, args.blind)
    (work / "task.md").write_text(task)
    print(f"diagnosing… (work dir {work}, max {cfg.max_turns} turns)", flush=True)
    r = subprocess.run(cmd + ["--", task], cwd=work, env=env, capture_output=True, text=True, timeout=1800)
    del env, token
    if r.returncode != 0 and not r.stdout.strip():
        raise RuntimeError(f"claude failed: {r.stderr.strip()[:500]}")
    out = json.loads(r.stdout)
    (work / "result.json").write_text(json.dumps(out, indent=2, ensure_ascii=False))
    report = out.get("result") or ""
    (work / "report.md").write_text(report)
    denials = [d.get("tool_input", {}).get("command") or d.get("tool_name") for d in out.get("permission_denials", [])]
    print(f"report: {work / 'report.md'}")
    print(f"turns={out.get('num_turns')} duration_s={out.get('duration_ms', 0) / 1000:.0f} "
          f"cost_usd={out.get('total_cost_usd')} subtype={out.get('subtype')} denials={len(denials)}")
    for d in denials[:5]:
        print(f"  denied: {str(d)[:100]}")
    return 0 if report else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="chaos.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="chaos.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    p = sub.add_parser("show")
    p.add_argument("experiment")
    p = sub.add_parser("run")
    p.add_argument("experiment")
    p.add_argument("--yes", action="store_true", help="user approved the blast radius")
    p = sub.add_parser("rollback")
    p.add_argument("run_id")
    p.add_argument("--after", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--reason", default="manual")
    p = sub.add_parser("status")
    p.add_argument("run_id", nargs="?")
    sub.add_parser("rbac", help="print the read-only RBAC manifest for the diagnosis agent")
    p = sub.add_parser("diagnose")
    p.add_argument("run_id", nargs="?", help="diagnose a recorded run (omit for a live incident)")
    p.add_argument("--blind", action="store_true", help="do not tell the agent what was injected")
    p.add_argument("--symptom", help="incident description given to the agent (blind/live mode)")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(Path(args.config))
        handler = {"check": cmd_check, "show": cmd_show, "run": cmd_run, "rollback": cmd_rollback,
                   "status": cmd_status, "rbac": cmd_rbac, "diagnose": cmd_diagnose}[args.cmd]
        return handler(cfg, args)
    except GuardError as ex:
        print(f"REFUSED: {ex}", file=sys.stderr)
        return 2
    except RuntimeError as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
