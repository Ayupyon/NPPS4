"""Exercise the deployed entrypoints with temporary configuration and SQLite data."""

import argparse
import contextlib
import http.client
import json
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

import Cryptodome.PublicKey.RSA

ROOT = pathlib.Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
LISTEN_ADDRESS = re.compile(r"(?:Uvicorn running on|Listening at:) http://127\.0\.0\.1:(\d+)")


def prepare_config(directory: pathlib.Path) -> dict[str, str]:
    data_directory = directory / "data"
    master_data = data_directory / "db"
    master_data.mkdir(parents=True)
    # An empty player database only needs these master databases to exist at import time.
    for name in ("effort", "exchange", "item", "live", "museum", "scenario", "subscenario", "unit"):
        (master_data / f"{name}.db_").touch()
    # The game settings preload and a historical fix query these two databases during startup.
    settings_sql = pathlib.Path(__file__).with_name("smoke_game_settings.sql").read_text(encoding="utf-8")
    with contextlib.closing(sqlite3.connect(master_data / "game_mater.db_")) as database:
        database.executescript(settings_sql)
    with contextlib.closing(sqlite3.connect(master_data / "achievement.db_")) as database:
        database.execute("CREATE TABLE achievement_m (achievement_id INTEGER PRIMARY KEY, reset_type INTEGER)")

    key_path = directory / "test-key.pem"
    key_path.write_bytes(Cryptodome.PublicKey.RSA.generate(2048).export_key())
    config_path = directory / "config.toml"
    config_path.write_text(
        f"""
[main]
data_directory = {json.dumps(str(data_directory), ensure_ascii=False)}
server_private_key = {json.dumps(str(key_path), ensure_ascii=False)}

[database]
url = {json.dumps(f"sqlite+aiosqlite:///{data_directory / 'main.sqlite3'}", ensure_ascii=False)}

[download]
backend = "none"

[download.none]
# Use a synthetic master version outside the real 59.4 live data overlay.
client_version = "59.0"

[admin_api]
auto_start_collector = false
""",
        encoding="utf-8",
    )
    environment = {
        key: value for key, value in os.environ.items() if not key.upper().startswith(("NPPS4_", "NPPS_", "UVICORN_"))
    }
    environment.update(NPPS4_CONFIG=str(config_path), PYTHONUNBUFFERED="1")
    return environment


def verify_http(
    command: list[str], endpoint: str, environment: dict[str, str], log_path: pathlib.Path, *, workers: int = 1
) -> None:
    """Wait for the bound port, check the response, and shut down the server process group."""
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, *command],
            cwd=ROOT,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                status = process.poll()
                if status is not None:
                    raise RuntimeError(f"Server exited with status {status} before serving {endpoint}")
                output = log_path.read_text(encoding="utf-8", errors="replace")
                match = LISTEN_ADDRESS.search(output)
                if match and output.count("Application startup complete.") >= workers:
                    break
                time.sleep(0.1)
            else:
                raise TimeoutError(f"Server did not finish starting {workers} worker(s) for {endpoint}")

            with contextlib.closing(http.client.HTTPConnection(HOST, int(match[1]), timeout=5)) as client:
                client.request("GET", endpoint)
                response = client.getresponse()
                if response.status != 200:
                    raise RuntimeError(f"{endpoint} returned HTTP {response.status}")
                payload = json.loads(response.read())
            if not isinstance(payload, dict) or (endpoint == "/api/v1/health" and payload.get("status") != "ok"):
                raise RuntimeError(f"{endpoint} returned unexpected JSON")
            if endpoint == "/server_info.json":
                for field in ("server_version", "application_key"):
                    if not isinstance(payload.get(field), str) or not payload[field]:
                        raise RuntimeError(f"{endpoint} did not return a nonempty {field}")

        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise

    if process.returncode not in (0, -signal.SIGTERM):
        raise RuntimeError(f"Server exited with status {process.returncode} while stopping {endpoint}")
    output = log_path.read_text(encoding="utf-8", errors="replace")
    if output.count("Application shutdown complete.") < workers:
        raise RuntimeError(f"Server did not complete its shutdown for {endpoint}")
    print(f"{log_path.stem}: {endpoint} returned HTTP 200 with the expected JSON and shut down cleanly")


def verify_config(directory: pathlib.Path, environment: dict[str, str]) -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import pathlib
import sys

from npps4.config.data import ConfigData

directory = pathlib.Path(sys.argv[1])
data_directory = directory / "data"
settings = ConfigData.model_validate({})
if (
    settings.main.data_directory != str(data_directory)
    or settings.main.server_private_key != str(directory / "test-key.pem")
    or settings.database.url != f"sqlite+aiosqlite:///{data_directory / 'main.sqlite3'}"
    or settings.download.backend != "none"
    or settings.admin_api.auto_start_collector
):
    raise SystemExit("Configuration did not load the isolated startup settings")
""",
            str(directory),
        ],
        cwd=ROOT,
        env=environment,
        check=True,
    )
    print("ConfigData.model_validate({}) loaded the isolated TOML")


def smoke_startup(directory: pathlib.Path, game_workers: tuple[int, ...]) -> None:
    environment = prepare_config(directory)
    verify_config(directory, environment)

    servers = [
        (["main.py", "-H", HOST, "-p", "0", "-w", str(workers)], "/server_info.json", f"game-{workers}.log", workers)
        for workers in game_workers
    ]
    servers.append(
        (["-m", "uvicorn", "npps4.run.admin_api:main", "--host", HOST, "--port", "0"], "/api/v1/health", "admin.log", 1)
    )
    for command, endpoint, log_name, workers in servers:
        log_path = directory / log_name
        try:
            verify_http(command, endpoint, environment, log_path, workers=workers)
        except Exception:
            print(log_path.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", action="store_true", help="Use the empty /config mount and test Gunicorn")
    args = parser.parse_args()
    if args.container:
        directory = pathlib.Path("/config")
        if os.environ.get("NPPS4_CONFIG") != str(directory / "config.toml") or any(directory.iterdir()):
            parser.error("Container smoke testing requires an empty /config mount and NPPS4_CONFIG=/config/config.toml")
        smoke_startup(directory, (1, 2))
    else:
        with tempfile.TemporaryDirectory(prefix="npps4-smoke-") as temporary:
            smoke_startup(pathlib.Path(temporary), (1,))


if __name__ == "__main__":
    main()
