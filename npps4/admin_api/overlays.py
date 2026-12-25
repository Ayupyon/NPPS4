"""Global application, recovery, and backup of staged static assets."""

import json
import pathlib
import tempfile

import fastapi
import fastapi.responses
import pydantic

from . import songs
from ..config import config
from ..static_assets import compiler, overlay_store


class _CleanupFileResponse(fastapi.responses.FileResponse):
    """Remove a temporary export file on every exit path, including 416 Range and cancellation."""

    def __init__(self, path: pathlib.Path, *, media_type: str, filename: str) -> None:
        super().__init__(path, media_type=media_type, filename=filename)
        self._cleanup_path = path

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._cleanup_path.unlink(missing_ok=True)


class RevisionRequest(pydantic.BaseModel):
    expected_revision: pydantic.StrictInt = pydantic.Field(ge=0)


class RollbackRequest(RevisionRequest):
    snapshot_id: pydantic.StrictInt | None = pydantic.Field(default=None, gt=0)


def status(store: overlay_store.OverlayStore) -> dict:
    result = store.get_status()
    result["revision"] = result["staged_revision"]
    base = config.get_base_assets_directory()
    result["base_release_tag"] = None
    result["apply_status"] = None
    if base is not None:
        try:
            result["base_release_tag"] = json.loads((base / "manifest.json").read_bytes()).get("release_tag")
        except (OSError, ValueError, AttributeError):
            pass
    try:
        result["apply_status"] = json.loads((config.get_compiled_assets_directory() / "apply-status.json").read_bytes())
    except (OSError, ValueError):
        pass
    return result


def conflict(error: overlay_store.ConflictError) -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=409, content={"detail": str(error), "current_revision": error.current_revision}
    )


def apply_error(error: compiler.ApplyError) -> fastapi.HTTPException:
    """Report validation failures as 422 and unavailable or rolled-back releases as 503."""
    message = str(error)
    status_code = 503 if message.startswith(("Activation rolled back:", "An installed base assets")) else 422
    return fastapi.HTTPException(status_code, message)


def create_router() -> fastapi.APIRouter:
    router = fastapi.APIRouter(route_class=songs.SongRoute)

    @router.get("/overlays/status")
    def get_status() -> dict:
        return status(overlay_store.OverlayStore())

    @router.post("/overlays/apply", dependencies=[fastapi.Depends(songs.require_csrf)])
    def apply(body: RevisionRequest):
        try:
            return compiler.apply_overlays(overlay_store.OverlayStore(), body.expected_revision)
        except overlay_store.ConflictError as error:
            return conflict(error)
        except compiler.ApplyError as error:
            raise apply_error(error) from error
        except (ValueError, OSError) as error:
            raise fastapi.HTTPException(422 if isinstance(error, ValueError) else 500, str(error)) from error

    @router.post("/overlays/discard", dependencies=[fastapi.Depends(songs.require_csrf)])
    def discard(body: RevisionRequest):
        store = overlay_store.OverlayStore()
        try:
            revision = compiler.discard_overlays(store, body.expected_revision)
        except overlay_store.ConflictError as error:
            return conflict(error)
        except (ValueError, OSError) as error:
            raise fastapi.HTTPException(422 if isinstance(error, ValueError) else 500, str(error)) from error
        return {"revision": revision, "pending_apply": store.get_status()["pending_apply"]}

    @router.post("/overlays/rollback", dependencies=[fastapi.Depends(songs.require_csrf)])
    def rollback(body: RollbackRequest):
        try:
            return compiler.rollback_overlays(overlay_store.OverlayStore(), body.expected_revision, body.snapshot_id)
        except overlay_store.ConflictError as error:
            return conflict(error)
        except LookupError as error:
            raise fastapi.HTTPException(404, str(error)) from error
        except compiler.ApplyError as error:
            raise apply_error(error) from error
        except (ValueError, OSError) as error:
            raise fastapi.HTTPException(422 if isinstance(error, ValueError) else 500, str(error)) from error

    @router.get("/overlays/export")
    def export() -> fastapi.responses.FileResponse:
        with tempfile.NamedTemporaryFile(prefix="npps4-overlays-", suffix=".sqlite", delete=False) as temporary:
            path = pathlib.Path(temporary.name)
        try:
            revision = overlay_store.OverlayStore().export_backup(path)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return _CleanupFileResponse(
            path,
            media_type="application/vnd.sqlite3",
            filename=f"overlays-rev-{revision}.sqlite",
        )

    return router
