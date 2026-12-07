import json
import os
import pathlib
import tempfile
import types
import unittest
import unittest.mock

import npps4.system.reward_egg as reward_egg


class LiveRecoveryDiagnosticsTest(unittest.TestCase):
    def test_capture_is_opt_in_user_scoped_and_omits_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            target = pathlib.Path(directory, "failed.json")
            context = types.SimpleNamespace(
                raw_request_data=json.dumps(
                    {
                        "timeStamp": 123,
                        "commandNum": "command.123",
                        "live_difficulty_id": 2078,
                        "precise_score_log": {"random_seed": 123},
                        "token": "private-token",
                        "authorize": "private-header",
                        "password": "private-password",
                    }
                ).encode()
            )
            with unittest.mock.patch.dict(os.environ, {}, clear=True):
                reward_egg.capture_failed_live(context, 1)
                self.assertFalse(target.exists())
                os.environ["NPPS4_LIVE_RECOVERY_DIAGNOSTICS"] = str(target)
                os.environ["NPPS4_LIVE_RECOVERY_DIAGNOSTIC_USER"] = "1"
                reward_egg.capture_failed_live(context, 2)
                self.assertFalse(target.exists())
                reward_egg.capture_failed_live(context, 1)
                data = target.read_text(encoding="utf-8")
                self.assertNotIn("private-", data)
                self.assertEqual(json.loads(data)["body"]["precise_score_log"], {"random_seed": 123})
                self.assertEqual(json.loads(data)["payload_hash"], reward_egg.request_identity(context, "live")[1])

    def test_capture_is_bounded_and_io_failure_does_not_break_gameplay(self):
        with tempfile.TemporaryDirectory() as directory:
            target = pathlib.Path(directory, "failed.json")
            context = types.SimpleNamespace(
                raw_request_data=json.dumps(
                    {
                        "timeStamp": 123,
                        "commandNum": "command.123",
                        "precise_score_log": "x" * (2 * 1024 * 1024),
                    }
                ).encode()
            )
            with unittest.mock.patch.dict(
                os.environ,
                {
                    "NPPS4_LIVE_RECOVERY_DIAGNOSTICS": str(target),
                    "NPPS4_LIVE_RECOVERY_DIAGNOSTIC_USER": "1",
                },
            ):
                reward_egg.capture_failed_live(context, 1)
                self.assertFalse(target.exists())
                context.raw_request_data = b'{"timeStamp":123,"commandNum":"command.123"}'
                with unittest.mock.patch.object(pathlib.Path, "write_bytes", side_effect=OSError("no storage")):
                    reward_egg.capture_failed_live(context, 1)
                self.assertFalse(target.exists())
