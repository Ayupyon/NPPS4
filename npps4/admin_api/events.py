"""Shared event authoring. Saving a configuration never changes the running schedule."""

import base64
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
import fastapi.responses
import pydantic

from . import (
    catalog_store,
    custom_members,
    event_release,
    item_store,
    item_validation,
    song_store,
    song_validation,
    songs,
)
from ..config import config

from typing import Annotated, Literal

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
    expected_revision: int = pydantic.Field(ge=0)


class SaveTemplate(Mutation):
    template: Template


class SaveEvent(Mutation):
    id: EventID
    event: Event
    images: list[str | None] = pydantic.Field(min_length=2, max_length=2)


def check(valid: object, message: str) -> None:
    if not valid:
        raise fastapi.HTTPException(422, message)


def assets(identity: str) -> list[str]:
    return [f"events/definitions/{identity}/assets/{name}.png" for name in ("banner", "background")]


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


def selected_units() -> dict:
    from ..static_assets import overlay_store

    rules, _ = custom_members.load_rules()
    units = dict(rules.units)
    custom = custom_members.stored_members(overlay_store.OverlayStore())
    units.update({key: [record["sid"], record["rarity"]] for key, record in custom.items()})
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
        if path.is_file():
            try:
                stops = json.loads(path.read_bytes())
            except ValueError as error:
                raise OSError(f"Corrupt event stop file {path.name}: {error}") from error
            if not isinstance(stops, dict):
                raise OSError(f"Corrupt event stop file {path.name}: expected a JSON object")
        else:
            stops = {}
        stops[identity] = now
        file = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
                file = pathlib.Path(staged.name)
                staged.write(song_validation.encode(stops))
            file.chmod(0o644)
            file.replace(path)
        except BaseException:
            if file is not None:
                file.unlink(missing_ok=True)
            raise


def create_router() -> fastapi.APIRouter:
    from . import overlays
    from ..static_assets import compiler_support, overlay_store, previews

    router = fastapi.APIRouter(prefix="/events", route_class=songs.SongRoute)
    mutate = [fastapi.Depends(songs.require_csrf)]

    def conflict(error: overlay_store.ConflictError):
        return fastapi.responses.JSONResponse(
            status_code=409,
            content={
                "detail": str(error),
                "current_revision": error.current_revision,
            },
        )

    def require_revision(store: overlay_store.OverlayStore, expected: int) -> None:
        current = store.get_meta("staged_revision")
        if expected != current:
            raise overlay_store.ConflictError("Staged revision has changed", current_revision=current)

    def rebuild(store: overlay_store.OverlayStore) -> None:
        previews.rebuild_staged_previews(
            store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
        )

    def context() -> tuple[dict, Document, dict]:
        local = catalog_store.event_summaries()
        references = local["reward_references"]
        schedules = {}
        for kind, value in references.items():
            if kind in KINDS and isinstance(value, dict):
                for row in value.get("schedules", []):
                    schedules[f"{KINDS.index(kind)}-{VARIANTS[row['scenario']]}"] = row
        templates = {}
        for identity in local["templates"]:
            raw = catalog_store.event_template_detail(identity)
            if raw is None:
                raise fastapi.HTTPException(503, "Base event template is unavailable")
            try:
                templates[identity] = Template.model_validate(raw)
            except ValueError as error:
                raise fastapi.HTTPException(503, "Invalid event template") from error
        document = Document(schema_version=1, base_client_version="59.4", templates=templates, events={})
        return local, document, {"jpRewards": schedules, "prizes": references["prizes"]}

    def source_entry(store: overlay_store.OverlayStore, identity: str) -> dict:
        for kind in ("event", "definition", "custom"):
            entry = store.get_entry("events", kind, identity)
            if entry is not None:
                return entry
        raise fastapi.HTTPException(404, "Unknown event")

    def source_art(store: overlay_store.OverlayStore, entry: dict) -> dict[str, bytes]:
        document, sources, references = compiler_support.entry_document(entry)
        art = document.get("art", document.get("artwork", {}))
        try:
            return {
                role: compiler_support.verified_blob(
                    compiler_support.blob_digest(art.get(role, sources.get(role)), sources, references), store.get_blob
                )
                for role in ("banner", "background")
            }
        except (AttributeError, ValueError) as error:
            raise fastapi.HTTPException(503, "Stored event artwork is unavailable or invalid") from error

    def publication_index(store: overlay_store.OverlayStore) -> dict:
        base = config.get_base_assets_directory()
        try:
            installed = json.loads((base / "events/installed.json").read_bytes()) if base is not None else None
            if not isinstance(installed, dict) or not isinstance(installed.get("entries"), dict):
                raise ValueError("Invalid installed index")
        except (OSError, ValueError, TypeError) as error:
            raise fastapi.HTTPException(503, "Base event installation index is unavailable") from error
        entries = dict(installed["entries"])
        for entry in store.list_entries("events", "publication"):
            entries[entry["entry_key"]] = entry["payload"].get("document", entry["payload"])
        return {"entries": entries, "next_event_id": store.get_meta("next_event_id")}

    def preview_runtime(
        store: overlay_store.OverlayStore,
        identity: str,
        event: StoredEvent,
        publication: dict,
        preset: dict,
        tracks: list[dict],
        artwork: dict[str, bytes],
    ) -> tuple[dict, dict]:
        from ..static_assets import compile_songs

        base = config.get_base_assets_directory()
        if base is None:
            raise fastapi.HTTPException(503, "Base song catalog is unavailable")
        compiled = config.get_compiled_assets_directory()
        compiled.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".event-preview-", dir=compiled) as temporary:
            directory = base / "songs"
            entries = store.list_entries("songs")
            if entries:
                directory = pathlib.Path(temporary) / "songs"
                compile_songs.compile_songs(base, directory, entries, store.get_blob, "preview")
            return event_release.compile_snapshot(
                identity,
                event,
                publication,
                preset,
                tracks,
                artwork,
                live_database=directory / "live.db_",
                beatmaps_dir=directory / "beatmaps",
                temporary_root=pathlib.Path(temporary),
            )

    @router.get("/deployment")
    def deployment():
        store = overlay_store.OverlayStore()
        state = overlays.status(store)
        entries = publication_index(store)["entries"]
        installed = {}
        directory = config.get_active_module_directory("events")
        if directory is not None:
            try:
                installed = json.loads((directory / "installed.json").read_bytes())["entries"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return {
            key: state[key]
            for key in (
                "revision",
                "applied_revision",
                "applied_generation",
                "pending_apply",
                "apply_status",
                "dirty_domains",
            )
        } | {"entries": entries, "installed": installed}

    @router.get("/presets/{kind}")
    def preset(kind: str):
        check(kind in event_release.KINDS, "Unsupported preset")
        presets = catalog_store.event_summaries()["presets"]
        if kind not in presets:
            raise fastapi.HTTPException(503, "Base event preset is unavailable")
        return presets[kind]

    @router.get("")
    def list_events() -> dict:
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
        local, _, refs = context()
        return {
            "revision": revision,
            "document": {
                "schema_version": 1,
                "base_client_version": "59.4",
                "templates": local["templates"],
                "events": {item["id"]: item for item in local["events"]},
            },
            "events": local["events"],
            "templates": local["templates"],
            "presets": local["presets"],
            "reward_references": local["reward_references"],
            "jpRewards": refs["jpRewards"],
            "prizes": refs["prizes"],
        }

    @router.get("/templates/{identity}")
    def template_detail(identity: TemplateID) -> dict:
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
        catalog_store.event_summaries()
        template = catalog_store.event_template_detail(identity)
        if template is None:
            raise fastapi.HTTPException(404, "Unknown reward template")
        try:
            document = Template.model_validate(template).model_dump()
        except pydantic.ValidationError as error:
            raise fastapi.HTTPException(503, "Invalid reward template") from error
        return {"revision": revision, "document": document}

    @router.get("/{identity}")
    def detail(identity: EventID) -> dict:
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
        catalog_store.event_summaries()
        return {
            "revision": revision,
            "document": catalog_store.event_detail(identity),
        }

    @router.get("/{identity}/images")
    def images(identity: EventID) -> dict:
        store = overlay_store.OverlayStore()
        artwork = source_art(store, source_entry(store, identity))
        return {"images": [base64.b64encode(artwork[role]).decode("ascii") for role in ("banner", "background")]}

    @router.put("/templates", dependencies=mutate)
    def save_template(body: SaveTemplate):
        store = overlay_store.OverlayStore()
        try:
            require_revision(store, body.expected_revision)
            _, document, refs = context()
            template = body.template
            validate_rows(template, active_items(), refs["prizes"], template_slots(template, document, refs))
            payload = template.model_dump()
            revision = store.apply_mutations(
                body.expected_revision,
                upserts=[
                    {
                        "domain": "events",
                        "kind": "template",
                        "entry_key": template.id,
                        "payload": payload,
                        "blob_refs": [],
                        "gameplay_affecting": False,
                    }
                ],
            )
            rebuild(store)
            return {"revision": revision, "document": payload}
        except overlay_store.ConflictError as error:
            return conflict(error)

    @router.put("", dependencies=mutate)
    def save_event(body: SaveEvent):
        store = overlay_store.OverlayStore()
        try:
            require_revision(store, body.expected_revision)
            local, document, refs = context()
            event = body.event
            items, tracks, units = active_items(), song_store.event_tracks(), selected_units()
            check_policy(event, document, refs)
            validate_songs(event, tracks)
            validate_prize_bindings(event, items, refs["prizes"])
            validate_rows(event, items, refs["prizes"], validate_event(event, units, refs))
            previous = store.get_entry("events", "event", body.id)
            previous_document = previous["payload"].get("document", previous["payload"]) if previous else None
            previous_art = source_art(store, previous) if previous else {}
            artwork, blobs = {}, {}
            for role, encoded in zip(("banner", "background"), body.images, strict=True):
                if encoded is None:
                    check(role in previous_art, "New events require both images")
                    content = previous_art[role]
                else:
                    content = item_validation.decode_png(encoded)
                    check(content[16:24] == struct.pack(">II", 1380, 640), "Event PNG must be 1380 x 640")
                try:
                    previews.validate_image_bytes(content)
                except ValueError as error:
                    raise fastapi.HTTPException(422, f"Invalid event {role} image: {error}") from error
                digest = hashlib.sha256(content).hexdigest()
                artwork[role] = digest
                blobs[digest] = content
            previous_kind = previous_document.get("k") if previous_document else None
            preset = previous_document.get("preset") if previous_document and previous_kind == event.k else None
            if preset is None and event.k < len(event_release.KINDS):
                preset = local["presets"].get(KINDS[event.k])
                if preset is None:
                    raise fastapi.HTTPException(503, "Base event preset is unavailable")
            payload = event.model_dump() | {
                "art": artwork,
                "revision": previous_document.get("revision", 0) + 1 if previous_document else 1,
                "preset": preset,
            }
            revision = store.apply_mutations(
                body.expected_revision,
                upserts=[
                    {
                        "domain": "events",
                        "kind": "event",
                        "entry_key": body.id,
                        "payload": payload,
                        "blob_refs": sorted(set(artwork.values())),
                        "gameplay_affecting": False,
                    }
                ],
                blobs=blobs,
            )
            rebuild(store)
            return {
                "revision": revision,
                "id": body.id,
                "document": catalog_store._staged_event(body.id, payload).model_dump(exclude_none=True),
            }
        except overlay_store.ConflictError as error:
            return conflict(error)

    @router.post("/{identity}/{action}", dependencies=mutate)
    def lifecycle(
        identity: EventID,
        action: Literal["preview", "publish", "withdraw", "terminate", "archive", "delete"],
        body: Mutation,
    ):
        store = overlay_store.OverlayStore()
        try:
            require_revision(store, body.expected_revision)
            entry = source_entry(store, identity)
            payload = entry["payload"].get("document", entry["payload"])
            event = catalog_store._staged_event(identity, payload)
            schedule = publication_index(store)
            previous = schedule["entries"].get(identity)
            now = int(time.time())
            if action == "delete":
                if previous is not None and previous.get("state") != "archived":
                    raise fastapi.HTTPException(409, "Published events must be archived before deletion")
                revision = store.apply_mutations(
                    body.expected_revision,
                    deletes=[
                        ("events", entry["kind"], identity),
                        ("events", "publication", identity),
                    ],
                )
                rebuild(store)
                return {"revision": revision, "deleted": True, "id": identity}
            try:
                if action in ("preview", "publish"):
                    local, document, refs = context()
                    items, tracks, units = active_items(), song_store.event_tracks(), selected_units()
                    validate_prize_bindings(event, items, refs["prizes"])
                    validate_songs(event, tracks)
                    validate_rows(event, items, refs["prizes"], validate_event(event, units, refs))
                    check_policy(event, document, refs)
                    publication = event_release.reserve(schedule, identity, event, now)
                    preset = event.preset or local["presets"].get(KINDS[event.k])
                    runtime, rules = preview_runtime(
                        store, identity, event, publication, preset, tracks, source_art(store, entry)
                    )
                    if action == "preview":
                        return {
                            "revision": body.expected_revision,
                            "entry": publication,
                            "previous": previous,
                            "runtime": runtime,
                            "rules": rules,
                        }
                    publication["snapshot"] = {"document": payload}
                    refs_for_publication = entry["blob_refs"]
                else:
                    if previous is None:
                        raise ValueError("No published revision")
                    publication = dict(previous)
                    if action == "terminate" and previous.get("state") == "published" and previous.get("terminated"):
                        stop_at = publication["end_at"]
                        try:
                            stop_local(identity, stop_at)
                        except OSError as error:
                            raise fastapi.HTTPException(
                                503,
                                f"Event termination is already saved in overlays.sqlite at revision "
                                f"{body.expected_revision}, but failed to write {config.event_stops().name}: {error}",
                            ) from error
                        return {"revision": body.expected_revision, "id": identity, "publication": publication}
                    event_release.transitions(publication, action, now)
                    old = store.get_entry("events", "publication", identity)
                    refs_for_publication = old["blob_refs"] if old else []
                publication["updated_at"] = now
                revision = store.apply_mutations(
                    body.expected_revision,
                    upserts=[
                        {
                            "domain": "events",
                            "kind": "publication",
                            "entry_key": identity,
                            "payload": publication,
                            "blob_refs": refs_for_publication,
                            "gameplay_affecting": True,
                        }
                    ],
                    extra_meta={"next_event_id": schedule["next_event_id"]},
                )
            except (ValueError, KeyError, TypeError, IndexError) as error:
                if isinstance(error, overlay_store.ConflictError):
                    raise
                raise fastapi.HTTPException(422, str(error)) from error
            if action == "terminate":
                try:
                    stop_local(identity, publication["end_at"])
                except OSError as error:
                    raise fastapi.HTTPException(
                        503,
                        f"Event termination was saved in overlays.sqlite at revision {revision}, "
                        f"but failed to write {config.event_stops().name}; retry terminate with "
                        f"expected_revision={revision}: {error}",
                    ) from error
            rebuild(store)
            return {"revision": revision, "id": identity, "publication": publication}
        except overlay_store.ConflictError as error:
            return conflict(error)

    return router
