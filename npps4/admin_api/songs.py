"""Authenticated song catalog editing and local staged assets."""

import asyncio
import hashlib
import ipaddress
import json
import mimetypes
import pathlib
import re
import socket
import struct
import tempfile
import zlib

import fastapi
import fastapi.exceptions
import fastapi.responses
import fastapi.routing
import honkypy
import httpx
import pydantic

from . import preview_audio, song_store, song_validation
from .. import idoltype, util
from ..config import config
from ..download import n4dlapi
from ..static_assets import compiler_support, overlay_store, previews
from ..system import random_chart, song_catalog

from typing import Annotated, Any, Literal

Json = song_validation.Json
Status = Literal["enabled", "disabled", "archived", "all"]
PAGE = Annotated[int, fastapi.Query(ge=1)]
PAGE_SIZE = Annotated[int, fastapi.Query(ge=1, le=100)]
TRACK_ID = Annotated[int, fastapi.Path(gt=0, lt=2**63)]
PREVIEW_LIMIT = 30 * 1024**2
PREVIEW_REDIRECT_LIMIT = 3
MAX_PREVIEW_ASSET_BYTES = 20 * 1024**2
ZIP_LOCAL_HEADER = struct.Struct("<4s5H3L2H")


class SongRoute(fastapi.routing.APIRoute):
    """Return the contract's string detail for body and query validation."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: fastapi.Request) -> fastapi.Response:
            try:
                return await handler(request)
            except fastapi.exceptions.RequestValidationError as error:
                detail = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors())
                raise fastapi.HTTPException(422, detail) from error

        return handle


def require_csrf(request: fastapi.Request) -> None:
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        raise fastapi.HTTPException(403, "Missing or invalid CSRF header")


class IdAllocator:
    """Reserve explicit IDs before allocating the lowest free custom IDs."""

    def __init__(self, used: dict[str, set[int]], track: song_validation.Track, custom: bool):
        self.used = used
        self.custom = custom
        self.explicit: dict[str, set[int]] = {name: set() for name in song_store.ID_FIELDS}
        self.reserve("live_track_id", track.live_track_id, 10001)
        for setting in track.settings:
            self.reserve("live_setting_id", setting.live_setting_id, 50001)
            for entry in setting.entries:
                self.reserve("live_difficulty_id", entry.live_difficulty_id, 50001, 89999)
                for reward in entry.goal_rewards:
                    if reward.live_goal_reward_id is not None:
                        self.reserve("live_goal_reward_id", reward.live_goal_reward_id, 100001)

    def reserve(self, field: str, value: int | None, minimum: int, maximum: int = 2**63 - 1) -> None:
        if not value:
            if not self.custom:
                raise fastapi.HTTPException(422, f"Official tracks require an explicit {field}")
            return
        if field == "live_difficulty_id" and 90000 <= value <= 99999:
            raise fastapi.HTTPException(422, f"{field} {value} is reserved for Marathon")
        if value in self.used[field] or value in self.explicit[field]:
            raise fastapi.HTTPException(409, f"{field} {value} is already in use")
        if self.custom and not minimum <= value <= maximum:
            raise fastapi.HTTPException(422, f"{field} {value} is outside the allowed custom ID range")
        self.explicit[field].add(value)

    def allocate(self, field: str, value: int | None, start: int, stop: int = 2**63) -> int:
        if value:
            return value
        allocated = next(
            (i for i in range(start, stop) if i not in self.used[field] and i not in self.explicit[field]), None
        )
        if allocated is None:
            raise fastapi.HTTPException(409, f"No unused custom {field} is available")
        self.used[field].add(allocated)
        return allocated


def prepare_track(track: song_validation.Track, allocator: IdAllocator, templates: dict[str, Json]) -> Json:
    """Assign IDs and serialize settings and entries in their repository format."""
    track_id = allocator.allocate("live_track_id", track.live_track_id, 10001)
    settings = []
    reward_ids = set()
    for setting in track.settings:
        if setting.live_track_id not in (None, 0, track_id):
            raise fastapi.HTTPException(422, "Setting references a different track")
        setting_id = allocator.allocate("live_setting_id", setting.live_setting_id, 50001)
        setting_doc = setting.model_dump(by_alias=True, exclude={"entries"}) | {
            "live_track_id": track_id,
            "live_setting_id": setting_id,
        }
        if setting.random_chart is None:
            setting_doc.pop("random_chart")
        entries = []
        for entry in setting.entries:
            entry.live_difficulty_id = allocator.allocate("live_difficulty_id", entry.live_difficulty_id, 50001, 90000)
            document = song_validation.entry_document(entry, setting_id, templates, allocator.custom)
            for reward in document["goal_rewards"]:
                reward_id = reward["live_goal_reward_id"]
                if reward_id in reward_ids or reward_id in allocator.used["live_goal_reward_id"]:
                    raise fastapi.HTTPException(409, f"live_goal_reward_id {reward_id} is already in use")
                reward_ids.add(reward_id)
            entries.append(document)
        settings.append(setting_doc | {"entries": entries})
    return track.model_dump(by_alias=True, exclude={"settings"}) | {"live_track_id": track_id, "settings": settings}


def _normalize_placeholder_charts(track: Json, uploads: dict[str, list[Any]]) -> dict[str, list[Any]]:
    prefix = "Live_cnew_"
    renamed = {}
    for setting in track["settings"]:
        for field in ("notes_setting_asset", "notes_setting_asset_en"):
            name = setting[field]
            if name and name.startswith(prefix) and name in uploads:
                normalized = f"Live_c{track['live_track_id']}_{name.removeprefix(prefix)}"
                setting[field] = normalized
                renamed[name] = normalized
    if uploads.keys() & set(renamed.values()):
        raise fastapi.HTTPException(422, "An allocated chart filename already exists in chart uploads")
    return {renamed.get(name, name): notes for name, notes in uploads.items()}


def _preview_media_type(path: str) -> str:
    known = song_validation.ASSET_MEDIA_TYPES.get(song_validation.asset_extension(path))
    guess = known or mimetypes.guess_type(path.removesuffix(".imag"))[0] or ""
    return guess if guess.startswith(("audio/", "image/")) and guess != "image/svg+xml" else "application/octet-stream"


async def _resolve_public_asset_host(url: httpx.URL) -> str:
    """Resolve every address and return an approved address for the connection."""
    if url.scheme not in ("http", "https") or not url.host or url.userinfo:
        raise fastapi.HTTPException(502, "Invalid asset provider URL")
    records = await asyncio.to_thread(
        socket.getaddrinfo,
        url.raw_host.decode("ascii"),
        url.port or (443 if url.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    )
    addresses = []
    for _, _, _, _, endpoint in records:
        address = ipaddress.ip_address(endpoint[0])
        if isinstance(address, ipaddress.IPv6Address):
            if address.scope_id or address.is_site_local:
                raise fastapi.HTTPException(502, "Asset provider URL resolves to a non-public address")
            address = address.ipv4_mapped or address
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise fastapi.HTTPException(502, "Asset provider URL resolves to a non-public address")
        addresses.append(address)
    if not addresses:
        raise fastapi.HTTPException(502, "Asset provider hostname has no addresses")
    return str(next((address for address in addresses if address.version == 4), addresses[0]))


async def _download_asset(
    client: httpx.AsyncClient,
    url: httpx.URL,
    byte_range: tuple[int, int] | None = None,
    archive_size: int | None = None,
) -> tuple[bytes, int | None]:
    for redirects in range(PREVIEW_REDIRECT_LIMIT + 1):
        address = await _resolve_public_asset_host(url)
        headers = {"Accept-Encoding": "identity", "Host": url.netloc.decode("ascii")}
        if byte_range is not None:
            start, count = byte_range
            headers["Range"] = f"bytes={start}-{start + count - 1}"
        # Connect to the checked IP while preserving the hostname for HTTP and TLS.
        async with client.stream(
            "GET",
            url.copy_with(host=address),
            headers=headers,
            extensions={"sni_hostname": url.raw_host.decode("ascii")},
        ) as response:
            if response.has_redirect_location:
                if redirects == PREVIEW_REDIRECT_LIMIT:
                    break
                redirected = url.join(response.headers["location"])
                if url.scheme == "https" and redirected.scheme == "http":
                    raise fastapi.HTTPException(502, "Asset provider redirected HTTPS to HTTP")
                url = redirected
                continue
            response.raise_for_status()
            limit = PREVIEW_LIMIT
            total = None
            if byte_range is not None:
                start, count = byte_range
                end = start + count - 1
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if (
                    response.status_code != 206
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or match is None
                ):
                    raise ValueError("Asset provider did not honor the ZIP range request")
                first, last, total = map(int, match.groups())
                if (first, last) != (start, end) or last >= total or archive_size not in (None, total):
                    raise ValueError("Unexpected ZIP Content-Range")
                limit = count
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                if len(content) + len(chunk) > limit:
                    raise fastapi.HTTPException(413, "Asset exceeds the preview size limit")
                content.extend(chunk)
            if byte_range is not None and len(content) != limit:
                raise ValueError("Incomplete ZIP range response")
            return bytes(content), total
    raise fastapi.HTTPException(502, "Asset provider redirected too many times")


def _preview_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=5, follow_redirects=False, trust_env=False, limits=httpx.Limits(max_keepalive_connections=0)
    )


def _decode_audio_member(payload: bytes, entry: song_catalog.OfficialAudioIndexEntry) -> bytes:
    if entry.compress_type == 8:
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        decoded = bytearray()
        for start in range(0, len(payload), 64 * 1024):
            chunk = payload[start : start + 64 * 1024]
            decoded.extend(decoder.decompress(chunk, entry.uncompressed_size - len(decoded) + 1))
            if len(decoded) > entry.uncompressed_size or decoder.unconsumed_tail:
                raise fastapi.HTTPException(413, "ZIP member exceeds its indexed size")
        if not decoder.eof or decoder.unused_data:
            raise ValueError("Invalid ZIP deflate stream")
        payload = bytes(decoded)
    if len(payload) != entry.uncompressed_size or zlib.crc32(payload) != entry.crc32:
        raise ValueError("ZIP member size or CRC32 mismatch")
    if len(payload) >= 16:
        try:
            context, _ = honkypy.decrypt_setup_probe(pathlib.PurePosixPath(entry.member).name, payload[:16])
        except honkypy.HonkyPyError:
            pass
        else:
            return context.decrypt_block(payload[context.HEADER_SIZE :])
    return payload


async def _fetch_indexed_audio(entry: song_catalog.OfficialAudioIndexEntry) -> bytes | None:
    if max(entry.compressed_size, entry.uncompressed_size) > MAX_PREVIEW_ASSET_BYTES:
        raise fastapi.HTTPException(413, "Asset exceeds the preview size limit")
    try:
        async with asyncio.timeout(10), _preview_client() as client:
            url = httpx.URL(entry.url)
            offset = entry.local_header_offset
            header, archive_size = await _download_asset(client, url, (offset, ZIP_LOCAL_HEADER.size))
            signature, _, flags, method, _, _, _, _, _, name_size, extra_size = ZIP_LOCAL_HEADER.unpack(header)
            if signature != b"PK\x03\x04" or flags & 0x41 or method != entry.compress_type or not name_size:
                raise ValueError("Invalid ZIP local file header")
            block, _ = await _download_asset(
                client,
                url,
                (offset + ZIP_LOCAL_HEADER.size, name_size + extra_size + entry.compressed_size),
                archive_size,
            )
            if block[:name_size].decode("utf-8" if flags & 0x800 else "cp437") != entry.member:
                raise ValueError("ZIP local header does not match the indexed member")
            return _decode_audio_member(block[name_size + extra_size :], entry)
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (404, 410):
            return None
        raise fastapi.HTTPException(502, "The asset provider returned an error") from error
    except (TimeoutError, httpx.TimeoutException) as error:
        raise fastapi.HTTPException(504, "The asset provider timed out") from error
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, zlib.error) as error:
        raise fastapi.HTTPException(502, "Could not read the indexed audio from n4dlapi") from error


async def _indexed_audio_response(
    path: str, entry: song_catalog.OfficialAudioIndexEntry, media_type: str, headers: dict[str, str]
) -> fastapi.Response | None:
    cache = preview_audio.CACHE
    local = cache.path(config.get_preview_audio_cache_directory(), path, entry.crc32, entry.uncompressed_size)
    cap = config.get_preview_audio_cache_max_bytes()
    expected_sizes = (
        entry.uncompressed_size,
        *(size for size in (entry.uncompressed_size - 16, entry.uncompressed_size - 4) if size > 0),
    )
    pending = cache.pending(local)
    async with pending.lock:
        cache_headers = headers | {"ETag": f'"{entry.crc32:08x}-{entry.uncompressed_size:x}"'}
        if cap and (
            hit := await cache.file_response(
                local,
                media_type,
                cache_headers | {"X-Asset-Source": "audio-cache"},
                lambda: cache.hit(local, expected_sizes, cap),
            )
        ):
            return hit
        if pending.content is None:
            pending.content = await _fetch_indexed_audio(entry)
        content = pending.content
        if content is None:
            return None
        range_headers = cache_headers | {"X-Asset-Source": "n4dlapi-range"}
        if cap and (
            stored := await cache.file_response(
                local,
                media_type,
                range_headers,
                lambda: cache.store(local, content, cap),
            )
        ):
            return stored
        return fastapi.Response(content, media_type=media_type, headers=range_headers)


async def proxy_asset(request: fastapi.Request, path: str) -> bytes:
    """Fetch one game asset within a total deadline and byte budget."""
    try:
        async with asyncio.timeout(10):
            links = await n4dlapi.get_raw_files(request, idoltype.PlatformType.Android, [path])
            if not links or not links[0].url:
                raise fastapi.HTTPException(404, "Asset not found")
            if links[0].size > PREVIEW_LIMIT:
                raise fastapi.HTTPException(413, "Asset exceeds the preview size limit")
            async with _preview_client() as client:
                content, _ = await _download_asset(client, httpx.URL(links[0].url))
                return content
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 404:
            raise fastapi.HTTPException(404, "Asset not found") from error
        raise fastapi.HTTPException(502, "The asset provider returned an error") from error
    except (TimeoutError, httpx.TimeoutException) as error:
        raise fastapi.HTTPException(504, "The asset provider timed out") from error
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, IndexError) as error:
        raise fastapi.HTTPException(502, "Could not read the asset from n4dlapi") from error


def create_router(main_path: pathlib.Path | None) -> fastapi.APIRouter:
    """Create routes to be mounted inside the application's admin router."""
    router = fastapi.APIRouter(route_class=SongRoute)
    mutate = [fastapi.Depends(require_csrf)]

    @router.get("/songs")
    def list_songs(
        q: str | None = None,
        member_category: int | None = None,
        attribute: int | None = None,
        origin: song_validation.Origin | None = None,
        status: Status = "all",
        random_enabled: bool | None = None,
        page: PAGE = 1,
        page_size: PAGE_SIZE = 25,
    ) -> Json:
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
        items = song_store.list_tracks()
        query = q.strip().casefold() if q else ""
        filtered = []
        for item in items:
            if random_enabled is not None and random_enabled != any(
                row.get("random_chart", {}).get("enabled") for row in item["difficulties"]
            ):
                continue
            state = "archived" if item["archived"] else "enabled" if item["enabled"] else "disabled"
            if status not in ("all", state) or (origin is not None and item["origin"] != origin):
                continue
            if member_category is not None and item["member_category"] != member_category:
                continue
            if attribute is not None and attribute not in item["attributes"]:
                continue
            if query and not any(
                query in str(item[key] if item[key] is not None else "").casefold()
                for key in ("live_track_id", "name", "name_en", "name_kana", "name_kana_en")
            ):
                continue
            filtered.append({key: value for key, value in item.items() if key != "name_kana_en"})
        start = (page - 1) * page_size
        return {
            "total": len(filtered),
            "page": page,
            "page_size": page_size,
            "items": filtered[start : start + page_size],
            "revision": revision,
        }

    @router.get("/songs/reward-templates")
    async def reward_templates() -> Json:
        return {"templates": song_store.template_summaries(await asyncio.to_thread(song_store.templates))}

    @router.post("/songs/validate-beatmap", dependencies=mutate)
    def validate_beatmap(body: song_validation.BeatmapRequest) -> Json:
        try:
            notes = song_validation.parse_notes(body.notes)
        except pydantic.ValidationError as error:
            return {
                "valid": False,
                "errors": [song_validation.validation_detail(error)],
                "warnings": [],
                "stats": song_validation.beatmap_stats([]),
            }
        return {
            "valid": True,
            "random_error": random_chart.compatibility_error([note.model_dump() for note in notes]),
            "errors": [],
            "warnings": song_validation.marathon_warnings(notes, body.capital_value, body.ac_flag),
            "stats": song_validation.beatmap_stats(notes),
        }

    @router.get("/songs/preview-asset")
    async def preview_asset(request: fastapi.Request, path: str) -> fastapi.Response:
        try:
            compiler_support.relative_path(path)
            if not path.startswith(("assets/sound/", "assets/image/live/", "en/assets/image/live/")):
                raise ValueError("Asset path is outside the preview allowlist")
        except ValueError as error:
            raise fastapi.HTTPException(400, str(error)) from error
        headers = {"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"}
        media_type = _preview_media_type(path)
        store = overlay_store.OverlayStore()
        for item in store.list_entries("songs", "track"):
            document, sources, references = compiler_support.entry_document(item)
            if path in document.get("asset_overrides", {}):
                try:
                    digest = compiler_support.blob_digest(document["asset_overrides"][path], sources, references)
                    content = compiler_support.verified_blob(digest, store.get_blob)
                except ValueError as error:
                    raise fastapi.HTTPException(503, "Stored song asset is invalid") from error
                return fastapi.Response(content, media_type=media_type, headers=headers | {"X-Asset-Source": "overlay"})
        asset = song_catalog.get_asset_override(path)
        if asset and (local := song_catalog.resolve_public_file(f"songs/{asset.path}")):
            return fastapi.responses.FileResponse(
                local, media_type=media_type, headers=headers | {"X-Asset-Source": "static-catalog"}
            )
        preview = previews.resolve_preview(path)
        if preview is not None:
            return fastapi.responses.FileResponse(
                preview.path,
                media_type=preview.content_type,
                headers=headers | {"X-Asset-Source": preview.source},
            )
        entry = song_catalog.get_official_audio_index_entry(path)
        if entry is not None and (audio := await _indexed_audio_response(path, entry, media_type, headers)) is not None:
            return audio
        return fastapi.Response(
            await proxy_asset(request, path), media_type=media_type, headers=headers | {"X-Asset-Source": "n4dlapi"}
        )

    @router.get("/songs/rotations")
    def get_rotations() -> Json:
        store = overlay_store.OverlayStore()
        now = int(util.time())
        return {
            "revision": store.get_meta("staged_revision"),
            "rotations": song_store.rotations(),
            "special_entries": song_store.special_entries(),
            "game_day_offset_minutes": config.CONFIG_DATA.gameplay.game_day_offset_minutes,
            "current_game_day": util.get_days_since_unix(now),
            "server_timestamp": now,
        }

    @router.put("/songs/rotations", dependencies=mutate)
    def put_rotations(body: song_validation.RotationEdit):
        store = overlay_store.OverlayStore()
        current = store.get_meta("staged_revision")
        if body.expected_revision != current:
            return fastapi.responses.JSONResponse(
                status_code=409,
                content={
                    "detail": "Staged revision has changed",
                    "current_revision": current,
                },
            )
        keys = {(row.rotation_group_id, row.base_date) for row in body.rotations}
        if len(keys) != len(body.rotations):
            raise fastapi.HTTPException(422, "Duplicate rotation group and base date")
        targets = {entry["live_difficulty_id"]: entry for entry in song_store.special_entries()}
        target_ids = {row.live_difficulty_id for row in body.rotations}
        missing = target_ids - targets.keys()
        if missing:
            raise fastapi.HTTPException(422, f"Rotations reference missing special entries: {sorted(missing)}")
        warnings = [
            f"Rotation target {identity} is disabled"
            for identity in sorted(target_ids)
            if targets[identity]["disabled"]
        ]
        try:
            revision = store.apply_mutations(
                body.expected_revision,
                upserts=[
                    {
                        "domain": "songs",
                        "kind": "rotation",
                        "entry_key": "schedule",
                        "payload": {"rotations": [row.model_dump() for row in body.rotations]},
                        "blob_refs": [],
                        "gameplay_affecting": True,
                    }
                ],
            )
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
        return {"revision": revision, "warnings": warnings}

    @router.get("/songs/{track_id}")
    def detail(track_id: TRACK_ID) -> Json:
        revision = overlay_store.OverlayStore().get_meta("staged_revision")
        track = song_store.local_track(track_id)
        references = song_store.references(track, song_store.rotations(), main_path)
        return {
            "revision": revision,
            "track": track,
            "references": references,
        }

    @router.get("/songs/{track_id}/charts/{filename}")
    def chart(track_id: TRACK_ID, filename: str) -> Any:
        name = song_validation.chart_name(filename, 400)
        track = song_store.local_track(track_id)
        if not any(
            name in (setting["notes_setting_asset"], setting.get("notes_setting_asset_en"))
            for setting in track["settings"]
        ):
            raise fastapi.HTTPException(404, "Chart not found")
        store = overlay_store.OverlayStore()
        entry = store.get_entry("songs", "track", str(track_id))
        if entry is not None:
            chart_sources = entry["payload"].get("charts", {})
            if name in chart_sources:
                try:
                    digest = compiler_support.blob_digest(chart_sources[name], {}, set(entry["blob_refs"]))
                    return json.loads(compiler_support.verified_blob(digest, store.get_blob))
                except ValueError as error:
                    raise fastapi.HTTPException(503, "Stored chart is invalid") from error
        standalone = store.get_entry("songs", "beatmap", name)
        if standalone is not None:
            try:
                value = standalone["payload"].get("sha256", standalone["payload"].get("blob"))
                digest = compiler_support.blob_digest(value, {}, set(standalone["blob_refs"]))
                return json.loads(compiler_support.verified_blob(digest, store.get_blob))
            except ValueError as error:
                raise fastapi.HTTPException(503, "Stored chart is invalid") from error
        base = config.get_base_assets_directory()
        if base is not None:
            target = song_catalog._module_file(base.resolve(), ["songs", "beatmaps", name])
        else:
            target = song_catalog._module_file(song_store.RESOURCES.resolve(), ["beatmaps", name])
        if target is not None:
            return song_store.read_json(target)
        raise fastapi.HTTPException(404, "Chart not found")

    def conflict(error: overlay_store.ConflictError):
        return fastapi.responses.JSONResponse(
            status_code=409,
            content={
                "detail": str(error),
                "current_revision": error.current_revision,
            },
        )

    def require_revision(store: overlay_store.OverlayStore, expected: int) -> None:
        current = store.get_meta("staged_revision")
        if expected != current:
            raise overlay_store.ConflictError("Staged revision has changed", current_revision=current)

    def validate_candidate(store: overlay_store.OverlayStore, candidate: Json, blobs: dict[str, bytes]) -> None:
        from ..static_assets import compile_songs

        base = config.get_base_assets_directory()
        if base is None or not (base / "songs/live.db_").is_file():
            raise fastapi.HTTPException(503, "Base song catalog is unavailable")
        entries = [
            entry
            for entry in store.list_entries("songs")
            if not (entry["kind"] == candidate["kind"] and entry["entry_key"] == candidate["entry_key"])
        ] + [candidate]
        compiled = config.get_compiled_assets_directory()
        compiled.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix=".song-validation-", dir=compiled) as temporary:
                compile_songs.compile_songs(
                    base,
                    pathlib.Path(temporary) / "songs",
                    entries,
                    lambda digest: blobs.get(digest) or store.get_blob(digest),
                    "staged",
                )
        except (ValueError, OSError, KeyError, TypeError, pydantic.ValidationError) as error:
            raise fastapi.HTTPException(422, f"Song validation failed: {error}") from error

    def technical_charts() -> set[str]:
        with song_store.read_database(song_store.live_path()) as database:
            groups = song_store._settings(database, include_technical=True)
        return {
            setting[field]
            for settings in groups.values()
            for setting in settings
            if setting["difficulty"] == 5
            for field in ("notes_setting_asset", "notes_setting_asset_en")
            if setting.get(field)
        }

    def save(body: song_validation.SongEdit, track_id: int | None = None):
        store = overlay_store.OverlayStore()
        try:
            require_revision(store, body.expected_revision)
            previous = song_store.local_track(track_id) if track_id is not None else None
            if previous is not None:
                if body.track.live_track_id != track_id or body.track.origin != previous["origin"]:
                    raise fastapi.HTTPException(409, "Track ID and origin cannot change")
            else:
                body.track.origin = "custom"
            used = song_store.local_identities(track_id)
            for entry in store.list_entries("songs", "track"):
                if entry["entry_key"] == str(track_id):
                    continue
                document = entry["payload"].get("document", entry["payload"])
                for field, values in song_store.track_identities(document).items():
                    used[field].update(values)
            protected = technical_charts()
            if protected & (set(body.chart_uploads) | set(body.chart_deletes)):
                raise fastapi.HTTPException(409, "Cannot change a protected TECH beatmap")
            track = prepare_track(
                body.track, IdAllocator(used, body.track, body.track.origin == "custom"), song_store.templates()
            )
            if track_id is None and not body.track.live_track_id:
                body = body.model_copy(
                    update={"chart_uploads": _normalize_placeholder_charts(track, body.chart_uploads)}
                )
            if previous is not None:
                current = song_store.track_identities(track)
                removed = {key: values - current[key] for key, values in song_store.track_identities(previous).items()}
                if any(removed.values()):
                    references = song_store.references(
                        previous | {"origin": "custom"}, song_store.rotations(), main_path, removed
                    )
                    if not references["can_hard_delete"]:
                        raise fastapi.HTTPException(409, references["hard_delete_block_reason"])
            prior = store.get_entry("songs", "track", str(track["live_track_id"]))
            charts = dict(prior["payload"].get("charts", {})) if prior else {}
            for name in body.chart_deletes:
                name = song_validation.chart_name(name)
                if name not in charts:
                    raise fastapi.HTTPException(422, f"Unknown staged chart: {name}")
                del charts[name]
            blobs = {}
            for name, notes in body.chart_uploads.items():
                name = song_validation.chart_name(name)
                try:
                    song_validation.parse_notes(notes)
                    content = song_validation.encode(notes)
                except (ValueError, pydantic.ValidationError) as error:
                    raise fastapi.HTTPException(422, f"Invalid beatmap {name}: {error}") from error
                with song_store.read_database(song_store.live_path()) as database:
                    shared = database.execute(
                        "SELECT 1 FROM live_setting_m WHERE live_track_id != ? "
                        "AND (notes_setting_asset = ? OR notes_setting_asset_en = ?) LIMIT 1",
                        (track["live_track_id"], name, name),
                    ).fetchone()
                base = config.get_base_assets_directory()
                original = base / "songs/beatmaps" / name if base is not None else None
                if shared and original is not None and original.is_file() and original.read_bytes() != content:
                    raise fastapi.HTTPException(409, f"Beatmap is shared by another track: {name}")
                digest = hashlib.sha256(content).hexdigest()
                charts[name] = digest
                blobs[digest] = content
            uploads = song_validation.decode_assets(body.asset_uploads)
            asset_blobs = dict(prior["payload"].get("asset_blobs", {})) if prior else {}
            deleted_assets = {song_validation.asset_path(name) for name in body.asset_deletes}
            if deleted_assets - asset_blobs.keys() or deleted_assets & uploads.keys():
                raise fastapi.HTTPException(422, "Deleted assets must exist and cannot also be uploaded")
            deleted_digests = {asset_blobs[name] for name in deleted_assets}
            for name in deleted_assets:
                del asset_blobs[name]
            for name, content in uploads.items():
                digest = hashlib.sha256(content).hexdigest()
                asset_blobs[name] = digest
                blobs[digest] = content
            for virtual, name in track["asset_overrides"].items():
                compiler_support.relative_path(virtual)
                content = uploads.get(f"assets/{name}", uploads.get(name))
                if content is None:
                    digest = asset_blobs.get(f"assets/{name}", asset_blobs.get(name, name))
                    content = blobs.get(digest) or store.get_blob(digest)
                if content is None:
                    raise fastapi.HTTPException(422, f"Missing song asset: {virtual}")
                digest = hashlib.sha256(content).hexdigest()
                track["asset_overrides"][virtual] = digest
                blobs[digest] = content
            if deleted_digests & set(track["asset_overrides"].values()):
                raise fastapi.HTTPException(422, "A deleted asset is still referenced by the track")
            references = sorted(set(charts.values()) | set(track["asset_overrides"].values()))
            asset_blobs = {name: digest for name, digest in asset_blobs.items() if digest in references}
            candidate = {
                "domain": "songs",
                "kind": "track",
                "entry_key": str(track["live_track_id"]),
                "payload": {"document": track, "charts": charts, "asset_blobs": asset_blobs},
                "blob_refs": references,
                "gameplay_affecting": True,
            }
            validate_candidate(store, candidate, blobs)
            revision = store.apply_mutations(body.expected_revision, upserts=[candidate], blobs=blobs)
            previews.rebuild_staged_previews(
                store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
            )
            return {"live_track_id": track["live_track_id"], "revision": revision, "track": track, "warnings": []}
        except overlay_store.ConflictError as error:
            return conflict(error)

    @router.post("/songs", status_code=201, dependencies=mutate)
    def create(body: song_validation.SongEdit):
        return save(body)

    @router.put("/songs/{track_id}", dependencies=mutate)
    def update(track_id: TRACK_ID, body: song_validation.SongEdit):
        return save(body, track_id)

    @router.patch("/songs/{track_id}/status", dependencies=mutate)
    def set_status(track_id: TRACK_ID, body: song_validation.StatusEdit):
        store = overlay_store.OverlayStore()
        try:
            require_revision(store, body.expected_revision)
            track = song_store.local_track(track_id) | {"enabled": body.enabled, "archived": body.archived}
            entry = store.get_entry("songs", "track", str(track_id))
            payload = dict(entry["payload"]) if entry else {"document": track, "charts": {}}
            payload["document"] = track
            candidate = {
                "domain": "songs",
                "kind": "track",
                "entry_key": str(track_id),
                "payload": payload,
                "blob_refs": entry["blob_refs"] if entry else [],
                "gameplay_affecting": True,
            }
            validate_candidate(store, candidate, {})
            revision = store.apply_mutations(body.expected_revision, upserts=[candidate])
            previews.rebuild_staged_previews(
                store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
            )
            return {"live_track_id": track_id, "enabled": body.enabled, "archived": body.archived, "revision": revision}
        except overlay_store.ConflictError as error:
            return conflict(error)

    @router.delete("/songs/{track_id}", dependencies=mutate)
    def delete(track_id: TRACK_ID, expected_revision: int = fastapi.Query(ge=0)):
        store = overlay_store.OverlayStore()
        try:
            require_revision(store, expected_revision)
            track = song_store.local_track(track_id)
            if track["origin"] != "custom":
                raise fastapi.HTTPException(409, "Official track cannot be hard-deleted")
            references = song_store.references(track, song_store.rotations(), main_path)
            if not references["can_hard_delete"]:
                raise fastapi.HTTPException(409, references["hard_delete_block_reason"])
            if store.get_entry("songs", "track", str(track_id)) is None:
                raise fastapi.HTTPException(404, "Staged custom song not found")
            revision = store.apply_mutations(expected_revision, deletes=[("songs", "track", str(track_id))])
            previews.rebuild_staged_previews(
                store, config.get_base_assets_directory(), config.get_compiled_assets_directory()
            )
            return {"deleted": True, "live_track_id": track_id, "revision": revision}
        except overlay_store.ConflictError as error:
            return conflict(error)

    return router
