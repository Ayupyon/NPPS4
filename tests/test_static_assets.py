import hashlib
import json
import os
import pathlib
import tempfile
import types
import unittest
import unittest.mock
import zipfile

import fastapi
import httpx
import pydantic_settings
import sqlalchemy.ext.asyncio

import npps4.config.data as config_data
import npps4.db.live as master
import npps4.game.download as game_download
import npps4.game.live as game_live
from npps4 import idoltype
from npps4.app import app
from npps4.config import config
from npps4.db import main
from npps4.download import dltype, download
from npps4.game import rlive
from npps4.idol import error, session
from npps4.system import beatmap, item_catalog, live, score_match_delivery, song_catalog, unit_catalog
from npps4.system.medley import engine, gateway


class StaticAssetsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        release = self.directory / "releases" / "fixture"
        self.current = self.directory / "current"
        self.songs = release / "songs"
        self.songs.mkdir(parents=True)
        self.current.symlink_to(release, target_is_directory=True)
        self.enterContext(
            unittest.mock.patch.object(
                config.CONFIG_DATA,
                "static_assets",
                config_data.StaticAssets(base_dir=str(self.current), compiled_dir=str(self.directory / "compiled")),
            )
        )
        self.database = self.songs / "live.db_"
        self.database.touch()
        self.write_catalog([1], [102, 202, 302, 402])
        self.asset_data = b"fixture audio"
        self.asset_sha256 = hashlib.sha256(self.asset_data).hexdigest()
        self.asset_md5 = hashlib.md5(self.asset_data, usedforsecurity=False).hexdigest()
        self.virtual_path = "en/assets/sound/live/fixture.wav"
        self.asset_path = f"assets/{self.asset_sha256}.wav"
        (self.songs / "assets").mkdir()
        (self.songs / self.asset_path).write_bytes(self.asset_data)
        self.write_asset_manifest({self.virtual_path: self.asset_path})
        self.beatmap_name = "fixture/chart.json"
        self.notes = [
            {"timing_sec": 2, "notes_attribute": 1, "notes_level": 1, "effect": 1, "effect_value": 0, "position": 1}
        ]
        self.beatmap_file = self.songs / "beatmaps" / self.beatmap_name
        self.beatmap_file.parent.mkdir(parents=True)
        self.beatmap_file.write_text(json.dumps(self.notes))
        self.custom_zip = self.write_zip("client/live_packages/1.zip", {self.virtual_path: self.asset_data})
        self.request = fastapi.Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [],
                "scheme": "https",
                "server": ("fixture.test", 443),
                "router": app.core.router,
            }
        )

    def write_catalog(self, tracks: list[int], difficulties: list[int]) -> None:
        (self.songs / "catalog_meta.json").write_text(
            json.dumps(
                {
                    "disabled_track_ids": tracks,
                    "disabled_difficulty_ids": difficulties,
                    "track_origins": {},
                    "track_count": 3,
                    "setting_count": 9,
                    "difficulty_count": 9,
                    "revision": "fixture",
                    "built_at": "2026-12-10T00:00:00Z",
                }
            )
        )

    def write_asset_manifest(self, assets: dict[str, str]) -> None:
        (self.songs / "assets_manifest.json").write_text(
            json.dumps(
                {
                    "assets": {
                        virtual_path: {
                            "path": asset_path,
                            "size": len(self.asset_data),
                            "md5": self.asset_md5,
                            "sha256": self.asset_sha256,
                        }
                        for virtual_path, asset_path in assets.items()
                    }
                }
            )
        )

    def write_zip(self, relative_path: str, files: dict[str, bytes]) -> pathlib.Path:
        path = self.songs / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for filename, data in files.items():
                archive.writestr(filename, data)
        return path

    async def test_toml_config_and_two_stage_fallback(self) -> None:
        class TomlSettings(config_data.ConfigData):
            model_config = pydantic_settings.SettingsConfigDict(toml_file=str(self.directory / "config.toml"))

        settings = self.directory / "config.toml"
        settings.write_text('[download]\nbackend = "none"\n')
        self.assertEqual(TomlSettings().static_assets, config_data.StaticAssets())
        settings.write_text(
            '[download]\nbackend = "none"\n'
            '[static_assets]\nbase_dir = "configured"\ncompiled_dir = "compiled"\n'
            'public_asset_base_url = "/game-assets"\npreview_audio_cache_dir = "preview-cache"\n'
            "preview_audio_cache_max_mb = 0\n"
        )
        values = TomlSettings().static_assets
        self.assertEqual(values.base_dir, "configured")
        self.assertEqual(values.compiled_dir, "compiled")
        self.assertEqual(values.public_asset_base_url, "/game-assets")
        self.assertEqual(values.preview_audio_cache_dir, "preview-cache")
        self.assertEqual(values.preview_audio_cache_max_mb, 0)
        settings.write_text('[static_assets]\ndir = "deprecated"\n')
        with self.assertRaisesRegex(ValueError, "deprecated"):
            TomlSettings()

        backend = unittest.mock.Mock()
        backend.get_server_version.return_value = (59, 4)
        backend.get_db_path.return_value = "original.db_"
        legacy_notes = self.directory / "resources" / "beatmaps" / self.beatmap_name
        legacy_notes.parent.mkdir(parents=True)
        legacy_notes.write_text("[]")
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            unittest.mock.patch.object(
                download.master_overlay, "prepare_live_database", return_value="overlay.db_"
            ) as overlay,
            unittest.mock.patch.object(config, "ROOT_DIR", str(self.directory)),
        ):
            context = session.BasicSchoolIdolContext()
            self.assertEqual(download.get_db_path("live"), str(self.database))
            self.assertEqual((await beatmap.get_beatmap_data(self.beatmap_name, context))[0].timing_sec, 2)
            self.assertEqual(download.get_db_path("unit"), "original.db_")
            backend.get_db_path.assert_called_once_with("unit")
            overlay.assert_not_called()

            self.beatmap_file.unlink()
            self.assertEqual(await beatmap.get_beatmap_data(self.beatmap_name, context), [])
            self.database.unlink()
            with self.assertRaises(song_catalog.SongCatalogError):
                download.get_db_path("live")
            self.songs.rename(self.songs.with_name("removed-songs"))
            for directory in (str(self.current), ""):
                with (
                    self.subTest(directory=directory),
                    unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "base_dir", directory),
                ):
                    self.assertIsNone(song_catalog.get_live_db_path())
                    self.assertEqual(download.get_db_path("live"), "overlay.db_")
                    self.assertEqual(await beatmap.get_beatmap_data(self.beatmap_name, context), [])
                    self.assertFalse(song_catalog.is_track_disabled(1))
                    self.assertIsNone(song_catalog.get_asset_override(self.virtual_path))
                    self.assertIsNone(song_catalog.resolve_public_file(f"songs/{self.asset_path}"))
            self.assertEqual(overlay.call_count, 2)

    async def test_public_route_only_serves_public_contained_files(self) -> None:
        self.assertEqual(song_catalog.get_metadata().revision, "fixture")
        self.assertTrue(song_catalog.is_track_disabled(1))
        self.assertTrue(song_catalog.is_difficulty_disabled(102))
        self.assertEqual(song_catalog.get_beatmap_path(self.beatmap_name), self.beatmap_file)
        (self.songs / "assets" / "private-link").symlink_to(self.database)
        (self.songs / "assets" / "outside-link").symlink_to(self.directory / "outside")
        (self.directory / "outside").write_bytes(b"outside")
        (self.songs / "client" / "fake.db_").touch()
        (self.songs / "beatmaps" / "outside.json").symlink_to(self.directory / "outside")
        self.assertIsNone(song_catalog.get_beatmap_path("../catalog_meta.json"))
        self.assertIsNone(song_catalog.get_beatmap_path("outside.json"))
        denied = [
            "songs/live.db_",
            f"songs/beatmaps/{self.beatmap_name}",
            "songs/catalog_meta.json",
            "songs/assets_manifest.json",
            "manifest.json",
            "songs/assets/private-link",
            "songs/assets/outside-link",
            "songs/assets/../live.db_",
            "songs/client/fake.db_",
            f".previous-1/songs/{self.asset_path}",
            f"/songs/{self.asset_path}",
        ]
        transport = httpx.ASGITransport(app=app.core)
        async with httpx.AsyncClient(transport=transport, base_url="https://fixture.test") as client:
            for path in denied:
                with self.subTest(path=path):
                    self.assertIsNone(song_catalog.resolve_public_file(path))
                    response = await client.get(f"/game-assets/{path.replace('..', '%2E%2E')}")
                    self.assertEqual(response.status_code, 404)
            response = await client.get(f"/game-assets/songs/{self.asset_path}")
            self.assertEqual(response.content, self.asset_data)
            response = await client.get("/game-assets/songs/client/live_packages/1.zip")
            self.assertEqual(response.content, self.custom_zip.read_bytes())

    async def test_layered_songs_beatmaps_previews_and_audio_index(self) -> None:
        compiled = pathlib.Path(config.CONFIG_DATA.static_assets.compiled_dir)
        generation = compiled / "releases/second"
        songs = generation / "songs"
        songs.mkdir(parents=True)
        (songs / "live.db_").write_bytes(b"overlay database")
        (compiled / "current").symlink_to(generation, target_is_directory=True)
        self.assertEqual(song_catalog.get_live_db_path(), songs / "live.db_")
        self.assertEqual(song_catalog.get_beatmap_path(self.beatmap_name), self.beatmap_file)
        overlay_beatmap = songs / "beatmaps" / self.beatmap_name
        overlay_beatmap.parent.mkdir(parents=True)
        overlay_beatmap.write_text("[]")
        self.assertEqual(song_catalog.get_beatmap_path(self.beatmap_name), overlay_beatmap)
        overlay_beatmap.unlink()
        overlay_beatmap.symlink_to(self.directory / "outside")
        (self.directory / "outside").write_text("[]")
        self.assertEqual(song_catalog.get_beatmap_path(self.beatmap_name), self.beatmap_file)

        audio_key = "assets/sound/live/test.wav"
        (self.songs / "official_audio_index.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "base_url": "https://example.test/",
                    "entries": {
                        audio_key: {
                            "url": "https://example.test/audio.zip",
                            "member": "audio.wav",
                            "local_header_offset": 0,
                            "compressed_size": 1,
                            "uncompressed_size": 1,
                            "compress_type": 0,
                            "crc32": 0,
                        }
                    },
                }
            )
        )
        self.assertEqual(song_catalog.get_official_audio_index_entry(audio_key).member, "audio.wav")
        preview = self.current.resolve() / "previews"
        (preview / "images").mkdir(parents=True)
        (preview / "images/a.webp").write_bytes(b"webp")
        english = "en/assets/image/live/fixture.png"
        (preview / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "items": {
                        english: {
                            "file": "images/a.webp",
                            "content_type": "image/webp",
                            "size": 4,
                            "sha256": hashlib.sha256(b"webp").hexdigest(),
                        }
                    },
                }
            )
        )
        first = song_catalog.get_official_preview(english)
        self.assertIsNotNone(first)
        self.assertEqual(song_catalog.get_official_preview("assets/image/live/en/fixture.png"), first)
        self.assertEqual(song_catalog.get_official_preview("external/" + english), first)
        self.assertIsNone(song_catalog.get_official_preview("en/assets/image/live/../fixture.png"))

    async def test_song_manifest_declarations_fail_closed_and_allow_unrelated_modules(self) -> None:
        compiled = pathlib.Path(config.CONFIG_DATA.static_assets.compiled_dir)
        generation = compiled / "current"
        generation.mkdir(parents=True)
        manifest = generation / "manifest.json"
        backend = unittest.mock.Mock()
        backend.get_db_path.return_value = "legacy-live.db_"
        backend.get_server_version.return_value = (1, 0)
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            manifest.write_text(json.dumps({"modules": {"songs": {}}}))
            with self.assertRaises(song_catalog.SongCatalogError):
                download.get_db_path("live")
            backend.get_db_path.assert_not_called()

            manifest.write_text(json.dumps({"modules": {"units": {}}}))
            stat = manifest.stat()
            os.utime(manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            (generation / "units").mkdir()
            self.assertEqual(song_catalog.get_live_db_path(), self.database)

            self.songs.rename(self.songs.with_name("saved-songs"))
            base_manifest = self.songs.parent / "manifest.json"
            base_manifest.write_text(json.dumps({"modules": {"songs": {}}}))
            with self.assertRaises(song_catalog.SongCatalogError):
                download.get_db_path("live")
            backend.get_db_path.assert_not_called()

            base_manifest.write_text(json.dumps({"modules": {"units": {}}}))
            stat = base_manifest.stat()
            os.utime(base_manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            self.assertEqual(download.get_db_path("live"), "legacy-live.db_")
            backend.get_db_path.assert_called_once_with("live")

    async def test_song_manifest_symlinks_and_invalid_content_fail_closed(self) -> None:
        compiled = pathlib.Path(config.CONFIG_DATA.static_assets.compiled_dir)
        generation = compiled / "current"
        generation.mkdir(parents=True)
        target = self.directory / "manifest-target.json"
        target.write_text(json.dumps({"modules": {}}))
        cases = {
            "malformed JSON": "{",
            "missing modules": "{}",
            "invalid modules": '{"modules": []}',
            "invalid root": "[]",
            "symlink": None,
            "broken symlink": None,
        }
        for root in (generation, self.songs.parent):
            for failure, contents in cases.items():
                with self.subTest(layer=root.name, failure=failure):
                    manifest = root / "manifest.json"
                    if contents is None:
                        manifest.symlink_to(target if failure == "symlink" else self.directory / "missing.json")
                    else:
                        manifest.write_text(contents)
                    with self.assertRaises(ValueError):
                        song_catalog.module_root("songs")
                    with self.assertRaises(song_catalog.SongCatalogError):
                        song_catalog.get_live_db_path()
                    with self.assertRaises(unit_catalog.UnitCatalogError):
                        unit_catalog.get_bundle()
                    manifest.unlink()

        (generation / "songs").mkdir()
        (generation / "songs/live.db_").touch()
        (generation / "manifest.json").write_text("{}")
        with self.assertRaises(song_catalog.SongCatalogError):
            song_catalog.get_live_db_path()

    async def test_manifest_read_errors_are_wrapped_by_each_catalog(self) -> None:
        compiled = pathlib.Path(config.CONFIG_DATA.static_assets.compiled_dir)
        generation = compiled / "current"
        generation.mkdir(parents=True)
        (generation / "manifest.json").write_text(json.dumps({"modules": {}}))
        with unittest.mock.patch.object(song_catalog, "_manifest_modules", side_effect=OSError("read failed")):
            for loader, exception in (
                (song_catalog.get_live_db_path, song_catalog.SongCatalogError),
                (item_catalog.get_item_db_path, item_catalog.ItemCatalogError),
                (unit_catalog.get_bundle, unit_catalog.UnitCatalogError),
            ):
                with self.subTest(loader=loader.__name__), self.assertRaisesRegex(exception, "read failed"):
                    loader()

    async def test_unit_only_generation_preserves_other_layers_and_manifest_cache(self) -> None:
        compiled = pathlib.Path(config.CONFIG_DATA.static_assets.compiled_dir)
        generation = compiled / "releases/unit-only"
        (generation / "units").mkdir(parents=True)
        manifest = generation / "manifest.json"
        manifest.write_text(json.dumps({"modules": {"units": {}}}))
        (compiled / "current").symlink_to(generation, target_is_directory=True)
        staged = compiled / "staged-previews"
        staged.mkdir()
        base = self.songs.parent
        (base / "previews").mkdir()
        event_client = base / "events/client"
        event_client.mkdir(parents=True)
        (event_client / "package.zip").write_bytes(b"base event")

        song_catalog._manifest_modules.cache_clear()
        self.assertEqual(song_catalog.get_live_db_path(), self.database)
        self.assertEqual(song_catalog.get_live_db_path(), self.database)
        self.assertGreater(song_catalog._manifest_modules.cache_info().hits, 0)
        self.assertEqual(song_catalog.get_beatmap_path(self.beatmap_name), self.beatmap_file)
        self.assertEqual(song_catalog.preview_roots(), [staged, base / "previews"])
        self.assertEqual(config.event_directory().resolve(), (base / "events").resolve())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.core), base_url="https://test") as client:
            self.assertEqual((await client.get("/game-assets/events/client/package.zip")).content, b"base event")
            # Empty compiled/units fails active validation, whereas a corrupt live.db_ also returns 503.
            response = await client.get("/event-health")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["revision"], "unit-only")
            self.assertIn("UnitCatalogError", response.json()["error"])

        stat = manifest.stat()
        replacement = generation / "replacement.json"
        replacement.write_text(json.dumps({"modules": {"songs": {}}}))
        self.assertEqual(replacement.stat().st_size, stat.st_size)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(manifest)
        with self.assertRaises(song_catalog.SongCatalogError):
            song_catalog.get_live_db_path()

        manifest.write_text(json.dumps({"modules": {"events": {}}}))
        self.assertEqual(song_catalog.module_root("events"), generation / "events")

    async def test_medley_verification_prefers_layered_beatmap(self) -> None:
        setting = types.SimpleNamespace(
            live_track_id=5, difficulty=3, attribute_icon_id=1, notes_setting_asset=self.beatmap_name
        )
        payload = self.beatmap_file.read_bytes()
        song = {
            "live_setting_id": 12,
            "track_id": 5,
            "difficulty": 3,
            "attribute": 1,
            "chart_sha256": hashlib.sha256(payload).hexdigest(),
            "notes": len(self.notes),
        }
        adapter = gateway.NPPSGateway(types.SimpleNamespace())
        with unittest.mock.patch.object(
            gateway.live, "get_live_setting", unittest.mock.AsyncMock(return_value=setting)
        ):
            self.assertEqual((await adapter.verify_songs([song]))["12"], self.notes)
            self.beatmap_file.unlink()
            fallback = self.directory / "resources/beatmaps" / self.beatmap_name
            fallback.parent.mkdir(parents=True)
            fallback.write_bytes(payload)
            with unittest.mock.patch.object(config, "ROOT_DIR", str(self.directory)):
                self.assertEqual((await adapter.verify_songs([song]))["12"], self.notes)
            setting.notes_setting_asset = "../outside.json"
            with self.assertRaises(engine.MFError):
                await adapter.verify_songs([song])

    async def test_none_backend_accepts_any_active_database_without_update_zips(self) -> None:
        for active in ("live", "item", "unit"):
            with (
                self.subTest(active=active),
                unittest.mock.patch.object(download, "CURRENT_BACKEND", download.none_backend),
                unittest.mock.patch.object(
                    song_catalog, "get_live_db_path", return_value=self.database if active == "live" else None
                ),
                unittest.mock.patch.object(
                    item_catalog, "get_item_db_path", return_value=self.database if active == "item" else None
                ),
                unittest.mock.patch.object(
                    unit_catalog, "get_unit_db_path", return_value=self.database if active == "unit" else None
                ),
            ):
                self.assertEqual(
                    await download.get_update_files(self.request, idoltype.PlatformType.Android, (59, 3)), []
                )

    async def test_raw_file_precedence_preserves_request_order(self) -> None:
        def override(domain: str) -> song_catalog.AssetOverride:
            return song_catalog.AssetOverride(path=f"assets/{domain}.png", size=1, md5="0" * 32, sha256="0" * 64)

        event_name = "assets/image/event/published/" + "a" * 32 + "/banner.png.imag"
        event = dltype.BaseInfo(url="https://event.test/banner", size=1, checksums=dltype.Checksum())
        legacy = dltype.BaseInfo(url="https://legacy.test/file", size=1, checksums=dltype.Checksum())
        store = unittest.mock.Mock()
        store.raw_file.return_value = event
        backend = unittest.mock.Mock()
        backend.get_raw_files = unittest.mock.AsyncMock(return_value=[legacy])
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            unittest.mock.patch.object(download.event_presentation, "protocol_version", return_value=1),
            unittest.mock.patch.object(download.event_presentation, "get_store", return_value=store),
            unittest.mock.patch.object(score_match_delivery.store, "read_catalog", return_value={"releases": {}}),
            unittest.mock.patch.object(
                unit_catalog,
                "get_asset_override",
                side_effect=lambda name: override("unit") if name == "shared" else None,
            ),
            unittest.mock.patch.object(
                item_catalog,
                "get_asset_override",
                side_effect=lambda name: override("item") if name in ("shared", "item") else None,
            ),
            unittest.mock.patch.object(
                song_catalog,
                "get_asset_override",
                side_effect=lambda name: override("song") if name in ("shared", "item", "song") else None,
            ),
        ):
            files = ["shared", "item", "song", event_name, "legacy"]
            values = await download.get_raw_files(self.request, idoltype.PlatformType.Android, files)
        self.assertIn("/units/assets/unit.png", values[0].url)
        self.assertIn("/items/assets/item.png", values[1].url)
        self.assertIn("/songs/assets/song.png", values[2].url)
        self.assertEqual([value.url for value in values[3:]], [event.url, legacy.url])
        backend.get_raw_files.assert_awaited_once_with(self.request, idoltype.PlatformType.Android, ["legacy"])

    async def test_live_db_update_follows_backend_and_server_info_versions(self) -> None:
        database = b"fixture database"
        self.database.write_bytes(database)
        filename = f"live_db_{hashlib.sha256(database).hexdigest()[:8]}.zip"
        package = self.write_zip(f"client/update/{filename}", {"db/live/live.db_": database})
        self.write_zip("client/update/live_db_deadbeef.zip", {"db/live/live.db_": b"old"})
        self.assertEqual(song_catalog.get_live_db_update_package(), (package, package.stat().st_size))
        backend = unittest.mock.Mock()
        backend.get_server_version.return_value = (59, 4)
        backend.get_update_files = unittest.mock.AsyncMock(
            return_value=[
                dltype.UpdateInfo(
                    url="https://backend.test/update.zip", size=20, version="59.3", checksums=dltype.Checksum()
                )
            ]
        )
        context = unittest.mock.Mock(spec=session.SchoolIdolAuthParams, request=self.request)
        request = game_download.DownloadUpdateRequest(
            target_os="Android", install_version="59.4", external_version="59.3"
        )
        original_url_for = self.request.url_for
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            unittest.mock.patch.object(config, "inject_server_info", return_value=True),
            unittest.mock.patch.object(game_download.svinfo, "generate_server_info", return_value=("fixture", 30)),
            unittest.mock.patch.object(self.request, "url_for", wraps=self.request.url_for) as url_for,
        ):
            url_for.side_effect = lambda name, **params: (
                "https://fixture.test/server-info.zip" if name == "server_info" else original_url_for(name, **params)
            )
            result = (await game_download.download_update(context, request)).root
            backend.get_update_files.assert_awaited_once_with(self.request, idoltype.PlatformType.Android, (59, 3))
        self.assertEqual([item.version for item in result], ["59.3", "59.4", "59.4"])
        self.assertEqual(
            [item.url for item in result],
            [
                "https://backend.test/update.zip",
                "https://fixture.test/server-info.zip",
                f"https://fixture.test/game-assets/songs/client/update/{filename}",
            ],
        )
        self.assertEqual(result[-1].size, str(package.stat().st_size))

        request.external_version = "59.4"
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", download.none_backend),
            unittest.mock.patch.object(config, "inject_server_info", return_value=False),
        ):
            self.assertEqual((await game_download.download_update(context, request)).root, [result[-1]])

        package.unlink()
        self.assertIsNone(song_catalog.get_live_db_update_package())
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            unittest.mock.patch.object(config, "inject_server_info", return_value=False),
        ):
            self.assertEqual((await game_download.download_update(context, request)).root, result[:1])

    def test_asset_lookup_normalizes_client_paths_and_rejects_unsafe_targets(self) -> None:
        assets = {
            self.virtual_path: self.asset_path,
            "missing": "assets/missing.wav",
            "traversal": "assets/../live.db_",
            "outside": "assets/outside.wav",
            "client": "client/live_packages/1.zip",
        }
        (self.songs / "assets" / "outside.wav").symlink_to(self.database)
        self.write_asset_manifest(assets)
        override = song_catalog.get_asset_override(self.virtual_path)
        self.assertIsNotNone(override)
        windows_path = f"/external/{self.virtual_path}".replace("/", "\\")
        for path in (f"/external/{self.virtual_path}", windows_path):
            with self.subTest(path=path):
                self.assertEqual(song_catalog.get_asset_override(path), override)
        for name in ("missing", "traversal", "outside", "client", f"../{self.virtual_path}"):
            with self.subTest(name=name):
                self.assertIsNone(song_catalog.get_asset_override(name))

    def test_public_file_url_preserves_absolute_prefix_and_encodes_path(self) -> None:
        for prefix in ("https://cdn.test/release", "https://cdn.test/release/"):
            with (
                self.subTest(prefix=prefix),
                unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "public_asset_base_url", prefix),
            ):
                self.assertEqual(
                    song_catalog.public_file_url(self.request, "songs/assets/chart preview.wav"),
                    "https://cdn.test/release/songs/assets/chart%20preview.wav",
                )

    async def test_raw_override_and_live_package_preserve_backend_contract(self) -> None:
        platform = idoltype.PlatformType.Android
        first = dltype.BaseInfo(url="https://backend.test/first", size=10, checksums=dltype.Checksum())
        second = dltype.BaseInfo(url="https://backend.test/second", size=20, checksums=dltype.Checksum())
        backend = unittest.mock.Mock()
        backend.get_raw_files = unittest.mock.AsyncMock(return_value=[first, second])
        backend.get_single_package = unittest.mock.AsyncMock(return_value=[first])
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "public_asset_base_url", "/cdn/files"),
        ):
            links = await download.get_raw_files(
                self.request,
                platform,
                [
                    "first",
                    f"external//{self.virtual_path}",
                    "second",
                    self.virtual_path,
                ],
            )
            backend.get_raw_files.assert_awaited_once_with(self.request, platform, ["first", "second"])
            self.assertEqual(links[::2], [first, second])
            self.assertEqual(links[1], links[3])
            self.assertEqual(links[1].url, f"https://fixture.test/cdn/files/songs/{self.asset_path}")
            self.assertEqual(links[1].size, len(self.asset_data))
            self.assertEqual(links[1].checksums, dltype.Checksum(md5=self.asset_md5, sha256=self.asset_sha256))

            custom = await download.get_single_package(self.request, platform, dltype.DownloadPackageType.LIVE, 1)
            self.assertEqual(custom[0].url, "https://fixture.test/cdn/files/songs/client/live_packages/1.zip")
            self.assertEqual(custom[0].size, self.custom_zip.stat().st_size)
            self.assertEqual(custom[0].checksums.sha256, hashlib.sha256(self.custom_zip.read_bytes()).hexdigest())
            backend.get_single_package.assert_not_awaited()
            self.assertEqual(await download.get_single_package(self.request, platform, 1, 999), [first])
            self.assertEqual(await download.get_single_package(self.request, platform, 2, 1), [first])
            self.assertEqual(
                backend.get_single_package.await_args_list,
                [
                    unittest.mock.call(self.request, platform, 1, 999),
                    unittest.mock.call(self.request, platform, 2, 1),
                ],
            )

    async def prepare_live_db(self) -> session.SchoolIdolUserParams:
        live_engine = sqlalchemy.ext.asyncio.create_async_engine(f"sqlite+aiosqlite:///{self.database}")
        main_engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{self.directory / 'main.sqlite3'}"
        )
        self.addAsyncCleanup(live_engine.dispose)
        self.addAsyncCleanup(main_engine.dispose)
        self.enterContext(
            unittest.mock.patch.object(
                master, "get_sessionmaker", return_value=sqlalchemy.ext.asyncio.async_sessionmaker(live_engine)
            )
        )
        self.enterContext(
            unittest.mock.patch.object(main, "sessionmaker", sqlalchemy.ext.asyncio.async_sessionmaker(main_engine))
        )
        async with live_engine.begin() as db:
            await db.run_sync(master.LiveSetting.metadata.create_all)
        async with main_engine.begin() as db:
            await db.run_sync(main.User.metadata.create_all)

        context = session.SchoolIdolUserParams(
            self.request,
            fastapi.BackgroundTasks(),
            f"consumerKey={config.get_consumer_key()}",
            "59.4",
            idoltype.Language.en,
            idoltype.PlatformType.Android,
        )
        self.addAsyncCleanup(context.db.cleanup)
        self.addAsyncCleanup(context.db.rollback)
        player = main.User(name="Fixture")
        context.db.main.add(player)
        await context.db.main.flush()
        context.token = session.TokenData(user_id=player.id, client_key=b"", server_key=b"")
        for track in (1, 2, 3):
            context.db.main.add(main.NormalLiveUnlock(user_id=player.id, live_track_id=track))
            for group in (1, 2, 3):
                chart = group * 100 + track
                setting = {
                    column.name: 0 if isinstance(column.type, sqlalchemy.Integer) else ""
                    for column in master.LiveSetting.__table__.columns
                    if not column.nullable
                }
                context.db.live.add(
                    master.LiveSetting(
                        **(
                            setting
                            | {
                                "live_setting_id": chart,
                                "live_track_id": track,
                                "difficulty": 6 if group == 3 else 1,
                                "attribute_icon_id": 1,
                                "notes_setting_asset": self.beatmap_name,
                            }
                        )
                    )
                )
                entry = {
                    "live_difficulty_id": chart,
                    "live_setting_id": chart,
                    "capital_type": 1,
                    "capital_value": 5,
                    "c_rank_complete": 1,
                    "b_rank_complete": 2,
                    "a_rank_complete": 3,
                    "s_rank_complete": 4,
                }
                context.db.live.add(
                    master.NormalLive(**entry, default_unlocked_flag=1)
                    if group == 1
                    else master.SpecialLive(
                        **entry, exclude_clear_count_flag=0, exclude_effort_point_flag=0, exclude_live_bonus_flag=0
                    )
                )
        context.db.main.add(
            main.LiveClear(
                user_id=player.id,
                live_difficulty_id=101,
                difficulty=1,
                hi_score=1234,
                hi_combo_cnt=10,
                clear_cnt=1,
            )
        )
        await context.db.main.flush()
        await context.db.live.flush()
        return context

    async def test_live_visibility_start_rejection_and_history(self) -> None:
        context = await self.prepare_live_db()
        event_rule = {
            "start": "2026-12-10 00:00:00",
            "end": "2026-12-11 00:00:00",
            "songs": [{"id": 400 + track, "setting_id": 100 + track, "cost": 5} for track in (1, 2, 3)],
        }
        with (
            unittest.mock.patch.object(live.marathon, "enabled", return_value=False),
            unittest.mock.patch.object(live.marathon, "visible_period", return_value=({"id": 1}, event_rule)),
            unittest.mock.patch.object(live.marathon, "period", return_value=({"id": 1}, event_rule)),
            unittest.mock.patch.object(live.marathon, "active_period", return_value=True),
            unittest.mock.patch.object(live.marathon, "reserved_song", return_value=False),
            unittest.mock.patch.object(game_live.delivery, "listings", return_value=[]),
            unittest.mock.patch.object(
                live, "get_special_live_rotation_difficulty_id", return_value={1: 201, 2: 202, 3: 203}
            ),
        ):
            status = await game_live.live_livestatus(context)
            for items, expected in (
                (status.normal_live_status_list, [103]),
                (status.special_live_status_list, [203]),
                (status.training_live_status_list, [303]),
                (status.marathon_live_status_list, [403]),
            ):
                self.assertEqual([item.live_difficulty_id for item in items], expected)
            schedule = await game_live.live_schedule(context)
            self.assertEqual([item.live_difficulty_id for item in schedule.live_list], [203, 403])

            with unittest.mock.patch.object(game_live, "play_live") as start:
                for chart in (101, 102):
                    with self.subTest(chart=chart), self.assertRaises(error.IdolError) as failure:
                        await game_live.live_play(
                            context,
                            game_live.LivePlayRequest(
                                live_difficulty_id=chart,
                                party_user_id=1,
                                unit_deck_id=1,
                                lp_factor=1,
                                is_training=False,
                            ),
                        )
                    self.assertEqual(failure.exception.error_code, error.ERROR_CODE_LIVE_NOT_FOUND)
                start.assert_not_awaited()

            settings = await live.get_live_setting_from_difficulty_id(context, 101)
            self.assertIsNotNone(settings)
            info = await live.get_live_info(context, 101, settings)
            self.assertEqual(info.notes_list[0].timing_sec, 2)
            player = await context.db.main.get(main.User, context.token.user_id)
            clear = await live.get_live_clear_data(context, player, 101)
            self.assertEqual(clear.hi_score, 1234)

            with unittest.mock.patch.object(
                rlive.secrets.SystemRandom, "shuffle", side_effect=lambda values: values.sort()
            ):
                chart, _ = await rlive.select_chart(context, rlive.Draw(difficulty=1, attribute=1, lp_factor=1))
                self.assertEqual(chart, 103)
                self.write_catalog([1, 3], [102, 202, 302, 402])
                with self.assertRaises(error.IdolError) as failure:
                    await rlive.select_chart(context, rlive.Draw(difficulty=1, attribute=1, lp_factor=1))
                self.assertEqual(failure.exception.error_code, error.ERROR_CODE_LIVE_NOT_FOUND)

    async def test_disabled_party_list_and_training_start_fail_before_preparation(self) -> None:
        context = await self.prepare_live_db()
        with (
            unittest.mock.patch.object(live.marathon, "enabled", return_value=True),
            unittest.mock.patch.object(live.marathon, "reserved_song", return_value=False),
            unittest.mock.patch.object(live.marathon, "prepare_party") as prepare_party,
            unittest.mock.patch.object(game_live, "build_party_list") as build_party,
            unittest.mock.patch.object(live.marathon, "play") as start,
        ):
            for chart, is_training in ((101, False), (102, False), (301, True), (302, True)):
                with self.subTest(chart=chart), self.assertRaises(error.IdolError) as failure:
                    await game_live.live_partylist(
                        context,
                        game_live.LivePartyListRequest(live_difficulty_id=chart, is_training=is_training, lp_factor=1),
                    )
                self.assertEqual(failure.exception.error_code, error.ERROR_CODE_LIVE_NOT_FOUND)
            for chart in (301, 302):
                with self.subTest(chart=chart), self.assertRaises(error.IdolError) as failure:
                    await game_live.live_play(
                        context,
                        game_live.LivePlayRequest(
                            live_difficulty_id=chart, is_training=True, lp_factor=1, party_user_id=1, unit_deck_id=1
                        ),
                    )
                self.assertEqual(failure.exception.error_code, error.ERROR_CODE_LIVE_NOT_FOUND)
            prepare_party.assert_not_awaited()
            build_party.assert_not_awaited()
            start.assert_not_awaited()

    async def test_track_status_helpers_filter_disabled_tracks_and_difficulties(self) -> None:
        context = await self.prepare_live_db()
        player = await context.db.main.get(main.User, context.token.user_id)
        self.assertIsNotNone(player)
        with unittest.mock.patch.object(live.marathon, "enabled", return_value=False):
            for track, normal, training in ((1, [], []), (2, [], []), (3, [103], [303])):
                with self.subTest(track=track):
                    normal_status = await live.get_normal_live_clear_status_of_track(context, player, track)
                    training_status = await live.get_training_live_clear_status_of_track(context, player, track)
                    self.assertEqual([item.live_difficulty_id for item in normal_status], normal)
                    self.assertEqual([item.live_difficulty_id for item in training_status], training)

    async def test_random_live_lot_replaces_cached_draw_after_chart_is_disabled(self) -> None:
        context = await self.prepare_live_db()
        draw_request = rlive.Draw(difficulty=1, attribute=1, lp_factor=1)
        with (
            unittest.mock.patch.object(config.CONFIG_DATA.gameplay, "random_live_rotation_anchor", None),
            unittest.mock.patch.object(live.marathon, "enabled", return_value=False),
            unittest.mock.patch.object(live.marathon, "reserved_song", return_value=False),
            unittest.mock.patch.object(live, "get_special_live_rotation_difficulty_id", return_value={1: 203}),
            unittest.mock.patch.object(
                rlive.secrets.SystemRandom, "shuffle", side_effect=lambda candidates: candidates.sort()
            ),
            unittest.mock.patch.object(
                game_live,
                "build_party_list",
                return_value=game_live.LivePartyListResponse(party_list=[], training_energy=1, training_energy_max=1),
            ),
        ):
            initial = await rlive.lot(context, draw_request)
            self.assertEqual(initial.live_info.live_difficulty_id, 103)
            cached = await rlive.lot(context, draw_request)
            self.assertEqual(cached.token, initial.token)

            self.write_catalog([1], [102, 103, 202, 302, 402])
            replacement = await rlive.lot(context, draw_request)
            self.assertEqual(replacement.live_info.live_difficulty_id, 203)
            self.assertNotEqual(replacement.token, initial.token)
            stored = await context.db.main.get(main.DestinyRandomLive, context.token.user_id)
            self.assertIsNotNone(stored)
            self.assertEqual((stored.chart_id, stored.token), (203, replacement.token))

    async def test_event_health_and_hot_switch_caches(self) -> None:
        import sqlite3
        from npps4.system import event_charts, event_song_goal

        with sqlite3.connect(self.database) as connection:
            connection.execute("CREATE TABLE meta (id INTEGER PRIMARY KEY)")
            connection.commit()

        compiled = pathlib.Path(config.CONFIG_DATA.static_assets.compiled_dir)
        first = compiled / "releases/first"
        second = compiled / "releases/second"
        for release, reward_id, amount in ((first, 1, 100), (second, 2, 200)):
            events_dir = release / "events"
            revisions_dir = events_dir / "event-extra-charts/revisions"
            revisions_dir.mkdir(parents=True)
            goals = {
                "schema_version": 1,
                "songs": {
                    "101": {
                        "setting_id": 101,
                        "goals": [
                            {
                                "live_goal_type": goal_type,
                                "rank": rank,
                                "live_goal_reward_id": reward_id * 100 + goal_type * 10 + rank,
                                "add_type": 3001,
                                "item_id": 3,
                                "amount": amount,
                                "item_category_id": 3,
                            }
                            for goal_type in (1, 2, 3)
                            for rank in (1, 2, 3, 4)
                        ],
                    }
                },
            }
            (events_dir / "event_song_goals.json").write_text(json.dumps(goals), encoding="utf-8")
            extra_doc = {
                "schema_version": 1,
                "rule_origin": "private-server-extension",
                "period_key": "p1",
                "event_id": 1,
                "songs": [{"id": 90001, "setting_id": 101, "cost": amount, "base_point": 60}],
            }
            canonical = json.dumps(extra_doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            stem = hashlib.sha256(canonical).hexdigest()[:32]
            (revisions_dir / f"{stem}.json").write_bytes(canonical)
            (events_dir / "schedule.json").write_text(json.dumps({"schema_version": 1, "events": []}), encoding="utf-8")

        link = compiled / "current"
        link.symlink_to(first, target_is_directory=True)
        event_song_goal.load_catalog.cache_clear()
        event_charts._cached_revisions.clear()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.core), base_url="https://test") as client:
            self.assertEqual((await client.get("/event-health")).status_code, 200)
            self.assertEqual(event_song_goal.definition({"id": 101, "setting_id": 101})["goals"][0]["amount"], 100)
            available, _ = event_charts.revisions([{"songs": []}])
            self.assertEqual(next(iter(available.values()))["songs"][0]["cost"], 100)

            swap = compiled / "next"
            swap.symlink_to(second, target_is_directory=True)
            swap.replace(link)
            self.assertEqual((await client.get("/event-health")).status_code, 200)
            self.assertEqual(event_song_goal.definition({"id": 101, "setting_id": 101})["goals"][0]["amount"], 200)
            available, _ = event_charts.revisions([{"songs": []}])
            self.assertEqual(next(iter(available.values()))["songs"][0]["cost"], 200)

            third = compiled / "releases/third"
            (third / "events").mkdir(parents=True)
            (third / "events/schedule.json").write_text("{invalid", encoding="utf-8")
            swap = compiled / "next"
            swap.symlink_to(third, target_is_directory=True)
            swap.replace(link)
            bad = await client.get("/event-health")
            self.assertEqual(bad.status_code, 503)
            self.assertEqual(bad.json()["revision"], "third")
            self.assertIn("error", bad.json())

            fourth = compiled / "releases/fourth"
            (fourth / "events").mkdir(parents=True)
            (fourth / "events/schedule.json").write_text(
                json.dumps({"schema_version": 1, "events": []}), encoding="utf-8"
            )
            songs_dir = fourth / "songs"
            songs_dir.mkdir()
            (songs_dir / "live.db_").write_bytes(b"not a sqlite database")
            swap = compiled / "next"
            swap.symlink_to(fourth, target_is_directory=True)
            swap.replace(link)
            bad_db = await client.get("/event-health")
            self.assertEqual(bad_db.status_code, 503)
            self.assertEqual(bad_db.json()["revision"], "fourth")
            self.assertIn("SongCatalogError", bad_db.json()["error"])
