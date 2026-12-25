"""Runtime item catalog, client delivery, previews and legacy fallback tests."""

import base64
import contextlib
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import types
import unittest
import unittest.mock
import zipfile

import fastapi
import httpx
import sqlalchemy

from npps4 import idoltype
from npps4.app import app
from npps4.config import config
from npps4.db import item as item_db
from npps4.db import live as live_db
from npps4.download import dltype, download
from npps4.game import download as game_download
from npps4.idol import session
from npps4.system import item_catalog, song_catalog

from tests import item_bundle_fixtures


class ItemCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.release = self.root / "releases/first"
        self.items = self.release / "items"
        self.items.mkdir(parents=True)
        self.current = self.root / "current"
        self.current.symlink_to(self.release, target_is_directory=True)
        self.enterContext(unittest.mock.patch.object(config, "get_base_assets_directory", return_value=self.current))
        self.database = self.items / "item.db_"
        self.db_package = item_bundle_fixtures.create_bundle(self.items)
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

    def write_metadata(self, directory: pathlib.Path, changes: dict) -> None:
        value = {
            "schema_version": 1,
            "base_client_version": "59.4",
            "revision": "fixture",
            "built_at": "fixed",
            "documents": item_bundle_fixtures.metadata(directory / "item.db_")["documents"],
        } | changes
        (directory / "catalog_meta.json").write_text(json.dumps(value))

    def write_zip(self, name: str, contents: dict[str, bytes]) -> pathlib.Path:
        path = self.items / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for virtual, content in contents.items():
                archive.writestr(virtual, content)
        return path

    def install_png(self):
        content = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII="
        )
        self.virtual = item_bundle_fixtures.ICON
        self.asset_package, path = item_bundle_fixtures.install_asset(self.items, content)
        return content, path

    async def test_installed_database_overrides_backend_and_only_absence_falls_back(self):
        backend = unittest.mock.Mock()
        backend.get_db_path.return_value = "legacy-item.db_"
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            self.assertEqual(download.get_db_path("item"), self.database.as_posix())
            backend.get_db_path.assert_not_called()
            self.database.unlink()
            with self.assertRaises(item_catalog.ItemCatalogError):
                download.get_db_path("item")
            shutil.rmtree(self.items)
            self.assertEqual(download.get_db_path("item"), "legacy-item.db_")
            backend.get_db_path.assert_called_once_with("item")
        self.assertIsNone(item_catalog.get_item_db_path())
        self.assertEqual(item_catalog.get_update_packages(), [])

    async def test_layered_items_prefer_compiled_and_restore_zip_free_base(self):
        self.db_package.unlink()
        compiled = self.root / "compiled"
        generation = compiled / "releases/generation"
        overlay = generation / "items"
        item_bundle_fixtures.create_bundle(overlay)
        with unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=compiled):
            self.assertEqual(item_catalog.get_item_db_path(), self.database)
            self.assertEqual(item_catalog.get_update_packages(), [])
            (compiled / "current").symlink_to(generation, target_is_directory=True)
            self.assertEqual(item_catalog.get_item_db_path(), overlay / "item.db_")
            self.assertIsNotNone(item_catalog.get_item_db_update_package())
            package = next((overlay / "client/update").glob("item_db_*.zip"))
            package.unlink()
            with self.assertRaises(item_catalog.ItemCatalogError):
                item_catalog.get_item_db_path()
            (compiled / "current").unlink()
            self.assertEqual(item_catalog.get_item_db_path(), self.database)
            (compiled / "current").symlink_to(self.release, target_is_directory=True)
            with self.assertRaises(item_catalog.ItemCatalogError):
                item_catalog.get_item_db_path()
            (compiled / "current").unlink()

    async def test_item_manifest_declarations_fail_closed_and_allow_unrelated_modules(self):
        compiled = self.root / "compiled"
        generation = compiled / "current"
        generation.mkdir(parents=True)
        manifest = generation / "manifest.json"
        backend = unittest.mock.Mock()
        backend.get_db_path.return_value = "legacy-item.db_"
        with (
            unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=compiled),
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
        ):
            manifest.write_text(json.dumps({"modules": {"items": {}}}))
            with self.assertRaises(item_catalog.ItemCatalogError):
                download.get_db_path("item")
            backend.get_db_path.assert_not_called()

            manifest.write_text(json.dumps({"modules": {"units": {}}}))
            (generation / "units").mkdir()
            self.assertEqual(item_catalog.get_item_db_path(), self.database)

            self.items.rename(self.release / "saved-items")
            base_manifest = self.release / "manifest.json"
            base_manifest.write_text(json.dumps({"modules": {"items": {}}}))
            with self.assertRaises(item_catalog.ItemCatalogError):
                download.get_db_path("item")
            backend.get_db_path.assert_not_called()

            base_manifest.write_text(json.dumps({"modules": {"units": {}}}))
            self.assertEqual(download.get_db_path("item"), "legacy-item.db_")
            backend.get_db_path.assert_called_once_with("item")

    async def test_item_manifest_symlinks_and_invalid_content_fail_closed(self):
        compiled = self.root / "compiled"
        generation = compiled / "current"
        generation.mkdir(parents=True)
        target = self.root / "manifest-target.json"
        target.write_text(json.dumps({"modules": {}}))
        cases = {
            "malformed JSON": "{",
            "missing modules": "{}",
            "invalid modules": '{"modules": []}',
            "invalid root": "[]",
            "symlink": None,
            "broken symlink": None,
        }
        with unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=compiled):
            for root in (generation, self.release):
                for failure, contents in cases.items():
                    with self.subTest(layer=root.name, failure=failure):
                        manifest = root / "manifest.json"
                        if contents is None:
                            manifest.symlink_to(target if failure == "symlink" else self.root / "missing.json")
                        else:
                            manifest.write_text(contents)
                        with self.assertRaises(item_catalog.ItemCatalogError):
                            item_catalog.get_item_db_path()
                        manifest.unlink()

            item_bundle_fixtures.create_bundle(generation / "items")
            (generation / "manifest.json").write_text("{}")
            with self.assertRaises(item_catalog.ItemCatalogError):
                item_catalog.get_item_db_path()

    async def test_item_and_live_sessions_follow_generation_and_base(self):
        compiled = self.root / "compiled"

        def add_song_database(root: pathlib.Path, name: str) -> None:
            songs = root / "songs"
            songs.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(songs / "live.db_")) as database, database:
                database.execute("CREATE TABLE marker (value TEXT)")
                database.execute("INSERT INTO marker VALUES (?)", (name,))

        add_song_database(self.release, "base")
        generations = []
        for name in ("first", "second"):
            generation = compiled / "releases" / name
            items = generation / "items"
            package = item_bundle_fixtures.create_bundle(items)
            with contextlib.closing(sqlite3.connect(items / "item.db_")) as database, database:
                database.execute("UPDATE kg_item_m SET name = ? WHERE item_id = 2", (name,))
            (items / "catalog_meta.json").write_bytes(
                item_bundle_fixtures.encoded(item_bundle_fixtures.metadata(items / "item.db_"))
            )
            package.unlink()
            item_bundle_fixtures.seal_database(items)
            add_song_database(generation, name)
            generations.append(generation)

        async def read_value(module: types.ModuleType, statement: str) -> str:
            async with module.get_session() as session:
                return await session.scalar(sqlalchemy.text(statement))

        item_query = "SELECT name FROM kg_item_m WHERE item_id = 2"
        live_query = "SELECT value FROM marker"
        with unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=compiled):
            (compiled / "current").symlink_to(generations[0], target_is_directory=True)
            async with item_db.get_session() as old_item, live_db.get_session() as old_live:
                self.assertEqual(await old_item.scalar(sqlalchemy.text(item_query)), "first")
                self.assertEqual(await old_live.scalar(sqlalchemy.text(live_query)), "first")
                next_link = compiled / "next"
                next_link.symlink_to(generations[1], target_is_directory=True)
                next_link.replace(compiled / "current")
                self.assertEqual(await read_value(item_db, item_query), "second")
                self.assertEqual(await read_value(live_db, live_query), "second")
                self.assertEqual(await old_item.scalar(sqlalchemy.text(item_query)), "first")
                self.assertEqual(await old_live.scalar(sqlalchemy.text(live_query)), "first")
            (compiled / "current").unlink()
            self.assertEqual(await read_value(item_db, item_query), "Currency 2")
            self.assertEqual(await read_value(live_db, live_query), "base")

    async def test_layered_previews_and_inode_cache_invalidation(self):
        compiled = self.root / "compiled"
        generation = compiled / "releases/generation"
        generation.mkdir(parents=True)
        (compiled / "current").symlink_to(generation, target_is_directory=True)
        roots = [compiled / "staged-previews", generation / "previews", self.release / "previews"]
        key = "assets/image/item/official.png"

        def write_preview(root: pathlib.Path, image: str) -> pathlib.Path:
            (root / "images").mkdir(parents=True, exist_ok=True)
            (root / f"images/{image}.webp").write_bytes(image.encode())
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "items": {
                            key: {
                                "file": f"images/{image}.webp",
                                "content_type": "image/webp",
                                "size": len(image),
                                "sha256": hashlib.sha256(image.encode()).hexdigest(),
                            }
                        },
                    }
                )
            )
            return manifest

        write_preview(roots[2], "base")
        write_preview(roots[1], "live")
        staged_manifest = write_preview(roots[0], "old0")
        with unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=compiled):
            song_catalog._read_model.cache_clear()
            self.assertEqual(item_catalog.get_official_preview(key).path.read_bytes(), b"old0")
            self.assertEqual(item_catalog.get_official_preview(key).path.read_bytes(), b"old0")
            self.assertGreater(song_catalog._read_model.cache_info().hits, 0)
            (roots[0] / "images/old0.webp").write_bytes(b"bad0")
            self.assertEqual(item_catalog.get_official_preview(key).path.read_bytes(), b"live")
            (roots[0] / "images/old0.webp").write_bytes(b"old0")
            stat = staged_manifest.stat()
            replacement = write_preview(self.root / "replacement", "new0")
            os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            (roots[0] / "images/new0.webp").write_bytes(b"new0")
            replacement.replace(staged_manifest)
            self.assertEqual(item_catalog.get_official_preview(key).path.read_bytes(), b"new0")
            staged_manifest.unlink()
            self.assertEqual(item_catalog.get_official_preview(key).path.read_bytes(), b"live")
            (roots[1] / "manifest.json").unlink()
            self.assertEqual(item_catalog.get_official_preview(key).path.read_bytes(), b"base")

    async def test_database_and_asset_packages_match_content_hashes(self):
        self.assertEqual(item_catalog.get_update_packages(), [(self.db_package, self.db_package.stat().st_size)])
        self.install_png()
        self.assertEqual(
            item_catalog.get_item_assets_update_package(), (self.asset_package, self.asset_package.stat().st_size)
        )
        self.db_package.rename(self.db_package.with_name("item_db_deadbeef.zip"))
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_item_db_update_package()
        self.asset_package.unlink()
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_item_assets_update_package()

    async def test_base_item_assets_require_their_package_without_a_database_package(self):
        self.install_png()
        self.db_package.unlink()
        self.assertEqual(item_catalog.get_item_db_path(), self.database)
        self.assertEqual(item_catalog.get_update_packages(), [(self.asset_package, self.asset_package.stat().st_size)])
        self.asset_package.unlink()
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_item_db_path()

    async def test_update_endpoint_appends_both_item_packages(self):
        self.install_png()
        backend = unittest.mock.Mock()
        backend.get_server_version.return_value = (59, 4)
        backend.get_update_files = unittest.mock.AsyncMock(return_value=[])
        context = unittest.mock.Mock(spec=session.SchoolIdolAuthParams, request=self.request)
        request = game_download.DownloadUpdateRequest(
            target_os="Android", install_version="59.4", external_version="59.3"
        )
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend), unittest.mock.patch.object(
            config, "inject_server_info", return_value=False
        ):
            result = (await game_download.download_update(context, request)).root
        self.assertEqual(
            [value.url for value in result],
            [
                f"https://fixture.test/game-assets/items/client/update/{path.name}"
                for path in (self.db_package, self.asset_package)
            ],
        )
        self.assertEqual([value.version for value in result], ["59.4", "59.4"])
        self.assertEqual(
            [value.size for value in result],
            [str(path.stat().st_size) for path in (self.db_package, self.asset_package)],
        )
        with unittest.mock.patch.object(
            config, "get_static_assets_public_base_url", return_value="https://cdn.test/catalog"
        ):
            self.assertEqual(
                item_catalog.public_file_url(self.request, "items/client/update/a.zip"),
                "https://cdn.test/catalog/items/client/update/a.zip",
            )

    async def test_public_files_and_raw_overrides_are_contained(self):
        content, path = self.install_png()
        backend = unittest.mock.Mock()
        backend.get_raw_files = unittest.mock.AsyncMock(
            return_value=[dltype.BaseInfo(url="https://legacy.test/x", size=2, checksums=dltype.Checksum())]
        )
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend), unittest.mock.patch.object(
            download.event_presentation, "protocol_version", return_value=None
        ):
            values = await download.get_raw_files(
                self.request, idoltype.PlatformType.Android, [self.virtual, "legacy.png"]
            )
        self.assertIn("/items/assets/", values[0].url)
        self.assertEqual(values[1].url, "https://legacy.test/x")
        backend.get_raw_files.assert_awaited_once_with(self.request, idoltype.PlatformType.Android, ["legacy.png"])
        (self.items / "assets/private.png").symlink_to(self.database)
        for virtual in (
            "items/item.db_",
            "items/catalog_meta.json",
            "items/assets_manifest.json",
            "items/assets/../item.db_",
            "items/assets/private.png",
            "items/client/item.db_",
            "../items/assets/a.png",
            "/items/assets/a.png",
        ):
            self.assertIsNone(item_catalog.resolve_public_file(virtual), virtual)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.core), base_url="https://fixture.test"
        ) as client:
            response = await client.get(f"/game-assets/items/{path}")
            self.assertEqual(response.content, content)
            self.assertEqual((await client.get("/game-assets/items/item.db_")).status_code, 404)

    async def test_preview_resolution_and_symlink_rejection(self):
        previews = self.release / "previews"
        (previews / "images").mkdir(parents=True)
        payload = b"RIFFwebp"
        image = previews / "images/a.webp"
        image.write_bytes(payload)
        manifest = {
            "schema_version": 1,
            "items": {
                "assets/image/item/official.png": {
                    "file": "images/a.webp",
                    "content_type": "image/webp",
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            },
        }
        (previews / "manifest.json").write_text(json.dumps(manifest))
        preview = item_catalog.get_official_preview("assets/image/item/official.png")
        self.assertEqual(preview.path, image)
        self.assertIsNone(item_catalog.get_official_preview("../images/a.webp"))
        image.unlink()
        image.symlink_to(self.database)
        self.assertIsNone(item_catalog.get_official_preview("assets/image/item/official.png"))
        self.database.unlink()
        self.database.symlink_to(self.root / "outside.db_")
        (self.root / "outside.db_").write_bytes(b"private")
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_item_db_path()

    async def test_metadata_follows_atomic_release_switch_and_invalid_sidecar(self):
        self.write_metadata(self.items, {"revision": "one"})
        self.assertEqual(item_catalog.get_metadata().revision, "one")
        other = self.root / "releases/second"
        (other / "items").mkdir(parents=True)
        shutil.copyfile(self.database, other / "items/item.db_")
        (other / "items/client/update").mkdir(parents=True)
        shutil.copyfile(self.db_package, other / "items/client/update" / self.db_package.name)
        self.write_metadata(other / "items", {"revision": "two"})
        shutil.copyfile(self.items / "assets_manifest.json", other / "items/assets_manifest.json")
        temporary = self.root / "next"
        temporary.symlink_to(other, target_is_directory=True)
        temporary.replace(self.current)
        self.assertEqual(item_catalog.get_metadata().revision, "two")
        (other / "items/catalog_meta.json").write_text("invalid")
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_metadata()

    async def test_invalid_or_incomplete_bundles_fail_closed(self):
        original_database = self.database.read_bytes()
        original_metadata = (self.items / "catalog_meta.json").read_bytes()
        original_package = self.db_package.read_bytes()
        incomplete = self.root / "missing-table.db"
        with contextlib.closing(sqlite3.connect(incomplete)) as database, database:
            database.execute("CREATE TABLE kg_item_m (item_id INTEGER)")
        for failure in (
            "empty",
            "truncated",
            "corrupt",
            "missing table",
            "missing database",
            "missing metadata",
            "bad metadata",
            "incomplete metadata",
            "missing package",
            "bad package",
            "wrong payload",
        ):
            with self.subTest(failure=failure):
                self.database.write_bytes(original_database)
                (self.items / "catalog_meta.json").write_bytes(original_metadata)
                for package in (self.items / "client/update").glob("*.zip"):
                    package.unlink()
                self.db_package.write_bytes(original_package)
                if failure in ("empty", "truncated", "corrupt", "missing table"):
                    content = {
                        "empty": b"",
                        "truncated": original_database[:100],
                        "corrupt": b"corrupt SQLite",
                        "missing table": incomplete.read_bytes(),
                    }[failure]
                    self.database.write_bytes(content)
                    self.write_zip(
                        f"client/update/item_db_{hashlib.sha256(content).hexdigest()[:8]}.zip",
                        {"db/item/item.db_": content},
                    )
                elif failure == "missing database":
                    self.database.unlink()
                elif failure == "missing metadata":
                    (self.items / "catalog_meta.json").unlink()
                elif failure in ("bad metadata", "incomplete metadata"):
                    (self.items / "catalog_meta.json").write_bytes(b"not JSON" if failure == "bad metadata" else b"{}")
                elif failure == "missing package":
                    self.db_package.unlink()
                    self.assertEqual(item_catalog.get_item_db_path(), self.database)
                    self.assertEqual(item_catalog.get_update_packages(), [])
                    continue
                elif failure == "bad package":
                    self.db_package.write_bytes(b"not ZIP")
                elif failure == "wrong payload":
                    self.write_zip(
                        self.db_package.relative_to(self.items).as_posix(),
                        {"db/item/item.db_": b"x" * len(original_database)},
                    )
                with self.assertRaises(item_catalog.ItemCatalogError):
                    item_catalog.get_item_db_path()
                with self.assertRaises(item_catalog.ItemCatalogError):
                    item_catalog.get_update_packages()
                backend = unittest.mock.Mock()
                backend.get_db_path.return_value = "legacy.db_"
                with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
                    with self.assertRaises(item_catalog.ItemCatalogError):
                        download.get_db_path("item")
                    backend.get_db_path.assert_not_called()

    async def test_validated_bundle_is_cached_per_file_generation(self):
        item_catalog._valid_bundle.cache_clear()
        with unittest.mock.patch.object(item_catalog.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            for _ in range(5):
                self.assertEqual(item_catalog.get_item_db_path(), self.database)
        self.assertEqual(connect.call_count, 1)

    async def test_database_replacement_with_preserved_mtime_uses_matching_update(self):
        initial = item_catalog.get_item_db_update_package()
        assert initial is not None
        self.assertEqual(initial[0], self.db_package)
        previous = self.database.stat()
        with contextlib.closing(sqlite3.connect(self.database)) as database, database:
            database.execute("UPDATE kg_item_m SET name='Changed name' WHERE item_id=2")
        self.assertEqual(self.database.stat().st_size, previous.st_size)
        os.utime(self.database, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.write_metadata(self.items, {})
        content = self.database.read_bytes()
        package = self.write_zip(
            f"client/update/item_db_{hashlib.sha256(content).hexdigest()[:8]}.zip", {"db/item/item.db_": content}
        )
        self.assertNotEqual(package, self.db_package)
        self.db_package.unlink()
        current = item_catalog.get_item_db_update_package()
        assert current is not None
        self.assertEqual(current[0], package)

    async def test_complete_schema_metadata_and_asset_regressions(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII="
        )
        for failure in (*item_bundle_fixtures.STRUCTURAL_FAILURES, *item_bundle_fixtures.ASSET_FAILURES):
            with self.subTest(failure=failure):
                release = self.root / failure
                items = release / "items"
                item_bundle_fixtures.create_bundle(items)
                if failure in item_bundle_fixtures.STRUCTURAL_FAILURES:
                    item_bundle_fixtures.break_structure(items, failure)
                else:
                    item_bundle_fixtures.break_assets(items, failure, png)
                with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=release):
                    with self.assertRaises(item_catalog.ItemCatalogError):
                        item_catalog.get_item_db_path()
                    with self.assertRaises(item_catalog.ItemCatalogError):
                        item_catalog.get_update_packages()

    async def test_asset_changes_invalidate_previously_valid_bundle(self):
        self.install_png()
        self.assertEqual(item_catalog.get_item_db_path(), self.database)
        self.asset_package.unlink()
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_item_db_path()
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_update_packages()
        self.install_png()
        self.assertEqual(item_catalog.get_item_db_path(), self.database)
        record = item_catalog.get_asset_manifest().assets[self.virtual]
        blob = self.items / record.path
        stamp = blob.stat()
        blob.write_bytes(b"x" * stamp.st_size)
        os.utime(blob, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with self.assertRaises(item_catalog.ItemCatalogError):
            item_catalog.get_item_db_path()
