"""Serveo entrance for the existing test server; manual start/stop, no session timer."""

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

import httpx
import uvicorn

import serveo_gateway

from typing import TextIO

REPO = pathlib.Path(__file__).resolve().parents[1]
W = REPO / "data" / "launcher" / "serveo"
SSH = r"C:\Windows\System32\OpenSSH\ssh.exe"
KEYGEN = r"C:\Windows\System32\OpenSSH\ssh-keygen.exe"
EXPECTED_FINGERPRINT = "SHA256:GnmVK+70U6GqbupoV+gg7LnHHUsW1IjrK0cLqvDJxIk"
# Obtained by SSH handshake and matched against https://serveo.net/docs/ on 2026-12-05.
HOST_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIGX8CMtRKSA58fmA3I6oat6+7Z6VUwGbzYUE5FVrA3g1"
PORT = 51376
GATEWAY_PORT = 51496
URL_PATTERN = re.compile(r"https://([a-z0-9-]+\.(?:serveousercontent\.com|serveo\.net))")
state_lock = threading.RLock()
stop_event = threading.Event()
state = {}


def now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def save_state() -> None:
    with state_lock:
        temp = W / "state.tmp"
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf8")
        temp.replace(W / "state.json")


def prepare_ssh() -> pathlib.Path:
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(HOST_KEY)).digest()).decode().rstrip("=")
    if fingerprint != EXPECTED_FINGERPRINT:
        raise RuntimeError("Bundled Serveo host key failed fingerprint verification")
    (W / "known_hosts").write_text("[serveo.net]:443 ssh-ed25519 " + HOST_KEY + "\n", encoding="ascii")
    (W / "ssh_config").write_text("", encoding="ascii")
    identity = W / "entrance_identity"
    if not identity.exists():
        subprocess.run(
            [KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "npps4-serveo-entrance", "-f", str(identity)],
            check=True,
            capture_output=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    state["verified_host_key"] = fingerprint
    return identity


def ssh_arguments(identity: pathlib.Path) -> list[str]:
    args = [SSH, "-T", "-p", "443", "-F", str(W / "ssh_config"), "-i", str(identity)]
    # Serveo anonymous sessions use keyboard-interactive with zero prompts. BatchMode
    # disables it. Passwords and personal agents/keys remain disabled; stdin is DEVNULL.
    for option in (
        "BatchMode=no",
        "IdentitiesOnly=yes",
        "IdentityAgent=none",
        "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=yes",
        "StrictHostKeyChecking=yes",
        "HostKeyAlgorithms=ssh-ed25519",
        'UserKnownHostsFile="' + (W / "known_hosts").as_posix() + '"',
        "GlobalKnownHostsFile=NUL",
        "ConnectTimeout=15",
        "ExitOnForwardFailure=yes",
        "ServerAliveInterval=30",
        "ServerAliveCountMax=3",
    ):
        args.extend(["-o", option])
    args.extend(["-R", f"80:127.0.0.1:{GATEWAY_PORT}", "npps4test@serveo.net"])
    return args


def read_events(stream: TextIO) -> None:
    # Serveo stdout can contain request paths. Persist only URL-registration events,
    # never access lines, query strings, cookies or request data.
    with (W / "events.jsonl").open("a", encoding="utf8") as log:
        for raw in stream:
            line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw).strip()
            match = re.fullmatch(r"Forwarding HTTP traffic from (https://\S+)", line)
            if not match:
                continue
            url = match.group(1)
            parsed = URL_PATTERN.fullmatch(url)
            if not parsed or parsed.group(1) in ("console.serveo.net", "status.serveo.net"):
                with state_lock:
                    state["error"] = "Serveo returned an unsupported public URL"
                    save_state()
                stop_event.set()
                continue
            with state_lock:
                old = state.get("public_url")
                if old and old != url:
                    # Do not silently rotate a URL that a game client already uses.
                    state["error"] = "Serveo changed the URL during this session; stopped instead of switching"
                    state["status"] = "stopping"
                    stop_event.set()
                    save_state()
                    continue
                serveo_gateway.app.state.public_host = parsed.group(1)
                state.update(public_url=url, status="ready", url_updated_utc=now())
                (W / "public-url.txt").write_text(url + "\n", encoding="ascii")
                save_state()
            log.write(json.dumps({"utc": now(), "event": "registered", "public_url": url}) + "\n")
            log.flush()


def clear_published_url() -> None:
    for path in (W / "public-url.txt", W.parent / "alternate-url.txt"):
        if path.exists() and path.read_text(encoding="ascii").strip() == state.get("public_url"):
            path.unlink()


def main() -> None:
    W.mkdir(parents=True, exist_ok=True)
    with (W / "runner.lock").open("a+b") as lock:
        lock.seek(0)
        if not lock.read(1):
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("The Serveo entrance is already running.", flush=True)
            return
        (W / "stop.request").unlink(missing_ok=True)
        state.update(
            schema_version=1,
            runner_path=str(pathlib.Path(__file__).resolve()),
            supervisor_pid=os.getpid(),
            started_utc=now(),
            status="starting",
            local_port=PORT,
            provider="serveo",
            auto_reconnect=False,
            session_time_limit=None,
            phone_acceptance="pending",
        )
        save_state()
        proc = None
        gateway = None
        gateway_thread = None
        reader = None
        try:
            info = httpx.get(f"http://127.0.0.1:{PORT}/server_info.json", timeout=8, trust_env=False).json()
            if info.get("mf_test_instance") != "github-51376":
                raise RuntimeError("Expected running test instance github-51376 was not found")
            identity = prepare_ssh()
            gateway = uvicorn.Server(
                uvicorn.Config(
                    serveo_gateway.app,
                    host="127.0.0.1",
                    port=GATEWAY_PORT,
                    access_log=False,
                    log_level="warning",
                    proxy_headers=False,
                )
            )
            gateway_thread = threading.Thread(target=gateway.run, daemon=True)
            gateway_thread.start()
            for _ in range(50):
                if gateway.started:
                    break
                time.sleep(0.1)
            if not gateway.started:
                raise RuntimeError("Serveo HTTPS metadata gateway could not start")
            state["gateway_port"] = GATEWAY_PORT
            with (W / "ssh-stderr.log").open("w", encoding="utf8") as err:
                proc = subprocess.Popen(
                    ssh_arguments(identity),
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
                startup_deadline = time.monotonic() + 40
                while proc.poll() is None and not (W / "stop.request").exists() and not stop_event.is_set():
                    if not state.get("public_url") and time.monotonic() > startup_deadline:
                        raise RuntimeError("Serveo did not allocate an entrance within 40 seconds")
                    time.sleep(0.5)
                state["stop_reason"] = "requested" if (W / "stop.request").exists() else "provider_or_connection_closed"
        except Exception as exc:
            with state_lock:
                state["error"] = str(exc)
                state["error_type"] = type(exc).__name__
            print(type(exc).__name__ + ": " + str(exc), flush=True)
        finally:
            if proc:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)
                if reader:
                    reader.join(timeout=3)
                state["ssh_exit_code"] = proc.returncode
            if gateway:
                gateway.should_exit = True
            if gateway_thread:
                gateway_thread.join(timeout=5)
            with state_lock:
                state.update(status="failed" if state.get("error") else "stopped", stopped_utc=now())
                serveo_gateway.app.state.public_host = None
                clear_published_url()
                save_state()


if __name__ == "__main__":
    main()
