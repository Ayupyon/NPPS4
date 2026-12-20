"""Shared event authoring. Saving a configuration never changes the running schedule."""

import asyncio
import base64
import contextlib
import datetime
import hashlib
import json
import pathlib
import re
import struct
import tempfile
import threading
import time

import fastapi
import pydantic

from ..config import config
from . import (
    catalog_store,
    custom_members,
    event_release,
    github_repo,
    item_store,
    item_validation,
    members,
    song_store,
    song_validation,
    songs,
)

from typing import Annotated, Literal

PATH = "events/config.json"
KINDS = ("marathon", "score_match", "medley_festival", "team_duty", "challenge_festival", "adventure_stroll")
VARIANTS = {"sr": 0, "two_sr": 1, "ur": 3, "two_sr_transfer": 4, "seven_sr": 7, "three_ur": 8, "no_card": 9}
GROUPS = ((0, 1, 2), (0, 1, 3), (0, 1, 2), (0, 1, 2, 4), (0, 1), (0, 1, 2, 5))
EventID = Annotated[str, pydantic.Field(pattern=r"^[a-f0-9]{32}$")]
TemplateID = Annotated[str, pydantic.Field(pattern=r"^(jp-[0-5]-[0-9]|custom-[a-z0-9]{1,40})$")]


class Model(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)


class Schedule(Model):
    name: str = pydantic.Field(min_length=1, max_length=128)
    k: int = pydantic.Field(ge=0, lt=len(KINDS))
    rows: list[list[int | str]] = pydantic.Field(min_length=1, max_length=5000)


class Template(Schedule):
    id: TemplateID
    v: int = pydantic.Field(gt=0)
    variant: int = pydantic.Field(ge=0, le=9)
    note: str = pydantic.Field(max_length=1000)
    people: str = pydantic.Field(default="", pattern=r"^[0-9]{0,4}$")


class AppliedTemplate(Model):
    """Source metadata only. The resolved reward rows belong to the event."""

    id: TemplateID
    v: int = pydantic.Field(gt=0)
    variant: int = pydantic.Field(ge=0, le=9)
    name: str = pydantic.Field(min_length=1, max_length=128)
    groups: list[int] = pydantic.Field(min_length=1, max_length=4)
    edited: list[int] = pydantic.Field(default_factory=list, max_length=4)


class Event(Schedule):
    policy: AppliedTemplate | None = None
    team: int
    focus: list[int]
    multi: bool
    noFocus: bool = False
    additional: dict[Annotated[str, pydantic.Field(pattern=r"^(a[1-5]|old[0-9]+)$")], int] = pydantic.Field(
        default_factory=dict
    )
    songs: list[int | list[str | int]] = pydantic.Field(min_length=1, max_length=2000)
    song_pool_mode: Literal["merged", "phased"] | None = None
    prize_bindings: dict[str, str] = pydantic.Field(default_factory=dict)
    rules: dict = pydantic.Field(default_factory=dict)
    preview_minutes: int = pydantic.Field(default=0, ge=0, le=525600)
    times: list[str] = pydantic.Field(min_length=4, max_length=4)


class StoredEvent(Event):
    preset: dict | None = None
    revision: int = pydantic.Field(gt=0)
    art: list[str] = pydantic.Field(min_length=2, max_length=2)


class Document(Model):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    definitions: list[EventID] = pydantic.Field(default_factory=list)
    templates: dict[TemplateID, Template]
    events: dict[EventID, StoredEvent]


class Mutation(Model):
    base_commit_sha: str = pydantic.Field(min_length=1, max_length=64)


class SaveTemplate(Mutation):
    template: Template


class SaveEvent(Mutation):
    id: EventID
    event: Event
    expected_revision: int | None = pydantic.Field(default=None, gt=0)
    images: list[str | None] = pydantic.Field(min_length=2, max_length=2)


def check(valid: object, message: str) -> None:
    if not valid:
        raise fastapi.HTTPException(422, message)


def assets(identity: str) -> list[str]:
    return [f"events/definitions/{identity}/assets/{name}.png" for name in ("banner", "background")]


@contextlib.contextmanager
def required_resource(repo: github_repo.GitHubRepository, path: str):
    try:
        yield
    except fastapi.HTTPException as error:
        if error.status_code != 404:
            raise
        raise fastapi.HTTPException(
            503, f"Cannot read {repo.repo} ({repo.branch}) / {path}. Check the static branch and access."
        ) from error


async def read_config(repo: github_repo.GitHubRepository, path: str, head: str):
    with required_resource(repo, path):
        return await repo.get_file_json(path, head)


def index_file(doc):
    doc.definitions = sorted(doc.events)
    return song_validation.encode(doc.model_dump(exclude_none=True) | {"events": {}})


def definition_files(identity: str, event: StoredEvent) -> dict[str, bytes]:
    """Serialize a saved event without changing its revision or artwork."""
    summary = event.model_dump(exclude_none=True, exclude={"songs", "rows", "rules", "preset", "times"})
    summary["schedule"] = {
        field: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).isoformat()
        for field, timestamp in event_release.timeline(event).items()
    }
    parts = {
        "event": summary,
        "songs": event.songs,
        "rewards": event.rows,
        "rules": {"preset": event.preset, "rules": event.rules},
    }
    return {
        f"events/definitions/{identity}/{part}.json": song_validation.encode(value) for part, value in parts.items()
    }


def migrate_inline_events(document: Document, files: dict[str, bytes]) -> None:
    """Include every unindexed inline event in the same index update."""
    for identity in sorted(set(document.events) - set(document.definitions)):
        try:
            files.update(definition_files(identity, document.events[identity]))
        except (ValueError, OverflowError, OSError) as error:
            raise fastapi.HTTPException(422, f"Cannot migrate event {identity}: invalid timeline") from error


async def read_definition(repo, head, key):
    base = f"events/definitions/{key}"
    event, songs_data, rows, options = await asyncio.gather(
        *(read_config(repo, f"{base}/{name}.json", head) for name in ("event", "songs", "rewards", "rules"))
    )
    timing = event.pop("schedule")
    times = [
        datetime.datetime.fromisoformat(timing[name]).astimezone(event_release.SHANGHAI).strftime("%Y-%m-%dT%H:%M")
        for name in ("start_at", "end_at", "settle_until", "close_at")
    ]
    return StoredEvent.model_validate(event | options | dict(times=times, songs=songs_data, rows=rows))


async def load(repo: github_repo.GitHubRepository, head: str) -> Document:
    try:
        doc = Document.model_validate(await read_config(repo, PATH, head))
        for key in doc.definitions:
            doc.events[key] = await read_definition(repo, head, key)
    except pydantic.ValidationError as error:
        raise fastapi.HTTPException(502, "Invalid event configuration") from error
    check(all(key == t.id for key, t in doc.templates.items()), "Invalid template key")
    check(all(e.art == assets(key) for key, e in doc.events.items()), "Invalid event artwork path")
    return doc


async def references(repo: github_repo.GitHubRepository, head: str) -> dict:
    prizes, *sources = await asyncio.gather(
        *(read_config(repo, f"events/rewards/{kind}.json", head) for kind in ("prizes", *KINDS))
    )
    schedules = {}
    for k, source in enumerate(sources):
        check(source["kind"] == KINDS[k] and source["schema_version"] == 1, "Invalid schedule header")
        for row in source["schedules"]:
            variant = VARIANTS[row["scenario"]]
            schedules[f"{k}-{variant}"] = row
    return {"jpRewards": schedules, "prizes": prizes}


def active_items() -> set[str]:
    return {
        f"{kind}:{doc['item'][fields[1]]}"
        for kind, fields in item_validation.TABLES.items()
        for doc in item_store.local_documents(kind)
        if not doc["archived"]
    }


def positive(value: str | int) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9]{1,10}", value)) and 0 < int(value) <= 2147483647


def validate_rows(data: Schedule, items: set[str], prizes: list, bindings: set[str]) -> None:
    check(data.name.strip(), "Missing name")
    ranges: dict[int, set[tuple[int, int]]] = {}
    seen = set()
    for row in data.rows:
        check(len(row) == 5, "Invalid reward row")
        group, start, end, prize, amount = row
        check(isinstance(group, int) and group in GROUPS[data.k], "Unsupported reward group")
        assert isinstance(group, int)
        check(not isinstance(data, Template) or group <= 3, "Unsupported template group")
        check(positive(start) and positive(amount), "Invalid threshold or quantity")
        if group in (1, 2, 3):
            check(positive(end) and int(start) <= int(end), "Invalid ranking interval")
        else:
            check(end in ("", "0"), "Unexpected interval end")
            end = start
        if isinstance(prize, int):
            check(4 <= prize < len(prizes), "Unknown prize")
        else:
            check(prize in items or prize in bindings, "Unknown item or card slot")
        key = (group, int(start), int(end), prize)
        check(key not in seen, "Duplicate reward")
        seen.add(key)
        ranges.setdefault(group, set()).add((int(start), int(end)))
    for intervals in ranges.values():
        last = 0
        for low, high in sorted(intervals):
            check(low > last, "Overlapping ranks")
            last = high


def validate_songs(event: Event, tracks: list[dict]) -> None:
    by_id = {t["live_track_id"]: t for t in tracks}
    by_setting = {c["live_setting_id"]: t for t in tracks for c in t["charts"]}
    check((event.k == 1) == (event.song_pool_mode is not None), "Invalid pool mode")
    check(event.k != 0 or len(event.songs) == 1, "Select one Token Collection track")
    seen = set()
    for entry in event.songs:
        if event.k in (1, 5):
            if not isinstance(entry, list) or len(entry) != 2:
                raise fastapi.HTTPException(422, "Missing track placement")
            place, ref = entry
            check(
                isinstance(place, str) and (place in ("0", "1") if event.k == 1 else 0 < len(place.strip()) <= 32),
                "Invalid placement",
            )
            if isinstance(ref, str):
                check(re.fullmatch(r"t[1-9][0-9]{0,9}", ref), "Invalid track ID")
                track = by_id.get(int(ref[1:]))
            else:
                track = by_setting.get(ref)
        else:
            check(isinstance(entry, int), "Invalid track")
            track = by_id.get(entry) if isinstance(entry, int) else None
        if not track:
            raise fastapi.HTTPException(422, "Unknown or disabled track")
        if event.k == 1:
            check(
                any(
                    not c["swing_flag"]
                    and not c["ac_flag"]
                    and (c["difficulty"] == 4 if track["daily"] else 1 <= c["difficulty"] <= 4)
                    for c in track["charts"]
                ),
                "No usable Score Match chart",
            )
        key = tuple(entry) if isinstance(entry, list) else entry
        check(key not in seen, "Duplicate track")
        seen.add(key)


def validate_event(event: Event, units: dict, refs: dict) -> set[str]:
    check(event.team in (1, 2), "Invalid group")
    if event.noFocus:
        check(not event.focus and f"{event.k}-9" in refs["jpRewards"], "Invalid no-card scenario")
    else:
        check(len(event.focus) >= 2 if event.multi else len(event.focus) == 1, "Invalid focus count")
    cards = [*event.focus, *event.additional.values()]
    check(
        len(set(cards)) == len(cards) and all(i != 3989 and str(i) in units for i in cards),
        "Unknown or duplicate member",
    )
    for slot, i in event.additional.items():
        if slot.startswith("a"):
            check(units[str(i)][1] == ("SR" if slot in ("a2", "a3") else "SSR"), "Invalid bonus rarity")
    try:
        times = [datetime.datetime.strptime(t, "%Y-%m-%dT%H:%M") for t in event.times]
    except ValueError as error:
        raise fastapi.HTTPException(422, "Invalid event date") from error
    check(datetime.datetime(1970, 1, 1, 8) <= times[0] < times[1] <= times[2] <= times[3], "Invalid event timeline")
    check(event.k != 3 or times[3] - times[1] == datetime.timedelta(days=1), "Invalid close time")
    return {f"u{i}" for i in cards}


async def selected_units(repo: github_repo.GitHubRepository, head: str, event: Event) -> dict:
    """Resolve selected official and custom members at the checked revision."""
    rules = await read_config(repo, members.RULES, head)
    units = dict(rules["units"])
    identities = set(event.focus) | set(event.additional.values())
    if any(identity >= custom_members.FIRST_ID for identity in identities):
        custom, _, _ = await custom_members.snapshot(repo, head)
        units.update({key: [record.sid, record.rarity] for key, record in custom.members.items()})
    return units


def validate_prize_bindings(event: Event, items: set[str], prizes: list) -> None:
    """Card mappings must refer to the cards selected for this event."""
    selected = {f"u{identity}" for identity in (*event.focus, *event.additional.values())}
    for prize, binding in event.prize_bindings.items():
        check(prize.isdecimal() and int(prize) < len(prizes), "Invalid prize mapping")
        check(binding in items or binding in selected, "Reward mapping must use a selected card or active item")


def check_policy(event: Event, doc: Document, refs: dict) -> None:
    policy = event.policy
    if not policy:
        return
    allowed = {g for g in GROUPS[event.k] if g <= 3}
    check(len(set(policy.groups)) == len(policy.groups) and set(policy.groups) <= allowed, "Invalid template groups")
    check(set(policy.edited) <= set(policy.groups), "Invalid edited groups")
    if policy.id.startswith("jp-"):
        key = f"{event.k}-{policy.variant}"
        check(policy.id == f"jp-{key}" and key in refs["jpRewards"], "Unknown reward preset")
    latest = doc.templates.get(policy.id)
    if latest:
        check(latest.k == event.k and policy.v <= latest.v, "Invalid template version")
        if policy.v == latest.v:
            check(policy.variant == latest.variant and policy.name == latest.name, "Template reference mismatch")
    else:
        check(policy.id.startswith("jp-") and policy.v == 1, "Unknown applied template")


async def read_art(repo: github_repo.GitHubRepository, path: str, head: str) -> bytes:
    with required_resource(repo, path):
        content = await repo.get_file_bytes(path, head)
    if content[16:24] != struct.pack(">II", 1380, 640):
        raise fastapi.HTTPException(502, "Invalid stored event image dimensions")
    try:
        await asyncio.to_thread(item_validation.validate_png, content)
    except (ValueError, struct.error) as error:
        raise fastapi.HTTPException(502, "Invalid stored event image") from error
    return content


def template_slots(t: Template, doc: Document, refs: dict) -> set[str]:
    preset = t.id.startswith("jp-")
    if preset:
        check(t.id == f"jp-{t.k}-{t.variant}" and t.id[3:] in refs["jpRewards"], "Unknown preset")
    previous = doc.templates.get(t.id)
    check(not previous or previous.k == t.k, "Template kind changed")
    check(t.v == (previous.v if previous else int(preset)) + 1, "Invalid template version")
    check(
        not any(other.id != t.id and other.k == t.k and other.name == t.name for other in doc.templates.values()),
        "Duplicate name",
    )
    if t.variant == 9:
        check(f"{t.k}-9" in refs["jpRewards"], "Unsupported no-card template")
        return set()
    count = (1, 2, 4, 1, 2, 1, 0, 7, 3)[t.variant]
    if t.variant == 6:
        count = int(t.people or "4003")
        check(2 <= count <= 4003, "Invalid focus count")
    return {f"s{i+1}" for i in range(count)} | {"a1", "a2", "a3", "a4", "a5"}


_stop_lock = threading.Lock()


def stop_local(identity, now):
    path = config.event_stops()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _stop_lock:
        stops = json.loads(path.read_bytes()) if path.is_file() else {}
        stops[identity] = now
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
            staged.write(song_validation.encode(stops))
        file = pathlib.Path(staged.name)
        file.chmod(0o644)
        file.replace(path)


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(prefix="/events", route_class=songs.SongRoute)
    mutate = [fastapi.Depends(songs.require_csrf)]

    @router.get("/deployment")
    async def deployment():
        repo = github_repo.GitHubRepository()
        head = await songs.checked_head(repo) if repo.configured else None
        schedule = await read_config(repo, event_release.SCHEDULE, head) if head else {"entries": {}}
        root = config.get_static_assets_directory()
        installed = {}
        status = {}
        if root:
            path = root / "events/installed.json"
            if path.is_file():
                installed = json.loads(path.read_bytes())["entries"]
            status_path = root.parent / "event-status.json"
            if status_path.is_file():
                status = json.loads(status_path.read_bytes())
                if status["state"] in ("checking", "failed"):
                    installed = {}
        workflow = {}
        if head:
            try:
                run = await repo.get_latest_workflow_run()
                if run and run["head_sha"] == head:
                    workflow = {key: run.get(key) for key in ("status", "conclusion", "html_url", "head_sha")}
            except fastapi.HTTPException:
                workflow = {"status": "unavailable"}
        domains = catalog_store.deployment_status(head)
        return dict(
            base_commit_sha=head,
            entries=schedule["entries"],
            installed=installed,
            status=status,
            workflow=workflow,
            modules=domains,
            **domains["events"],
        )

    @router.get("/presets/{kind}")
    async def preset(kind: str):
        check(kind in event_release.KINDS, "Unsupported preset")
        presets = catalog_store.event_summaries()["presets"]
        if kind not in presets:
            raise fastapi.HTTPException(404, "Preset not found")
        return presets[kind]

    @router.post("/{identity}/{action}", dependencies=mutate)
    async def lifecycle(
        identity: EventID,
        action: Literal["preview", "publish", "withdraw", "terminate", "archive", "delete"],
        body: Mutation,
    ):
        repo = github_repo.GitHubRepository()
        if action != "preview":
            repo.require_write_access()
        head = await songs.checked_head(repo, body.base_commit_sha)
        doc = await load(repo, head)
        event = doc.events.get(identity)
        if event is None:
            raise fastapi.HTTPException(404, "Unknown event")
        schedule = await read_config(repo, event_release.SCHEDULE, head)
        previous = schedule["entries"].get(identity)
        now = int(time.time())
        files = {}
        deletes = []
        snapshot = {}
        try:
            if action == "delete":
                check(previous is None, "Published events must be archived")
                del doc.events[identity]
                migrate_inline_events(doc, files)
                files[PATH] = index_file(doc)
                candidate_paths = set(
                    assets(identity)
                    + [f"events/definitions/{identity}/{part}.json" for part in ("event", "songs", "rewards", "rules")]
                )
                tree = await repo.get_tree(await repo.get_commit_tree_sha(head))
                deletes = [item["path"] for item in tree if item["type"] == "blob" and item["path"] in candidate_paths]
            elif action in ("publish", "preview"):
                entry = event_release.reserve(schedule, identity, event, now)
                refs, items, tracks, units = await asyncio.gather(
                    references(repo, head),
                    asyncio.to_thread(active_items),
                    asyncio.to_thread(song_store.event_tracks),
                    selected_units(repo, head, event),
                )
                validate_prize_bindings(event, items, refs["prizes"])
                validate_songs(event, tracks)
                validate_rows(event, items, refs["prizes"], validate_event(event, units, refs))
                source = event.preset or await read_config(repo, f"events/presets/{entry['kind']}/default.json", head)
                snapshot = {
                    "assets/" + path.split("/")[-1]: await read_art(repo, path, head) for path in assets(identity)
                }
                runtime, rules = await asyncio.to_thread(
                    event_release.compile_snapshot, identity, event, entry, source, tracks, snapshot
                )
                snapshot.update(
                    {"runtime.json": song_validation.encode(runtime), "rules.json": song_validation.encode(rules)}
                )
                if action == "preview":
                    return dict(entry=entry, previous=previous, runtime=runtime, rules=rules)
            else:
                entry = previous
                if action == "terminate" and entry:
                    prefix = f"events/published/{identity}/{entry['revision']}"
                    for name, digest in entry["hashes"].items():
                        data = await repo.get_file_bytes(f"{prefix}/{name}", head)
                        check(hashlib.sha256(data).hexdigest() == digest, "Snapshot mismatch")
                        snapshot[name] = data
                event_release.transitions(entry, action, now)
                if action == "terminate":
                    runtime = json.loads(snapshot["runtime.json"])
                    runtime.get("schedule", runtime).update(end_at=now, settle_until=entry["settle_until"])
                    snapshot["runtime.json"] = song_validation.encode(runtime)
            if snapshot:
                entry["hashes"] = {name: hashlib.sha256(data).hexdigest() for name, data in snapshot.items()}
                files.update(
                    {f"events/published/{identity}/{entry['revision']}/{name}": data for name, data in snapshot.items()}
                )
            if action != "delete":
                if set(doc.events) - set(doc.definitions):
                    migrate_inline_events(doc, files)
                    files[PATH] = index_file(doc)
                entry["updated_at"] = now
                files[event_release.SCHEDULE] = song_validation.encode(schedule)
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise fastapi.HTTPException(422, str(error)) from error
        commit = await repo.atomic_commit(head, f"feat(events): {action} {identity}", files, deletes)
        if action == "terminate":
            await asyncio.to_thread(stop_local, identity, now)
        return dict(base_commit_sha=commit)

    @router.get("")
    async def list_events() -> dict:
        local = await asyncio.to_thread(catalog_store.event_summaries)
        repo = github_repo.GitHubRepository()
        refs = local["reward_references"]
        schedules = {}
        for kind, source in refs.items():
            if kind in KINDS and isinstance(source, dict):
                for row in source.get("schedules", []):
                    schedules[f"{KINDS.index(kind)}-{VARIANTS[row['scenario']]}"] = row
        return {
            "base_commit_sha": None,
            "target": {"repo": repo.repo, "branch": repo.branch, "path": PATH},
            "document": {
                "schema_version": 1,
                "base_client_version": "59.4",
                "templates": local["templates"],
                "events": {item["id"]: item for item in local["events"]},
            },
            "events": local["events"],
            "templates": local["templates"],
            "presets": local["presets"],
            "reward_references": refs,
            "jpRewards": schedules,
            "prizes": refs.get("prizes", []),
            "modules": catalog_store.deployment_status(None),
            "write_configured": bool(repo.configured and repo.token),
        }

    @router.get("/templates/{identity}")
    async def template_detail(identity: TemplateID) -> dict:
        repo = github_repo.GitHubRepository()
        head = await songs.checked_head(repo) if repo.configured else None
        template = None
        if head:
            index = await read_config(repo, PATH, head)
            template = index.get("templates", {}).get(identity)
        if template is None and (not head or identity.startswith("jp-")):
            template = await asyncio.to_thread(catalog_store.event_template_detail, identity, bool(head))
        if template is None:
            raise fastapi.HTTPException(404, "Unknown reward template")
        try:
            document = Template.model_validate(template).model_dump()
        except pydantic.ValidationError as error:
            raise fastapi.HTTPException(502, "Invalid reward template") from error
        if head:
            return members.storage_snapshot(repo, head, f"events/templates/{identity}.json", document)
        return {"base_commit_sha": None, "target": None, "document": document}

    @router.get("/{identity}")
    async def detail(identity: EventID) -> dict:
        repo = github_repo.GitHubRepository()
        if repo.configured:
            head = await songs.checked_head(repo)
            index = await read_config(repo, PATH, head)
            definitions = index.get("definitions", [])
            inline_events = index.get("events", {})
            if identity not in definitions and identity not in inline_events:
                raise fastapi.HTTPException(404, "Unknown event")
            try:
                if identity in definitions:
                    event = await read_definition(repo, head, identity)
                    path = f"events/definitions/{identity}"
                else:
                    event = StoredEvent.model_validate(inline_events[identity])
                    path = PATH
            except pydantic.ValidationError as error:
                raise fastapi.HTTPException(502, "Invalid event configuration") from error
            check(event.art == assets(identity), "Invalid event artwork path")
            return members.storage_snapshot(repo, head, path, event.model_dump(exclude_none=True))
        event = await asyncio.to_thread(catalog_store.event_detail, identity)
        return {"base_commit_sha": None, "target": None, "document": event}

    @router.get("/{identity}/images")
    async def images(identity: EventID, base_commit_sha: str) -> dict:
        repo = github_repo.GitHubRepository()
        head = await songs.checked_head(repo, base_commit_sha)
        index = await read_config(repo, PATH, head)
        if identity not in index.get("definitions", []) and identity not in index.get("events", {}):
            raise fastapi.HTTPException(404, "Unknown event")
        files = await asyncio.gather(*(read_art(repo, path, head) for path in assets(identity)))
        return {"images": [base64.b64encode(content).decode("ascii") for content in files]}

    @router.put("/templates", dependencies=mutate)
    async def save_template(body: SaveTemplate) -> dict:
        return await save(body)

    @router.put("", dependencies=mutate)
    async def save_event(body: SaveEvent) -> dict:
        return await save(body)

    async def save(body: SaveTemplate | SaveEvent) -> dict:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await songs.checked_head(repo, body.base_commit_sha)
        doc = await load(repo, head)
        refs, items = await asyncio.gather(references(repo, head), asyncio.to_thread(active_items))
        files: dict[str, bytes] = {}
        if isinstance(body, SaveTemplate):
            template = body.template
            validate_rows(template, items, refs["prizes"], template_slots(template, doc, refs))
            doc.templates[template.id] = template
            files[f"events/templates/{template.id}.json"] = song_validation.encode(template.model_dump())
            message = f"feat(events): save reward template {template.id}"
        else:
            event = body.event
            previous = doc.events.get(body.id)
            if body.expected_revision != (previous.revision if previous else None):
                raise fastapi.HTTPException(409, "Event revision changed. Reopen the saved event.")
            check_policy(event, doc, refs)
            units, tracks = await asyncio.gather(
                selected_units(repo, head, event), asyncio.to_thread(song_store.event_tracks)
            )
            validate_songs(event, tracks)
            validate_prize_bindings(event, items, refs["prizes"])
            validate_rows(event, items, refs["prizes"], validate_event(event, units, refs))
            paths = assets(body.id)
            for path, encoded in zip(paths, body.images, strict=True):
                if encoded is None:
                    check(previous is not None, "New events require both images")
                    # Only reuse the server-selected file at the verified revision.
                    await read_art(repo, path, head)
                    continue
                png = await asyncio.to_thread(item_validation.decode_png, encoded)
                check(struct.unpack_from(">II", png, 16) == (1380, 640), "Event PNG must be 1380 x 640")
                files[path] = png
            preset = previous.preset if previous and previous.k == event.k else None
            if preset is None and event.k < 5:
                preset = await read_config(repo, f"events/presets/{KINDS[event.k]}/default.json", head)
            doc.events[body.id] = StoredEvent(
                preset=preset, **event.model_dump(), art=paths, revision=previous.revision + 1 if previous else 1
            )
            files.update(definition_files(body.id, doc.events[body.id]))
            message = f"feat(events): save event {body.id}"
        migrate_inline_events(doc, files)
        files[PATH] = index_file(doc)
        document = doc.model_dump(exclude_none=True)
        commit = await repo.atomic_commit(head, message, files, [])
        return members.storage_snapshot(repo, commit, PATH, document)

    return router
