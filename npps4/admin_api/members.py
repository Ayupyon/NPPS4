"""Versioned member editor overrides in the configured static resource repository."""

import asyncio
import json
import re

import fastapi
import pydantic

from . import github_repo, songs

from typing import Annotated, Any, Literal

PATH = "units/overrides.json"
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
    base_commit_sha: str = pydantic.Field(min_length=1, max_length=64)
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


async def repository_records(
    repo: github_repo.GitHubRepository, head: str, group: str, filename: str, legacy: str, key: str
):
    """Merge a legacy aggregate with per-ID documents at one immutable revision."""
    tree = await songs.repository_tree(repo, head)
    raw = (
        await repo.get_file_json(legacy, head)
        if legacy in tree
        else {"schema_version": 1, "base_client_version": "59.4", key: {}}
    )
    if not isinstance(raw, dict) or not isinstance(raw.get(key), dict):
        raise fastapi.HTTPException(502, "Invalid legacy member configuration")
    paths = {}
    pattern = re.compile(rf"units/{group}/([1-9][0-9]*)/{re.escape(filename)}")
    for path in tree:
        match = pattern.fullmatch(path)
        if match:
            paths[match[1]] = path
    values = await asyncio.gather(*(repo.get_file_json(path, head) for path in paths.values()))
    if group == "overrides":
        values = [
            {"unitId": int(identity), "changes": {}} | value if isinstance(value, dict) else value
            for identity, value in zip(paths, values, strict=True)
        ]
    elif group == "custom":
        values = [
            (
                {key: value for key, value in record.items() if key != "unitId"}
                if isinstance(record, dict) and record.get("unitId", int(identity)) == int(identity)
                else record
            )
            for identity, record in zip(paths, values, strict=True)
        ]
    combined = dict(raw[key])
    combined.update(zip(paths, values, strict=True))
    return raw | {key: combined}, raw, tree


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
        raise fastapi.HTTPException(502, "Invalid 59.4 member configuration in static-resources") from exc


async def snapshot(repo: github_repo.GitHubRepository, head: str) -> tuple[Document, Rules]:
    result, index = await asyncio.gather(
        repository_records(repo, head, "overrides", "override.json", PATH, "overrides"),
        repo.get_file_json(RULES, head),
    )
    return validate_configuration(result[0], index)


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
        if not repo.configured:
            from . import catalog_store

            return {
                "base_commit_sha": None,
                "target": None,
                "document": {
                    "schema_version": 1,
                    "base_client_version": "59.4",
                    "overrides": catalog_store.local_member_records(False),
                },
            }
        head = await songs.checked_head(repo)
        doc, _ = await snapshot(repo, head)
        return storage_snapshot(repo, head, PATH, doc.model_dump(exclude_none=True))

    @router.get("/members/{unit_id}/overrides")
    async def get_override(unit_id: int) -> dict:
        from . import catalog_store

        repo = github_repo.GitHubRepository()
        if repo.configured:
            head = await songs.checked_head(repo)
            doc, rules = await snapshot(repo, head)
            if str(unit_id) not in rules.units:
                raise fastapi.HTTPException(404, "Unknown member ID")
            record = doc.overrides.get(str(unit_id))
            try:
                original = await repo.get_file_json(f"units/official/{unit_id}/unit.json", head)
            except fastapi.HTTPException as error:
                if error.status_code != 404:
                    raise
                original = None
            if original is not None:
                if (
                    not isinstance(original, dict)
                    or not isinstance(original.get("unit"), dict)
                    or original["unit"].get("unit_id") != unit_id
                ):
                    raise fastapi.HTTPException(502, "Invalid original member configuration")
                original = original | {"native": original["unit"], "card": None}
                try:
                    local_original = catalog_store.unit_detail(unit_id)["original"]
                    if local_original:
                        original["card"] = local_original["card"]
                except fastapi.HTTPException as error:
                    if error.status_code not in (404, 503):
                        raise
            return storage_snapshot(
                repo,
                head,
                f"units/overrides/{unit_id}/override.json",
                record.model_dump(exclude_none=True) if record else {},
            ) | {"original": original, "original_peer_ids": original_peer_ids(rules, unit_id)}
        detail, raw_rules = catalog_store.member_editor_snapshot(unit_id)
        try:
            rules = Rules.model_validate_json(json.dumps(raw_rules))
        except (ValueError, TypeError) as error:
            raise fastapi.HTTPException(503, "Invalid installed member editor rules") from error
        return {
            "base_commit_sha": None,
            "target": None,
            "document": detail["override"],
            "original": detail["original"],
            "original_peer_ids": original_peer_ids(rules, unit_id),
        }

    @router.put("/members/{unit_id}/overrides", dependencies=[fastapi.Depends(songs.require_csrf)])
    async def put_override(unit_id: int, body: Mutation) -> dict:
        if unit_id != body.document.unitId:
            raise fastapi.HTTPException(422, "Member ID does not match the path")
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await songs.checked_head(repo, body.base_commit_sha)
        result, index = await asyncio.gather(
            repository_records(repo, head, "overrides", "override.json", PATH, "overrides"),
            repo.get_file_json(RULES, head),
        )
        raw, legacy, tree = result
        doc, rules = validate_configuration(raw, index)
        before = doc.model_dump(exclude_none=True)
        try:
            apply_changes(doc, rules, body)
        except ValueError as exc:
            raise fastapi.HTTPException(422, str(exc)) from exc
        after = doc.model_dump(exclude_none=True)
        legacy_ids = set(legacy["overrides"])
        if after == before and str(unit_id) not in legacy_ids:
            raise fastapi.HTTPException(422, "No member configuration changes")
        upserts = {}
        deletes = []
        changed = {
            key
            for key in before["overrides"].keys() | after["overrides"].keys()
            if before["overrides"].get(key) != after["overrides"].get(key)
        }
        changed.add(str(unit_id))
        for key in changed:
            path = f"units/overrides/{key}/override.json"
            if key in after["overrides"]:
                upserts[path] = songs.song_validation.encode(after["overrides"][key])
            elif path in tree:
                deletes.append(path)
            legacy["overrides"].pop(key, None)
        if PATH in tree and legacy_ids.intersection(changed):
            # The aggregate contains only unmigrated records, never the merged view.
            original = await repo.get_file_json(PATH, head)
            for key in changed:
                original["overrides"].pop(key, None)
            upserts[PATH] = songs.song_validation.encode(original)
        message = f"feat(units): update overrides for member {unit_id}"
        commit = await repo.atomic_commit(head, message, upserts, deletes)
        return storage_snapshot(repo, commit, f"units/overrides/{unit_id}/override.json", after)

    return router
