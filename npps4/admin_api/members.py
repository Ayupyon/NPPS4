"""Versioned member editor overrides in the configured static resource repository."""

import asyncio
import json
import re

import fastapi
import pydantic

from . import github_repo, songs

from typing import Annotated, Literal

PATH = "units/overrides.json"
RULES = "units/editor-rules.json"
MAX_VALUE = 2**31 - 1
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


class Document(StrictModel):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    overrides: dict[str, Override]


class Mutation(StrictModel):
    base_commit_sha: str = pydantic.Field(min_length=1, max_length=64)
    document: Override
    sync_unit_ids: list[Identity] = pydantic.Field(default_factory=list, max_length=128)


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


async def snapshot(repo: github_repo.GitHubRepository, head: str) -> tuple[Document, Rules]:
    raw, index = await asyncio.gather(repo.get_file_json(PATH, head), repo.get_file_json(RULES, head))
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
        raise fastapi.HTTPException(502, "Invalid 59.4 member configuration in static-resources") from exc


def set_record(doc: Document, record: Override) -> None:
    key = str(record.unitId)
    if record.changes or record.skillTemplate or record.growth:
        doc.overrides[key] = record
    else:
        doc.overrides.pop(key, None)


def apply_changes(doc: Document, rules: Rules, body: Mutation) -> None:
    source = body.document
    check_record(source, rules)
    if body.sync_unit_ids:
        key = str(source.unitId)
        sid, rarity, kind, *_ = rules.units[key]
        peers = {
            int(identity)
            for identity, unit in rules.units.items()
            if unit[0] == sid and unit[1] == rarity and (unit[2] == 3) == (kind == 3)
        }
        if not sid or not rules.skills[str(sid)][1] or len(peers) < 2 or sorted(peers) != sorted(body.sync_unit_ids):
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


def storage_snapshot(repo: github_repo.GitHubRepository, head: str, path: str, document: dict) -> dict:
    """Report the server-selected destination separately from the stored document."""
    return {
        "base_commit_sha": head,
        "target": {"repo": repo.repo, "branch": repo.branch, "path": path},
        "document": document,
    }


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(route_class=songs.SongRoute)

    @router.get("/members/overrides")
    async def get_overrides() -> dict:
        repo = github_repo.GitHubRepository()
        head = await songs.checked_head(repo)
        doc, _ = await snapshot(repo, head)
        return storage_snapshot(repo, head, PATH, doc.model_dump(exclude_none=True))

    @router.put("/members/{unit_id}/overrides", dependencies=[fastapi.Depends(songs.require_csrf)])
    async def put_override(unit_id: int, body: Mutation) -> dict:
        if unit_id != body.document.unitId:
            raise fastapi.HTTPException(422, "Member ID does not match the path")
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await songs.checked_head(repo, body.base_commit_sha)
        doc, rules = await snapshot(repo, head)
        before = doc.model_dump(exclude_none=True)
        try:
            apply_changes(doc, rules, body)
        except ValueError as exc:
            raise fastapi.HTTPException(422, str(exc)) from exc
        after = doc.model_dump(exclude_none=True)
        if after == before:
            raise fastapi.HTTPException(422, "No member configuration changes")
        data = (json.dumps(after, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
        message = f"feat(units): update overrides for member {unit_id}"
        commit = await repo.atomic_commit(head, message, {PATH: data}, [])
        return storage_snapshot(repo, commit, PATH, after)

    return router
