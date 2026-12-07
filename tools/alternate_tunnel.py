"""Optional localhost.run entrance to the existing NPPS4 test instance."""

import base64
import datetime
import hashlib
import json
import msvcrt
import os
import pathlib
import re
import subprocess
import threading
import time
from typing import TextIO

import httpx
import uvicorn

from alternate_gateway import app

REPO = pathlib.Path(__file__).resolve().parents[1]
W = REPO / "data" / "launcher" / "alternate"
SSH = r"C:\Windows\System32\OpenSSH\ssh.exe"
KEYSCAN = r"C:\Windows\System32\OpenSSH\ssh-keyscan.exe"
EXPECTED = "SHA256:pG6qrBxubYfWa1Zadu/V0NUgjEDiBds/7e2xzte/QNM"
PORT = 51376
GATEWAY_PORT = 51490
state_lock = threading.RLock()
state = {}


def now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def save_state() -> None:
    with state_lock:
        temp = W / "state.tmp"
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf8")
        temp.replace(W / "state.json")


def verify_host_key() -> str:
    p = subprocess.run(
        [KEYSCAN, "-T", "10", "-t", "ed25519", "localhost.run"],
        capture_output=True,
        timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    for line in p.stdout.decode("ascii", errors="replace").splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[1] != "ssh-ed25519":
            continue
        fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(parts[2])).digest()).decode().rstrip(
            "="
        )
        if fingerprint != EXPECTED:
            raise RuntimeError("Provider SSH host key differs from the published fingerprint")
        (W / "known_hosts").write_text(line + "\n", encoding="ascii")
        return fingerprint
    raise RuntimeError("Could not verify provider host key")


def read_events(stream: TextIO) -> None:
    with (W / "events.jsonl").open("a", encoding="utf8") as log:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue
            kind = event.get("type", "")
            data = event.get("data") or {}
            safe = {"observed_utc": now(), "type": kind}
            if kind == "run.localhost.tunnel.registered":
                address = data.get("address", "")
                if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.lhr\.life", address):
                    continue
                url = "https://" + address
                with state_lock:
                    old = state.get("public_url")
                    state.update(public_url=url, status="ready", url_updated_utc=now())
                    if old and old != url:
                        state.setdefault("previous_urls", []).append(old)
                    (W / "public-url.txt").write_text(url + "\n", encoding="ascii")
                    (W.parent / "alternate-url.txt").write_text(url + "\n", encoding="ascii")
                    save_state()
                safe["public_url"] = url
            elif kind == "run.localhost.tunnel.notice":
                safe["stage"] = data.get("stage")
                safe["message"] = str(data.get("message", ""))[:400]
            log.write(json.dumps(safe, ensure_ascii=False) + "\n")
            log.flush()


def main() -> None:
    W.mkdir(parents=True, exist_ok=True)
    # Single instance; no PID-only termination that might hit a reused process ID.
    with (W / "runner.lock").open("a+b") as lock:
        lock.seek(0)
        if not lock.read(1):
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("The alternate entrance is already running.", flush=True)
            return
        (W / "stop.request").unlink(missing_ok=True)
        state.update(
            schema_version=1,
            runner_path=str(pathlib.Path(__file__).resolve()),
            supervisor_pid=os.getpid(),
            started_utc=now(),
            status="starting",
            local_port=PORT,
            provider="localhost.run",
            scope="Additional entrance to the existing github-51376 game server",
        )
        save_state()
        proc = None
        gateway = None
        gateway_thread = None
        try:
            info = httpx.get(f"http://127.0.0.1:{PORT}/server_info.json", timeout=8).json()
            if info.get("mf_test_instance") != "github-51376":
                raise RuntimeError("Expected running test instance github-51376 was not found")
            state["verified_host_key"] = verify_host_key()
            gateway = uvicorn.Server(
                uvicorn.Config(
                    app, host="127.0.0.1", port=GATEWAY_PORT, access_log=False, log_level="warning", proxy_headers=False
                )
            )
            gateway_thread = threading.Thread(target=gateway.run, daemon=True)
            gateway_thread.start()
            for _ in range(50):
                if gateway.started:
                    break
                time.sleep(0.1)
            if not gateway.started:
                raise RuntimeError("HTTPS metadata gateway could not start")
            state["gateway_port"] = GATEWAY_PORT
            (W / "ssh_config").write_text("", encoding="ascii")
            args = [
                SSH,
                "-T",
                "-F",
                str(W / "ssh_config"),
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "IdentityFile=none",
                "-o",
                "IdentityAgent=none",
                "-o",
                "PasswordAuthentication=no",
                "-o",
                "KbdInteractiveAuthentication=no",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                'UserKnownHostsFile="' + (W / "known_hosts").as_posix() + '"',
                "-o",
                "GlobalKnownHostsFile=NUL",
                "-o",
                "ConnectTimeout=15",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-R",
                f"80:127.0.0.1:{GATEWAY_PORT}",
                "nokey@localhost.run",
                "--",
                "--output",
                "json",
            ]
            with (W / "ssh-stderr.log").open("w", encoding="utf8") as err:
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=err,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    encoding="utf8",
                    errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                state["ssh_pid"] = proc.pid
                save_state()
                reader = threading.Thread(target=read_events, args=(proc.stdout,), daemon=True)
                reader.start()
                while proc.poll() is None and not (W / "stop.request").exists():
                    time.sleep(1)
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)
                reader.join(timeout=3)
                state["ssh_exit_code"] = proc.returncode
        except Exception as exc:
            state["error_type"] = type(exc).__name__
            print(type(exc).__name__ + ": " + str(exc), flush=True)
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            if gateway:
                gateway.should_exit = True
            if gateway_thread:
                gateway_thread.join(timeout=5)
            state.update(status="stopped", stopped_utc=now())
            address_file = W.parent / "alternate-url.txt"
            if address_file.exists() and address_file.read_text("ascii").strip() == state.get("public_url"):
                address_file.unlink()
            save_state()


if __name__ == "__main__":
    main()
