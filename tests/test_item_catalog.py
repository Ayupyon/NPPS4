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
import unittest
import unittest.mock
import zipfile

import fastapi
import httpx

from npps4 import idoltype
from npps4.app import app
from npps4.config import config
from npps4.download import dltype, download
from npps4.game import download as game_download
from npps4.idol import session
from npps4.system import item_catalog

from tests import item_bundle_fixtures


class ItemCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.release = self.root / "releases/first"
        self.items = self.release / "items"
        self.items.mkdir(parents=True)
        self.current = self.root / "current"
        self.current.symlink_to(self.release, target_is_directory=True)
        self.enterContext(unittest.mock.patch.object(config, "get_static_assets_directory", return_value=self.current))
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

    async def test_installed_database_overrides_backend_and_missing_falls_back(self):
        backend = unittest.mock.Mock()
        backend.get_db_path.return_value = "legacy-item.db_"
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            self.assertEqual(download.get_db_path("item"), self.database.as_posix())
            backend.get_db_path.assert_not_called()
            self.database.unlink()
            self.assertEqual(download.get_db_path("item"), "legacy-item.db_")
            backend.get_db_path.assert_called_once_with("item")
        self.assertIsNone(item_catalog.get_item_db_path())
        self.assertEqual(item_catalog.get_update_packages(), [])

    async def test_database_and_asset_packages_match_content_hashes(self):
        self.assertEqual(item_catalog.get_update_packages(), [(self.db_package, self.db_package.stat().st_size)])
        self.install_png()
        self.assertEqual(
            item_catalog.get_item_assets_update_package(), (self.asset_package, self.asset_package.stat().st_size)
        )
        self.db_package.rename(self.db_package.with_name("item_db_deadbeef.zip"))
        self.assertIsNone(item_catalog.get_item_db_update_package())
        self.asset_package.unlink()
        self.assertIsNone(item_catalog.get_item_assets_update_package())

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
        self.assertIsNone(item_catalog.get_item_db_path())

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
        self.assertEqual(item_catalog.get_metadata().revision, "")

    async def test_invalid_or_incomplete_bundles_fall_back_to_legacy(self):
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
                elif failure == "bad package":
                    self.db_package.write_bytes(b"not ZIP")
                elif failure == "wrong payload":
                    self.write_zip(
                        self.db_package.relative_to(self.items).as_posix(),
                        {"db/item/item.db_": b"x" * len(original_database)},
                    )
                self.assertIsNone(item_catalog.get_item_db_path())
                self.assertEqual(item_catalog.get_update_packages(), [])
                backend = unittest.mock.Mock()
                backend.get_db_path.return_value = "legacy.db_"
                with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
                    self.assertEqual(download.get_db_path("item"), "legacy.db_")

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
                with unittest.mock.patch.object(config, "get_static_assets_directory", return_value=release):
                    self.assertIsNone(item_catalog.get_item_db_path())
                    self.assertEqual(item_catalog.get_update_packages(), [])

    async def test_asset_changes_invalidate_previously_valid_bundle(self):
        self.install_png()
        self.assertEqual(item_catalog.get_item_db_path(), self.database)
        self.asset_package.unlink()
        self.assertIsNone(item_catalog.get_item_db_path())
        self.assertEqual(item_catalog.get_update_packages(), [])
        self.install_png()
        self.assertEqual(item_catalog.get_item_db_path(), self.database)
        record = item_catalog.get_asset_manifest().assets[self.virtual]
        blob = self.items / record.path
        stamp = blob.stat()
        blob.write_bytes(b"x" * stamp.st_size)
        os.utime(blob, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertIsNone(item_catalog.get_item_db_path())
