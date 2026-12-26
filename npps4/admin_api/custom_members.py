"""Maintain custom members and their plain artwork outside catalog overrides."""

import contextlib
import copy
import hashlib
import pathlib
import re
import sqlite3
import struct

import fastapi
import fastapi.responses
import pydantic

from . import item_validation, members, songs
from ..config import config
from ..static_assets import compiler_support, overlay_store, previews

from typing import Annotated, Literal

RULES = "units/custom-rules.json"
Slot = Literal["main", "awakened"]
Text = Annotated[str, pydantic.Field(max_length=80)]
FIRST_ID = 1000001


class CustomRules(members.StrictModel):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    bases: dict[str, int]
    tags: list[int]
    leaders: list[int]


class FixedFrame(members.StrictModel):
    mode: Literal["fixed"]


class CropFrame(members.StrictModel):
    mode: Literal["crop"]
    zoom: int = pydantic.Field(ge=100, le=500)
    x: float = pydantic.Field(ge=0, le=1)
    y: float = pydantic.Field(ge=0, le=1)
    rendered: str


class Member(members.StrictModel):
    name: Text
    title: Text
    kind: int = pydantic.Field(default=1, ge=1, le=7)
    rarity: Literal["N", "R", "SR", "SSR", "UR"]
    color: Literal["Smile", "Pure", "Cool", "All"]
    awakenedOnly: bool
    baseId: members.Identity
    growth: members.Growth
    sid: int
    skillName: Text
    lead: int
    bonusTag: int
    bonusColor: int
    changes: dict[str, int | float] = pydantic.Field(max_length=128)
    # Requests may replace a digest with a base64 PNG. Only digests are persisted.
    art: dict[Slot, str]
    # Older members have plain artwork only, with no declared dimensions.
    frames: dict[Slot, FixedFrame | CropFrame] = pydantic.Field(default_factory=dict)


class Document(members.StrictModel):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    members: dict[str, Member]


class Mutation(members.StrictModel):
    expected_revision: int = pydantic.Field(ge=0)
    document: Member


def check(member: Member, rules: members.Rules, catalog: CustomRules) -> None:
    if not member.name.strip() or not member.sid and member.skillName:
        raise ValueError("Invalid member or skill name")
    if "main" not in member.art or member.awakenedOnly and "awakened" in member.art:
        raise ValueError("Expected a main image and optionally a separate awakened image")
    if member.frames.keys() - member.art.keys():
        raise ValueError("Missing artwork for frame")
    kind = member.kind
    if kind in (5, 6) and not member.awakenedOnly:
        raise ValueError("BOX and costume cards start awakened")
    if kind in (4, 7) and (member.awakenedOnly or "awakened" in member.art):
        raise ValueError("Practice and arena cards have no awakening stage")
    prefix = "" if kind == 1 else f"{kind}."
    if member.baseId != catalog.bases.get(f"{prefix}{member.rarity}.{member.color}"):
        raise ValueError("Incorrect growth base")
    _, rarity, base_kind, cap, minimums, _ = rules.units[str(member.baseId)]
    if (rarity, base_kind) != (member.rarity, kind):
        raise ValueError("Base does not match card kind or rarity")
    if kind in (4, 6, 7) and (cap != 1 or member.lead):
        raise ValueError("Special cards have one level and no leader skill")
    members.check_growth(member.growth, cap)
    if member.sid:
        template = rules.skills.get(str(member.sid))
        if not template or kind in (6, 7):
            raise ValueError("Invalid skill template")
        if kind == 4:
            if template[:2] != (0, 0):
                raise ValueError("Practice cards can only provide skill experience")
        elif template[0] <= 0 or not template[1]:
            raise ValueError("Invalid skill template")
    if member.lead and member.lead not in catalog.leaders:
        raise ValueError("Invalid leader type")
    if member.bonusTag and (not member.lead or member.bonusTag not in catalog.tags):
        raise ValueError("Invalid leader bonus")
    if member.bonusColor not in (1, 2, 3):
        raise ValueError("Invalid bonus attribute")
    extras = int(bool(member.bonusTag)) if member.lead else -1
    members.check_fields(member.changes, rules, member.sid, minimums, extras)


def load_rules() -> tuple[members.Rules, CustomRules]:
    base = config.get_base_assets_directory()
    if base is None:
        raise fastapi.HTTPException(503, "Base member rules are unavailable")
    try:
        editor = members.Rules.model_validate_json((base / members.RULES).read_bytes())
        custom = CustomRules.model_validate_json((base / RULES).read_bytes())
        return editor, custom
    except (OSError, ValueError, KeyError) as error:
        raise fastapi.HTTPException(503, "Base member rules are unavailable or invalid") from error


def stored_members(store: overlay_store.OverlayStore) -> dict[str, dict]:
    return {
        entry["entry_key"]: entry["payload"].get("document", entry["payload"])
        for entry in store.list_entries("units", "custom")
    }


def check_card_size(content: bytes) -> None:
    if content[16:24] != struct.pack(">II", 512, 720):
        raise fastapi.HTTPException(422, "Fixed artwork and rendered crops must be 512 x 720")


def prepare_art(store: overlay_store.OverlayStore, member: Member) -> tuple[list[str], dict[str, bytes]]:
    blobs: dict[str, bytes] = {}
    references: set[str] = set()

    def source(value: str, crop_source: bool = False) -> str:
        content = store.get_blob(value) if re.fullmatch(r"[0-9a-f]{64}", value) else None
        if content is None:
            content = item_validation.decode_png(value, crop_source=crop_source)
            try:
                previews.validate_image_bytes(content)
            except ValueError as error:
                raise fastapi.HTTPException(422, f"Invalid artwork image: {error}") from error
        else:
            try:
                compiler_support.verified_blob(value, store.get_blob)
                item_validation.validate_png(content, crop_source=crop_source)
                previews.validate_image_bytes(content)
            except ValueError as error:
                raise fastapi.HTTPException(422, "Existing artwork is invalid") from error
        if not crop_source:
            check_card_size(content)
        digest = hashlib.sha256(content).hexdigest()
        blobs[digest] = content
        references.add(digest)
        return digest

    for slot, value in member.art.items():
        frame = member.frames.get(slot)
        member.art[slot] = source(value, crop_source=isinstance(frame, CropFrame))
        if isinstance(frame, CropFrame):
            frame.rendered = source(frame.rendered)
    return sorted(references), blobs


def gameplay_projection(value: dict) -> dict:
    result = copy.deepcopy(value)
    for frame in result.get("frames", {}).values():
        if frame.get("mode") == "crop":
            for field in ("zoom", "x", "y"):
                frame.pop(field, None)
    return result


def check_revision(store: overlay_store.OverlayStore, expected: int) -> None:
    current = store.get_meta("staged_revision")
    if expected != current:
        raise overlay_store.ConflictError("Staged revision has changed", current_revision=current)


def conflict_response(error: overlay_store.ConflictError) -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=409, content={"detail": str(error), "current_revision": error.current_revision}
    )


def save(body: Mutation, identity: int | None = None):
    store = overlay_store.OverlayStore()
    try:
        check_revision(store, body.expected_revision)
        records = stored_members(store)
        if identity is None:
            identity = max((int(key) for key in records), default=FIRST_ID - 1) + 1
            if identity > members.MAX_VALUE:
                raise fastapi.HTTPException(409, "No available custom IDs")
        elif identity < FIRST_ID or str(identity) not in records:
            raise fastapi.HTTPException(404, "Unknown custom member")
        previous = records.get(str(identity))
        member = body.document.model_copy(deep=True)
        rules, catalog = load_rules()
        try:
            check(member, rules, catalog)
        except (ValueError, KeyError) as error:
            raise fastapi.HTTPException(422, str(error)) from error
        references, blobs = prepare_art(store, member)
        document = member.model_dump(exclude_none=True)
        if document == previous:
            raise fastapi.HTTPException(422, "No custom member changes")
        applied = next(
            (
                entry["payload"].get("document", entry["payload"])
                for entry in store.get_applied_entries()
                if entry["domain"] == "units" and entry["kind"] == "custom" and entry["entry_key"] == str(identity)
            ),
            None,
        )
        changed = applied is None or gameplay_projection(applied) != gameplay_projection(document)
        revision = store.apply_mutations(
            body.expected_revision,
            upserts=[
                {
                    "domain": "units",
                    "kind": "custom",
                    "entry_key": str(identity),
                    "payload": document,
                    "blob_refs": references,
                    "gameplay_affecting": changed,
                }
            ],
            blobs=blobs,
        )
        previews.rebuild_staged_previews(
            store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
        )
        return {"revision": revision, "id": identity, "document": document}
    except overlay_store.ConflictError as error:
        return conflict_response(error)


def player_ownership(main_path: pathlib.Path | None, identity: int) -> tuple[int, int]:
    if main_path is None:
        raise fastapi.HTTPException(503, "Cannot verify player ownership for this database")
    if not main_path.exists():
        return 0, 0
    try:
        with contextlib.closing(sqlite3.connect(main_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='unit'").fetchone():
                return 0, 0
            return connection.execute(
                "SELECT COUNT(DISTINCT user_id), COUNT(*) FROM unit WHERE unit_id = ?", (identity,)
            ).fetchone()
    except sqlite3.Error as error:
        raise fastapi.HTTPException(503, "Cannot verify player ownership") from error


def event_references(store: overlay_store.OverlayStore, identity: int) -> list[str]:
    def contains(value: object, selected: bool = False) -> bool:
        if isinstance(value, dict):
            return any(
                contains(
                    child, selected or key in ("focus", "additional", "rewards", "rows", "prize_bindings", "unit_id")
                )
                for key, child in value.items()
            )
        if isinstance(value, list):
            return any(contains(child, selected) for child in value)
        if isinstance(value, str):
            return value == f"u{identity}" or selected and value == str(identity)
        return selected and type(value) is int and value == identity

    entries = store.list_entries("events") + [
        entry for entry in store.get_applied_entries() if entry["domain"] == "events"
    ]
    return sorted({entry["entry_key"] for entry in entries if contains(entry["payload"])})


def create_router(main_path: pathlib.Path | None = None) -> fastapi.APIRouter:
    router = fastapi.APIRouter(prefix="/members/custom", route_class=songs.SongRoute)
    csrf = [fastapi.Depends(songs.require_csrf)]

    @router.get("")
    def get_members() -> dict:
        store = overlay_store.OverlayStore()
        return {
            "revision": store.get_meta("staged_revision"),
            "document": {"schema_version": 1, "base_client_version": "59.4", "members": stored_members(store)},
        }

    @router.get("/{identity}")
    def get_member(identity: int) -> dict:
        store = overlay_store.OverlayStore()
        revision = store.get_meta("staged_revision")
        record = stored_members(store).get(str(identity))
        if record is None:
            raise fastapi.HTTPException(404, "Unknown custom member")
        return {"revision": revision, "document": record}

    @router.get("/{identity}/art/{slot}")
    def image(identity: int, slot: Slot, cropped: bool = False) -> fastapi.Response:
        store = overlay_store.OverlayStore()
        record = stored_members(store).get(str(identity))
        if record is None:
            raise fastapi.HTTPException(404, "Unknown custom member")
        value = record.get("frames", {}).get(slot, {}).get("rendered") if cropped else record.get("art", {}).get(slot)
        content = store.get_blob(value) if isinstance(value, str) else None
        if content is None:
            raise fastapi.HTTPException(404, "Artwork not found")
        if hashlib.sha256(content).hexdigest() != value:
            raise fastapi.HTTPException(503, "Stored artwork is corrupt")
        return fastapi.Response(content, media_type="image/png", headers={"Cache-Control": "private, no-cache"})

    @router.post("", dependencies=csrf)
    def create(body: Mutation):
        return save(body)

    @router.put("/{identity}", dependencies=csrf)
    def update(identity: int, body: Mutation):
        return save(body, identity)

    @router.delete("/{identity}", dependencies=csrf)
    def delete(identity: int, expected_revision: int = fastapi.Query(ge=0)):
        store = overlay_store.OverlayStore()
        try:
            check_revision(store, expected_revision)
            if identity < FIRST_ID or store.get_entry("units", "custom", str(identity)) is None:
                raise fastapi.HTTPException(404, "Unknown custom member")
            owner_count, unit_count = player_ownership(main_path, identity)
            references = event_references(store, identity)
            if owner_count or references:
                return fastapi.responses.JSONResponse(
                    status_code=409,
                    content={
                        "detail": "Custom member is owned or referenced by events",
                        "owner_count": owner_count,
                        "unit_count": unit_count,
                        "event_references": references,
                    },
                )
            revision = store.apply_mutations(expected_revision, deletes=[("units", "custom", str(identity))])
            previews.rebuild_staged_previews(
                store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
            )
            return {"deleted": True, "id": identity, "revision": revision}
        except overlay_store.ConflictError as error:
            return conflict_response(error)

    return router
