"""Authenticated item catalog CRUD with atomic GitHub source updates."""

import asyncio
import copy
import pathlib

import fastapi
import fastapi.responses

from . import github_repo, item_store, item_validation, songs
from ..system import item_catalog

from typing import Annotated, Literal

Json = item_validation.Json
Kind = item_validation.Kind
ITEM_ID = Annotated[int, fastapi.Path(gt=0, lt=2**63)]


def folder(kind: Kind, identity: int) -> str:
    return f"items/{kind}/{identity}"


async def read_document(repo: github_repo.GitHubRepository, head: str, kind: Kind, identity: int) -> Json:
    return await repo.get_file_json(f"{folder(kind, identity)}/item.json", head)


def create_router(main_path: pathlib.Path | None) -> fastapi.APIRouter:
    """Mount under the authenticated /api/v1 router."""
    router = fastapi.APIRouter(route_class=songs.SongRoute)
    mutate = [fastapi.Depends(songs.require_csrf)]
    index = songs.RepositoryTracks()

    @router.get("/items", response_model=item_validation.ItemList)
    def list_items(
        kind: Kind = "general",
        q: str | None = None,
        subtype: str | None = None,
        origin: item_validation.Origin | None = None,
        status: Literal["all", "active", "archived"] = "all",
        page: songs.PAGE = 1,
        page_size: songs.PAGE_SIZE = 24,
    ) -> Json:
        scouting = item_store.scouting_item_ids()
        values = [item_store.describe(kind, document, scouting) for document in item_store.local_documents(kind)]
        subtypes = [
            {"value": value, "label": item_store.SUBTYPE_LABELS[value]}
            for value in sorted({item["subtype"] for item in values})
        ]
        query = (q or "").strip().casefold()
        filtered = [
            item
            for item in values
            if (origin is None or item["origin"] == origin)
            and (subtype is None or item["subtype"] == subtype)
            and (status == "all" or item["archived"] == (status == "archived"))
            and (
                not query
                or any(
                    query in str(item[field] or "").casefold()
                    for field in ("item_id", "name", "name_en", "description", "description_en")
                )
            )
        ]
        return {
            "items": filtered[(page - 1) * page_size : page * page_size],
            "total": len(filtered),
            "page": page,
            "page_size": page_size,
            "subtypes": subtypes,
        }

    @router.get("/items/assets/{path:path}")
    def asset(path: str) -> fastapi.responses.FileResponse:
        # Validate before any manifest lookup and never delegate arbitrary network URLs.
        try:
            github_repo.validate_path(path)
        except ValueError as error:
            raise fastapi.HTTPException(400, str(error)) from error
        if override := item_catalog.get_asset_override(path):
            local = item_catalog.resolve_public_file(f"items/{override.path}")
            if local is not None:
                return fastapi.responses.FileResponse(
                    local, media_type="image/png", headers={"X-Asset-Source": "items"}
                )
        if preview := item_catalog.get_official_preview(path):
            return fastapi.responses.FileResponse(
                preview.path, media_type=preview.content_type, headers={"X-Asset-Source": "previews"}
            )
        raise fastapi.HTTPException(404, "Item preview not found")

    @router.get("/items/{kind}/{item_id}", response_model=item_validation.ItemDetail)
    async def detail(kind: Kind, item_id: ITEM_ID) -> Json:
        repo = github_repo.GitHubRepository()
        if repo.configured:
            head = await songs.checked_head(repo)
            document = await read_document(repo, head, kind, item_id)
        else:
            head = item_catalog.get_metadata().revision or None
            document = await asyncio.to_thread(item_store.local_document, kind, item_id)
        summary = await asyncio.to_thread(item_store.describe, kind, document)
        stats = await asyncio.to_thread(item_store.references, kind, item_id, main_path)
        return (
            document
            | {
                key: summary[key]
                for key in (
                    "kind",
                    "item_id",
                    "protected",
                    "subtype",
                    "subtype_label",
                    "effect_summary",
                    "in_game_usable",
                    "usage_note",
                    "overridden",
                )
            }
            | {
                "asset_previews": item_store.preview_urls(document),
                "usage_stats": stats,
                "can_restore": document["origin"] == "official",
                "base_commit_sha": head,
            }
        )

    async def prepare_files(
        repo: github_repo.GitHubRepository,
        head: str,
        tree: dict[str, Json],
        kind: Kind,
        identity: int,
        document: Json,
        body: item_validation.ItemEdit,
    ) -> tuple[dict[str, bytes], list[str]]:
        root = folder(kind, identity)
        existing = {path.removeprefix(root + "/assets/") for path in tree if path.startswith(root + "/assets/")}
        uploads = {
            item_validation.asset_name(name): item_validation.decode_png(content)
            for name, content in body.asset_uploads.items()
        }
        deletes = {item_validation.asset_name(name) for name in body.asset_deletes}
        if deletes - existing or deletes & uploads.keys():
            raise fastapi.HTTPException(422, "Deleted assets must exist and cannot also be uploaded")
        available = (existing - deletes) | uploads.keys()
        icons = {
            value.removeprefix("external/")
            for field, value in document["item"].items()
            if field in item_validation.ICON_FIELDS and value
        }
        for virtual, filename in document["asset_overrides"].items():
            item_validation.asset_name(virtual)
            item_validation.asset_name(filename)
            if virtual not in icons or filename not in available:
                raise fastapi.HTTPException(422, f"Missing override source or icon field: {virtual}")
        upserts = {f"{root}/assets/{name}": content for name, content in uploads.items()}
        others = [
            path
            for path in tree
            if path.startswith("items/") and path.endswith("/item.json") and path != f"{root}/item.json"
        ]
        # Only read other owners when a virtual path can conflict.
        owners = [
            path for path in others if any(name.startswith(path.removesuffix("item.json") + "assets/") for name in tree)
        ]
        if document["asset_overrides"]:
            for path, other in (await index.read_documents(repo, head, tree, owners)).items():
                for virtual, filename in other.get("asset_overrides", {}).items():
                    if virtual not in document["asset_overrides"]:
                        continue
                    current = f"{root}/assets/{document['asset_overrides'][virtual]}"
                    previous = path.removesuffix("item.json") + f"assets/{filename}"
                    digest = songs.git_blob_sha(upserts[current]) if current in upserts else tree[current]["sha"]
                    if previous not in tree or digest != tree[previous]["sha"]:
                        raise fastapi.HTTPException(409, f"Conflicting item asset override: {virtual}")
        upserts[f"{root}/item.json"] = item_validation.encode(document)
        return upserts, [f"{root}/assets/{name}" for name in sorted(deletes)]

    async def save(kind: Kind, body: item_validation.ItemEdit, identity: int | None = None) -> Json:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        if identity is not None and not body.base_commit_sha:
            raise fastapi.HTTPException(422, "base_commit_sha is required when editing")
        head = await songs.checked_head(repo, body.base_commit_sha)
        tree = await songs.repository_tree(repo, head)
        previous = await read_document(repo, head, kind, identity) if identity is not None else None
        key = item_validation.TABLES[kind][1]
        proposed: int | None = getattr(body.document.item, key, None)
        if identity is None:
            used = {
                int(path.split("/")[2])
                for path in tree
                if path.startswith(f"items/{kind}/") and path.endswith("/item.json")
            }
            used.update(document["item"][key] for document in await asyncio.to_thread(item_store.local_documents, kind))
            identity = proposed if proposed is not None else max([item_validation.MINIMUM_ID - 1, *used]) + 1
            if identity in used:
                raise fastapi.HTTPException(409, "Item ID is already in use")
            if identity >= 2**63:
                raise fastapi.HTTPException(409, "No custom item ID is available")
        assert identity is not None
        document = item_validation.document(body.document, kind, identity, previous)
        if exchange := document.get("item_exchange"):
            target = exchange["next_item_id"]
            if exchange["amount"] <= 0 or (target != identity and f"items/general/{target}/item.json" not in tree):
                raise fastapi.HTTPException(422, "Invalid item exchange target or amount")
        upserts, deletes = await prepare_files(repo, head, tree, kind, identity, document, body)
        sha = await repo.atomic_commit(head, body.commit_message, upserts, deletes)
        return {"kind": kind, "item_id": identity, "commit_sha": sha, "document": document}

    @router.post("/items/{kind}", status_code=201, response_model=item_validation.MutationResult, dependencies=mutate)
    async def create(kind: Kind, body: item_validation.ItemEdit) -> Json:
        return await save(kind, body)

    @router.put("/items/{kind}/{item_id}", response_model=item_validation.MutationResult, dependencies=mutate)
    async def update(kind: Kind, item_id: ITEM_ID, body: item_validation.ItemEdit) -> Json:
        return await save(kind, body, item_id)

    @router.patch("/items/{kind}/{item_id}/archive", response_model=item_validation.MutationResult, dependencies=mutate)
    async def archive(kind: Kind, item_id: ITEM_ID, body: item_validation.ArchiveEdit) -> Json:
        if kind == "general" and item_id in item_validation.PROTECTED_IDS:
            raise fastapi.HTTPException(422, "Protected currencies cannot be archived")
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await songs.checked_head(repo, body.base_commit_sha)
        document = await read_document(repo, head, kind, item_id)
        document = copy.deepcopy(document) | {"archived": body.archived}
        sha = await repo.atomic_commit(
            head,
            f"chore(items): archive {kind} {item_id}",
            {f"{folder(kind, item_id)}/item.json": item_validation.encode(document)},
            [],
        )
        return {"kind": kind, "item_id": item_id, "commit_sha": sha, "document": document}

    @router.post("/items/{kind}/{item_id}/restore", response_model=item_validation.MutationResult, dependencies=mutate)
    async def restore(kind: Kind, item_id: ITEM_ID, body: item_validation.RestoreEdit) -> Json:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await songs.checked_head(repo, body.base_commit_sha)
        current = await read_document(repo, head, kind, item_id)
        if current["origin"] != "official":
            raise fastapi.HTTPException(422, "Only official items can be restored")
        document = await asyncio.to_thread(item_store.baseline, kind, item_id)
        tree = await songs.repository_tree(repo, head)
        deletes = [path for path in tree if path.startswith(f"{folder(kind, item_id)}/assets/")]
        sha = await repo.atomic_commit(
            head,
            f"fix(items): restore {kind} {item_id} baseline",
            {f"{folder(kind, item_id)}/item.json": item_validation.encode(document)},
            deletes,
        )
        return {"kind": kind, "item_id": item_id, "commit_sha": sha, "document": document}

    async def repository_references(
        repo: github_repo.GitHubRepository, head: str, tree: dict[str, Json], kind: Kind, identity: int
    ) -> list[str]:
        paths = [
            path
            for path in tree
            if (path.startswith("songs/") and path.endswith(("/track.json", "/static_tables.json")))
            or (kind == "general" and path.startswith("items/general/") and path.endswith("/item.json"))
        ]
        documents = await index.read_documents(repo, head, tree, paths)
        templates = await repo.get_file_json(songs.TEMPLATES, head) if songs.TEMPLATES in tree else {}
        found = []
        for path, document in documents.items():
            if path.startswith("items/"):
                if (
                    document.get("item_exchange", {}).get("next_item_id") == identity
                    and document["item"]["item_id"] != identity
                ):
                    found.append(path + "/item_exchange")
                continue
            expanded = copy.deepcopy(document)
            for setting in expanded.get("settings", []):
                for entry in setting.get("entries", []):
                    entry["goal_rewards"] = [
                        templates.get(reward.get("template"), {})
                        | reward.get("overrides", {})
                        | {key: value for key, value in reward.items() if key not in ("template", "overrides")}
                        for reward in entry.get("goal_rewards", [])
                    ]
            found.extend(item_store.json_references(expanded, kind, identity, path))
        return found

    @router.delete("/items/{kind}/{item_id}", response_model=item_validation.MutationResult, dependencies=mutate)
    async def delete(
        kind: Kind, item_id: ITEM_ID, force: bool = False, base_commit_sha: str | None = None
    ) -> Json | fastapi.responses.JSONResponse:
        if kind == "general" and item_id in item_validation.PROTECTED_IDS:
            raise fastapi.HTTPException(422, "Protected currencies cannot be deleted")
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await songs.checked_head(repo, base_commit_sha)
        document = await read_document(repo, head, kind, item_id)
        if document["origin"] != "custom":
            raise fastapi.HTTPException(422, "Official items cannot be hard-deleted")
        tree = await songs.repository_tree(repo, head)
        remote_references = await repository_references(repo, head, tree, kind, item_id)
        # Sample ownership after remote I/O, immediately before the deletion decision.
        stats = await asyncio.to_thread(item_store.references, kind, item_id, main_path)
        stats["static_references"] = sorted(set(stats["static_references"] + remote_references))
        if any(
            reference.startswith("items/general/") and reference.endswith("/item_exchange")
            for reference in stats["static_references"]
        ):
            return fastapi.responses.JSONResponse(
                status_code=409,
                content=stats
                | {
                    "forceable": False,
                    "reason": "Item is a target of an item exchange; remove incoming exchanges before deleting it",
                },
            )
        if not force and (stats["owner_count"] or stats["static_references"]):
            return fastapi.responses.JSONResponse(status_code=409, content=stats)
        deletes = [path for path in tree if path.startswith(f"{folder(kind, item_id)}/")]
        sha = await repo.atomic_commit(head, f"chore(items): delete custom {kind} {item_id}", {}, deletes)
        return {"kind": kind, "item_id": item_id, "commit_sha": sha, "deleted": True}

    return router
