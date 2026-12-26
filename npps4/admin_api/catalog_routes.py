"""Authenticated routes for installed unit catalogs and image previews."""

import re

import fastapi
import fastapi.responses

from . import catalog_store, songs
from ..static_assets import compiler_support, previews

from typing import Literal


def resolve_preview(path: str, variant: str) -> previews.ResolvedPreview:
    try:
        compiler_support.relative_path(path)
        resolved = previews.resolve_preview(path, variant)
    except ValueError as error:
        raise fastapi.HTTPException(400, str(error)) from error
    if resolved is None:
        raise fastapi.HTTPException(404, "Preview not found")
    return resolved


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(route_class=songs.SongRoute)

    @router.get("/previews/{path:path}")
    def preview(request: fastapi.Request, path: str, variant: Literal["thumb", "medium", "card", "full"] = "full"):
        resolved = resolve_preview(path, "medium" if variant == "card" else variant)
        etag = f'"{resolved.sha256}"'
        headers = {"ETag": etag, "Cache-Control": "private, max-age=300", "X-Asset-Source": resolved.source}
        candidates = (value.strip().removeprefix("W/") for value in request.headers.get("If-None-Match", "").split(","))
        if any(value in (etag, "*") for value in candidates):
            return fastapi.Response(status_code=304, headers=headers)
        return fastapi.responses.FileResponse(resolved.path, media_type=resolved.content_type, headers=headers)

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
