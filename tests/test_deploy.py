"""A release should be verifiable, reversible, and leave the database outside the tree."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "scripts" / "deploy.py"


class TestDeploy(unittest.TestCase):
    def load(self):
        spec = importlib.util.spec_from_file_location("argus_deploy", DEPLOY)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_promotes_release_and_retains_previous_tree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "argus"
            stage = root / "release"
            target.mkdir()
            (target / "VERSION").write_text("old")
            stage.mkdir(mode=0o700)
            (stage / "VERSION").write_text("new")
            calls = []
            backup = self.load().promote(stage, target, lambda: calls.append("restart"), lambda: calls.append("health"))
            self.assertEqual(target.stat().st_mode & 0o777, 0o755)
            self.assertEqual((target / "VERSION").read_text(), "new")
            self.assertEqual((backup / "VERSION").read_text(), "old")
            self.assertEqual(calls, ["restart", "health"])

    def test_failed_health_restores_old_release(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "argus"
            stage = root / "release"
            target.mkdir()
            (target / "VERSION").write_text("old")
            stage.mkdir()
            (stage / "VERSION").write_text("new")
            calls = []
            def restart():
                calls.append("restart")
            def unhealthy():
                raise RuntimeError("health failed")
            with self.assertRaisesRegex(RuntimeError, "health failed"):
                self.load().promote(stage, target, restart, unhealthy)
            self.assertEqual((target / "VERSION").read_text(), "old")
            self.assertEqual(calls, ["restart", "restart"])
