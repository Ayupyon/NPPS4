"""Revisioned member editor overrides in the local overlay store."""

import json
import re

import fastapi
import pydantic

from . import songs
from ..config import config
from ..static_assets import overlay_store, previews

from typing import Annotated, Any, Literal

RULES = "units/editor-rules.json"
MAX_VALUE = 2**31 - 1
MAX_SYNC_PEERS = 128
Identity = Annotated[int, pydantic.Field(gt=0, le=MAX_VALUE)]


class StrictModel(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class SkillTemplate(StrictModel):
    sid: int
    effect: int
    trigger: int


class Growth(StrictModel):
    mode: Literal["original", "custom", "manual"]
    curve: int
    levels: list[int] = pydantic.Field(min_length=1, max_length=500)
    edits: dict[str, str] = pydantic.Field(max_length=4000)


class Override(StrictModel):
    unitId: Identity
    changes: dict[str, int | float] = pydantic.Field(max_length=128)
    skillTemplate: SkillTemplate | None = None
    growth: Growth | None = None
    metadata: dict[str, Any] | None = None
    asset_overrides: dict[str, str] | None = None


class Document(StrictModel):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    overrides: dict[str, Override]


class Mutation(StrictModel):
    expected_revision: int = pydantic.Field(ge=0)
    document: Override
    sync_unit_ids: list[Identity] = pydantic.Field(default_factory=list, max_length=MAX_SYNC_PEERS)


class Rules(StrictModel):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    # Original skill, rarity, kind, cap, minimum base attributes, extra leader count (-1 for none).
    units: dict[str, tuple[int, str, int, int, tuple[int, int, int, int], int]]
    # Effect, trigger, number of levels and the editable column indices.
    skills: dict[str, tuple[int, int, int, str]]


def check_growth(growth: Growth, cap: int) -> None:
    levels = growth.levels
    if (levels[0], levels[-1]) != (1, cap) or sorted(set(levels)) != levels:
        raise ValueError("Invalid growth anchors")
    if growth.curve not in (1, 2) or (cap <= 100 and growth.curve != 1):
        raise ValueError("Invalid growth curve")
    if cap == 1 and (growth.mode != "original" or growth.edits):
        raise ValueError("This member has no growth curve")
    for key, raw in growth.edits.items():
        cell = re.fullmatch(r"(custom|manual)\.([1-9][0-9]{0,2})\.[0-3]", key)
        if not cell or int(cell[2]) > cap or (cell[1] == "custom" and int(cell[2]) not in levels):
            raise ValueError("Invalid growth cell")
        if not re.fullmatch(r"[0-9]{1,10}", raw) or not 1 <= int(raw) <= MAX_VALUE:
            raise ValueError("Invalid growth value")


def check_record(record: Override, rules: Rules) -> None:
    unit = rules.units.get(str(record.unitId))
    if not unit:
        raise ValueError("Unknown member ID")
    if record.unitId == 3989 and (record.changes or record.growth or record.skillTemplate):
        raise ValueError("The native placeholder member cannot be edited")
    original, _, kind, cap, minimums, extras = unit
    if record.growth:
        check_growth(record.growth, cap)
    sid = original
    if template := record.skillTemplate:
        sid = template.sid
        if kind not in (1, 2, 3, 4, 5) or sid == original:
            raise ValueError("Invalid template change")
        if not sid:
            if (template.effect, template.trigger) != (-1, 0):
                raise ValueError("Invalid empty skill")
        else:
            skill = rules.skills.get(str(sid))
            if not skill or skill[:2] != (template.effect, template.trigger) or (kind == 4) != (skill[0] == 0):
                raise ValueError("Unknown or incompatible skill template")
    check_fields(record.changes, rules, sid, minimums, extras)


def check_fields(
    changes: dict[str, int | float], rules: Rules, sid: int, minimums: tuple[int, int, int, int], extras: int
) -> None:
    for key, value in changes.items():
        low, high, decimal = 0, MAX_VALUE, False
        if stat := re.fullmatch(r"stat\.([0-3])", key):
            low = minimums[int(stat[1])]
        elif key == "rate" and extras >= 0:
            pass
        elif (extra := re.fullmatch(r"extra\.(0|[1-9][0-9]?)", key)) and int(extra[1]) < extras:
            pass
        elif sid and (field := re.fullmatch(r"skill\.([1-9][0-9]?)\.([0-4])", key)):
            effect, _, count, columns = rules.skills[str(sid)]
            col = field[2]
            if int(field[1]) > count or col not in columns:
                raise ValueError("Unavailable skill field")
            low = 1 if col in ("0", "4") else 0
            high = 100 if col == "1" else MAX_VALUE
            decimal = col == "3" or (col == "2" and effect in (2000, 2600))
        else:
            raise ValueError("Unknown or read-only member field")
        if not low <= value <= high or (not decimal and not isinstance(value, int)) or round(value, 3) != value:
            raise ValueError("Invalid member value")


def validate_configuration(raw: dict, index: dict) -> tuple[Document, Rules]:
    """Validate merged records before exposing or changing repository data."""
    try:
        doc = Document.model_validate(raw)
        # JSON arrays are tuples in the typed read-only catalog.
        rules = Rules.model_validate_json(json.dumps(index))
        for key, record in doc.overrides.items():
            if key != str(record.unitId):
                raise ValueError("Mismatched member ID")
            check_record(record, rules)
        return doc, rules
    except (KeyError, ValueError, TypeError) as exc:
        raise fastapi.HTTPException(503, "Invalid base member rules or stored overrides") from exc


def set_record(doc: Document, record: Override) -> None:
    key = str(record.unitId)
    if record.changes or record.skillTemplate or record.growth or record.metadata is not None or record.asset_overrides:
        doc.overrides[key] = record
    else:
        doc.overrides.pop(key, None)


def original_peer_ids(rules: Rules, unit_id: int) -> list[int]:
    """Return the complete original group eligible for shared skill edits."""
    unit = rules.units.get(str(unit_id))
    if unit is None or unit_id == 3989:
        return []
    sid, rarity, kind, *_ = unit
    if not sid:
        return []
    skill = rules.skills.get(str(sid))
    if skill is None:
        raise fastapi.HTTPException(502, "Invalid original skill in member editor rules")
    if not skill[1]:
        return []
    try:
        peers = sorted(
            int(identity)
            for identity, candidate in rules.units.items()
            if candidate[0] == sid and candidate[1] == rarity and (candidate[2] == 3) == (kind == 3)
        )
    except ValueError as error:
        raise fastapi.HTTPException(502, "Invalid member ID in member editor rules") from error
    return peers if 2 <= len(peers) <= MAX_SYNC_PEERS else []


def apply_changes(doc: Document, rules: Rules, body: Mutation) -> None:
    source = body.document.model_copy(deep=True)
    if source.unitId == 3989:
        raise ValueError("The native placeholder member cannot be edited")
    current = doc.overrides.get(str(source.unitId))
    for name in ("metadata", "asset_overrides"):
        existing = getattr(current, name) if current else None
        submitted = getattr(source, name)
        if name in source.model_fields_set and submitted != existing:
            raise ValueError(f"{name} cannot be changed by the member editor")
        setattr(source, name, existing)
    check_record(source, rules)
    if body.sync_unit_ids:
        key = str(source.unitId)
        peers = set(original_peer_ids(rules, source.unitId))
        if not peers or sorted(peers) != sorted(body.sync_unit_ids):
            raise ValueError("Review the original skill ID, rarity and promo group")
        previous = doc.overrides.get(key, Override(unitId=source.unitId, changes={}))
        changed_type = source.skillTemplate != previous.skillTemplate
        old = {} if changed_type else previous.changes
        fields = {
            k
            for k in old.keys() | source.changes.keys()
            if k.startswith("skill.") and old.get(k) != source.changes.get(k)
        }
        if not fields and not changed_type:
            raise ValueError("No shared skill changes")
        for identity in peers - {source.unitId}:
            target = doc.overrides.get(str(identity), Override(unitId=identity, changes={}))
            if target.skillTemplate != source.skillTemplate:
                target.skillTemplate = source.skillTemplate
                target.changes = {k: v for k, v in target.changes.items() if not k.startswith("skill.")}
                target.changes.update({k: v for k, v in source.changes.items() if k.startswith("skill.")})
            else:
                for field in fields:
                    if field in source.changes:
                        target.changes[field] = source.changes[field]
                    else:
                        target.changes.pop(field, None)
            check_record(target, rules)
            set_record(doc, target)
    set_record(doc, source)


def configuration(store: overlay_store.OverlayStore) -> tuple[Document, Rules]:
    base = config.get_base_assets_directory()
    if base is None:
        raise fastapi.HTTPException(503, "Base member rules are unavailable")
    try:
        index = json.loads((base / RULES).read_bytes())
        records = {
            entry["entry_key"]: entry["payload"].get("document", entry["payload"])
            for entry in store.list_entries("units", "override")
        }
        return validate_configuration({"schema_version": 1, "base_client_version": "59.4", "overrides": records}, index)
    except OSError as error:
        raise fastapi.HTTPException(503, "Base member rules are unavailable") from error


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(route_class=songs.SongRoute)

    @router.get("/members/overrides")
    def get_overrides() -> dict:
        store = overlay_store.OverlayStore()
        revision = store.get_meta("staged_revision")
        document, _ = configuration(store)
        return {"revision": revision, "document": document.model_dump(exclude_none=True)}

    @router.get("/members/{unit_id}/overrides")
    def get_override(unit_id: int) -> dict:
        from . import catalog_store

        store = overlay_store.OverlayStore()
        revision = store.get_meta("staged_revision")
        document, rules = configuration(store)
        if str(unit_id) not in rules.units:
            raise fastapi.HTTPException(404, "Unknown member ID")
        detail, _ = catalog_store.member_editor_snapshot(unit_id)
        record = document.overrides.get(str(unit_id))
        return {
            "revision": revision,
            "document": record.model_dump(exclude_none=True) if record else {},
            "original": detail["original"],
            "original_peer_ids": original_peer_ids(rules, unit_id),
        }

    @router.put("/members/{unit_id}/overrides", dependencies=[fastapi.Depends(songs.require_csrf)])
    def put_override(unit_id: int, body: Mutation):
        if unit_id != body.document.unitId:
            raise fastapi.HTTPException(422, "Member ID does not match the path")
        store = overlay_store.OverlayStore()
        current_revision = store.get_meta("staged_revision")
        if body.expected_revision != current_revision:
            return fastapi.responses.JSONResponse(
                status_code=409,
                content={
                    "detail": "Staged revision has changed",
                    "current_revision": current_revision,
                },
            )
        document, rules = configuration(store)
        before = document.model_dump(exclude_none=True)["overrides"]
        try:
            apply_changes(document, rules, body)
        except ValueError as error:
            raise fastapi.HTTPException(422, str(error)) from error
        after = document.model_dump(exclude_none=True)["overrides"]
        changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        if not changed:
            raise fastapi.HTTPException(422, "No member configuration changes")
        upserts, deletes = [], []
        for key in sorted(changed, key=int):
            if key not in after:
                deletes.append(("units", "override", key))
                continue
            previous = store.get_entry("units", "override", key)
            record = after[key]
            upserts.append(
                {
                    "domain": "units",
                    "kind": "override",
                    "entry_key": key,
                    "payload": record,
                    "blob_refs": previous["blob_refs"] if previous else [],
                    "gameplay_affecting": any(
                        record.get(field) for field in ("changes", "growth", "skillTemplate", "asset_overrides")
                    ),
                }
            )
        try:
            revision = store.apply_mutations(body.expected_revision, upserts=upserts, deletes=deletes)
        except overlay_store.ConflictError as error:
            return fastapi.responses.JSONResponse(
                status_code=409,
                content={
                    "detail": str(error),
                    "current_revision": error.current_revision,
                },
            )
        previews.rebuild_staged_previews(
            store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
        )
        return {"revision": revision, "document": document.model_dump(exclude_none=True)}

    return router
