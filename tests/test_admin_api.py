import concurrent.futures
import contextlib
import csv
import datetime
import hashlib
import hmac
import io
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import unittest.mock

import fastapi.testclient

import npps4.admin_api.app as admin_app
import npps4.admin_api.auth as auth
import npps4.config.data as config
import npps4.system.online_monitor as monitor

CSRF = {"X-Requested-With": "XMLHttpRequest"}
PASSWORD = "a private password 🔑"
API = "/api/v1"
MONITOR = f"{API}/monitor"
MIDNIGHT = int(datetime.datetime(2026, 12, 8, 16, tzinfo=datetime.UTC).timestamp())


class PasswordTests(unittest.TestCase):
    def test_hash_format_and_verification(self) -> None:
        encoded = auth.hash_password(PASSWORD)
        algorithm, cost, block_size, parallelism, salt, key = encoded.split("$")
        self.assertEqual(algorithm, "scrypt")
        expected = hashlib.scrypt(
            PASSWORD.encode(),
            salt=bytes.fromhex(salt),
            n=int(cost),
            r=int(block_size),
            p=int(parallelism),
            maxmem=128 * 1024**2,
            dklen=len(bytes.fromhex(key)),
        )
        self.assertEqual(key, expected.hex())
        self.assertTrue(auth.verify_password(PASSWORD, encoded))
        self.assertFalse(auth.verify_password("wrong", encoded))
        self.assertFalse(auth.verify_password(PASSWORD, "scrypt$9999999999$8$1$ff$" + key))
        self.assertFalse(auth.verify_password(PASSWORD, "malformed"))
        self.assertNotEqual(encoded, auth.hash_password(PASSWORD))

    def test_password_cli(self) -> None:
        script = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "set_admin_password.py"
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(script), "--password", PASSWORD],
                cwd=directory,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(list(pathlib.Path(directory).iterdir()), [])
        settings = tomllib.loads(result.stdout)
        self.assertEqual(set(settings), {"admin_api"})
        self.assertTrue(auth.verify_password(PASSWORD, settings["admin_api"]["admin_password_hash"]))


class AdminAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.password_hash = auth.hash_password(PASSWORD)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        self.source = self.root / "main.sqlite3"
        self.history = self.root / "online-monitor" / "history-60s.sqlite3"
        self.client = self.new_client()

    def new_client(
        self,
        *,
        configured: bool = True,
        auto_start: bool = False,
        secure: bool = False,
        client_ip: str = "testclient",
    ) -> fastapi.testclient.TestClient:
        settings = config._AdminAPI(
            admin_password_hash=self.password_hash if configured else "",
            session_secret="test-session-secret",
            auto_start_collector=auto_start,
            cookie_secure=secure,
        )
        application = admin_app.create_app(
            settings, database_url=f"sqlite+aiosqlite:///{self.source.as_posix()}", history_path=self.history
        )
        return fastapi.testclient.TestClient(application, client=(client_ip, 1234))

    def login(self) -> int:
        response = self.client.post(f"{API}/auth/login", json={"password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["expires_at"]

    def write_sessions(self, sessions: list[tuple[int, int]]) -> None:
        with contextlib.closing(sqlite3.connect(self.source)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS session (user_id INTEGER, last_accessed INTEGER)")
            conn.execute("DELETE FROM session")
            conn.executemany("INSERT INTO session VALUES (?, ?)", sessions)

    def test_health_and_all_protected_routes(self) -> None:
        self.assertEqual(self.client.get(f"{API}/health").json(), {"status": "ok"})
        for path in (
            "auth/me",
            "monitor/overview",
            "monitor/online",
            "monitor/dau",
            "monitor/export/online.csv",
            "monitor/export/dau.csv",
            "monitor/status",
        ):
            with self.subTest(path=path):
                response = self.client.get(f"{API}/{path}")
                self.assertEqual((response.status_code, response.json()), (401, {"detail": "Not authenticated"}))
        for path in ("auth/logout", "monitor/collect-now"):
            response = self.client.post(f"{API}/{path}")
            self.assertEqual((response.status_code, response.json()), (401, {"detail": "Not authenticated"}))
        self.assertFalse(self.history.exists())

    def test_cookie_login_me_logout_and_csrf(self) -> None:
        expires = self.login()
        before = self.client.get(f"{API}/auth/me")
        self.assertEqual(before.json(), {"authenticated": True, "expires_at": expires})
        for path in (f"{API}/auth/logout", f"{MONITOR}/collect-now"):
            self.assertEqual(self.client.post(path).status_code, 403)
            self.assertEqual(self.client.post(path, headers={"X-Requested-With": "other"}).status_code, 403)
        response = self.client.post(f"{API}/auth/logout", headers=CSRF)
        self.assertEqual(response.json(), {"authenticated": False})
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertEqual(self.client.get(f"{API}/auth/me").status_code, 401)
        self.assertFalse(self.history.exists())

    def test_cookie_flags_and_cors(self) -> None:
        client = self.new_client(secure=True)
        response = client.post(
            f"{API}/auth/login", json={"password": PASSWORD}, headers={"Origin": "http://localhost:5173"}
        )
        cookie = response.headers["set-cookie"]
        for flag in (auth.COOKIE_NAME + "=", "HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=43200"):
            self.assertIn(flag, cookie)
        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:5173")
        self.assertEqual(response.headers["access-control-allow-credentials"], "true")
        preflight = {
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Requested-With, Authorization",
        }
        self.assertEqual(
            client.options(
                f"{MONITOR}/collect-now", headers={**preflight, "Origin": "http://localhost:5173"}
            ).status_code,
            200,
        )
        self.assertEqual(
            client.options(
                f"{MONITOR}/collect-now", headers={**preflight, "Origin": "http://example.test"}
            ).status_code,
            400,
        )

    def test_bearer_tampering_and_expiration(self) -> None:
        expires = self.login()
        token = self.client.cookies[auth.COOKIE_NAME]
        self.client.cookies.clear()
        header = {"Authorization": f"Bearer {token}"}
        self.assertEqual(self.client.get(f"{API}/auth/me", headers=header).json()["expires_at"], expires)
        self.assertEqual(self.client.post(f"{API}/auth/logout", headers=header).status_code, 200)
        invalid = {"Authorization": f"Bearer {'0' if token[0] != '0' else '1'}{token[1:]}"}
        self.assertEqual(self.client.get(f"{API}/auth/me", headers=invalid).status_code, 401)
        with unittest.mock.patch.object(auth.time, "time", return_value=expires):
            self.assertEqual(self.client.get(f"{API}/auth/me", headers=header).status_code, 401)

    def test_unconfigured_and_rate_limit(self) -> None:
        unconfigured = self.new_client(configured=False)
        response = unconfigured.post(f"{API}/auth/login", json={"password": PASSWORD})
        self.assertEqual((response.status_code, response.json()), (503, {"detail": "Admin password is not configured"}))
        for _ in range(5):
            response = self.client.post(f"{API}/auth/login", json={"password": "wrong"})
            self.assertEqual((response.status_code, response.json()), (401, {"detail": "Invalid password"}))
        response = self.client.post(f"{API}/auth/login", json={"password": PASSWORD})
        self.assertEqual((response.status_code, response.json()), (429, {"detail": "Too many failed login attempts"}))
        self.assertGreaterEqual(int(response.headers["retry-after"]), 1)
        self.assertLessEqual(int(response.headers["retry-after"]), 60)
        second = fastapi.testclient.TestClient(self.client.app, client=("192.0.2.2", 1000))
        self.assertEqual(second.post(f"{API}/auth/login", json={"password": PASSWORD}).status_code, 200)
        elapsed = time.monotonic()
        with unittest.mock.patch.object(auth.time, "monotonic", return_value=elapsed + 61):
            self.assertEqual(self.client.post(f"{API}/auth/login", json={"password": PASSWORD}).status_code, 200)

    def test_password_verification_runs_concurrently_for_different_ips(self) -> None:
        second = fastapi.testclient.TestClient(self.client.app, client=("192.0.2.2", 1000))
        verifying = threading.Barrier(2, timeout=5)

        def verify(password: str, encoded: str) -> bool:
            verifying.wait()
            return password == PASSWORD and encoded == self.password_hash

        with (
            unittest.mock.patch.object(auth, "verify_password", side_effect=verify),
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor,
        ):
            requests = [
                executor.submit(client.post, f"{API}/auth/login", json={"password": PASSWORD})
                for client in (self.client, second)
            ]
            self.assertEqual([request.result(timeout=10).status_code for request in requests], [200, 200])

    def test_legacy_database_and_dau_privacy_rollover(self) -> None:
        self.history.parent.mkdir()
        old = MIDNIGHT - 86405
        with contextlib.closing(sqlite3.connect(self.history)) as conn, conn:
            conn.execute("CREATE TABLE samples (at INTEGER PRIMARY KEY, count INTEGER, error TEXT)")
            conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO samples VALUES (?, 123, NULL)", (old,))

        first = MIDNIGHT - 5
        previous = [(1, first), (1, first - 1), (2, first)]
        self.write_sessions(previous)
        source_bytes = self.source.read_bytes()
        with unittest.mock.patch.object(monitor, "probe_server"):
            with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
                monitor.collect_sample(conn, self.source, 480, now=first)
                monitor.collect_sample(conn, self.source, 480, now=MIDNIGHT - 1)
            self.assertEqual(self.source.read_bytes(), source_bytes)
            self.write_sessions([(1, MIDNIGHT), (3, MIDNIGHT), (4, MIDNIGHT)])
            with contextlib.closing(monitor.open_history(self.history, self.source)) as conn:
                monitor.collect_sample(conn, self.source, 480, now=MIDNIGHT)
                salt = bytes.fromhex(conn.execute("SELECT value FROM metadata WHERE key = 'dau_salt'").fetchone()[0])
                digest = hmac.digest(salt, b"1", "sha256").hex()
                self.assertEqual(
                    [
                        tuple(row)
                        for row in conn.execute(
                            "SELECT day, first_seen, last_seen FROM daily_active_visitors WHERE user_hash = ? ORDER BY day",
                            (digest,),
                        )
                    ],
                    [("2026-12-08", first, MIDNIGHT - 1), ("2026-12-09", MIDNIGHT, MIDNIGHT)],
                )
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_active_visitors").fetchone()[0], 5)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM daily_active_visitors WHERE length(user_hash) != 64").fetchone()[
                        0
                    ],
                    0,
                )
                self.assertEqual(
                    tuple(conn.execute("SELECT * FROM samples WHERE at = ?", (old,)).fetchone()), (old, 123, None)
                )

        self.login()
        with (
            unittest.mock.patch.object(admin_app.time, "time", return_value=MIDNIGHT + 1),
            unittest.mock.patch.object(auth.AdminAuth, "token_expiry", return_value=MIDNIGHT + 500),
        ):
            overview = self.client.get(f"{MONITOR}/overview").json()
            result = self.client.get(f"{MONITOR}/dau", params={"days": 3}).json()
            response = self.client.get(
                f"{MONITOR}/export/dau.csv", params={"start_day": "2026-12-07", "end_day": "2026-12-09"}
            )
        self.assertEqual(
            overview,
            {
                "current_online": 3,
                "latest_sample_at": MIDNIGHT,
                "latest_error": None,
                "collector_healthy": True,
                "first_sample_at": old,
                "peak_online": {"at": old, "count": 123},
                "today_day": "2026-12-09",
                "today_dau": 3,
                "today_partial": False,
                "yesterday_day": "2026-12-08",
                "yesterday_dau": 2,
                "dau_delta": 1,
                "dau_delta_percent": 50.0,
                "peak_dau": {"day": "2026-12-09", "dau": 3},
                "dau_first_day": "2026-12-08",
                "dau_tz_offset_minutes": 480,
                "sample_interval_seconds": 5,
                "active_window_seconds": 60,
            },
        )
        self.assertEqual(
            result["days"],
            [
                {
                    "day": "2026-12-07",
                    "dau": None,
                    "peak_online": 123,
                    "peak_at": old,
                    "sample_count": 1,
                    "failed_samples": 0,
                    "partial": True,
                },
                {
                    "day": "2026-12-08",
                    "dau": 2,
                    "peak_online": 2,
                    "peak_at": first,
                    "sample_count": 2,
                    "failed_samples": 0,
                    "partial": True,
                },
                {
                    "day": "2026-12-09",
                    "dau": 3,
                    "peak_online": 3,
                    "peak_at": MIDNIGHT,
                    "sample_count": 1,
                    "failed_samples": 0,
                    "partial": False,
                },
            ],
        )
        self.assertEqual(result["tz_offset_minutes"], 480)
        self.assertEqual(response.headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(
            response.headers["content-disposition"], 'attachment; filename="dau-2026-12-07-2026-12-09.csv"'
        )
        lines = list(csv.reader(io.StringIO(response.text)))
        self.assertEqual(
            lines[0], ["day", "dau", "peak_online", "peak_at", "sample_count", "failed_samples", "partial"]
        )
        self.assertEqual(lines[1], ["2026-12-07", "", "123", str(old), "1", "0", "true"])

    def test_online_downsampling_and_raw_csv(self) -> None:
        self.login()
        start = MIDNIGHT - 600
        samples: list[tuple[int, int | None, str | None]] = [(start + i * 5, i % 4, None) for i in range(120)]
        samples[20] = (samples[20][0], 99, None)
        samples[60] = (samples[60][0], None, "offline")
        with contextlib.closing(monitor.open_history(self.history)) as conn, conn:
            conn.execute("INSERT INTO samples VALUES (?, 150, NULL)", (start - 5,))
            conn.executemany("INSERT INTO samples VALUES (?, ?, ?)", samples)
        params = {"range": "custom", "start": start, "end": samples[-1][0]}
        result = self.client.get(f"{MONITOR}/online", params={**params, "max_points": 60}).json()
        self.assertTrue(result["downsampled"])
        self.assertEqual(result["total_rows"], 120)
        self.assertEqual(result["failed_samples"], 1)
        self.assertTrue(result["partial"])
        self.assertEqual(result["gaps"], 0)
        self.assertEqual(result["peak"], {"count": 150, "at": start - 5})
        self.assertEqual(result["period_peak"], {"count": 99, "at": samples[20][0]})
        self.assertLessEqual(len(result["points"]), 60)
        self.assertIn({"at": samples[20][0], "count": 99, "min": 1, "max": 99, "error": None}, result["points"])
        raw = self.client.get(f"{MONITOR}/online", params=params).json()
        self.assertFalse(raw["downsampled"])
        self.assertEqual(
            raw["points"][60], {"at": samples[60][0], "count": None, "min": None, "max": None, "error": "offline"}
        )
        response = self.client.get(f"{MONITOR}/export/online.csv", params=params)
        self.assertEqual(response.headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(
            response.headers["content-disposition"], f'attachment; filename="online-{start}-{samples[-1][0]}.csv"'
        )
        lines = list(csv.reader(io.StringIO(response.text)))
        self.assertEqual(len(lines), 121)
        self.assertEqual(lines[0], ["unix_time", "local_time", "active_accounts", "error"])
        self.assertEqual(lines[1], [str(start), "2026-12-08 23:50:00", "0", ""])
        self.assertEqual(lines[61][2:], ["", "offline"])

    def test_monitor_query_validation(self) -> None:
        self.login()
        for path, params in [
            ("online", {"range": "invalid"}),
            ("online", {"max_points": 59}),
            ("online", {"max_points": 2001}),
            ("online", {"range": "custom", "start": 5, "end": 4}),
            ("online", {"range": "custom", "start": 5, "end": 2**65}),
            ("export/online.csv", {"range": "custom", "start": 5}),
            ("dau", {"days": 0}),
            ("dau", {"days": 366}),
            ("dau", {"start_day": "2026-12-09"}),
            ("dau", {"start_day": "2026-02-30", "end_day": "2026-03-01"}),
            ("export/dau.csv", {"start_day": "2026-12-09", "end_day": "2026-12-08"}),
        ]:
            with self.subTest(path=path, params=params):
                self.assertEqual(self.client.get(f"{MONITOR}/{path}", params=params).status_code, 422)

    def test_custom_dau_range_is_limited_to_366_days_inclusive(self) -> None:
        self.login()
        for path in ("dau", "export/dau.csv"):
            with self.subTest(path=path):
                response = self.client.get(
                    f"{MONITOR}/{path}", params={"start_day": "2024-01-01", "end_day": "2025-01-01"}
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json(), {"detail": "Date range cannot exceed 366 days"})

        response = self.client.get(f"{MONITOR}/dau", params={"start_day": "2024-01-01", "end_day": "2024-12-31"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["days"]), 366)

    def test_collect_now_status_and_missing_source(self) -> None:
        self.login()
        empty = self.client.get(f"{MONITOR}/status").json()
        self.assertFalse(empty["collector_running"])
        self.assertFalse(empty["collector_healthy"])
        self.assertIsNone(empty["latest_sample_at"])
        self.assertEqual(empty["active_window_seconds"], 60)
        self.assertGreater(empty["history_db_bytes"], 0)
        with unittest.mock.patch.object(monitor, "probe_server"):
            response = self.client.post(f"{MONITOR}/collect-now", headers=CSRF)
            self.assertEqual(response.status_code, 200)
            failure = response.json()
            self.assertIsNone(failure["count"])
            self.assertIn("OperationalError", failure["error"])
            self.assertFalse(self.source.exists())
            self.assertIsNone(self.client.get(f"{MONITOR}/overview").json()["today_dau"])
            result = self.client.get(f"{MONITOR}/status").json()
            self.assertEqual(result["latest_error"], failure["error"])
            self.assertEqual(result["latest_sample_at"], failure["at"])
            self.write_sessions([])
            success = self.client.post(f"{MONITOR}/collect-now", headers=CSRF).json()
            self.assertEqual(success["count"], 0)
            self.assertIsNone(success["error"])
            self.assertTrue(self.client.get(f"{MONITOR}/status").json()["collector_healthy"])
            self.assertEqual(self.client.get(f"{MONITOR}/overview").json()["today_dau"], 0)

    def test_lifespan_respects_shared_collector_lock(self) -> None:
        client = self.new_client(auto_start=True)
        with monitor.collector_lock(self.history.parent) as acquired:
            self.assertTrue(acquired)
            with unittest.mock.patch.object(monitor, "sample_history") as sample, client:
                client.post(f"{API}/auth/login", json={"password": PASSWORD})
                status = client.get(f"{MONITOR}/status").json()
                self.assertTrue(status["collector_running"])
                self.assertTrue(status["auto_start_collector"])
                sample.assert_not_called()

        sampled = threading.Event()

        def signal_sample(*arguments: object) -> monitor.Sample:
            sampled.set()
            return monitor.Sample(at=int(time.time()), count=0, error=None)

        with unittest.mock.patch.object(monitor, "sample_history", side_effect=signal_sample), client:
            self.assertTrue(sampled.wait(timeout=2))
            with monitor.collector_lock(self.history.parent) as acquired:
                self.assertFalse(acquired)
        with monitor.collector_lock(self.history.parent) as acquired:
            self.assertTrue(acquired)


if __name__ == "__main__":
    unittest.main()
