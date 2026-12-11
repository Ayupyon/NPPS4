import hashlib
import json
import pathlib
import tempfile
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
from npps4.system import beatmap, live, song_catalog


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
                config.CONFIG_DATA, "static_assets", config_data.StaticAssets(dir=str(self.current))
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
            '[static_assets]\ndir = "configured"\npublic_asset_base_url = "/game-assets"\n'
            'preview_audio_cache_dir = "preview-cache"\npreview_audio_cache_max_mb = 0\n'
            '[static_assets.github]\nrepo = "example/assets"\nbranch = "preview"\n'
            'token_env = "OPTIONAL_TOKEN"\nsync_trigger_file = "/runtime/trigger"\n'
        )
        self.assertEqual(
            TomlSettings().static_assets.model_dump(),
            {
                "dir": "configured",
                "public_asset_base_url": "/game-assets",
                "preview_audio_cache_dir": "preview-cache",
                "preview_audio_cache_max_mb": 0,
                "github": {
                    "repo": "example/assets",
                    "branch": "preview",
                    "token_env": "OPTIONAL_TOKEN",
                    "sync_trigger_file": "/runtime/trigger",
                },
            },
        )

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
            for directory in (str(self.current), ""):
                with (
                    self.subTest(directory=directory),
                    unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "dir", directory),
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
            unittest.mock.patch.object(master, "sessionmaker", sqlalchemy.ext.asyncio.async_sessionmaker(live_engine))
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
