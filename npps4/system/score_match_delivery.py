"""Negotiate Score Match artwork and persist login acknowledgements."""

import hashlib
import json
import pathlib

from . import score_match
from . import team_duty
from .events import schedule
from .. import idol
from .. import util
from ..config import config
from ..download import event_presentation

from typing import Any

ROOT = pathlib.Path(config.ROOT_DIR)
store = event_presentation.Store(ROOT)
store.catalog = config.event_directory() / "score_match_presentation.json"


def marker(context: idol.SchoolIdolParams) -> bool | None:
    rows = team_duty.client_requests(context)
    if not any("score_match_protocol" in row for row in rows):
        return None
    return all(type(row.get("score_match_protocol")) is int and row["score_match_protocol"] == 1 for row in rows)


def descriptor(p: Any, m: Any):
    # Shipped clients require open < start < end < close when validating artwork.
    # The event's actual visibility and matching windows still use POLICY dates.
    dates = {k: p[k] for k in ("open", "start", "end", "close")}
    dates["open"] = min(dates["open"], dates["start"] - 1)
    dates["close"] = max(dates["close"], dates["end"] + 1)
    return dict(
        event_id=p["event_id"],
        event_category_id=2,
        event_category=2,
        name=p["name"],
        **{k + "_date": util.timestamp_to_datetime(value) for k, value in dates.items()},
        banner_asset_name=m["assets"]["banner"]["path"],
        result_banner_asset_name=m["assets"]["banner"]["path"],
        banner_se_asset_name="",
        description="四人同曲竞技；活动PT与SMpt分别排名。",
        member_category=1,
        sif005_period_key=p["instance"],
        sif006_rule_version=p["version"],
        event_presentation_protocol=1,
    )


def _event_resource_path(filename: str) -> pathlib.Path:
    path = pathlib.Path(filename)
    return path if path.is_absolute() else config.event_directory() / filename


def home_binding(p: Any, filename: str = "score_match_home.json"):
    b = json.loads(_event_resource_path(filename).read_text("utf8"))
    if b["art_key"] != p.get("art_key", "sif006-first-sm-art-r2"):
        raise ValueError("wrong SM asset binding")
    rev = b["revision"]
    if len(rev) != 32 or any(ch not in "0123456789abcdef" for ch in rev):
        raise ValueError("bad revision")
    if b["zip_path"] != f"score-match/releases/{rev}/package.zip":
        raise ValueError("bad package path")
    raw = (config.event_directory() / "client" / b["zip_path"]).read_bytes()
    if len(raw) != b["zip_size"] or hashlib.sha256(raw).hexdigest() != b["zip_sha256"]:
        raise ValueError("SM package checksum mismatch")
    return b


def presentation_store(catalog_name: str = "score_match_presentation.json") -> event_presentation.Store:
    catalog_path = _event_resource_path(catalog_name)
    if catalog_path == store.catalog:
        return store
    custom = event_presentation.Store(ROOT)
    custom.catalog = catalog_path
    return custom


def resources(event: schedule.Event) -> tuple[dict, dict] | None:
    selected_store = presentation_store(event.options.get("presentation_catalog", "score_match_presentation.json"))
    try:
        policy = event.rules
        manifest = selected_store.for_period(policy.get("art_key", "sif006-first-sm-art-r2"))
        if manifest:
            return manifest, home_binding(policy, event.options.get("home_manifest", "score_match_home.json"))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def receipt_key(event: schedule.Event) -> str:
    return "sm_assets:" + token_hash(event.instance_key)[:32]


async def receipt(context: idol.SchoolIdolParams, event: schedule.Event, binding: dict) -> dict | None:
    identity = getattr(context, "token_text", None)
    if not identity or not getattr(context, "token", None) or not context.token.user_id:
        return None
    saved = await team_duty.get_payload(context, 0, context.token.user_id, receipt_key(event))
    if saved and saved["token"] == token_hash(identity) and saved["revision"] == binding["revision"]:
        return saved
    return None


async def remember(context: idol.SchoolIdolParams, event: schedule.Event, binding: dict, ready: bool) -> None:
    identity = getattr(context, "token_text", None)
    if identity and getattr(context, "token", None) and context.token.user_id:
        await score_match.lock(context)
        await team_duty.put_payload(
            context,
            0,
            context.token.user_id,
            receipt_key(event),
            {"token": token_hash(identity), "revision": binding["revision"], "ready": ready, "time": util.time()},
        )


async def offer(
    context: idol.SchoolIdolAuthParams, event: schedule.Event, excluded: list[int]
) -> tuple[str, int] | None:
    if marker(context) is not True or (delivery := resources(event)) is None:
        return None
    _, binding = delivery
    ready = binding["package_id"] in excluded
    await remember(context, event, binding, ready)
    if not ready:
        return binding["zip_path"], binding["zip_size"]


async def confirm(context: idol.SchoolIdolUserParams, event: schedule.Event) -> None:
    if (delivery := resources(event)) is None:
        return
    _, binding = delivery
    await score_match.lock(context)
    saved = await receipt(context, event, binding)
    if saved and not saved["ready"] and 0 <= util.time() - saved["time"] < 1800:
        await remember(context, event, binding, True)
