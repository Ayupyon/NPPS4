"""Exercise song editing, preview caching, and transport safety with local catalogs."""

import asyncio
import base64
import collections.abc
import contextlib
import hashlib
import io
import json
import pathlib
import shutil
import socket
import sqlite3
import tempfile
import unittest
import unittest.mock
import zipfile

import fastapi
import fastapi.testclient
import honkypy
import httpx

from npps4.admin_api import app, auth, song_store, song_validation, songs
from npps4.config import config, data
from npps4.download import dltype
from npps4.system import song_catalog
from tests import admin_overlay_fixtures, song_overlay_fixtures

from typing import Any

API = "/api/v1"
SONGS = f"{API}/songs"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
CHART = song_overlay_fixtures.CHART
ASSET = song_overlay_fixtures.ASSET
NOTE = song_overlay_fixtures.NOTE
PNG = b"\x89PNG\r\n\x1a\nimage"
PASSWORD = "admin-song-test"


LIVE_SCHEMA = """
CREATE TABLE live_track_m (live_track_id INTEGER PRIMARY KEY, name TEXT, name_en TEXT, name_kana TEXT,
    name_kana_en TEXT, title_asset TEXT, title_asset_en TEXT, sound_asset TEXT,
    member_category INTEGER, member_tag_id INTEGER, unit_type_id INTEGER, release_tag TEXT, _encryption_release_id INTEGER);
CREATE TABLE live_time_m (live_track_id INTEGER PRIMARY KEY, live_time REAL);
CREATE TABLE live_setting_m (live_setting_id INTEGER PRIMARY KEY, live_track_id INTEGER, difficulty INTEGER,
    stage_level INTEGER, attribute_icon_id INTEGER, live_icon_asset TEXT, live_icon_asset_en TEXT,
    asset_movie_id INTEGER, asset_background_id INTEGER, notes_setting_asset TEXT, notes_setting_asset_en TEXT,
    c_rank_score INTEGER, b_rank_score INTEGER, a_rank_score INTEGER, s_rank_score INTEGER,
    c_rank_combo INTEGER, b_rank_combo INTEGER, a_rank_combo INTEGER, s_rank_combo INTEGER,
    ac_flag INTEGER, swing_flag INTEGER, lane_count INTEGER, release_tag TEXT, _encryption_release_id INTEGER);
CREATE TABLE normal_live_m (live_difficulty_id INTEGER PRIMARY KEY, live_setting_id INTEGER, capital_type INTEGER,
    capital_value INTEGER, default_unlocked_flag INTEGER, c_rank_complete INTEGER, b_rank_complete INTEGER,
    a_rank_complete INTEGER, s_rank_complete INTEGER);
CREATE TABLE special_live_m (live_difficulty_id INTEGER PRIMARY KEY, live_setting_id INTEGER, capital_type INTEGER,
    capital_value INTEGER, c_rank_complete INTEGER, b_rank_complete INTEGER, a_rank_complete INTEGER,
    s_rank_complete INTEGER, exclude_clear_count_flag INTEGER, exclude_effort_point_flag INTEGER,
    exclude_live_bonus_flag INTEGER);
CREATE TABLE free_live_m (live_difficulty_id INTEGER PRIMARY KEY, live_setting_id INTEGER, random_flag INTEGER);
CREATE TABLE live_goal_reward_m (live_goal_reward_id INTEGER PRIMARY KEY, live_difficulty_id INTEGER,
    live_goal_type INTEGER, rank INTEGER, add_type INTEGER, item_id INTEGER, item_category_id INTEGER,
    amount INTEGER, item_option TEXT);
CREATE TABLE special_live_rotation_m (rotation_group_id INTEGER, live_difficulty_id INTEGER, base_date TEXT,
    PRIMARY KEY (rotation_group_id, base_date));
"""


class AdminSongPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.password_hash = auth.hash_password(PASSWORD)

    def setUp(self) -> None:
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.catalog = root / "base"
        self.audio_cache = root / "audio-cache"
        module = self.catalog / "songs"
        (module / "assets").mkdir(parents=True)
        (module / "assets/preview.png").write_bytes(PNG)
        (module / "catalog_meta.json").write_text(json.dumps({"track_origins": {}}))
        (module / "assets_manifest.json").write_text(
            json.dumps(
                {
                    "assets": {
                        ASSET: {
                            "path": "assets/preview.png",
                            "size": len(PNG),
                            "md5": hashlib.md5(PNG).hexdigest(),
                            "sha256": hashlib.sha256(PNG).hexdigest(),
                        }
                    }
                }
            )
        )
        (module / "live.db_").touch()
        self.enterContext(unittest.mock.patch.object(config, "get_base_assets_directory", return_value=self.catalog))
        self.enterContext(
            unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=root / "compiled")
        )
        self.enterContext(
            unittest.mock.patch.object(config, "get_overlay_db_path", return_value=root / "overlay.sqlite")
        )
        self.enterContext(
            unittest.mock.patch.object(config, "get_preview_audio_cache_directory", return_value=self.audio_cache)
        )
        settings = data._AdminAPI(
            admin_password_hash=self.password_hash, cookie_secure=False, auto_start_collector=False
        )
        self.client = self.enterContext(fastapi.testclient.TestClient(app.create_app(settings)))
        self.assertEqual(self.client.post(f"{API}/auth/login", json={"password": PASSWORD}).status_code, 200)

    def test_beatmap_validation_and_stats(self) -> None:
        notes = [
            NOTE,
            NOTE | {"timing_sec": 6, "effect": 3, "effect_value": 2},
            NOTE
            | {
                "timing_sec": 11,
                "effect": 11,
                "speed": 0.75,
            },
            NOTE | {"timing_sec": 6, "effect": 4},
        ]
        result = self.client.post(
            f"{SONGS}/validate-beatmap",
            json={"notes": notes, "capital_value": 25, "ac_flag": 1},
            headers=CSRF,
        ).json()
        self.assertTrue(result["valid"])
        self.assertEqual(
            result["stats"],
            {
                "total_notes": 4,
                "tap_notes": 2,
                "hold_notes": 1,
                "swing_notes": 1,
                "star_notes": 1,
                "duration_sec": 11,
                "has_variable_speed": True,
                "recommended_combos": {"c": 1, "b": 2, "a": 3, "s": 4},
                "density_bins": [{"second": 0, "count": 1}, {"second": 5, "count": 2}, {"second": 10, "count": 1}],
            },
        )
        self.assertEqual(len(result["warnings"]), 2)
        result = self.client.post(
            f"{SONGS}/validate-beatmap",
            json={"notes": [NOTE | {"position": 10}], "capital_value": 5},
            headers=CSRF,
        ).json()
        self.assertFalse(result["valid"])
        self.assertIn("position", result["errors"][0])

    def test_preview_override_proxy_and_traversal(self) -> None:
        url = f"{SONGS}/preview-asset"
        local = self.client.get(url, params={"path": ASSET})
        self.assertEqual(
            (local.status_code, local.headers["x-asset-source"], local.content), (200, "static-catalog", PNG)
        )
        for path in ("assets/image/live/../bad.png", "assets/sound/a\x00.mp3", "assets/image/unit/1.png"):
            self.assertEqual(self.client.get(url, params={"path": path}).status_code, 400)
        payload = b"ID3mock audio"

        def download(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "8.8.8.8")
            self.assertEqual(request.headers["Host"], "assets.example")
            self.assertEqual(request.extensions["sni_hostname"], "assets.example")
            if request.url.path == "/sample.mp3":
                return httpx.Response(302, headers={"Location": "final.mp3"})
            self.assertEqual(request.url.path, "/final.mp3")
            return httpx.Response(200, content=payload)

        proxied = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(
            (proxied.status_code, proxied.headers["x-asset-source"], proxied.content), (200, "n4dlapi", payload)
        )

    def install_official_preview(self, virtual_path: str, filename: str, content: bytes) -> None:
        previews = self.catalog / "previews"
        (previews / "images").mkdir(parents=True, exist_ok=True)
        (previews / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "items": {
                        virtual_path: {
                            "file": filename,
                            "content_type": "image/webp",
                            "size": len(content),
                            "sha256": hashlib.sha256(content).hexdigest(),
                        }
                    },
                }
            )
        )

    def test_official_preview_priority_and_containment(self) -> None:
        route = f"{SONGS}/preview-asset"
        content = base64.b64decode("UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoEAAIAAUAmJaQAA3AA/v02aAA=")
        filename = "images/cover.webp"
        self.install_official_preview(ASSET, filename, content)
        previews = self.catalog / "previews"
        (previews / filename).write_bytes(content)
        custom = self.client.get(route, params={"path": ASSET})
        self.assertEqual(custom.headers["x-asset-source"], "static-catalog")
        self.assertEqual(custom.content, PNG)

        (self.catalog / "songs/assets_manifest.json").unlink()
        official = self.client.get(route, params={"path": ASSET})
        self.assertEqual(official.status_code, 200)
        self.assertEqual(official.content, content)
        self.assertEqual(official.headers["x-asset-source"], "base-previews")
        self.assertEqual(official.headers["content-type"], "image/webp")
        self.assertEqual(official.headers["cache-control"], "private, max-age=300")
        self.assertEqual(self.client.get(route, params={"path": "assets/image/live/../cover.webp"}).status_code, 400)

        for unsafe in ("../songs/assets/preview.png", "images/../cover.webp", "/etc/passwd"):
            with self.subTest(unsafe=unsafe):
                self.install_official_preview(ASSET, unsafe, content)
                self.assertIsNone(song_catalog.get_official_preview(ASSET))
        self.install_official_preview(ASSET, "images/link.webp", content)
        (previews / "images/link.webp").symlink_to(previews / filename)
        self.assertIsNone(song_catalog.get_official_preview(ASSET))

    def indexed_zip(self, files: collections.abc.Mapping[str, tuple[bytes, int]]) -> tuple[bytes, dict[str, dict]]:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for virtual, (content, compression) in files.items():
                member = zipfile.ZipInfo("external/" + virtual)
                member.extra = b"\xff\xff\x00\x08" + bytes(2048)
                archive.writestr(member, content, compress_type=compression)
            entries = {
                virtual: {
                    "url": "https://assets.example/songs.zip",
                    "member": info.filename,
                    "local_header_offset": info.header_offset,
                    "compressed_size": info.compress_size,
                    "uncompressed_size": info.file_size,
                    "compress_type": info.compress_type,
                    "crc32": info.CRC,
                }
                for virtual, info in zip(files, archive.infolist(), strict=True)
            }
        return stream.getvalue(), entries

    def install_audio_index(self, entries: dict[str, dict]) -> None:
        (self.catalog / "songs/official_audio_index.json").write_text(
            json.dumps({"schema_version": 1, "base_url": "https://assets.example/", "entries": entries})
        )

    @contextlib.contextmanager
    def mock_audio_upstream(self, archive: bytes, status_code: int = 206):
        requests = []
        original_client = httpx.AsyncClient

        def download(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "8.8.8.8")
            self.assertEqual(request.headers["Host"], "assets.example")
            start, end = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
            requests.append((start, end))
            return httpx.Response(
                status_code,
                content=archive[start : end + 1],
                headers={"Content-Range": f"bytes {start}-{end}/{len(archive)}", "Content-Encoding": "Identity"},
            )

        def resolve(host: str, port: int, **kwargs: Any) -> list[tuple]:
            address = "8.8.8.8" if host == "assets.example" else host
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))]

        with (
            unittest.mock.patch.object(songs.n4dlapi, "get_raw_files") as raw,
            unittest.mock.patch.object(socket, "getaddrinfo", side_effect=resolve),
            unittest.mock.patch.object(
                songs, "_preview_client", side_effect=lambda: original_client(transport=httpx.MockTransport(download))
            ),
        ):
            yield requests
            raw.assert_not_awaited()

    def test_indexed_audio_cache_and_range_seeking(self) -> None:
        original = b"ID3" + b"fixture audio" * 100
        route = f"{SONGS}/preview-asset"
        files = {
            "assets/sound/stored.mp3": (original, zipfile.ZIP_STORED),
            "assets/sound/deflated.mp3": (original, zipfile.ZIP_DEFLATED),
        }
        archive, entries = self.indexed_zip(files)
        self.install_audio_index(entries)
        with self.mock_audio_upstream(archive) as ranges:
            for path, entry in entries.items():
                with self.subTest(path=path):
                    first = self.client.get(route, params={"path": path})
                    self.assertEqual(first.status_code, 200, first.text)
                    self.assertEqual(first.headers["x-asset-source"], "n4dlapi-range")
                    self.assertEqual(first.content, original)
                    self.assertEqual(first.headers["content-type"], "audio/mpeg")
                    offset = entry["local_header_offset"]
                    end = offset + 30 + len(entry["member"]) + 2052 + entry["compressed_size"] - 1
                    self.assertEqual(ranges[-2:], [(offset, offset + 29), (offset + 30, end)])
                    hit = self.client.get(
                        route, params={"path": path}, headers={"Range": "bytes=3-8", "If-Range": first.headers["etag"]}
                    )
                    self.assertEqual(hit.status_code, 206)
                    self.assertEqual(hit.headers["x-asset-source"], "audio-cache")
                    self.assertEqual(hit.content, original[3:9])
        self.assertEqual(len(ranges), 4)
        self.assertEqual(len(list(self.audio_cache.iterdir())), 2)

    def test_indexed_encrypted_audio_decryption_and_cache_hit(self) -> None:
        original = b"ID3" + b"fixture encrypted audio" * 100
        route = f"{SONGS}/preview-asset"
        path = "assets/sound/encrypted.mp3"
        buffer = io.BytesIO()
        context = honkypy.encrypt_setup_by_gametype("JP", "encrypted.mp3", 3)
        honkypy.StreamIOWrapper(buffer, context, write_header=True).write(original)
        archive, entries = self.indexed_zip({path: (buffer.getvalue(), zipfile.ZIP_STORED)})
        self.install_audio_index(entries)
        with self.mock_audio_upstream(archive) as ranges:
            first = self.client.get(route, params={"path": path})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.headers["x-asset-source"], "n4dlapi-range")
            self.assertEqual(first.content, original)
            hit = self.client.get(
                route, params={"path": path}, headers={"Range": "bytes=0-15", "If-Range": first.headers["etag"]}
            )
            self.assertEqual(hit.status_code, 206)
            self.assertEqual(hit.headers["x-asset-source"], "audio-cache")
            self.assertEqual(hit.content, original[:16])
        self.assertEqual(len(ranges), 2)

    def test_indexed_audio_rejects_invalid_content_and_private_host(self) -> None:
        path = "assets/sound/sample.mp3"
        route = f"{SONGS}/preview-asset"
        archive, entries = self.indexed_zip({path: (b"ID3" + b"x" * (1024**2), zipfile.ZIP_DEFLATED)})
        original = entries[path]
        for field, value, status, request_count in (
            ("crc32", original["crc32"] ^ 1, 502, 2),
            ("member", "external/assets/sound/different.mp3", 502, 2),
            ("local_header_offset", original["local_header_offset"] + 1, 502, 1),
            ("uncompressed_size", 32, 413, 2),
            ("uncompressed_size", songs.MAX_PREVIEW_ASSET_BYTES + 1, 413, 0),
            ("url", "http://127.0.0.1/songs.zip", 502, 0),
        ):
            with self.subTest(field=field, value=value):
                self.install_audio_index({path: original | {field: value}})
                with self.mock_audio_upstream(archive) as ranges:
                    response = self.client.get(route, params={"path": path})
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(len(ranges), request_count)
                self.assertFalse(self.audio_cache.exists())

    def test_indexed_audio_lru_and_disk_disabled(self) -> None:
        route = f"{SONGS}/preview-asset"
        first, second, third, oversized = [f"assets/sound/{name}.mp3" for name in ("one", "two", "three", "large")]
        original = b"ID3" + b"x" * 450000
        files = dict.fromkeys((first, second, third), (original, zipfile.ZIP_DEFLATED))
        files[oversized] = (b"x" * (1024**2 + 1), zipfile.ZIP_DEFLATED)
        archive, entries = self.indexed_zip(files)
        self.install_audio_index(entries)
        with (
            self.mock_audio_upstream(archive) as ranges,
            unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "preview_audio_cache_max_mb", 1),
        ):
            for path in (first, second, first, third, oversized):
                response = self.client.get(route, params={"path": path})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertLessEqual(sum(item.stat().st_size for item in self.audio_cache.iterdir()), 1024**2)
            self.assertEqual(len(ranges), 8)
            expected = {
                hashlib.sha256(
                    f"{path}:{entries[path]['crc32']}:{entries[path]['uncompressed_size']}".encode()
                ).hexdigest()
                + ".mp3"
                for path in (first, third)
            }
            self.assertEqual({file.name for file in self.audio_cache.iterdir()}, expected)
        with (
            self.mock_audio_upstream(archive) as ranges,
            unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "preview_audio_cache_max_mb", 0),
        ):
            for _ in range(2):
                response = self.client.get(route, params={"path": second})
                self.assertEqual(response.headers["x-asset-source"], "n4dlapi-range")
                self.assertEqual(response.content, original)
            self.assertEqual(len(ranges), 4)
            self.assertEqual({file.name for file in self.audio_cache.iterdir()}, expected)

    def test_indexed_audio_rejects_range_ignored_by_provider(self) -> None:
        path = "assets/sound/sample.mp3"
        archive, entries = self.indexed_zip({path: (b"ID3sample", zipfile.ZIP_STORED)})
        self.install_audio_index(entries)
        with self.mock_audio_upstream(archive, status_code=200) as ranges:
            response = self.client.get(f"{SONGS}/preview-asset", params={"path": path})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(ranges, [(0, 29)])
        self.assertFalse(self.audio_cache.exists())

    def test_indexed_audio_reload_isolates_cache_generations(self) -> None:
        path = "assets/sound/sample.mp3"
        route = f"{SONGS}/preview-asset"
        etags = set()
        for content in (b"ID3old", b"ID3new"):
            archive, entries = self.indexed_zip({path: (content, zipfile.ZIP_STORED)})
            self.install_audio_index(entries)
            with self.mock_audio_upstream(archive) as ranges:
                first = self.client.get(route, params={"path": path})
                hit = self.client.get(route, params={"path": path})
            self.assertEqual(
                (first.status_code, first.headers["x-asset-source"], first.content), (200, "n4dlapi-range", content)
            )
            self.assertEqual(
                (hit.status_code, hit.headers["x-asset-source"], hit.content), (200, "audio-cache", content)
            )
            self.assertEqual(len(ranges), 2)
            etags.add(hit.headers["etag"])
        self.assertEqual(len(etags), 2)
        self.assertEqual(len(list(self.audio_cache.iterdir())), 2)

    def test_inflight_audio_requests_share_only_the_same_generation(self) -> None:
        path = "assets/sound/sample.mp3"
        payloads = {1: b"ID3old", 2: b"ID3new"}

        async def check() -> None:
            got_both = asyncio.Event()
            complete = asyncio.Event()
            seen = []

            async def fetch(entry: song_catalog.OfficialAudioIndexEntry) -> bytes:
                seen.append(entry.crc32)
                if len(seen) == 2:
                    got_both.set()
                await complete.wait()
                return payloads[entry.crc32]

            async def request(crc32: int) -> fastapi.Response | None:
                entry = song_catalog.OfficialAudioIndexEntry(
                    url="https://assets.example/songs.zip",
                    member=path,
                    local_header_offset=0,
                    compressed_size=6,
                    uncompressed_size=6,
                    compress_type=0,
                    crc32=crc32,
                )
                return await songs._indexed_audio_response(path, entry, "audio/mpeg", {})

            with (
                unittest.mock.patch.object(songs, "_fetch_indexed_audio", side_effect=fetch),
                unittest.mock.patch.object(config, "get_preview_audio_cache_max_bytes", return_value=0),
            ):
                async with asyncio.TaskGroup() as tasks:
                    responses = [tasks.create_task(request(crc32)) for crc32 in (1, 1, 2)]
                    await asyncio.wait_for(got_both.wait(), 2)
                    complete.set()
                self.assertEqual(seen, [1, 2])
                for response, expected in zip(responses, (payloads[1], payloads[1], payloads[2]), strict=True):
                    result = response.result()
                    self.assertIsNotNone(result)
                    assert result is not None
                    self.assertEqual(result.body, expected)

        asyncio.run(check())

    def test_cached_hit_survives_pinned_entries_over_cap(self) -> None:
        cache = songs.preview_audio.AudioCache()
        pinned, victim, hit, incoming = [
            cache.path(self.audio_cache, f"assets/sound/{name}.mp3", 0, 3)
            for name in ("pinned", "victim", "hit", "incoming")
        ]
        self.assertTrue(cache.store(pinned, b"0123456", 20))
        self.assertTrue(cache.store(victim, b"123", 20))
        cache.release(victim)
        self.assertTrue(cache.store(hit, b"456", 20))
        cache.release(hit)
        try:
            self.assertTrue(cache.hit(hit, 3, 5))
            cache.release(hit)
            self.assertFalse(victim.exists())
            self.assertFalse(cache.store(incoming, b"789", 5))
        finally:
            cache.release(pinned)

    def test_preview_rejects_https_redirect_downgrade(self) -> None:
        download = unittest.mock.Mock(
            return_value=httpx.Response(302, headers={"Location": "http://assets.example/sample.mp3"})
        )
        response = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(response.status_code, 502)
        download.assert_called_once()

    def preview_upstream(
        self, url: str, download: collections.abc.Callable[[httpx.Request], httpx.Response]
    ) -> httpx.Response:
        link = dltype.BaseInfo(url=url, size=16, checksums=dltype.Checksum(md5="", sha256=""))
        original_client = httpx.AsyncClient
        download_transport = httpx.MockTransport(download)

        def resolve(host: str, port: int, **kwargs: Any) -> list[tuple]:
            hosts = {"assets.example": ["8.8.8.8"], "mixed.example": ["8.8.8.8", "192.168.0.2"]}
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port)) for address in hosts.get(host, [host])]

        with (
            unittest.mock.patch.object(songs.n4dlapi, "get_raw_files", return_value=[link]) as raw,
            unittest.mock.patch.object(socket, "getaddrinfo", side_effect=resolve),
            unittest.mock.patch.object(
                httpx,
                "AsyncClient",
                side_effect=lambda **kwargs: original_client(transport=download_transport, **kwargs),
            ),
        ):
            proxied = self.client.get(f"{SONGS}/preview-asset", params={"path": "assets/sound/sample.mp3"})
        assert raw.await_args is not None
        self.assertEqual(raw.await_args.args[-1], ["assets/sound/sample.mp3"])
        return proxied

    def test_preview_rejects_non_public_addresses_and_schemes(self) -> None:
        download = unittest.mock.Mock()
        for url in (
            "http://10.0.0.1/sample.mp3",
            "http://127.0.0.1/sample.mp3",
            "http://169.254.169.254/sample.mp3",
            "http://[::1]/sample.mp3",
            "http://224.0.0.1/sample.mp3",
            "http://0.0.0.0/sample.mp3",
            "https://mixed.example/sample.mp3",
            "file:///sample.mp3",
        ):
            with self.subTest(url=url):
                response = self.preview_upstream(url, download)
                self.assertEqual(response.status_code, 502, response.text)
        download.assert_not_called()

    def test_preview_rejects_redirect_to_private_address(self) -> None:
        download = unittest.mock.Mock(
            return_value=httpx.Response(302, headers={"Location": "http://192.168.0.2/sample.mp3"})
        )
        response = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(response.status_code, 502, response.text)
        download.assert_called_once()

    def test_preview_stops_after_three_redirects(self) -> None:
        download = unittest.mock.Mock(side_effect=lambda request: httpx.Response(302, headers={"Location": "/again"}))
        response = self.preview_upstream("https://assets.example/sample.mp3", download)
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(download.call_count, 4)


class AdminSongMutationTests(admin_overlay_fixtures.LocalAdminCase):
    def test_automatic_ids_and_placeholder_charts_are_unique(self) -> None:
        identities, filenames = [], []
        for _ in range(2):
            track = song_overlay_fixtures.track(None, None, None, "special")
            track["settings"][0]["notes_setting_asset"] = "Live_cnew_expert.json"
            response = self.client.post(
                SONGS,
                headers=CSRF,
                json={
                    "expected_revision": self.revision(),
                    "track": track,
                    "chart_uploads": {"Live_cnew_expert.json": [NOTE]},
                },
            )
            self.assertEqual(response.status_code, 201, response.text)
            identity = response.json()["live_track_id"]
            filename = response.json()["track"]["settings"][0]["notes_setting_asset"]
            identities.append(identity)
            filenames.append(filename)
            self.assertIn(str(identity), filename)
            self.assertEqual(self.client.get(f"{SONGS}/{identity}/charts/{filename}").json(), [NOTE])
        self.assertEqual(len(set(identities)), 2)
        self.assertEqual(len(set(filenames)), 2)

    def test_rotation_warns_for_disabled_staged_target(self) -> None:
        created = self.create_song()
        self.assertEqual(created.status_code, 201, created.text)
        status = self.client.patch(
            f"{SONGS}/10001/status",
            headers=CSRF,
            json={"expected_revision": 1, "enabled": False, "archived": False},
        )
        self.assertEqual(status.status_code, 200, status.text)
        rotation = {"rotation_group_id": 12345, "live_difficulty_id": 50001, "base_date": "2027-01-01 00:00:00"}
        saved = self.client.put(
            f"{SONGS}/rotations", headers=CSRF, json={"expected_revision": 2, "rotations": [rotation]}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["warnings"], ["Rotation target 50001 is disabled"])

    def test_asset_upload_format_and_size_guards(self) -> None:
        for name, payload in (
            (
                "assets/image.png",
                {"content_base64": base64.b64encode(b"not png").decode(), "content_type": "image/png"},
            ),
            (
                "assets/audio.mp3",
                {"content_base64": base64.b64encode(b"ID3audio").decode(), "content_type": "image/png"},
            ),
            ("../escape.png", {"content_base64": base64.b64encode(PNG).decode(), "content_type": "image/png"}),
        ):
            with self.subTest(name=name), self.assertRaises(fastapi.HTTPException):
                song_validation.decode_assets({name: song_validation.AssetUpload.model_validate(payload)})
        with self.assertRaises(fastapi.HTTPException):
            song_validation.decode_assets(
                {
                    "assets/large.mp3": song_validation.AssetUpload(
                        content_base64=base64.b64encode(b"x" * (20 * 1024**2 + 1)).decode(), content_type="audio/mpeg"
                    )
                }
            )

    def test_auth_and_csrf_guard_mutations(self) -> None:
        track = song_overlay_fixtures.track(10001, 50001, 50001, "special")
        body = {"expected_revision": 0, "track": track}
        self.assertEqual(self.client.post(SONGS, json=body).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(SONGS).status_code, 401)
        self.assertEqual(self.client.post(SONGS, json=body, headers=CSRF).status_code, 401)
        self.assertEqual(self.revision(), 0)

    def test_create_update_list_detail_and_status_conflicts(self) -> None:
        created = self.create_song()
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["revision"], 1)
        track = created.json()["track"]
        identity = track["live_track_id"]
        result = self.client.get(SONGS, params={"q": track["name"], "origin": "custom"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn(identity, [row["live_track_id"] for row in result.json()["items"]])
        detail = self.client.get(f"{SONGS}/{identity}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["track"]["live_track_id"], identity)
        self.assertTrue(all(row["difficulty"] != 5 for row in detail.json()["track"]["settings"]))
        chart = track["settings"][0]["notes_setting_asset"]
        self.assertEqual(self.client.get(f"{SONGS}/{identity}/charts/{chart}").json(), [NOTE])
        track["name"] = "Changed song"
        changed = self.client.put(
            f"{SONGS}/{identity}", headers=CSRF, json={"expected_revision": self.revision(), "track": track}
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        stale = self.client.patch(
            f"{SONGS}/{identity}/status",
            headers=CSRF,
            json={"expected_revision": 1, "enabled": False, "archived": True},
        )
        self.assertEqual((stale.status_code, stale.json()["current_revision"]), (409, 2))
        disabled = self.client.patch(
            f"{SONGS}/{identity}/status",
            headers=CSRF,
            json={"expected_revision": 2, "enabled": False, "archived": True},
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(self.client.get(SONGS, params={"status": "archived", "q": "Changed song"}).json()["total"], 1)

    def test_random_chart_v2_validation_and_staged_filter(self) -> None:
        track = song_overlay_fixtures.track(10001, 50001, 50001, "special")
        track["settings"][0]["random_chart"] = {"algorithm": "sm-new-random-v2", "stage_level": 3, "enabled": True}
        invalid = json.loads(json.dumps(track))
        invalid["settings"][0]["swing_flag"] = 1
        self.assertEqual(self.create_song(track=invalid).status_code, 422)
        invalid = json.loads(json.dumps(track))
        invalid["settings"][0]["random_chart"]["algorithm"] = "unsupported"
        self.assertEqual(self.create_song(track=invalid).status_code, 422)
        for stage_level in (0, 13):
            invalid = json.loads(json.dumps(track))
            invalid["settings"][0]["random_chart"]["stage_level"] = stage_level
            self.assertEqual(self.create_song(track=invalid).status_code, 422)
        created = self.create_song(track=track)
        self.assertEqual(created.status_code, 201, created.text)
        listing = self.client.get(SONGS, params={"random_enabled": True, "q": track["name"]})
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.json()["total"], 1)
        self.assertEqual(listing.json()["items"][0]["difficulties"][0]["random_chart"]["algorithm"], "sm-new-random-v2")

    def test_base_random_metadata_filter_and_runtime_inheritance(self) -> None:
        with contextlib.closing(sqlite3.connect(self.base / "songs/live.db_")) as connection:
            track_id, setting_id, difficulty = connection.execute(
                "SELECT live_track_id, live_setting_id, difficulty FROM live_setting_m WHERE difficulty != 5 LIMIT 1"
            ).fetchone()
        metadata = song_catalog.CatalogMetadata.model_validate(
            {"random_charts": {str(setting_id): {"enabled": True, "algorithm": "sm-new-random-v2", "stage_level": 11}}}
        )
        with unittest.mock.patch.object(song_store, "base_metadata", return_value=metadata):
            enabled = self.client.get(SONGS, params={"random_enabled": True}).json()
            self.assertEqual([entry["live_track_id"] for entry in enabled["items"]], [track_id])
            variant_row = next(row for row in enabled["items"][0]["difficulties"] if "random_chart" in row)
            self.assertEqual(variant_row["random_chart"]["stage_level"], 11)
            self.assertGreater(self.client.get(SONGS, params={"random_enabled": False}).json()["total"], 0)
        variant = metadata.random_charts[str(setting_id)]
        source = {"difficulty": difficulty, "live_setting_id": setting_id}
        self.assertIsNone(variant.resolve(source, source_available=False))
        for level, background in ((1, 1), (10, 10), (11, 32), (12, 125)):
            variant.stage_level = level
            self.assertEqual(
                variant.resolve(source, source_available=True),
                source
                | {
                    "stage_level": level,
                    "asset_background_id": background,
                    "random_flag": 1,
                    "random_algorithm": "sm-new-random-v2",
                },
            )

    def test_invalid_ids_chart_and_assets_leave_store_unchanged(self) -> None:
        for change in ("id", "note", "asset"):
            track = song_overlay_fixtures.track(10001, 50001, 50001, "special")
            body = {"expected_revision": 0, "track": track, "chart_uploads": {CHART: [NOTE]}}
            if change == "id":
                track["live_track_id"] = 1
            elif change == "note":
                body["chart_uploads"][CHART] = [NOTE | {"position": 10}]
            else:
                track["asset_overrides"] = {ASSET: "bad.png"}
                body["asset_uploads"] = {
                    "assets/bad.png": {"content_base64": base64.b64encode(b"bad").decode(), "content_type": "image/png"}
                }
            response = self.client.post(SONGS, json=body, headers=CSRF)
            self.assertIn(response.status_code, (409, 422), response.text)
            self.assertEqual(self.revision(), 0)

    def test_rotation_full_replacement_checks_targets_and_disabled_entries(self) -> None:
        created = self.create_song()
        self.assertEqual(created.status_code, 201, created.text)
        rotation = {"rotation_group_id": 12345, "live_difficulty_id": 50001, "base_date": "2027-01-01 00:00:00"}
        saved = self.client.put(
            f"{SONGS}/rotations", headers=CSRF, json={"expected_revision": 1, "rotations": [rotation]}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.store.get_entry("songs", "rotation", "schedule")["payload"], {"rotations": [rotation]})
        self.assertEqual(self.client.get(f"{SONGS}/rotations").json()["rotations"], [rotation])
        duplicate = self.client.put(
            f"{SONGS}/rotations", headers=CSRF, json={"expected_revision": 2, "rotations": [rotation, rotation]}
        )
        self.assertEqual(duplicate.status_code, 422)
        missing = self.client.put(
            f"{SONGS}/rotations",
            headers=CSRF,
            json={"expected_revision": 2, "rotations": [rotation | {"live_difficulty_id": 99999999}]},
        )
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(self.revision(), 2)

    def test_deletion_checks_clears_unlocks_replays_events_and_rotation(self) -> None:
        created = self.create_song()
        self.assertEqual(created.status_code, 201, created.text)
        for table, field, value in (
            ("live_clear", "live_difficulty_id", 50001),
            ("normal_live_unlock", "live_track_id", 10001),
            ("live_replay", "live_difficulty_id", 50001),
        ):
            with self.subTest(table=table):
                with contextlib.closing(sqlite3.connect(self.main)) as connection, connection:
                    connection.execute(f"INSERT INTO {table} ({field}) VALUES (?)", (value,))
                response = self.client.delete(
                    f"{SONGS}/10001", params={"expected_revision": self.revision()}, headers=CSRF
                )
                self.assertEqual(response.status_code, 409, response.text)
                with contextlib.closing(sqlite3.connect(self.main)) as connection, connection:
                    connection.execute(f"DELETE FROM {table}")
        self.store.apply_mutations(
            self.revision(),
            upserts=[
                {"domain": "events", "kind": "event", "entry_key": "a" * 32, "payload": {"songs": [["0", "t10001"]]}}
            ],
        )
        self.assertEqual(
            self.client.delete(
                f"{SONGS}/10001", params={"expected_revision": self.revision()}, headers=CSRF
            ).status_code,
            409,
        )
        self.store.apply_mutations(self.revision(), deletes=[("events", "event", "a" * 32)])
        rotation = {"rotation_group_id": 12345, "live_difficulty_id": 50001, "base_date": "2027-01-01 00:00:00"}
        self.assertEqual(
            self.client.put(
                f"{SONGS}/rotations", headers=CSRF, json={"expected_revision": self.revision(), "rotations": [rotation]}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(
                f"{SONGS}/10001", params={"expected_revision": self.revision()}, headers=CSRF
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.put(
                f"{SONGS}/rotations", headers=CSRF, json={"expected_revision": self.revision(), "rotations": []}
            ).status_code,
            200,
        )
        deleted = self.client.delete(f"{SONGS}/10001", params={"expected_revision": self.revision()}, headers=CSRF)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIsNone(self.store.get_entry("songs", "track", "10001"))

    def test_technical_rows_are_hidden_and_their_charts_are_protected(self) -> None:
        base = self.root / "base"
        shutil.copytree(self.base / "songs", base / "songs")
        path = base / "songs/live.db_"
        with contextlib.closing(sqlite3.connect(path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            source = dict(
                connection.execute(
                    "SELECT * FROM live_setting_m WHERE live_track_id=1 AND difficulty != 5 LIMIT 1"
                ).fetchone()
            )
            source.update(
                live_setting_id=987654321,
                difficulty=5,
                notes_setting_asset="Protected-tech.json",
                notes_setting_asset_en=None,
            )
            columns = list(source)
            connection.execute(
                f"INSERT INTO live_setting_m ({','.join(chr(34)+name+chr(34) for name in columns)}) VALUES ({','.join('?' for _ in columns)})",
                tuple(source.values()),
            )
        (base / "songs/beatmaps/Protected-tech.json").write_text(json.dumps([NOTE]))
        with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=base):
            self.assertEqual(self.client.get(f"{SONGS}/1/charts/Protected-tech.json").status_code, 404)
            detail = self.client.get(f"{SONGS}/1")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertTrue(all(row["difficulty"] != 5 for row in detail.json()["track"]["settings"]))
            attempt = self.client.put(
                f"{SONGS}/1",
                headers=CSRF,
                json={
                    "expected_revision": 0,
                    "track": detail.json()["track"],
                    "chart_uploads": {"Protected-tech.json": [NOTE]},
                },
            )
            self.assertEqual(attempt.status_code, 409, attempt.text)
            self.assertEqual(self.revision(), 0)

    def test_malformed_jpeg_upload_rejected_before_commit(self) -> None:
        track = song_overlay_fixtures.track(10001, 50001, 50001, "special")
        track["asset_overrides"] = {ASSET: "bad.jpg"}
        malformed_jpeg = b"\xff\xd8\xff" + b"garbage-not-a-real-jpeg"
        response = self.client.post(
            SONGS,
            headers=CSRF,
            json={
                "expected_revision": 0,
                "track": track,
                "chart_uploads": {CHART: [NOTE]},
                "asset_uploads": {
                    "assets/bad.jpg": {
                        "content_base64": base64.b64encode(malformed_jpeg).decode(),
                        "content_type": "image/jpeg",
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.revision(), 0)
        self.assertEqual(self.store.list_entries("songs"), [])
        if self.database.exists():
            with contextlib.closing(sqlite3.connect(self.database)) as connection:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "blobs" in tables:
                    self.assertEqual(connection.execute("SELECT count(*) FROM blobs").fetchone(), (0,))
        preview = self.client.get(f"{API}/previews/{ASSET}")
        self.assertIn(preview.status_code, (200, 404), preview.text)

    def test_chart_read_rejects_symlinked_parent_directories(self) -> None:
        detail = self.client.get(f"{SONGS}/1")
        self.assertEqual(detail.status_code, 200, detail.text)
        chart_filename = detail.json()["track"]["settings"][0]["notes_setting_asset"]
        outside = self.root / "outside-beatmaps"
        outside.mkdir()
        (outside / chart_filename).write_text(json.dumps([NOTE]))

        beatmap_symlink_base = self.root / "base-beatmaps-symlink"
        shutil.copytree(self.base / "songs", beatmap_symlink_base / "songs")
        shutil.rmtree(beatmap_symlink_base / "songs/beatmaps")
        (beatmap_symlink_base / "songs/beatmaps").symlink_to(outside, target_is_directory=True)
        with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=beatmap_symlink_base):
            self.assertEqual(self.client.get(f"{SONGS}/1/charts/{chart_filename}").status_code, 404)

        outside_songs = self.root / "outside-songs"
        shutil.copytree(self.base / "songs", outside_songs)
        songs_symlink_base = self.root / "base-songs-symlink"
        songs_symlink_base.mkdir()
        (songs_symlink_base / "songs").symlink_to(outside_songs, target_is_directory=True)
        with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=songs_symlink_base):
            self.assertEqual(self.client.get(f"{SONGS}/1/charts/{chart_filename}").status_code, 404)
