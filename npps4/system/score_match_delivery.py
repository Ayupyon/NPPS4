"""Capability-gated native presentation and download acknowledgements."""

import datetime
import functools
import hashlib
import json
import pathlib
import time

from . import score_match
from .. import util
from ..config import config
from ..download import event_presentation

from typing import Any

ROOT = pathlib.Path(config.ROOT_DIR)
store = event_presentation.Store(ROOT)
store.catalog = ROOT / "resources/events/score_match_presentation.json"
sessions = {}
pending = {}


def endpoint(module: str, action: str):
    return lambda function: wrap(function, module, action)


def home_banner(out: dict, event: dict, asset: str) -> dict:
    out["banner_list"] = [entry for entry in out["banner_list"] if entry["banner_type"] != 0]
    out["banner_list"].insert(
        0,
        dict(
            banner_type=0,
            target_id=event["event_id"],
            asset_path=asset,
            fixed_flag=False,
            back_side=False,
            banner_id=1500000000
            + int(hashlib.sha256(event["sif005_period_key"].encode()).hexdigest()[:8], 16) % 500000000,
            start_date=event["open_date"],
            end_date=event["close_date"],
        ),
    )
    return out


def capable(c: Any):
    raw = c.raw_request_data
    if isinstance(raw, (bytes, str)):
        raw = json.loads(raw)
    if isinstance(raw, dict) and "score_match_protocol" in raw:
        return type(raw["score_match_protocol"]) is int and raw["score_match_protocol"] == 1
    if (
        isinstance(raw, list)
        and raw
        and all(
            isinstance(row, dict) and type(row.get("score_match_protocol")) is int and row["score_match_protocol"] == 1
            for row in raw
        )
    ):
        return True
    # Native page polling sends an array batch. Its transport need not preserve
    # the Lua table's extra top-level protocol field. A resource-acknowledged
    # session already proved support; do not replace its SM schedule with the
    # Marathon-only fallback on the next poll. Never infer support by user ID.
    ack = sessions.get(key(c))
    return bool(ack and time.monotonic() - ack[1] < 21600)


def active(c: Any):
    p = score_match.POLICY
    return p if p["enabled"] and p["open"] <= score_match.now() < p["close"] and capable(c) else None


def manifest(p: Any):
    # Asset binding follows the stable artwork key, independently of test instance suffixes.
    return store.for_period(p.get("art_key", "sif006-first-sm-art-r2"))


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


def key(c: Any):
    t = getattr(c, "token_text", None)
    return hashlib.sha256(t.encode()).digest() if isinstance(t, str) and t else None


def home_binding(p: Any):
    b = json.loads((ROOT / "resources/events/score_match_home.json").read_text("utf8"))
    if b["art_key"] != p.get("art_key", "sif006-first-sm-art-r2"):
        raise ValueError("wrong SM asset binding")
    rev = b["revision"]
    if len(rev) != 32 or any(ch not in "0123456789abcdef" for ch in rev):
        raise ValueError("bad revision")
    if b["zip_path"] != f"score-match/releases/{rev}/package.zip":
        raise ValueError("bad package path")
    raw = (ROOT / "static" / b["zip_path"]).read_bytes()
    if len(raw) != b["zip_size"] or hashlib.sha256(raw).hexdigest() != b["zip_sha256"]:
        raise ValueError("SM package checksum mismatch")
    return b


def remember(c: Any, b: Any):
    k = key(c)
    if k:
        if len(sessions) >= 4096:
            sessions.clear()
        sessions[k] = (b["revision"], time.monotonic())
        pending.pop(k, None)


def wrap(fn: Any, module: Any, action: Any):
    endpoint = (module, action)
    if endpoint not in {
        ("live", "schedule"),
        ("event", "eventList"),
        ("event", "presentation"),
        ("download", "event"),
        ("lbonus", "execute"),
        ("banner", "bannerList"),
    }:
        return fn

    @functools.wraps(fn)
    async def wrapped(c: Any, *args: Any, **kwargs: Any):
        p = active(c)
        if p is None:
            return await fn(c, *args, **kwargs)
        try:
            m = manifest(p)
            if not m:
                raise ValueError("unpublished SM artwork")
            b = home_binding(p)
        except (OSError, ValueError, KeyError, TypeError):
            # Resource faults never expose a partially downloaded event entry.
            if endpoint == ("event", "presentation"):
                return score_match.Wire(
                    dict(protocol_version=1, available=False, resource_error=True, event=None, presentation=None)
                )
            return await fn(c, *args, **kwargs)
        e = descriptor(p, m)
        if endpoint == ("event", "presentation"):
            request = args[0]
            if request.protocol_version != 1 or request.event_id not in (0, p["event_id"]):
                return await fn(c, *args, **kwargs)
            return score_match.Wire(
                dict(
                    protocol_version=1,
                    available=True,
                    event=e,
                    presentation=m,
                    resource_error=False,
                )
            )
        offered = pending.get(key(c))
        result = await fn(c, *args, **kwargs)
        out = result.model_dump(exclude_none=True) if result is not None else None
        if endpoint == ("live", "schedule"):
            # The original single-event UI requires one active descriptor; underlying
            # Marathon history and its direct APIs remain intact.
            out["event_list"] = [e]
            out["event_presentation_protocol"] = 1
        elif endpoint == ("event", "eventList"):
            entry = dict(
                banner_type=0,
                asset_path=e["banner_asset_name"],
                start_date=e["open_date"],
                end_date=e["close_date"],
                is_locked=False,
                is_new=True,
                description=p["name"],
                target_id=p["event_id"],
            )
            out = dict(
                target_list=[
                    dict(position=i, is_displayable=i == 1, event_list=[entry] if i == 1 else []) for i in range(1, 7)
                ]
            )
        elif endpoint == ("download", "event"):
            request = args[0]
            if int(request.package_type) != 5:
                return result
            if b["package_id"] in request.excluded_package_ids:
                remember(c, b)
                return result
            k = key(c)
            if k:
                sessions.pop(k, None)
                if len(pending) >= 4096:
                    pending.clear()
                pending[k] = (b["revision"], time.monotonic())
            url = str(c.request.url_for("static_file", path=b["zip_path"]))
            # Preserve the working API connection's scheme. Downgrading Android
            # to HTTP adds a redirect on HTTPS-only tunnels and can block the
            # download before any package request reaches this server.
            return result.__class__.model_validate([*out, dict(url=url, size=str(b["zip_size"]))])
        elif endpoint == ("lbonus", "execute"):
            if (
                offered
                and pending.get(key(c)) is offered
                and offered[0] == b["revision"]
                and time.monotonic() - offered[1] < 1800
            ):
                remember(c, b)
            return result
        elif endpoint == ("banner", "bannerList"):
            stamp = datetime.datetime.strptime(util.timestamp_to_datetime(score_match.now()), "%Y-%m-%d %H:%M:%S")
            out["time_limit"] = min(
                out["time_limit"], (stamp + datetime.timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
            )
            ack = sessions.get(key(c))
            if ack and ack[0] == b["revision"] and time.monotonic() - ack[1] < 21600:
                out = home_banner(out, e, b["asset_path"])
                # Keep an actively polling acknowledged session alive.
                remember(c, b)
        return score_match.Wire(out)

    wrapped.__annotations__ = dict(fn.__annotations__)
    # List-shaped download and empty lbonus retain their native response types.
    if endpoint not in {("download", "event"), ("lbonus", "execute")}:
        wrapped.__annotations__["return"] = score_match.Wire
    return wrapped
