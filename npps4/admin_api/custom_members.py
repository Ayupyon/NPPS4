"""Maintain custom members and their plain artwork outside catalog overrides."""

import asyncio
import hashlib
import json
import re
import struct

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
    base_commit_sha: str = pydantic.Field(min_length=1, max_length=64)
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


async def configuration(repo: github_repo.GitHubRepository, head: str):
    result, index, options = await asyncio.gather(
        members.repository_records(repo, head, "custom", "unit.json", PATH, "members"),
        repo.get_file_json(members.RULES, head),
        repo.get_file_json(RULES, head),
    )
    raw, legacy, tree = result
    try:
        doc = Document.model_validate(raw)
        rules = members.Rules.model_validate_json(json.dumps(index))
        catalog = CustomRules.model_validate(options)
        for key, record in doc.members.items():
            if not re.fullmatch("[1-9][0-9]{6,9}", key) or not FIRST_ID <= int(key) <= members.MAX_VALUE:
                raise ValueError("Invalid custom ID")
            check(record, rules, catalog)
            crops = [frame.rendered for frame in record.frames.values() if isinstance(frame, CropFrame)]
            if any(not re.fullmatch("[0-9a-f]{64}", digest) for digest in [*record.art.values(), *crops]):
                raise ValueError("Invalid artwork digest")
        return doc, rules, catalog, legacy, tree
    except (ValueError, TypeError, KeyError) as exc:
        raise fastapi.HTTPException(502, "Invalid custom member configuration in static-resources") from exc


async def snapshot(repo: github_repo.GitHubRepository, head: str) -> tuple[Document, members.Rules, CustomRules]:
    doc, rules, catalog, _, _ = await configuration(repo, head)
    return doc, rules, catalog


def image_path(identity: int, slot: Slot, cropped: bool = False, legacy: bool = False) -> str:
    suffix = "-crop" if cropped else ""
    directory = "" if legacy else "assets/"
    return f"units/custom/{identity}/{directory}{slot}{suffix}.png"


def check_card_size(content: bytes) -> None:
    if content[16:24] != struct.pack(">II", 512, 720):
        raise fastapi.HTTPException(422, "Fixed artwork and rendered crops must be 512 x 720")


async def check_existing_art(
    repo: github_repo.GitHubRepository,
    head: str,
    tree: dict,
    identity: int,
    slot: Slot,
    digest: str,
    *,
    cropped: bool = False,
    crop_source: bool = False,
) -> None:
    path = image_path(identity, slot, cropped)
    if path not in tree:
        path = image_path(identity, slot, cropped, legacy=True)
    if path not in tree:
        raise fastapi.HTTPException(502, "Existing custom artwork is missing")
    content = await repo.get_file_bytes(path, head)
    if not crop_source:
        check_card_size(content)
    try:
        item_validation.validate_png(content, crop_source=crop_source)
    except ValueError as error:
        raise fastapi.HTTPException(502, "Existing custom artwork is invalid") from error
    if hashlib.sha256(content).hexdigest() != digest:
        raise fastapi.HTTPException(502, "Existing custom artwork does not match its digest")


async def prepare_art(
    repo: github_repo.GitHubRepository, head: str, identity: int, member: Member, current: Member | None, tree: dict
) -> tuple[dict[str, bytes], list[str]]:
    previous = current.art if current else {}
    frames = current.frames if current else {}
    upserts: dict[str, bytes] = {}
    deletes = [
        image_path(identity, slot) for slot in previous if slot not in member.art and image_path(identity, slot) in tree
    ]
    for slot, old in frames.items():
        if (
            isinstance(old, CropFrame)
            and not isinstance(member.frames.get(slot), CropFrame)
            and image_path(identity, slot, True) in tree
        ):
            deletes.append(image_path(identity, slot, True))

    for slot, value in member.art.items():
        frame = member.frames.get(slot)
        old = frames.get(slot)
        path = image_path(identity, slot)
        if value != previous.get(slot):
            content = await asyncio.to_thread(
                item_validation.decode_png, value, crop_source=isinstance(frame, CropFrame)
            )
            if frame is None or isinstance(frame, FixedFrame):
                check_card_size(content)
            member.art[slot] = hashlib.sha256(content).hexdigest()
            upserts[path] = content
        else:
            if frame is None and isinstance(old, CropFrame):
                raise fastapi.HTTPException(422, "Select a frame when reusing a crop source")
            await check_existing_art(repo, head, tree, identity, slot, value, crop_source=isinstance(frame, CropFrame))

        if not isinstance(frame, CropFrame):
            continue
        # Only an unchanged source and crop can reuse an existing result by digest.
        if isinstance(old, CropFrame) and frame.rendered == old.rendered:
            if frame != old or path in upserts:
                raise fastapi.HTTPException(422, "Changed crop requires a new rendered PNG")
            await check_existing_art(repo, head, tree, identity, slot, frame.rendered, cropped=True)
            continue
        rendered = await asyncio.to_thread(item_validation.decode_png, frame.rendered)
        check_card_size(rendered)
        frame.rendered = hashlib.sha256(rendered).hexdigest()
        if not isinstance(old, CropFrame) or frame.rendered != old.rendered:
            upserts[image_path(identity, slot, True)] = rendered
    # Move unchanged legacy images together with metadata in the same commit.
    for slot in previous:
        for cropped in (False, True):
            old_path = image_path(identity, slot, cropped, legacy=True)
            if old_path not in tree:
                continue
            new_path = image_path(identity, slot, cropped)
            keep = slot in member.art and (not cropped or isinstance(member.frames.get(slot), CropFrame))
            if keep and new_path not in upserts and new_path not in tree:
                content = await repo.get_file_bytes(old_path, head)
                digest = member.frames[slot].rendered if cropped else member.art[slot]
                if hashlib.sha256(content).hexdigest() != digest:
                    raise fastapi.HTTPException(502, "Legacy artwork does not match its digest")
                upserts[new_path] = content
            deletes.append(old_path)
    return upserts, deletes


async def save(body: Mutation, identity: int | None = None) -> dict:
    repo = github_repo.GitHubRepository()
    repo.require_write_access()
    head = await songs.checked_head(repo, body.base_commit_sha)
    doc, rules, catalog, legacy, tree = await configuration(repo, head)
    if identity is None:
        identity = max(map(int, doc.members), default=FIRST_ID - 1) + 1
        if identity > members.MAX_VALUE:
            raise fastapi.HTTPException(409, "No available custom IDs")
    elif str(identity) not in doc.members:
        raise fastapi.HTTPException(404, "Unknown custom member")
    current = doc.members.get(str(identity))
    member = body.document
    try:
        check(member, rules, catalog)
    except ValueError as exc:
        raise fastapi.HTTPException(422, str(exc)) from exc
    upserts, deletes = await prepare_art(repo, head, identity, member, current, tree)
    if current == member and str(identity) not in legacy["members"] and not upserts and not deletes:
        raise fastapi.HTTPException(422, "No custom member changes")
    doc.members[str(identity)] = member
    after = doc.model_dump()
    upserts[f"units/custom/{identity}/unit.json"] = songs.song_validation.encode(after["members"][str(identity)])
    if str(identity) in legacy["members"]:
        del legacy["members"][str(identity)]
        upserts[PATH] = songs.song_validation.encode(legacy)
    commit = await repo.atomic_commit(head, f"feat(units): save custom member {identity}", upserts, deletes)
    return members.storage_snapshot(repo, commit, f"units/custom/{identity}/unit.json", after) | {"id": identity}


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(prefix="/members/custom", route_class=songs.SongRoute)
    csrf = [fastapi.Depends(songs.require_csrf)]

    @router.get("")
    async def get_members() -> dict:
        repo = github_repo.GitHubRepository()
        if not repo.configured:
            from . import catalog_store

            return {
                "base_commit_sha": None,
                "target": None,
                "document": {
                    "schema_version": 1,
                    "base_client_version": "59.4",
                    "members": catalog_store.local_member_records(True),
                },
            }
        head = await songs.checked_head(repo)
        doc, _, _ = await snapshot(repo, head)
        return members.storage_snapshot(repo, head, PATH, doc.model_dump())

    @router.get("/{identity}")
    async def get_member(identity: int) -> dict:
        from . import catalog_store

        repo = github_repo.GitHubRepository()
        if repo.configured:
            head = await songs.checked_head(repo)
            doc, _, _ = await snapshot(repo, head)
            record = doc.members.get(str(identity))
            if record is None:
                raise fastapi.HTTPException(404, "Unknown custom member")
            return members.storage_snapshot(repo, head, f"units/custom/{identity}/unit.json", record.model_dump())
        if identity < FIRST_ID:
            raise fastapi.HTTPException(404, "Unknown custom member")
        return {"base_commit_sha": None, "target": None, "document": catalog_store.unit_detail(identity)["override"]}

    @router.get("/{identity}/art/{slot}")
    async def image(
        identity: int, slot: Slot, ref: str = fastapi.Query(pattern="^[a-zA-Z0-9_-]{1,64}$"), cropped: bool = False
    ) -> fastapi.Response:
        repo = github_repo.GitHubRepository()
        try:
            content = await repo.get_file_bytes(image_path(identity, slot, cropped), ref)
        except fastapi.HTTPException as error:
            if error.status_code != 404:
                raise
            content = await repo.get_file_bytes(image_path(identity, slot, cropped, legacy=True), ref)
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
