import importlib.util
import pathlib
import sys
import unittest
from unittest import mock


class CIUnitTestRunnerTests(unittest.TestCase):
    def test_runner_uses_isolated_config_and_includes_overlay_regressions(self):
        script = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "ci_unittest.py"
        spec = importlib.util.spec_from_file_location("ci_unittest", script)
        module = importlib.util.module_from_spec(spec)
        smoke = mock.Mock()
        smoke.prepare_config.return_value = {"NPPS4_CONFIG": "/isolated/config.toml"}
        with mock.patch.dict(sys.modules, {"smoke_startup": smoke}):
            spec.loader.exec_module(module)
            with mock.patch.object(module.subprocess, "run") as run:
                module.main()
        smoke.prepare_config.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0][:3], [sys.executable, "-m", "unittest"])
        for name in (
            "tests.test_release_fetcher",
            "tests.test_overlay_store",
            "tests.test_overlays_api",
            "tests.test_medley_snapshot_artwork",
        ):
            self.assertIn(name, args[0])
        self.assertEqual(kwargs["env"], {"NPPS4_CONFIG": "/isolated/config.toml"})
        self.assertTrue(kwargs["check"])


if __name__ == "__main__":
    unittest.main()
