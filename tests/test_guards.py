"""Safety guards — no cluster needed.  Run: python3 -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import chaos  # noqa: E402

BASE = """
[target]
namespace = "{ns}"
[safety]
forbidden_namespaces = ["prod"]
max_duration_seconds = 600
abort_on_other_namespaces = ["prod"]
[[experiments]]
id = "{eid}"
type = "{etype}"
selector = "{sel}"
target = "{target}"
duration_seconds = {dur}
"""


def cfg_text(ns="dev", eid="exp-1", etype="pod-delete", sel="app=web", target="", dur=60):
    return BASE.format(ns=ns, eid=eid, etype=etype, sel=sel, target=target, dur=dur)


class GuardTests(unittest.TestCase):
    def load(self, text: str) -> chaos.Config:
        d = tempfile.mkdtemp()
        p = Path(d) / "chaos.toml"
        p.write_text(text)
        return chaos.load_config(p)

    def refused(self, text: str, fragment: str) -> None:
        with self.assertRaises(chaos.GuardError) as cm:
            self.load(text)
        self.assertIn(fragment, str(cm.exception))

    def test_valid(self):
        cfg = self.load(cfg_text())
        self.assertEqual(cfg.experiments["exp-1"].type, "pod-delete")

    def test_forbidden_namespace(self):
        self.refused(cfg_text(ns="prod"), "forbidden")

    def test_system_namespace_floor(self):
        # kube-system is refused even when not listed in forbidden_namespaces
        self.refused(cfg_text(ns="kube-system"), "forbidden")

    def test_empty_namespace(self):
        self.refused(cfg_text(ns=""), "namespace is required")

    def test_duration_over_cap(self):
        self.refused(cfg_text(dur=601), "duration_seconds")

    def test_unknown_type(self):
        self.refused(cfg_text(etype="node-drain"), "unknown type")

    def test_selector_injection(self):
        self.refused(cfg_text(sel="app=web; kubectl delete ns dev"), "selector")
        self.refused(cfg_text(sel="app in (a,b)"), "selector")
        self.refused(cfg_text(sel=""), "selector")

    def test_scale_target(self):
        self.refused(cfg_text(etype="scale-zero", target="namespace/dev"), "target")
        self.load(cfg_text(etype="scale-zero", target="deployment/web"))

    def test_bad_id(self):
        self.refused(cfg_text(eid="Bad_ID"), "experiment id")

    def test_run_requires_yes(self):
        d = tempfile.mkdtemp()
        p = Path(d) / "chaos.toml"
        p.write_text(cfg_text())
        rc = chaos.main(["--config", str(p), "run", "exp-1"])
        self.assertEqual(rc, 2)

    def test_unknown_experiment(self):
        d = tempfile.mkdtemp()
        p = Path(d) / "chaos.toml"
        p.write_text(cfg_text())
        self.assertEqual(chaos.main(["--config", str(p), "show", "nope"]), 2)

    def test_example_config_is_valid(self):
        ex = Path(__file__).resolve().parent.parent / "examples" / "chaos.toml"
        cfg = chaos.load_config(ex)
        self.assertEqual(len(cfg.experiments), 3)


if __name__ == "__main__":
    unittest.main()
