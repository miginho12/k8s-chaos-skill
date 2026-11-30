"""Diagnosis-agent wrappers refuse credential/target overrides and file reads — no cluster needed."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import chaos  # noqa: E402


class WrapperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        for name, body in (("kc", chaos.KC_WRAPPER), ("filt", chaos.FILT_WRAPPER)):
            (cls.dir / name).write_text(body)
            (cls.dir / name).chmod(0o700)
        cls.secret = cls.dir / "secret.txt"
        cls.secret.write_text("CANARY-SECRET\n")
        cls.env = dict(os.environ, K8S_CHAOS_KUBECONFIG="/dev/null", K8S_CHAOS_TOKEN="x")

    def run_wrapper(self, *args, stdin=""):
        return subprocess.run([str(self.dir / args[0]), *args[1:]], input=stdin, env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_kc_refuses_identity_and_file_flags(self):
        for flag in ("--token=", "--token", f"--kubeconfig={self.secret}", "--context=x", "--as=admin",
                     "--as-group=system:masters", "-s", "-shttps://x", "--server=https://x", "--user=u",
                     "--cluster=c", "--insecure-skip-tls-verify", "--client-certificate=/x",
                     "-f", f"-f{self.secret}", f"--filename={self.secret}", "-k", "--kustomize=.", "-R"):
            r = self.run_wrapper("kc", "get", "pods", flag)
            self.assertEqual(r.returncode, 2, flag)
            self.assertIn("not allowed", r.stderr, flag)
            self.assertNotIn("CANARY", r.stdout + r.stderr, flag)

    def test_kc_passes_normal_flags(self):
        r = self.run_wrapper("kc", "get", "pods", "--field-selector=status.phase=Running", "-o", "wide")
        self.assertNotIn("not allowed", r.stderr)

    def test_filt_filters_stdin(self):
        r = self.run_wrapper("filt", "rror", "5", stdin="a error\nb ok\nc Error\n")
        self.assertEqual(r.stdout.splitlines(), ["a error", "c Error"])

    def test_filt_refuses_files(self):
        for args in (("filt", "CANARY", "5", str(self.secret)), ("filt", "-f", str(self.secret)),
                     ("filt", "CANARY", str(self.secret))):
            r = self.run_wrapper(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertNotIn("CANARY-SECRET", r.stdout, args)


if __name__ == "__main__":
    unittest.main()
