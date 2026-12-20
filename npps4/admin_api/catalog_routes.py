"""Authenticated routes for installed unit catalogs and image previews."""

import hashlib
import json
import pathlib
import re

import fastapi
import fastapi.responses

from . import catalog_store, github_repo, songs

from typing import Literal


def resolve_preview(path: str, variant: str) -> tuple[pathlib.Path, str]:
    try:
        github_repo.validate_path(path)
    except ValueError as error:
        raise fastapi.HTTPException(400, str(error)) from error
    directory = catalog_store.root_path() / "previews"
    manifest = directory / "manifest.json"
    try:
        if manifest.resolve() != manifest.absolute() or not manifest.is_file():
            raise ValueError("Missing preview manifest")
        data = json.loads(manifest.read_bytes())
        entry = data["items"].get(path.removeprefix("external/"))
        if entry is None:
            raise fastapi.HTTPException(404, "Preview not found")
        selected = entry.get("variants", {}).get(variant) if "variants" in entry else entry
        if selected is None:
            raise fastapi.HTTPException(404, "Preview variant not found")
        name = github_repo.validate_path(selected["file"])
        if not name.startswith("images/"):
            raise ValueError("Invalid image path")
        target = directory / name
        if target.resolve() != target.absolute() or not target.is_file():
            raise ValueError("Missing preview image")
        if selected.get("content_type") != "image/webp" or target.stat().st_size != selected["size"]:
            raise ValueError("Invalid preview image")
        if hashlib.sha256(target.read_bytes()).hexdigest() != selected["sha256"]:
            raise ValueError("Preview checksum mismatch")
        return target, selected["content_type"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise fastapi.HTTPException(503, "Cannot read installed preview catalog") from error


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(route_class=songs.SongRoute)

    @router.get("/previews/{path:path}")
    def preview(path: str, variant: Literal["thumb", "medium", "card", "full"] = "full"):
        target, content_type = resolve_preview(path, "medium" if variant == "card" else variant)
        return fastapi.responses.FileResponse(target, media_type=content_type, headers={"X-Asset-Source": "previews"})

    @router.get("/members/catalog")
    def unit_list(
        request: fastapi.Request,
        q: str = "",
        page: songs.PAGE = 1,
        page_size: int = 24,
        sort: str = "number",
        direction: Literal["asc", "desc"] = "asc",
    ) -> dict:
        if page_size not in (24, 48, 96):
            raise fastapi.HTTPException(422, "Page size must be 24, 48, or 96")
        if sort not in ("number", "id", "rarity", "color", "role") and not re.fullmatch(
            r"stat:[0-9]{1,2}:(hp|smile|pure|cool)", sort
        ):
            raise fastapi.HTTPException(422, "Invalid unit sort")
        filters = {
            key: [part for value in request.query_params.getlist(key) for part in value.split(",") if part]
            for key in catalog_store.FACETS
            if key in request.query_params
        }
        if "kind" not in filters:
            filters["kind"] = sorted(catalog_store.DEFAULT_KINDS)
        return catalog_store.list_units(q, filters, sort, direction == "desc", page, page_size)

    @router.get("/members/catalog/{unit_id}")
    def unit_detail(unit_id: int) -> dict:
        return catalog_store.unit_detail(unit_id)

    return router
