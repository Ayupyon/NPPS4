"""Versioned cooperative song resources delivered before the native activity opens."""

import functools
import hashlib
import json
import pathlib

from ..config import config

from typing import Any

ROOT = pathlib.Path(config.ROOT_DIR)
MANIFEST = ROOT / "resources/events/team_duty_content.json"
PACKAGE = json.loads(MANIFEST.read_text("utf8")) if MANIFEST.exists() else None
KIND = "team_duty_content"


def current() -> dict | None:
    from . import team_duty

    if PACKAGE and team_duty.enabled() and team_duty.POLICY.instance == PACKAGE["instance"]:
        return PACKAGE
    return None


def session_hash(c: Any) -> str | None:
    token = getattr(c, "token_text", None)
    return hashlib.sha256(token.encode()).hexdigest() if token and getattr(c, "token", None) else None


@functools.lru_cache(maxsize=4)
def validate_archive(relative: str, size: int, digest: str) -> None:
    root = (ROOT / "static").resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Invalid cooperative content path")
    if path.stat().st_size != size or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("Cooperative content archive checksum mismatch")


async def offer(c: Any, excluded: list[int]) -> dict | None:
    from . import team_duty

    package = current()
    identity = session_hash(c)
    if package is None or identity is None or not team_duty.capable(c):
        return None
    validate_archive(package["zip_path"], package["zip_size"], package["zip_sha256"])
    await team_duty.sm.friend.lock(c)
    present = package["package_id"] in excluded
    await team_duty.put_payload(
        c,
        0,
        c.token.user_id,
        KIND,
        dict(session_hash=identity, revision=package["revision"], installed=present),
    )
    return None if present else package


async def confirm_login(c: Any) -> None:
    """The native login calls lbonus only after its event downloads complete."""
    from . import team_duty

    package = current()
    identity = session_hash(c)
    if package is None or identity is None:
        return
    await team_duty.sm.friend.lock(c)
    value = await team_duty.get_payload(c, 0, c.token.user_id, KIND)
    if value and value.get("session_hash") == identity and value.get("revision") == package["revision"]:
        await team_duty.put_payload(c, 0, c.token.user_id, KIND, value | dict(installed=True))


async def ready(c: Any) -> bool:
    from . import team_duty

    package = current()
    if package is None:
        return True
    identity = session_hash(c)
    if identity is None:
        return False
    value = await team_duty.get_payload(c, 0, c.token.user_id, KIND)
    return bool(
        value
        and value.get("session_hash") == identity
        and value.get("revision") == package["revision"]
        and value.get("installed") is True
    )
