"""network-partition enforcement probe — no cluster needed (kubectl is mocked).

A CNI that ignores NetworkPolicy must not produce a run that looks like "the app survived".
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import chaos  # noqa: E402

CONFIG = """
[target]
namespace = "dev"
[steady_state]
interval_seconds = 5
[[experiments]]
id = "cut"
type = "network-partition"
selector = "app=redis"
duration_seconds = 1
"""


def pod(name="redis-0", ip="10.0.0.7", ports=(6379,), phase="Running", deleting=False):
    meta = {"name": name}
    if deleting:
        meta["deletionTimestamp"] = "2026-12-02T00:00:00Z"
    return {"metadata": meta, "status": {"phase": phase, "podIP": ip},
            "spec": {"containers": [{"name": "c", "ports": [{"containerPort": p} for p in ports]}]}}


class ProbeBase(unittest.TestCase):
    def setUp(self) -> None:
        d = Path(tempfile.mkdtemp())
        (d / "chaos.toml").write_text(CONFIG)
        self.cfg = chaos.load_config(d / "chaos.toml")
        self.e = self.cfg.experiments["cut"]
        self.rs = chaos.RunState(self.cfg, chaos.new_run_id("cut"))
        self.rs.dir.mkdir(parents=True)
        self.rs.write({"status": "created"})
        self.kubectl_calls: list[tuple] = []
        for p in (
            mock.patch.object(chaos, "kubectl", side_effect=lambda _c, *a, **_k: self.kubectl_calls.append(a) or ""),
            mock.patch.object(chaos, "arm_timer", return_value=4242),
            mock.patch.object(chaos, "log"),
            mock.patch.object(chaos, "DEFAULT_POST_OBSERVE_S", 0),
            mock.patch.object(chaos.time, "sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)


class VerdictTests(ProbeBase):
    """observe() + verify_partition with probe_connect mocked."""

    def run_with(self, before, after) -> None:
        results = {"before": (before, "b"), "after": (after, "a")}
        self.after_called = False

        def fake(_c, _r, _e, tag):
            self.after_called |= tag == "after"
            return results[tag]

        with mock.patch.object(chaos, "probe_connect", side_effect=fake), \
             mock.patch.object(chaos, "apply_stdin"):
            chaos.observe(self.cfg, self.e, self.rs, baseline_samples=0)

    def test_not_enforced_rolls_back_and_fails(self) -> None:
        with self.assertRaises(RuntimeError) as cm:
            self.run_with(before=True, after=True)
        self.assertIn("NOT enforced", str(cm.exception))
        st = self.rs.read()
        self.assertEqual(st["probe"]["verdict"], "not-enforced")
        self.assertEqual(st["rollback_reason"], "not-enforced")
        self.assertIn(("delete", "networkpolicy", "k8s-chaos-cut", "--ignore-not-found"), self.kubectl_calls)

    def test_enforced_runs_normally(self) -> None:
        self.run_with(before=True, after=False)
        st = self.rs.read()
        self.assertEqual(st["probe"]["verdict"], "enforced")
        self.assertEqual(st["rollback_reason"], "duration")
        self.assertEqual(st["status"], "done")

    def test_baseline_failure_is_inconclusive_not_fatal(self) -> None:
        self.run_with(before=None, after=True)
        st = self.rs.read()
        self.assertEqual(st["probe"]["verdict"], "inconclusive")
        self.assertFalse(self.after_called, "no 'after' probe without a working baseline")
        self.assertEqual(st["status"], "done")


class ProbePodTests(ProbeBase):
    """probe_connect / probe_target with the Kubernetes API mocked."""

    def probe(self, phase=None, pods_list=None, apply_error=None):
        applied = []

        def apply(_c, obj):
            if apply_error:
                raise RuntimeError(apply_error)
            applied.append(obj)

        with mock.patch.object(chaos, "pods", return_value=pods_list if pods_list is not None else [pod()]), \
             mock.patch.object(chaos, "apply_stdin", side_effect=apply), \
             mock.patch.object(chaos, "kjson", return_value={"status": {"phase": phase}}), \
             mock.patch.object(chaos, "PROBE_POD_TIMEOUT_S", 0.05):
            result = chaos.probe_connect(self.cfg, self.rs, self.e, "after")
        return result, applied

    def test_succeeded_means_connected(self) -> None:
        (ok, detail), applied = self.probe(phase="Succeeded")
        self.assertIs(ok, True)
        c = applied[0]["spec"]["containers"][0]
        self.assertEqual(c["command"], ["nc", "-z", "-w", "3", "10.0.0.7", "6379"])
        self.assertEqual(c["image"], chaos.DEFAULT_PROBE_IMAGE)
        self.assertTrue(applied[0]["spec"]["securityContext"]["runAsNonRoot"])
        self.assertEqual(applied[0]["metadata"]["labels"][chaos.LABEL_RUN], self.rs.dir.name)
        deletes = [a for a in self.kubectl_calls if a[:2] == ("delete", "pod")]
        self.assertEqual(len(deletes), 1, "probe pod must always be cleaned up")

    def test_failed_means_blocked(self) -> None:
        (ok, _), _ = self.probe(phase="Failed")
        self.assertIs(ok, False)

    def test_pending_too_long_is_inconclusive(self) -> None:
        (ok, detail), _ = self.probe(phase="Pending")
        self.assertIsNone(ok)
        self.assertIn("did not finish", detail)

    def test_admission_rejection_is_inconclusive_and_cleaned(self) -> None:
        (ok, detail), _ = self.probe(apply_error="forbidden: violates PodSecurity")
        self.assertIsNone(ok)
        self.assertIn("forbidden", detail)
        self.assertTrue(any(a[:2] == ("delete", "pod") for a in self.kubectl_calls))

    def test_no_port_is_inconclusive(self) -> None:
        with mock.patch.object(chaos, "PROBE_TARGET_WAIT_S", 0):
            (ok, detail), applied = self.probe(phase="Succeeded", pods_list=[pod(ports=())])
        self.assertIsNone(ok)
        self.assertEqual(applied, [], "no pod is created when there is nothing to probe")

    def test_probe_port_overrides_container_port(self) -> None:
        self.e.probe_port = 6380
        (_, _), applied = self.probe(phase="Failed")
        self.assertEqual(applied[0]["spec"]["containers"][0]["command"][-1], "6380")

    def test_terminating_pods_are_skipped(self) -> None:
        with mock.patch.object(chaos, "pods", return_value=[pod(ip="10.0.0.1", deleting=True), pod(ip="10.0.0.2")]):
            self.assertEqual(chaos.probe_target(self.cfg, self.e), ("10.0.0.2", 6379))


class ConfigTests(unittest.TestCase):
    def test_bad_image_and_port_refused(self) -> None:
        d = Path(tempfile.mkdtemp())
        for extra, frag in (('[probe]\nimage = "busybox; rm -rf /"\n', "[probe].image"),
                            ("", "probe_port")):
            text = CONFIG + ("probe_port = 70000\n" if not extra else "") + extra
            (d / "chaos.toml").write_text(text)
            with self.assertRaises(chaos.GuardError) as cm:
                chaos.load_config(d / "chaos.toml")
            self.assertIn(frag, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
