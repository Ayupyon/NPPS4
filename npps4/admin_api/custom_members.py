"""Maintain custom members and their plain artwork outside catalog overrides."""

import asyncio
import hashlib
import json
import re

import fastapi
import pydantic

from . import github_repo, item_validation, members, songs

from typing import Annotated, Literal

PATH = "units/custom.json"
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


class Document(members.StrictModel):
    schema_version: Literal[1]
    base_client_version: Literal["59.4"]
    members: dict[str, Member]


class Mutation(members.StrictModel):
    base_commit_sha: str = pydantic.Field(min_length=1, max_length=64)
    document: Member


def check(member: Member, rules: members.Rules, catalog: CustomRules) -> None:
    if not member.name.strip() or not member.sid and member.skillName:
        raise ValueError("Invalid member or skill name")
    if "main" not in member.art or member.awakenedOnly and "awakened" in member.art:
        raise ValueError("Expected a main image and optionally a separate awakened image")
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


async def snapshot(repo: github_repo.GitHubRepository, head: str) -> tuple[Document, members.Rules, CustomRules]:
    raw, index, options = await asyncio.gather(
        repo.get_file_json(PATH, head), repo.get_file_json(members.RULES, head), repo.get_file_json(RULES, head)
    )
    try:
        doc = Document.model_validate(raw)
        rules = members.Rules.model_validate_json(json.dumps(index))
        catalog = CustomRules.model_validate(options)
        for key, record in doc.members.items():
            if not re.fullmatch("[1-9][0-9]{6,9}", key) or not FIRST_ID <= int(key) <= members.MAX_VALUE:
                raise ValueError("Invalid custom ID")
            check(record, rules, catalog)
            if any(not re.fullmatch("[0-9a-f]{64}", digest) for digest in record.art.values()):
                raise ValueError("Invalid artwork digest")
        return doc, rules, catalog
    except (ValueError, TypeError, KeyError) as exc:
        raise fastapi.HTTPException(502, "Invalid custom member configuration in static-resources") from exc


def image_path(identity: int, slot: Slot) -> str:
    return f"units/custom/{identity}/{slot}.png"


async def save(body: Mutation, identity: int | None = None) -> dict:
    repo = github_repo.GitHubRepository()
    repo.require_write_access()
    head = await songs.checked_head(repo, body.base_commit_sha)
    doc, rules, catalog = await snapshot(repo, head)
    if identity is None:
        identity = max(map(int, doc.members), default=FIRST_ID - 1) + 1
        if identity > members.MAX_VALUE:
            raise fastapi.HTTPException(409, "No available custom IDs")
    elif str(identity) not in doc.members:
        raise fastapi.HTTPException(404, "Unknown custom member")
    current = doc.members.get(str(identity))
    previous = current.art if current else {}
    member = body.document
    try:
        check(member, rules, catalog)
    except ValueError as exc:
        raise fastapi.HTTPException(422, str(exc)) from exc
    upserts = {}
    for slot, value in member.art.items():
        if value == previous.get(slot):
            continue
        content = await asyncio.to_thread(item_validation.decode_png, value)
        digest = hashlib.sha256(content).hexdigest()
        member.art[slot] = digest
        if digest != previous.get(slot):
            upserts[image_path(identity, slot)] = content
    if current == member:
        raise fastapi.HTTPException(422, "No custom member changes")
    deletes = [image_path(identity, slot) for slot in previous if slot not in member.art]
    doc.members[str(identity)] = member
    after = doc.model_dump()
    upserts[PATH] = (json.dumps(after, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    commit = await repo.atomic_commit(head, f"feat(units): save custom member {identity}", upserts, deletes)
    return {"base_commit_sha": commit, "document": after, "id": identity}


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(prefix="/members/custom", route_class=songs.SongRoute)
    csrf = [fastapi.Depends(songs.require_csrf)]

    @router.get("")
    async def get_members() -> dict:
        repo = github_repo.GitHubRepository()
        head = await songs.checked_head(repo)
        doc, _, _ = await snapshot(repo, head)
        return {"base_commit_sha": head, "document": doc.model_dump()}

    @router.get("/{identity}/art/{slot}")
    async def image(
        identity: int, slot: Slot, ref: str = fastapi.Query(pattern="^[a-zA-Z0-9_-]{1,64}$")
    ) -> fastapi.Response:
        content = await github_repo.GitHubRepository().get_file_bytes(image_path(identity, slot), ref)
        if not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise fastapi.HTTPException(502, "Invalid artwork")
        return fastapi.Response(content, media_type="image/png", headers={"Cache-Control": "private, no-cache"})

    @router.post("", dependencies=csrf)
    async def create(body: Mutation) -> dict:
        return await save(body)

    @router.put("/{identity}", dependencies=csrf)
    async def update(identity: int, body: Mutation) -> dict:
        return await save(body, identity)

    return router
