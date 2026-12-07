import contextlib
import importlib.util
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock

SPEC = importlib.util.spec_from_file_location(
    "online_monitor", pathlib.Path(__file__).resolve().parents[1] / "tools" / "online_monitor.py"
)
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


class OnlineMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.source = self.root / "game.sqlite3"
        self.history = self.root / "history.sqlite3"

    def test_distinct_accounts_boundary_anonymous_and_future(self) -> None:
        with contextlib.closing(sqlite3.connect(self.source)) as conn:
            conn.execute("CREATE TABLE session (user_id INTEGER, last_accessed INTEGER)")
            conn.executemany(
                "INSERT INTO session VALUES (?, ?)",
                [(1, 1000), (1, 990), (2, 941), (3, 940), (None, 1000), (0, 1000), (4, 1001)],
            )
            conn.commit()
        before = self.source.read_bytes()
        self.assertEqual(monitor.read_count(self.source, 1000), 2)
        self.assertEqual(self.source.read_bytes(), before)

    def test_account_expires_after_one_minute_without_new_request(self) -> None:
        with contextlib.closing(sqlite3.connect(self.source)) as conn:
            conn.execute("CREATE TABLE session (user_id INTEGER, last_accessed INTEGER)")
            conn.execute("INSERT INTO session VALUES (1, 1000)")
            conn.commit()
        self.assertEqual(monitor.read_count(self.source, 1059), 1)
        self.assertEqual(monitor.read_count(self.source, 1060), 0)

    def test_legacy_five_minute_history_cannot_mix_with_new_window(self) -> None:
        with unittest.mock.patch.object(monitor, "WINDOW", 300):
            monitor.open_history(self.history, self.source).close()
        with self.assertRaises(ValueError):
            monitor.open_history(self.history, self.source)

    def test_missing_source_is_not_created(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            monitor.read_count(self.source, 1000)
        self.assertFalse(self.source.exists())

    def test_period_peaks_restart_and_partial_coverage(self) -> None:
        with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
            conn.executemany("INSERT INTO samples VALUES (?, ?, ?)", [(100, 8, None), (105, 2, None), (110, 3, None)])
            conn.commit()
        with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
            result = monitor.report(conn, 105, 110, now=110)
            self.assertEqual(result["current"], 3)
            self.assertEqual(result["period_peak"], {"at": 110, "count": 3})
            self.assertEqual(result["peak"], {"at": 100, "count": 8})
            self.assertFalse(result["partial"])
            self.assertTrue(monitor.report(conn, 0, 110, now=110)["partial"])
            self.assertIsNone(monitor.report(conn, 105, 110, now=126)["current"])
            self.assertIsNone(monitor.report(conn, 105, 110, now=90)["current"])

    def test_failures_gaps_and_zero_are_distinct(self) -> None:
        with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
            conn.executemany(
                "INSERT INTO samples VALUES (?, ?, ?)", [(100, 0, None), (105, None, "down"), (150, 1, None)]
            )
            result = monitor.report(conn, 100, 150, now=150)
            self.assertEqual(result["gaps"], 1)
            self.assertEqual(result["failed_samples"], 1)
            self.assertTrue(result["partial"])
            zero = monitor.report(conn, 100, 100, now=150)
            self.assertEqual(zero["period_peak"]["count"], 0)
            self.assertIsNone(monitor.report(conn, 105, 105, now=150)["period_peak"])

    def test_unreachable_service_never_records_zero(self) -> None:
        with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
            with unittest.mock.patch.object(monitor, "probe_server", side_effect=OSError("down")):
                monitor.collect_sample(conn, self.source)
            row = conn.execute("SELECT * FROM samples").fetchone()
            self.assertIsNone(row["count"])
            self.assertIn("down", row["error"])

    def test_successful_collection(self) -> None:
        with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
            with unittest.mock.patch.object(monitor, "probe_server"), unittest.mock.patch.object(
                monitor, "read_count", return_value=4
            ):
                monitor.collect_sample(conn, self.source)
            row = conn.execute("SELECT * FROM samples").fetchone()
            self.assertEqual(row["count"], 4)
            self.assertIsNone(row["error"])

    def test_source_change_cannot_merge_different_servers(self) -> None:
        monitor.open_history(self.history, self.source).close()
        with self.assertRaises(ValueError):
            monitor.open_history(self.history, self.root / "other.sqlite3")

    def test_reversed_range(self) -> None:
        with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
            with self.assertRaises(ValueError):
                monitor.report(conn, 110, 100)

    def test_duplicate_collectors_are_locked_out(self) -> None:
        with unittest.mock.patch.object(monitor, "STATE", self.root):
            with monitor.collector_lock() as first:
                self.assertTrue(first)
                with monitor.collector_lock() as second:
                    self.assertFalse(second)
            with monitor.collector_lock() as restarted:
                self.assertTrue(restarted)


if __name__ == "__main__":
    unittest.main()
