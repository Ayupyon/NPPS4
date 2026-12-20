"""Authenticated song catalog editing and static asset synchronization."""

import asyncio
import collections.abc
import datetime
import hashlib
import ipaddress
import mimetypes
import os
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

from . import github_repo, preview_audio, song_store, song_validation
from .. import idoltype, util
from ..config import config
from ..download import n4dlapi
from ..system import random_chart, song_catalog

from typing import Annotated, Any, Literal

Json = song_validation.Json
Status = Literal["enabled", "disabled", "archived", "all"]
PAGE = Annotated[int, fastapi.Query(ge=1)]
PAGE_SIZE = Annotated[int, fastapi.Query(ge=1, le=100)]
TRACK_ID = Annotated[int, fastapi.Path(gt=0, lt=2**63)]
ROTATIONS = "songs/global/rotations.json"
TEMPLATES = "songs/global/reward_templates.json"
TRACK_DOCUMENT = re.compile(r"songs/tracks/[0-9]{5,}/track\.json")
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


def track_folder(track_id: int) -> str:
    return f"songs/tracks/{track_id:05d}"


async def checked_head(repo: github_repo.GitHubRepository, expected: str | None = None) -> str:
    head, _ = await repo.get_head_commit()
    if expected is not None and head != expected:
        raise fastapi.HTTPException(409, "GitHub branch HEAD moved. Reload and retry.")
    return head


async def read_track(repo: github_repo.GitHubRepository, track_id: int, ref: str) -> Json:
    return await repo.get_file_json(f"{track_folder(track_id)}/track.json", ref)


async def read_templates(repo: github_repo.GitHubRepository, ref: str | None = None) -> dict[str, Json]:
    if repo.configured:
        try:
            return await repo.get_file_json(TEMPLATES, ref)
        except fastapi.HTTPException as error:
            if error.status_code not in (404, 502, 503):
                raise
    return await asyncio.to_thread(song_store.templates)


async def repository_tree(repo: github_repo.GitHubRepository, head: str) -> dict[str, Json]:
    tree = await repo.get_tree(await repo.get_commit_tree_sha(head))
    return {item["path"]: item for item in tree if item["type"] == "blob"}


class RepositoryTracks:
    """Cache source documents by blob SHA and read each edit at one revision."""

    def __init__(self):
        self.documents: dict[tuple[str, str], Json] = {}

    async def read_documents(
        self, repo: github_repo.GitHubRepository, head: str, tree: dict[str, Json], paths: list[str]
    ) -> dict[str, Json]:
        semaphore = asyncio.Semaphore(8)

        async def fetch(path: str) -> Json:
            key = (repo.repo, tree[path]["sha"])
            if key not in self.documents:
                async with semaphore:
                    self.documents[key] = await repo.get_file_json(path, head)
            return self.documents[key]

        return dict(zip(paths, await asyncio.gather(*(fetch(path) for path in paths)), strict=True))

    async def check_assets(
        self,
        repo: github_repo.GitHubRepository,
        head: str,
        tree: dict[str, Json],
        track: Json,
        upserts: dict[str, bytes],
    ) -> None:
        overrides = track["asset_overrides"]
        if not overrides:
            return
        folder = track_folder(track["live_track_id"])
        owners = {
            path.split("/assets/", 1)[0] + "/track.json"
            for path in tree
            if path.startswith("songs/tracks/") and "/assets/" in path and not path.startswith(folder + "/")
        }
        documents = await self.read_documents(repo, head, tree, sorted(owners & tree.keys()))
        for path, document in documents.items():
            for virtual, filename in document["asset_overrides"].items():
                if virtual not in overrides:
                    continue
                source = f"{folder}/assets/{overrides[virtual]}"
                previous = path.removesuffix("track.json") + f"assets/{filename}"
                digest = git_blob_sha(upserts[source]) if source in upserts else tree[source]["sha"]
                if previous in tree and digest != tree[previous]["sha"]:
                    raise fastapi.HTTPException(
                        409, f"{virtual} is overridden by another track with different contents"
                    )

    async def rotation_targets(
        self, repo: github_repo.GitHubRepository, head: str, track_paths: set[str], target_ids: set[int]
    ) -> dict[int, bool]:
        """Resolve special entries and their disabled status at the commit being edited."""
        tree = await repository_tree(repo, head)
        known_paths = sorted(track_paths & tree.keys())
        known = await self.read_documents(repo, head, tree, known_paths)
        targets = _rotation_target_status(known.values(), target_ids)
        if unresolved := target_ids - targets.keys():
            other_paths = sorted(path for path in tree if path not in track_paths and TRACK_DOCUMENT.fullmatch(path))
            other = await self.read_documents(repo, head, tree, other_paths)
            targets.update(_rotation_target_status(other.values(), unresolved))
        return targets

    async def used_ids(
        self, repo: github_repo.GitHubRepository, head: str, tree: dict[str, Json], exclude_track: int | None
    ) -> dict[str, set[int]]:
        result = await asyncio.to_thread(song_store.local_identities, exclude_track)
        excluded = f"{track_folder(exclude_track)}/track.json" if exclude_track is not None else None
        active = song_catalog.get_metadata().revision
        installed = {}
        if active and active != head:
            try:
                installed = await repository_tree(repo, active)
            except fastapi.HTTPException as error:
                if error.status_code != 404:
                    raise
        if active != head:
            paths = [
                path
                for path, blob in tree.items()
                if path != excluded
                and TRACK_DOCUMENT.fullmatch(path)
                and installed.get(path, {}).get("sha") != blob["sha"]
            ]
            for document in (await self.read_documents(repo, head, tree, paths)).values():
                for name, values in song_store.track_identities(document).items():
                    result[name].update(values)
        static_tables = "songs/global/static_tables.json"
        if (
            static_tables in tree
            and active != head
            and installed.get(static_tables, {}).get("sha") != tree[static_tables]["sha"]
        ):
            static = await repo.get_file_json(static_tables, head)
            for reward in static["live_goal_reward_m"]:
                result["live_goal_reward_id"].add(reward["live_goal_reward_id"])
                result["live_difficulty_id"].add(reward["live_difficulty_id"])
        # Directory IDs remain reserved even if the local compiled database lags.
        result["live_track_id"].update(
            int(path.split("/")[2]) for path in tree if path != excluded and TRACK_DOCUMENT.fullmatch(path)
        )
        if len(self.documents) > 2048:
            self.documents.clear()
        return result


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


def _chart_paths(settings: list[Json], paths: set[str], custom: bool) -> set[str]:
    referenced = set()
    for setting in settings:
        names = {song_validation.chart_name(setting["notes_setting_asset"])}
        if setting.get("notes_setting_asset_en") is not None:
            names.add(song_validation.chart_name(setting.get("notes_setting_asset_en")))
        declared = {song_validation.chart_name(name) for name in setting.get("missing_beatmaps", [])}
        missing = names - paths
        if missing != declared or len(declared) != len(setting.get("missing_beatmaps", [])) or (custom and missing):
            raise fastapi.HTTPException(
                422, f"Missing charts or invalid missing_beatmaps declaration: {sorted(missing | declared)}"
            )
        referenced.update(names - missing)
    return referenced


def _check_asset_overrides(overrides: dict[str, str], files: set[str]) -> None:
    for virtual, source in overrides.items():
        if not song_validation.safe_path(virtual).startswith(("assets/", "en/assets/")):
            raise fastapi.HTTPException(422, f"Invalid client asset path {virtual!r}")
        relative = song_validation.asset_path(f"assets/{source}")
        if relative not in files or song_validation.asset_extension(virtual) != song_validation.asset_extension(source):
            raise fastapi.HTTPException(422, f"Missing or mismatched asset override {source!r} for {virtual!r}")


def special_entry_ids(track: Json) -> set[int]:
    return {
        entry["live_difficulty_id"]
        for setting in track["settings"]
        for entry in setting["entries"]
        if entry["mode"] == "special"
    }


def _rotation_target_status(documents: collections.abc.Iterable[Json], target_ids: set[int]) -> dict[int, bool]:
    targets = {}
    for document in documents:
        track_disabled = document["archived"] or not document["enabled"]
        for setting in document["settings"]:
            for entry in setting["entries"]:
                entry_id = entry["live_difficulty_id"]
                if entry["mode"] == "special" and entry_id in target_ids:
                    targets[entry_id] = track_disabled or not entry["enabled"]
    return targets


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


def git_blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()


def technical_only_charts(track: Json) -> set[str]:
    """Keep shared assets editable through the ordinary settings that own them."""
    protected: set[str] = set()
    visible: set[str] = set()
    for row in track["settings"]:
        target = protected if row["difficulty"] == 5 else visible
        for field in ("notes_setting_asset", "notes_setting_asset_en"):
            if name := row.get(field):
                target.add(name)
    return protected - visible


def validate_random_chart(setting: Json, parsed: dict[str, list[song_validation.CheckedNote]]) -> None:
    variant = setting.get("random_chart")
    if not variant or not variant["enabled"]:
        return
    if setting["lane_count"] != 9 or setting["swing_flag"]:
        raise fastapi.HTTPException(422, "Random v2 requires a nine-lane non-swing chart")
    for name in {setting["notes_setting_asset"], setting.get("notes_setting_asset_en")} - {None}:
        error = random_chart.compatibility_error(
            [note.model_dump() for note in parsed.get(name, [])], random_chart.Algorithm(variant["algorithm"])
        )
        if error:
            raise fastapi.HTTPException(422, f"{name}: {error}")


async def prepare_files(
    repo: github_repo.GitHubRepository, head: str, tree: dict[str, Json], track: Json, edit: song_validation.SongEdit
) -> tuple[dict[str, bytes], list[str], list[str]]:
    """Check the post-commit files and prepare one atomic tree change."""
    folder = track_folder(track["live_track_id"])
    existing = {path.removeprefix(folder + "/") for path in tree if path.startswith(folder + "/")}
    charts = {song_validation.chart_name(name): notes for name, notes in edit.chart_uploads.items()}
    assets = await asyncio.to_thread(song_validation.decode_assets, edit.asset_uploads)
    uploads = {f"charts/{name}" for name in charts} | set(assets)
    deletes = {f"charts/{song_validation.chart_name(name)}" for name in edit.chart_deletes}
    for setting in track["settings"]:
        if setting["difficulty"] == 5:
            for key in ("notes_setting_asset", "notes_setting_asset_en"):
                if name := setting.get(key):
                    deletes.discard(f"charts/{name}")
    deletes.update(song_validation.asset_path(name) for name in edit.asset_deletes)
    if uploads & deletes or deletes - existing:
        raise fastapi.HTTPException(422, "A deleted file must exist and cannot also be uploaded")
    final_files = (existing - deletes) | uploads
    _check_asset_overrides(track["asset_overrides"], final_files)
    available = {name.removeprefix("charts/") for name in final_files if name.startswith("charts/")}
    custom = track["origin"] == "custom"
    referenced = _chart_paths(track["settings"], available, custom)
    parsed = {}
    warnings = []
    upserts = {f"{folder}/{name}": content for name, content in assets.items()}
    for name in sorted(referenced | charts.keys()):
        notes = charts[name] if name in charts else await repo.get_file_json(f"{folder}/charts/{name}", head)
        try:
            parsed[name] = song_validation.parse_notes(notes)
        except pydantic.ValidationError as error:
            raise fastapi.HTTPException(422, f"{name}: {song_validation.validation_detail(error)}") from error
        if name in charts:
            try:
                content = song_validation.encode(notes)
            except (ValueError, UnicodeError) as error:
                raise fastapi.HTTPException(422, f"{name}: chart contains an invalid JSON value") from error
            digest = git_blob_sha(content)
            if any(
                path != f"{folder}/charts/{name}"
                and (path.endswith(f"/charts/{name}") or path == f"songs/extra_beatmaps/{name}")
                and item["sha"] != digest
                for path, item in tree.items()
            ):
                raise fastapi.HTTPException(409, f"{name} is used by another track with different contents")
            upserts[f"{folder}/charts/{name}"] = content

    for setting in track["settings"]:
        validate_random_chart(setting, parsed)
        names = {setting["notes_setting_asset"], setting.get("notes_setting_asset_en")} - {None}
        for name in sorted(names):
            if name not in parsed:
                warnings.append(f"Official reference beatmap missing: {name}")
                continue
            notes = parsed[name]
            if setting["s_rank_combo"] > len(notes):
                message = f"{name} has {len(notes)} notes for s_rank_combo {setting['s_rank_combo']}"
                if custom:
                    raise fastapi.HTTPException(422, message)
                warnings.append(message)
            entries = [entry for entry in setting["entries"] if entry["mode"] != "free"]
            for entry in entries:
                warnings.extend(
                    f"{name}: {warning}"
                    for warning in song_validation.marathon_warnings(
                        notes, entry["capital_value"], setting["ac_flag"], entry["capital_type"]
                    )
                )
            if not entries and (setting["ac_flag"] or any(note.speed != 1 for note in notes)):
                warnings.extend(
                    f"{name}: {warning}"
                    for warning in song_validation.marathon_warnings(notes, None, setting["ac_flag"])
                    if "LP cost" not in warning
                )
    upserts[f"{folder}/track.json"] = song_validation.encode(track)
    return upserts, [f"{folder}/{name}" for name in sorted(deletes)], list(dict.fromkeys(warnings))


def _trigger_sync() -> Json:
    target = config.get_static_assets_github().sync_trigger_file
    if not target:
        raise fastapi.HTTPException(503, "Static assets sync trigger file is not configured")
    path = pathlib.Path(config.ROOT_DIR) / target
    now = datetime.datetime.now(datetime.UTC)
    timestamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = pathlib.Path(file.name)
            file.write(now.isoformat() + "\n")
        os.replace(temporary, path)
    except OSError as error:
        raise fastapi.HTTPException(503, "Could not write the static assets sync trigger file") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"triggered": True, "trigger_file": str(path), "triggered_at": timestamp}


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
    index = RepositoryTracks()

    @router.get("/assets/sync-status")
    async def sync_status() -> Json:
        repo = github_repo.GitHubRepository()
        metadata = song_catalog.get_metadata()
        sha = message = workflow = error = None
        if repo.configured:
            try:
                sha, message = await repo.get_head_commit()
                run = await repo.get_latest_workflow_run()
                if run is not None:
                    workflow = {
                        key: run.get(key) for key in ("status", "conclusion", "html_url", "updated_at", "head_sha")
                    }
            except fastapi.HTTPException as upstream:
                error = upstream.detail
        else:
            error = "Static assets GitHub repository is not configured"
        from . import catalog_store

        domains = catalog_store.deployment_status(sha)
        return {
            "modules": domains,
            "pending_deployment": any(domain["pending_deployment"] for domain in domains.values()),
            "catalog_configured": config.get_static_assets_directory() is not None,
            "github_configured": repo.configured,
            "github_repo": repo.repo or None,
            "github_branch": repo.branch,
            "active_revision": metadata.revision or None,
            "active_built_at": metadata.built_at or None,
            "active_track_count": metadata.track_count,
            "github_head_sha": sha,
            "github_head_message": message,
            "in_sync": bool(sha and all(domain["in_sync"] for domain in domains.values())),
            "latest_workflow": workflow,
            "error": error,
        }

    @router.post("/assets/sync-now", dependencies=mutate)
    def sync_now() -> Json:
        return _trigger_sync()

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
        }

    @router.get("/songs/reward-templates")
    async def reward_templates() -> Json:
        return {"templates": song_store.template_summaries(await read_templates(github_repo.GitHubRepository()))}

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
            github_repo.validate_path(path)
            if not path.startswith(("assets/sound/", "assets/image/live/", "en/assets/image/live/")):
                raise ValueError("Asset path is outside the preview allowlist")
        except ValueError as error:
            raise fastapi.HTTPException(400, str(error)) from error
        headers = {"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"}
        media_type = _preview_media_type(path)
        asset = song_catalog.get_asset_override(path)
        if asset and (local := song_catalog.resolve_public_file(f"songs/{asset.path}")):
            return fastapi.responses.FileResponse(
                local, media_type=media_type, headers=headers | {"X-Asset-Source": "static-catalog"}
            )
        preview = song_catalog.get_official_preview(path)
        if preview is not None:
            return fastapi.responses.FileResponse(
                preview.path,
                media_type=preview.content_type,
                headers=headers | {"X-Asset-Source": "official-preview", "Cache-Control": "private, max-age=86400"},
            )
        entry = song_catalog.get_official_audio_index_entry(path)
        if entry is not None and (audio := await _indexed_audio_response(path, entry, media_type, headers)) is not None:
            return audio
        return fastapi.Response(
            await proxy_asset(request, path), media_type=media_type, headers=headers | {"X-Asset-Source": "n4dlapi"}
        )

    @router.get("/songs/rotations")
    async def get_rotations() -> Json:
        repo = github_repo.GitHubRepository()
        if repo.configured:
            sha = await checked_head(repo)
            rotations = await repo.get_file_json(ROTATIONS, sha)
        else:
            sha = song_catalog.get_metadata().revision or None
            rotations = await asyncio.to_thread(song_store.rotations)
        special_entries = await asyncio.to_thread(song_store.special_entries)
        now = int(util.time())
        return {
            "base_commit_sha": sha,
            "rotations": rotations,
            "special_entries": special_entries,
            "game_day_offset_minutes": config.CONFIG_DATA.gameplay.game_day_offset_minutes,
            "current_game_day": util.get_days_since_unix(now),
            "server_timestamp": now,
        }

    @router.put("/songs/rotations", dependencies=mutate)
    async def put_rotations(body: song_validation.RotationEdit) -> Json:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await checked_head(repo, body.base_commit_sha)

        def installed_targets() -> dict[int, int] | None:
            path = song_store.live_path()
            if not path.is_file():
                return None
            with song_store.read_database(path) as database:
                return dict(
                    database.execute(
                        "SELECT live_difficulty_id, live_track_id "
                        "FROM special_live_m JOIN live_setting_m USING (live_setting_id)"
                    ).fetchall()
                )

        keys = {(row.rotation_group_id, row.base_date) for row in body.rotations}
        if len(keys) != len(body.rotations):
            raise fastapi.HTTPException(422, "Duplicate rotation group and base date")
        existing = await asyncio.to_thread(installed_targets)
        target_ids = {row.live_difficulty_id for row in body.rotations}
        metadata = song_catalog.get_metadata()
        disabled = target_ids & metadata.disabled_difficulty_ids
        owners = existing or {}
        missing = target_ids - owners.keys()
        if target_ids and (existing is None or metadata.revision != head):
            # An older database may omit new entries or contain entries removed on GitHub.
            paths = {f"{track_folder(owners[target])}/track.json" for target in target_ids & owners.keys()}
            remote = await index.rotation_targets(repo, head, paths, target_ids)
            missing = target_ids - remote.keys()
            disabled.update(entry_id for entry_id, is_disabled in remote.items() if is_disabled)
        if missing:
            raise fastapi.HTTPException(422, f"Rotations reference missing special entries: {sorted(missing)}")
        warnings = [f"Rotation target {i} is disabled" for i in sorted(disabled)]
        content = song_validation.encode([row.model_dump() for row in body.rotations])
        sha = await repo.atomic_commit(head, body.commit_message, {ROTATIONS: content}, [])
        return {"commit_sha": sha, "warnings": warnings}

    @router.get("/songs/{track_id}")
    async def detail(track_id: TRACK_ID) -> Json:
        repo = github_repo.GitHubRepository()
        if repo.configured:
            sha = await checked_head(repo)
            track = await read_track(repo, track_id, sha)
            rotations = await repo.get_file_json(ROTATIONS, sha)
        else:
            sha = song_catalog.get_metadata().revision or None
            track = await asyncio.to_thread(song_store.local_track, track_id)
            rotations = await asyncio.to_thread(song_store.rotations)
        refs = await asyncio.to_thread(song_store.references, track, rotations, main_path)
        track = track | {"settings": [row for row in track["settings"] if row["difficulty"] != 5]}
        return {"base_commit_sha": sha, "track": track, "references": refs}

    @router.get("/songs/{track_id}/charts/{filename}")
    async def chart(track_id: TRACK_ID, filename: str) -> Any:
        name = song_validation.chart_name(filename, 400)
        repo = github_repo.GitHubRepository()
        if repo.configured:
            head = await checked_head(repo)
            track = await read_track(repo, track_id, head)
            if name in technical_only_charts(track):
                raise fastapi.HTTPException(404, "Chart not found")
            return await repo.get_file_json(f"{track_folder(track_id)}/charts/{name}", head)

        def local_chart() -> Any:
            track = song_store.local_track(track_id)
            if any(
                name in (setting["notes_setting_asset"], setting.get("notes_setting_asset_en"))
                for setting in track["settings"]
            ):
                root = (song_store.RESOURCES / "beatmaps").resolve()
                path = song_catalog.get_beatmap_path(name) or (root / name).resolve()
                if path.is_file() and (path.is_relative_to(root) or path == song_catalog.get_beatmap_path(name)):
                    return song_store.read_json(path)
            raise fastapi.HTTPException(404, "Chart not found")

        return await asyncio.to_thread(local_chart)

    async def save(body: song_validation.SongEdit, track_id: int | None = None) -> Json:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        if track_id is not None and not body.base_commit_sha:
            raise fastapi.HTTPException(422, "base_commit_sha is required")
        head = await checked_head(repo, body.base_commit_sha)
        previous = await read_track(repo, track_id, head) if track_id is not None else None
        if previous is not None:
            if body.track.live_track_id != track_id or body.track.origin != previous["origin"]:
                raise fastapi.HTTPException(409, "Track ID and origin cannot change")
        else:
            body.track.origin = "custom"
        tree = await repository_tree(repo, head)
        used = await index.used_ids(repo, head, tree, track_id)
        protected = [row for row in previous["settings"] if row["difficulty"] == 5] if previous else []
        if protected:
            if body.chart_uploads.keys() & technical_only_charts(previous):
                raise fastapi.HTTPException(409, "Cannot replace a protected TECH beatmap")
            reserved = song_store.track_identities({"live_track_id": track_id, "settings": protected})
            for field, values in reserved.items():
                if field != "live_track_id":
                    used[field].update(values)
        allocator = IdAllocator(used, body.track, body.track.origin == "custom")
        template_rows = await repo.get_file_json(TEMPLATES, head)
        track = prepare_track(body.track, allocator, template_rows)
        for index_in_track, row in enumerate(previous["settings"] if previous else []):
            if row["difficulty"] == 5:
                track["settings"].insert(index_in_track, row)
        if protected and body.chart_uploads.keys() & technical_only_charts(track):
            raise fastapi.HTTPException(409, "Cannot replace a protected TECH beatmap")
        if track_id is None and not body.track.live_track_id:
            body = body.model_copy(update={"chart_uploads": _normalize_placeholder_charts(track, body.chart_uploads)})
        if previous is not None:
            current = song_store.track_identities(track)
            removed = {key: values - current[key] for key, values in song_store.track_identities(previous).items()}
            previous_special = special_entry_ids(previous)
            removed_special = previous_special - special_entry_ids(track)
            if any(removed.values()) or removed_special:
                rotations = await repo.get_file_json(ROTATIONS, head)
                if any(row["live_difficulty_id"] in removed_special for row in rotations):
                    raise fastapi.HTTPException(409, "Track is referenced by B-Side rotations")
                if any(removed.values()):
                    refs = await asyncio.to_thread(
                        song_store.references, previous | {"origin": "custom"}, rotations, main_path, removed
                    )
                    if not refs["can_hard_delete"]:
                        raise fastapi.HTTPException(409, refs["hard_delete_block_reason"])
        upserts, deletes, warnings = await prepare_files(repo, head, tree, track, body)
        await index.check_assets(repo, head, tree, track, upserts)
        sha = await repo.atomic_commit(head, body.commit_message, upserts, deletes)
        return {"live_track_id": track["live_track_id"], "commit_sha": sha, "warnings": warnings}

    @router.post("/songs", status_code=201, dependencies=mutate)
    async def create(body: song_validation.SongEdit) -> Json:
        return await save(body)

    @router.put("/songs/{track_id}", dependencies=mutate)
    async def update(track_id: TRACK_ID, body: song_validation.SongEdit) -> Json:
        return await save(body, track_id)

    @router.patch("/songs/{track_id}/status", dependencies=mutate)
    async def set_status(track_id: TRACK_ID, body: song_validation.StatusEdit) -> Json:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await checked_head(repo, body.base_commit_sha)
        track = await read_track(repo, track_id, head)
        status = body.model_dump(exclude={"base_commit_sha"})
        sha = await repo.atomic_commit(
            head,
            f"chore(songs): update track {track_id} status",
            {f"{track_folder(track_id)}/track.json": song_validation.encode(track | status)},
            [],
        )
        return {"live_track_id": track_id, **status, "commit_sha": sha}

    @router.delete("/songs/{track_id}", dependencies=mutate)
    async def delete(track_id: TRACK_ID) -> Json:
        repo = github_repo.GitHubRepository()
        repo.require_write_access()
        head = await checked_head(repo)
        track = await read_track(repo, track_id, head)
        if any(row["difficulty"] == 5 for row in track["settings"]):
            raise fastapi.HTTPException(409, "Track contains protected TECH settings")
        if track["origin"] != "custom":
            raise fastapi.HTTPException(409, "Official track cannot be hard-deleted")
        rotations = await repo.get_file_json(ROTATIONS, head)
        refs = await asyncio.to_thread(song_store.references, track, rotations, main_path)
        if not refs["can_hard_delete"]:
            raise fastapi.HTTPException(409, refs["hard_delete_block_reason"])
        tree = await repository_tree(repo, head)
        paths = sorted(path for path in tree if path.startswith(f"{track_folder(track_id)}/"))
        sha = await repo.atomic_commit(head, f"chore(songs): delete custom track {track_id}", {}, paths)
        return {"deleted": True, "live_track_id": track_id, "commit_sha": sha}

    return router
