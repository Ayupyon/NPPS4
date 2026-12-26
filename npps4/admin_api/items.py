"""Authenticated item catalog editing backed by local staged overlays."""

import copy
import hashlib
import pathlib

import fastapi
import fastapi.responses

from . import item_store, item_validation, songs
from ..config import config
from ..static_assets import compiler_support, overlay_store, previews
from ..system import item_catalog

from typing import Annotated, Any, Literal

Json = item_validation.Json
Kind = item_validation.Kind
ITEM_ID = Annotated[int, fastapi.Path(gt=0, lt=2**63)]


def _conflict(error: overlay_store.ConflictError) -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=409, content={"detail": str(error), "current_revision": error.current_revision}
    )


def _check_revision(store: overlay_store.OverlayStore, revision: int) -> None:
    current = store.get_meta("staged_revision")
    if current != revision:
        raise overlay_store.ConflictError("Staged revision has changed", current_revision=current)


def _rebuild(store: overlay_store.OverlayStore) -> None:
    previews.rebuild_staged_previews(store, config.get_base_assets_directory(), config.get_compiled_assets_directory())


def _prepare_assets(
    store: overlay_store.OverlayStore,
    document: Json,
    previous: Json | None,
    previous_entry: Json | None,
    body: item_validation.ItemEdit,
) -> tuple[list[str], dict[str, bytes], dict[str, str]]:
    def _validate_image(content: bytes, label: str) -> None:
        try:
            previews.validate_image_bytes(content)
        except ValueError as error:
            raise fastapi.HTTPException(422, f"Invalid asset image: {label}") from error

    uploads = {}
    for name, content in body.asset_uploads.items():
        path = item_validation.asset_name(name)
        decoded = item_validation.decode_png(content)
        _validate_image(decoded, path)
        uploads[path] = decoded
    deleted = set(body.asset_deletes)
    previous_assets = (previous or {}).get("asset_overrides", {})
    aliases = dict(previous_entry["payload"].get("asset_blobs", {})) if previous_entry else {}
    if deleted - (set(previous_assets) | set(previous_assets.values()) | set(aliases)) or deleted & set(uploads):
        raise fastapi.HTTPException(422, "Deleted assets must exist and cannot also be uploaded")
    deleted_digests = {aliases.get(value, previous_assets.get(value, value)) for value in deleted}
    for name in deleted:
        aliases.pop(name, None)
    icons = {
        value.removeprefix("external/")
        for field, value in document["item"].items()
        if field in item_validation.ICON_FIELDS and value
    }
    blobs = {}
    references = set()
    for name, content in uploads.items():
        aliases[name] = hashlib.sha256(content).hexdigest()
    for virtual, source in document["asset_overrides"].items():
        item_validation.asset_name(virtual)
        if virtual not in icons:
            raise fastapi.HTTPException(422, f"Asset override must match an icon field: {virtual}")
        if source in uploads:
            content = uploads[source]
        else:
            content = store.get_blob(aliases.get(source, source))
            if content is None:
                raise fastapi.HTTPException(422, f"Missing asset source: {virtual}")
            try:
                item_validation.validate_png(content)
                previews.validate_image_bytes(content)
            except ValueError as error:
                raise fastapi.HTTPException(422, f"Invalid asset source: {virtual}") from error
        digest = hashlib.sha256(content).hexdigest()
        document["asset_overrides"][virtual] = digest
        blobs[digest] = content
        references.add(digest)
    if deleted_digests & references:
        raise fastapi.HTTPException(422, "A deleted asset is still referenced by the item")
    return sorted(references), blobs, {name: digest for name, digest in aliases.items() if digest in references}


def _overlay_references(store: overlay_store.OverlayStore, kind: Kind, identity: int) -> list[str]:
    references = []
    token = f"{kind}:{identity}"

    def contains_token(value: Any) -> bool:
        if isinstance(value, dict):
            return any(contains_token(child) for child in value.values())
        if isinstance(value, list):
            return any(contains_token(child) for child in value)
        return value == token

    templates = songs.song_store.templates()
    for entry in store.list_entries():
        domain, entry_kind, key = entry["domain"], entry["kind"], entry["entry_key"]
        payload = copy.deepcopy(entry["payload"])
        document = payload.get("document", payload)
        location = f"{domain}/{entry_kind}/{key}"
        if domain == "items" and entry_kind == "general" and kind == "general" and key != str(identity):
            if document.get("item_exchange", {}).get("next_item_id") == identity:
                references.append(f"items/general/{key}/item_exchange")
        if domain == "songs":
            for setting in document.get("settings", []):
                for song_entry in setting.get("entries", []):
                    song_entry["goal_rewards"] = [
                        templates.get(reward.get("template"), {})
                        | reward.get("overrides", {})
                        | {name: value for name, value in reward.items() if name not in ("template", "overrides")}
                        for reward in song_entry.get("goal_rewards", [])
                    ]
        if domain in ("songs", "events"):
            references.extend(item_store.json_references(document, kind, identity, location))
            if domain == "events" and contains_token(document):
                references.append(location)
    return references


def create_router(main_path: pathlib.Path | None) -> fastapi.APIRouter:
    router = fastapi.APIRouter(route_class=songs.SongRoute)
    mutate = [fastapi.Depends(songs.require_csrf)]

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
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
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
            "revision": revision,
        }

    @router.get("/items/assets/{path:path}")
    def asset(path: str):
        try:
            compiler_support.relative_path(path)
        except ValueError as error:
            raise fastapi.HTTPException(400, str(error)) from error
        store = overlay_store.OverlayStore()
        for entry in store.list_entries("items"):
            document, sources, references = compiler_support.entry_document(entry)
            overrides = document.get("asset_overrides", {})
            if path in overrides:
                try:
                    digest = compiler_support.blob_digest(overrides[path], sources, references)
                    content = compiler_support.verified_blob(digest, store.get_blob)
                except ValueError as error:
                    raise fastapi.HTTPException(503, "Stored item artwork is invalid") from error
                return fastapi.Response(content, media_type="image/png", headers={"X-Asset-Source": "overlay"})
        if override := item_catalog.get_asset_override(path):
            local = item_catalog.resolve_public_file(f"items/{override.path}")
            if local is not None:
                return fastapi.responses.FileResponse(
                    local, media_type="image/png", headers={"X-Asset-Source": "items"}
                )
        if preview := previews.resolve_preview(path):
            return fastapi.responses.FileResponse(
                preview.path, media_type=preview.content_type, headers={"X-Asset-Source": preview.source}
            )
        raise fastapi.HTTPException(404, "Item preview not found")

    @router.get("/items/{kind}/{item_id}", response_model=item_validation.ItemDetail)
    def detail(kind: Kind, item_id: ITEM_ID) -> Json:
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
        document = item_store.local_document(kind, item_id)
        summary = item_store.describe(kind, document)
        stats = item_store.references(kind, item_id, main_path)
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
                "revision": revision,
            }
        )

    def save(kind: Kind, body: item_validation.ItemEdit, identity: int | None = None):
        store = overlay_store.OverlayStore()
        try:
            _check_revision(store, body.expected_revision)
            records = item_store.local_documents(kind)
            key = item_validation.TABLES[kind][1]
            used = {record["item"][key] for record in records}
            previous = item_store.local_document(kind, identity) if identity is not None else None
            proposed = getattr(body.document.item, key, None)
            if identity is None:
                identity = proposed if proposed is not None else max([item_validation.MINIMUM_ID - 1, *used]) + 1
                if identity in used:
                    raise fastapi.HTTPException(409, "Item ID is already in use")
                if identity >= 2**63:
                    raise fastapi.HTTPException(409, "No custom item ID is available")
            document = item_validation.document(body.document, kind, identity, previous)
            if exchange := document.get("item_exchange"):
                targets = {record["item"]["item_id"] for record in item_store.local_documents("general")}
                if exchange["amount"] <= 0 or exchange["next_item_id"] not in targets | {identity}:
                    raise fastapi.HTTPException(422, "Invalid item exchange target or amount")
            previous_entry = store.get_entry("items", kind, str(identity))
            references, blobs, aliases = _prepare_assets(store, document, previous, previous_entry, body)
            for other in store.list_entries("items"):
                if other["kind"] == kind and other["entry_key"] == str(identity):
                    continue
                other_document, other_sources, other_refs = compiler_support.entry_document(other)
                for virtual, value in other_document.get("asset_overrides", {}).items():
                    if virtual in document["asset_overrides"]:
                        digest = compiler_support.blob_digest(value, other_sources, other_refs)
                        if digest != document["asset_overrides"][virtual]:
                            raise fastapi.HTTPException(409, f"Conflicting item asset override: {virtual}")
            revision = store.apply_mutations(
                body.expected_revision,
                upserts=[
                    {
                        "domain": "items",
                        "kind": kind,
                        "entry_key": str(identity),
                        "payload": {"document": document, "asset_blobs": aliases},
                        "blob_refs": references,
                        "gameplay_affecting": True,
                    }
                ],
                blobs=blobs,
            )
            _rebuild(store)
            return {"kind": kind, "item_id": identity, "revision": revision, "document": document}
        except overlay_store.ConflictError as error:
            return _conflict(error)

    @router.post("/items/{kind}", status_code=201, response_model=item_validation.MutationResult, dependencies=mutate)
    def create(kind: Kind, body: item_validation.ItemEdit):
        return save(kind, body)

    @router.put("/items/{kind}/{item_id}", response_model=item_validation.MutationResult, dependencies=mutate)
    def update(kind: Kind, item_id: ITEM_ID, body: item_validation.ItemEdit):
        return save(kind, body, item_id)

    @router.patch("/items/{kind}/{item_id}/archive", response_model=item_validation.MutationResult, dependencies=mutate)
    def archive(kind: Kind, item_id: ITEM_ID, body: item_validation.ArchiveEdit):
        if kind == "general" and item_id in item_validation.PROTECTED_IDS:
            raise fastapi.HTTPException(422, "Protected currencies cannot be archived")
        store = overlay_store.OverlayStore()
        try:
            _check_revision(store, body.expected_revision)
            document = item_store.local_document(kind, item_id) | {"archived": body.archived}
            previous = store.get_entry("items", kind, str(item_id))
            aliases = previous["payload"].get("asset_blobs", {}) if previous else {}
            revision = store.apply_mutations(
                body.expected_revision,
                upserts=[
                    {
                        "domain": "items",
                        "kind": kind,
                        "entry_key": str(item_id),
                        "payload": {"document": document, "asset_blobs": aliases},
                        "blob_refs": previous["blob_refs"] if previous else [],
                    }
                ],
            )
            _rebuild(store)
            return {"kind": kind, "item_id": item_id, "revision": revision, "document": document}
        except overlay_store.ConflictError as error:
            return _conflict(error)

    @router.post("/items/{kind}/{item_id}/restore", response_model=item_validation.MutationResult, dependencies=mutate)
    def restore(kind: Kind, item_id: ITEM_ID, body: item_validation.RestoreEdit):
        store = overlay_store.OverlayStore()
        try:
            _check_revision(store, body.expected_revision)
            if item_store.local_document(kind, item_id)["origin"] != "official":
                raise fastapi.HTTPException(422, "Only official items can be restored")
            document = item_store.baseline(kind, item_id)
            revision = store.apply_mutations(body.expected_revision, deletes=[("items", kind, str(item_id))])
            _rebuild(store)
            return {"kind": kind, "item_id": item_id, "revision": revision, "document": document}
        except overlay_store.ConflictError as error:
            return _conflict(error)

    @router.delete("/items/{kind}/{item_id}", response_model=item_validation.MutationResult, dependencies=mutate)
    def delete(kind: Kind, item_id: ITEM_ID, expected_revision: int = fastapi.Query(ge=0), force: bool = False):
        if kind == "general" and item_id in item_validation.PROTECTED_IDS:
            raise fastapi.HTTPException(422, "Protected currencies cannot be deleted")
        store = overlay_store.OverlayStore()
        try:
            _check_revision(store, expected_revision)
            if item_store.local_document(kind, item_id)["origin"] != "custom":
                raise fastapi.HTTPException(422, "Official items cannot be hard-deleted")
            stats = item_store.references(kind, item_id, main_path)
            stats["static_references"] = sorted(
                set(stats["static_references"] + _overlay_references(store, kind, item_id))
            )
            incoming = any(
                reference.startswith("items/general/") and reference.endswith("/item_exchange")
                for reference in stats["static_references"]
            )
            if incoming or not force and (stats["owner_count"] or stats["static_references"]):
                return fastapi.responses.JSONResponse(
                    status_code=409,
                    content=stats
                    | {
                        "forceable": not incoming,
                        "detail": "Item is still owned or referenced",
                    },
                )
            revision = store.apply_mutations(expected_revision, deletes=[("items", kind, str(item_id))])
            _rebuild(store)
            return {"kind": kind, "item_id": item_id, "revision": revision, "deleted": True}
        except overlay_store.ConflictError as error:
            return _conflict(error)

    return router
