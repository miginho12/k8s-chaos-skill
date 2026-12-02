"""Inject/rollback ordering and races — no cluster needed (kubectl is mocked).

The rollback timer is armed before the cluster changes, so it can fire at any moment;
these tests pin down that every interleaving leaves the cluster clean.
"""

import sys
import tempfile
import threading
import time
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
id = "kill"
type = "pod-delete"
selector = "app=web"
duration_seconds = 1
[[experiments]]
id = "cut"
type = "network-partition"
selector = "app=web"
duration_seconds = 1
"""


class OrderingTests(unittest.TestCase):
    def setUp(self) -> None:
        d = Path(tempfile.mkdtemp())
        (d / "chaos.toml").write_text(CONFIG)
        self.cfg = chaos.load_config(d / "chaos.toml")
        self.events: list[str] = []
        patches = [
            mock.patch.object(chaos, "kubectl", side_effect=lambda _c, *a, **_k: self.events.append("kubectl " + " ".join(a)) or ""),
            mock.patch.object(chaos, "apply_stdin", side_effect=lambda _c, o: self.events.append("apply " + o["kind"])),
            mock.patch.object(chaos, "arm_timer", side_effect=lambda _c, _r, secs: self.events.append(f"arm_timer {secs}") or 4242),
            # enforcement probe (tested in test_probe.py): connects before the cut, not after
            mock.patch.object(chaos, "probe_connect", side_effect=lambda _c, _r, _e, tag: (tag == "before", tag)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def new_run(self, exp_id: str) -> chaos.RunState:
        rs = chaos.RunState(self.cfg, chaos.new_run_id(exp_id))
        rs.dir.mkdir(parents=True)
        rs.write({"status": "created"})
        return rs

    def observe_fast(self, exp_id: str, rs: chaos.RunState) -> None:
        with mock.patch.object(chaos, "DEFAULT_POST_OBSERVE_S", 0), \
             mock.patch.object(chaos.time, "sleep"), \
             mock.patch.object(chaos, "log"):
            chaos.observe(self.cfg, self.cfg.experiments[exp_id], rs, baseline_samples=0)

    def test_timer_armed_before_cluster_changes(self) -> None:
        rs = self.new_run("kill")
        self.observe_fast("kill", rs)
        first_change = next(i for i, ev in enumerate(self.events) if ev.startswith("kubectl delete"))
        self.assertLess(self.events.index("arm_timer 6"), first_change, self.events)
        st = rs.read()
        self.assertEqual(st["timer_pid"], 4242)
        self.assertLessEqual(st["timer_armed_at"], st["injected_at"])

    def test_timer_backstop_has_grace_but_never_exceeds_cap(self) -> None:
        e = self.cfg.experiments["kill"]  # duration 1
        self.assertEqual(chaos.timer_seconds(self.cfg, e), 1 + chaos.TIMER_GRACE_S)
        self.cfg.max_duration = 3
        self.assertEqual(chaos.timer_seconds(self.cfg, e), 3)
        self.cfg.max_duration = 1  # duration == cap → no grace at all
        self.assertEqual(chaos.timer_seconds(self.cfg, e), 1)

    def test_observer_rolls_back_on_time_despite_slow_sample(self) -> None:
        rs = self.new_run("cut")  # duration 1s
        stamps: dict[str, float] = {}
        slow = threading.Event()

        def slow_sample(_cfg, _pf, phase):
            if phase == "chaos":
                slow.wait(3)  # e.g. a check timing out through a broken tunnel
            return f"{phase} OK", True

        def kubectl(_c, *a, **_k):
            if a[:2] == ("delete", "networkpolicy"):
                stamps["undo"] = time.monotonic()
            return ""

        def apply(_c, _o):
            stamps["inject"] = time.monotonic()

        with mock.patch.object(chaos, "sample_line", side_effect=slow_sample), \
             mock.patch.object(chaos, "kubectl", side_effect=kubectl), \
             mock.patch.object(chaos, "apply_stdin", side_effect=apply):
            self.observe_fast("cut", rs)
        self.assertLess(stamps["undo"] - stamps["inject"], 2.0, "rollback waited for the slow sample")
        self.assertEqual(rs.read()["rollback_reason"], "duration")

    def test_timer_fired_first_blocks_inject(self) -> None:
        rs = self.new_run("cut")
        self.assertTrue(chaos.rollback(self.cfg, rs, "timer"))  # nothing recorded yet → no-op undo
        with self.assertRaises(RuntimeError):
            chaos.inject(self.cfg, self.cfg.experiments["cut"], rs)
        self.assertEqual(self.events, [], "cluster must not be touched after an early rollback")

    def test_rollback_during_inject_waits_and_undoes(self) -> None:
        rs = self.new_run("cut")
        result: dict = {}

        def apply_and_race(_cfg, _obj) -> None:
            # the timer fires while the NetworkPolicy is being created
            t = threading.Thread(target=lambda: result.update(did=chaos.rollback(self.cfg, rs, "timer")))
            t.start()
            time.sleep(0.3)
            result["blocked"] = t.is_alive()
            result["thread"] = t
            self.events.append("apply NetworkPolicy")

        with mock.patch.object(chaos, "apply_stdin", side_effect=apply_and_race):
            chaos.inject(self.cfg, self.cfg.experiments["cut"], rs)
        result["thread"].join(5)
        self.assertTrue(result["blocked"], "rollback must wait for the in-flight inject")
        self.assertTrue(result["did"])
        self.assertEqual(self.events, ["apply NetworkPolicy", "kubectl delete networkpolicy k8s-chaos-cut --ignore-not-found"])
        self.assertEqual(rs.read()["rollback_reason"], "timer")

    def test_failed_inject_is_rolled_back_on_exit(self) -> None:
        rs = self.new_run("cut")
        with mock.patch.object(chaos, "apply_stdin", side_effect=RuntimeError("apply failed halfway")), \
             self.assertRaises(RuntimeError):
            self.observe_fast("cut", rs)
        st = rs.read()
        self.assertEqual(st["status"], "rolled_back")
        self.assertEqual(st["rollback_reason"], "observer-exit")
        self.assertIn("kubectl delete networkpolicy k8s-chaos-cut --ignore-not-found", self.events)


if __name__ == "__main__":
    unittest.main()
