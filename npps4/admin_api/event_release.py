"""Convert an editor revision into an immutable gameplay package."""

import contextlib
import copy
import datetime
import hashlib
import json
import pathlib
import sqlite3
import tempfile

SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))
KINDS = ("marathon", "score_match", "medley_festival", "team_duty", "challenge_festival")
SCHEDULE = "events/schedule.json"


def timeline(event):
    dates = [datetime.datetime.fromisoformat(value).replace(tzinfo=SHANGHAI) for value in event.times]
    start, end, settle, close = [int(value.timestamp()) for value in dates]
    if not 0 < start < end <= settle <= close:
        raise ValueError("Leave time to claim rewards after settlement")
    return dict(
        open_at=start - event.preview_minutes * 60,
        start_at=start,
        end_at=end,
        settle_until=settle,
        claim_until=close,
        close_at=close,
    )


def reserve(schedule, identity, event, now):
    if event.k >= len(KINDS):
        raise ValueError("Gameplay unavailable")
    if len(event.name) > 60 or any(ord(char) < 32 or char in "{}" for char in event.name):
        raise ValueError("Invalid event display name")
    kind = KINDS[event.k]
    timing = timeline(event)
    entries = schedule["entries"]
    previous = entries.get(identity)
    core = event.model_dump(exclude={"name", "times", "art", "revision"})
    digest = hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()
    if previous:
        if previous["state"] == "archived" or previous["kind"] != kind or previous.get("terminated"):
            raise ValueError("Locked publication")
        if previous["state"] == "published" and now >= previous["open_at"]:
            if (
                now >= previous["end_at"]
                or previous["core"] != digest
                or previous["start_at"] != timing["start_at"]
                or any(timing[k] < previous[k] for k in ("end_at", "settle_until", "close_at"))
            ):
                raise ValueError("Only presentation and time extensions are allowed")
        elif timing["open_at"] <= now:
            raise ValueError("Schedule a future opening")
        number = previous["event_id"]
    else:
        if timing["open_at"] <= now:
            raise ValueError("Schedule a future opening")
        number = schedule["next_event_id"]
        if not 0 < number <= 2147483647:
            raise ValueError("Event ID exhausted")
        schedule["next_event_id"] += 1
    for key, other in entries.items():
        if (
            key != identity
            and other["kind"] == kind
            and other["state"] == "published"
            and timing["open_at"] < other["close_at"]
            and other["open_at"] < timing["close_at"]
        ):
            raise ValueError("Overlapping event windows")
    entry = dict(
        **timing,
        event_id=number,
        kind=kind,
        state="published",
        core=digest,
        revision=(previous or {}).get("revision", 0) + 1,
        saved_revision=event.revision,
    )
    entries[identity] = entry
    return entry


def transitions(entry, action, now):
    if not entry or entry["state"] != "published":
        raise ValueError("No published revision")
    if action == "withdraw" and now < entry["open_at"]:
        entry["state"] = "withdrawn"
    elif action == "archive" and now >= entry["close_at"]:
        entry["state"] = "archived"
    elif action == "terminate" and entry["start_at"] < now < entry["end_at"]:
        entry["settle_until"] -= entry["end_at"] - now
        entry.update(end_at=now, terminated=True, revision=entry["revision"] + 1)
    else:
        raise ValueError("Operation unavailable in current phase")


def reward_tables(event):
    tables = {
        name: []
        for name in (
            "point_rewards",
            "point_rank_rewards",
            "score_rank_rewards",
            "rating_rank_rewards",
            "rewards",
            "rank_rewards",
            "common_goals",
        )
    }
    grouped = {}
    for index, (group, low, high, prize, amount) in enumerate(event.rows):
        if isinstance(prize, int):
            prize = event.prize_bindings.get(str(prize), prize)
        if isinstance(prize, int):
            raise ValueError(f"Resolve prize {prize} to an item or member before publication")
        unit = prize.startswith("u")
        number = int(prize[1:] if unit else prize.split(":")[1])
        item_type = "UNIT" if unit else "RECOVER_LP_ITEM" if prize.startswith("recovery:") else "ITEM"
        if prize in ("general:2", "general:3", "general:4"):
            item_type, number = {
                "general:2": ("SOCIAL_POINT", 2),
                "general:3": ("GAME_COIN", 3),
                "general:4": ("LOVECA", 0),
            }[prize]
        first = int(low)
        last = int(high or 0)
        if event.k in (2, 4):
            reward = dict(
                key=f"row-{index}",
                threshold=first,
                kind={
                    "UNIT": "unit",
                    "ITEM": "item",
                    "RECOVER_LP_ITEM": "recovery",
                    "SOCIAL_POINT": "social",
                    "GAME_COIN": "coin",
                    "LOVECA": "loveca",
                }[item_type],
                item_id=number,
                amount=int(amount),
            )
            if group:
                tables["rank_rewards"].append(
                    dict(metric="pt" if group == 1 else "score", first=first, last=last, reward=reward)
                )
            else:
                tables["rewards"].append(reward)
        else:
            name = {
                0: "point_rewards",
                1: "point_rank_rewards",
                2: "score_rank_rewards",
                3: "rating_rank_rewards",
                4: "common_goals",
            }.get(group)
            if not name:
                raise ValueError("Unsupported reward table")
            key = (name, first, last)
            record = grouped.setdefault(key, dict(id=f"{name}-{first}", items=[]))
            if group == 4:
                record.update(value=first)
            elif group:
                record.update({"from": first, "to": last})
            else:
                record.update(points=first, delivery="present")
            record["items"].append(dict(type=item_type, id=number, amount=int(amount)))
    for (name, _, _), record in sorted(grouped.items()):
        tables[name].append(record)
    if tables["common_goals"]:
        tables["common_goals"] = [dict(goals=tables["common_goals"])]
    return tables


def charts(event, tracks):
    selected = {}
    for value in event.songs:
        phase, ref = value if isinstance(value, list) else (None, value)
        for track in tracks:
            if phase is None and track["live_track_id"] != ref:
                continue
            if isinstance(ref, str) and ref != f"t{track['live_track_id']}":
                continue
            for chart in track["charts"]:
                if phase is not None and isinstance(ref, int) and chart["live_setting_id"] != ref:
                    continue
                if (
                    chart["ac_flag"]
                    or chart["swing_flag"]
                    or chart["difficulty"] not in ((1, 2, 3, 4, 6) if event.k in (2, 3) else (1, 2, 3, 4))
                ):
                    continue
                if event.k == 1 and track["daily"] and chart["difficulty"] != 4:
                    continue
                number = chart["live_difficulty_id"]
                song = dict(live_difficulty_id=number)
                if event.k == 1:
                    song["phase"] = 0 if event.song_pool_mode == "merged" else int(phase)
                    if track["daily"]:
                        song.update(difficulty=5, technical_fixed=True)
                    if number in selected and selected[number] != song:
                        song["phase"] = 0
                selected[number] = song
    if not selected:
        raise ValueError("No eligible chart")
    return list(selected.values())


def challenge(
    rules,
    songs,
    event,
    timing,
    common,
    *,
    live_database: pathlib.Path | None = None,
    beatmaps_dir: pathlib.Path | None = None,
):
    from ..system.events import simplified, schedule
    from ..system.challenge_festival import config

    with contextlib.closing(simplified._live_database(live_database)) as database:
        database.row_factory = sqlite3.Row
        pool = [
            simplified.compile_song(database, schedule.EventType.CHALLENGE_FESTIVAL, song, beatmaps_dir)
            for song in songs
        ]
    for course in rules["courses"]:
        eligible = [
            song | dict(resource_verified=True, asset_background_id=1)
            for song in pool
            if song["difficulty"] == course["course_id"]
        ]
        for index, requested in enumerate(course["rounds"]):
            course["rounds"][index] = [s for s in eligible if not requested or s["track_id"] in requested]
    data = rules | common | {key: timing[key] for key in ("start_at", "end_at", "settle_until", "close_at")}
    data.update(
        enabled=True,
        source_urls=[f"events/definitions/{common['instance_key']}"],
        revision=data.pop("client_revision"),
        navigator_unit_id=event.focus[0] if event.focus else rules.get("navigator_unit_id", 1),
        background_asset="assets/background.png",
        banner_asset="assets/banner.png",
    )
    config.Event.model_validate(data)
    return data


def compile_snapshot(
    identity,
    event,
    entry,
    preset,
    tracks,
    art,
    *,
    live_database: pathlib.Path | None = None,
    beatmaps_dir: pathlib.Path | None = None,
    temporary_root: pathlib.Path | None = None,
):
    from ..system.events import simplified

    kind = entry["kind"]
    timing = {k: entry[k] for k in timeline(event)}
    rules = copy.deepcopy(preset["rules"])
    if preset["event_type"] != kind or not event.rules.keys() <= rules.keys():
        raise ValueError("Invalid rule override")
    rules.update(event.rules)
    tables = reward_tables(event)
    songs = charts(event, tracks)
    common = dict(instance_key=identity, event_id=entry["event_id"], name=event.name)
    content = dict(songs=songs)
    presentation = dict(banner_asset="assets/banner.png")
    if event.k in (0, 1):
        for key in (
            "point_rewards",
            "point_rank_rewards",
            "score_rank_rewards" if event.k == 0 else "rating_rank_rewards",
        ):
            rules[key] = tables[key]
        if event.k == 0:
            presentation.update(point_icon_asset="assets/banner.png", point_name=event.name)
        else:
            rules["song_pool_mode"] = event.song_pool_mode
            presentation.update(art_key=identity)
            content["phase2_at"] = (timing["start_at"] + timing["end_at"]) // 2
    elif event.k == 2:
        if set(art) != {"banner", "background"}:
            raise ValueError("Medley artwork must contain exactly banner and background")
        content.update(rewards=tables["rewards"], rank_rewards=tables["rank_rewards"])
        presentation = dict(
            background="assets/background.png",
            banner="assets/banner.png",
            title="assets/banner.png",
            bgm_id=0,
            files={f"assets/{role}.png": hashlib.sha256(art[role]).hexdigest() for role in ("banner", "background")},
        )
    elif event.k == 3:
        content["options"] = dict(rewards_enabled=True, rewards=tables)
    else:
        rules.update(rewards=tables["rewards"], rank_rewards=tables["rank_rewards"])
        return (
            challenge(rules, songs, event, timing, common, live_database=live_database, beatmaps_dir=beatmaps_dir),
            preset,
        )
    runtime = common | dict(
        schema_version=2,
        static_release=True,
        event_type=kind,
        schedule=timing,
        rule_preset="rules.json",
        content=content,
        presentation=presentation,
        member_category=event.team,
    )
    compiled = dict(event_type=kind, rules=rules)
    with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
        base = pathlib.Path(directory)
        (base / "rules.json").write_text(json.dumps(compiled))
        simplified.compile_event(runtime, base, live_database=live_database, beatmaps_dir=beatmaps_dir)
    return runtime, compiled
