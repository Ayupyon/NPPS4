"""Unit bundle validation, client delivery, curve resolution and rollback."""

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

from npps4 import idol, idoltype
from npps4.app import app
from npps4.config import config
from npps4.db import main
from npps4.download import dltype, download
from npps4.game import download as game_download
from npps4.game import festival as game_festival
from npps4.game import live as game_live
from npps4.system import advanced, museum, profile, unit, unit_catalog, unit_model
from npps4.system.medley import gateway

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x04\x00\x00\x00\x02\x08\x02\x00\x00\x00\xf0\xca\xea4"
    b"\x00\x00\x00\x0bIDATx\x9cc`\xc0\x05\x00\x00\x1a\x00\x01\xbc<\xe0A\x00\x00\x00\x00IEND\xaeB`\x82"
)
VIRTUAL = "assets/image/units/icon.png"
CUSTOM_ID = 1000001
CUSTOM_MAIN = f"assets/image/units/custom/{CUSTOM_ID}/main.png"
CUSTOM_AWAKENED = f"assets/image/units/custom/{CUSTOM_ID}/awakened.png"


def write_zip(path: pathlib.Path, files: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


def make_bundle(
    directory: pathlib.Path, *, asset: bool = False, custom: bool = False, awakened: bool = True
) -> pathlib.Path:
    directory.mkdir(parents=True)
    database = directory / "unit.db_"
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript((pathlib.Path(__file__).parent / "fixtures/unit-schema.sql").read_text())

        def insert(table: str, overrides: dict) -> None:
            columns = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
            values = [overrides.get(name, "" if "TEXT" in kind else 0) for _, name, kind, *_ in columns]
            placeholders = ",".join("?" for _ in columns)
            connection.execute(f'INSERT INTO "{table}" VALUES ({placeholders})', values)

        insert("unit_m", {"unit_id": 132, "rarity": 4, "normal_icon_asset": VIRTUAL})
        insert("unit_m", {"unit_id": 200, "rarity": 2})
        if custom:
            insert(
                "unit_m",
                {
                    "unit_id": CUSTOM_ID,
                    "rarity": 4,
                    "normal_card_id": CUSTOM_ID,
                    "rank_max_card_id": CUSTOM_ID + 1,
                    "normal_unit_navi_asset_id": CUSTOM_ID,
                    "rank_max_unit_navi_asset_id": CUSTOM_ID + 1,
                    "normal_icon_asset": CUSTOM_MAIN,
                    "rank_max_icon_asset": CUSTOM_AWAKENED if awakened else CUSTOM_MAIN,
                },
            )
        insert("unit_level_limit_m", {"unit_level_limit_id": 1})
        for level in range(100, 501):
            insert("unit_level_limit_pattern_m", {"unit_level_limit_id": 1, "unit_level": level})
        connection.row_factory = sqlite3.Row
        native_rows = {row["unit_id"]: dict(row) for row in connection.execute("SELECT * FROM unit_m")}
    with contextlib.closing(sqlite3.connect(directory / "unit_catalog.sqlite")) as connection, connection:
        connection.executescript("""
            CREATE TABLE units (unit_id INTEGER PRIMARY KEY, unit_number INTEGER, rarity TEXT, color TEXT,
                kind INTEGER, unit_type_id INTEGER, name TEXT, title TEXT, skill_id INTEGER, leader_type INTEGER,
                is_custom INTEGER, unit_level_limit_id INTEGER, search_text TEXT, card_json TEXT,
                override_json TEXT, native_json TEXT);
            CREATE INDEX units_number ON units(unit_number, unit_id);
            CREATE INDEX units_facets ON units(rarity, color, kind, unit_id);
            CREATE INDEX units_person ON units(unit_type_id, unit_id);
            CREATE INDEX units_name ON units(name, unit_id);
            CREATE TABLE unit_limit_curves (unit_id INTEGER PRIMARY KEY, unit_level_limit_id INTEGER);
            CREATE INDEX unit_limit_curves_id ON unit_limit_curves(unit_level_limit_id);
            CREATE TABLE unit_tags (unit_id INTEGER, tag_id INTEGER);
            CREATE INDEX unit_tags_tag ON unit_tags(tag_id, unit_id);
            CREATE TABLE unit_albums (unit_id INTEGER, album_id INTEGER);
            CREATE INDEX unit_albums_album ON unit_albums(album_id, unit_id);
            CREATE TABLE catalog_documents (name TEXT, document_json TEXT);
        """)
        documents = {
            name: {}
            for name in (
                "aliases",
                "centers",
                "custom-rules",
                "editor-rules",
                "en",
                "growth",
                "limitGrowth",
                "people",
                "relationships",
                "series",
                "skillLevels",
                "tags",
                "zh",
            )
        }
        documents["tags"] = {"1": "fixture tag"}
        documents["series"] = {"2": ["fixture album"]}
        connection.executemany(
            "INSERT INTO catalog_documents VALUES (?, ?)",
            [(name, json.dumps(value)) for name, value in documents.items()],
        )
        units = [(132, 1), (200, None)]
        if custom:
            units.append((CUSTOM_ID, None))
        for identity, curve in units:
            card = {
                "id": identity,
                "no": identity,
                "rarity": "UR",
                "color": "Smile",
                "kind": 1,
                "who": 1,
                "name": "fixture",
                "title": "fixture",
                "sid": 0,
                "lead": 0,
                "tag": [1] if identity == 132 else [],
                "album": [2] if identity == 132 else [],
            }
            override = {}
            if identity == 132 and asset:
                override = {"asset_overrides": {VIRTUAL: "icon.png"}}
            elif identity == CUSTOM_ID:
                art = {"main": "fixture"}
                if awakened:
                    art["awakened"] = "fixture"
                override = {"art": art}
            connection.execute(
                "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    identity,
                    card["no"],
                    card["rarity"],
                    card["color"],
                    card["kind"],
                    card["who"],
                    card["name"],
                    card["title"],
                    card["sid"],
                    card["lead"],
                    int(identity == CUSTOM_ID),
                    curve,
                    "fixture",
                    json.dumps(card),
                    json.dumps(override),
                    json.dumps(native_rows[identity]),
                ),
            )
        connection.execute("INSERT INTO unit_limit_curves VALUES (132, 1)")
        connection.execute("INSERT INTO unit_tags VALUES (132, 1)")
        connection.execute("INSERT INTO unit_albums VALUES (132, 2)")
    (directory / "catalog_meta.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "base_client_version": "59.4",
                "revision": "test",
                "built_at": "test",
                "unit_level_limit_ids": {"132": 1},
            }
        )
    )
    client_database = {"db/unit/unit.db_": database.read_bytes()}
    if custom:
        cards = [
            {
                "unit_id": CUSTOM_ID,
                "rank": rank,
                "card_id": CUSTOM_ID + rank - 1,
                "unit_navi_asset_id": CUSTOM_ID + rank - 1,
                "asset": virtual,
            }
            for rank, virtual in ((1, CUSTOM_MAIN), (2, CUSTOM_AWAKENED if awakened else CUSTOM_MAIN))
        ]
        sidecar = json.dumps({"schema_version": 1, "base_client_version": "59.4", "cards": cards}).encode()
        (directory / "custom_card_art.json").write_bytes(sidecar)
        client_database["db/unit/custom_card_art.json"] = sidecar
    temporary = directory / "client/update/unit_db.zip"
    write_zip(temporary, client_database)
    package = temporary.with_name(f"unit_db_{hashlib.sha256(temporary.read_bytes()).hexdigest()[:8]}.zip")
    temporary.rename(package)
    assets = {}
    custom_assets = [CUSTOM_MAIN, *([CUSTOM_AWAKENED] if awakened else [])] if custom else []
    virtual_assets = ([VIRTUAL] if asset else []) + custom_assets
    if virtual_assets:
        digest = hashlib.sha256(PNG).hexdigest()
        blob = directory / "assets" / f"{digest}.png"
        blob.parent.mkdir()
        blob.write_bytes(PNG)
        record = {
            "path": f"assets/{digest}.png",
            "size": len(PNG),
            "md5": hashlib.md5(PNG, usedforsecurity=False).hexdigest(),
            "sha256": digest,
        }
        assets = {virtual: record for virtual in virtual_assets}
        suffix = hashlib.sha256(unit_catalog._canonical(assets)).hexdigest()[:8]
        write_zip(directory / f"client/update/unit_assets_{suffix}.zip", {virtual: PNG for virtual in assets})
    (directory / "assets_manifest.json").write_text(json.dumps({"assets": assets}))
    return package


def replace_asset_manifest(directory: pathlib.Path, assets: dict) -> None:
    """Make the manifest and client ZIP agree on the supplied assets."""
    for package in (directory / "client/update").glob("unit_assets_*.zip"):
        package.unlink()
    (directory / "assets_manifest.json").write_text(json.dumps({"assets": assets}))
    if assets:
        suffix = hashlib.sha256(unit_catalog._canonical(assets)).hexdigest()[:8]
        write_zip(
            directory / f"client/update/unit_assets_{suffix}.zip",
            {virtual: (directory / record["path"]).read_bytes() for virtual, record in assets.items()},
        )


class UnitCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.release = self.root / "release"
        self.directory = self.release / "units"
        self.package = make_bundle(self.directory, asset=True)
        self.enterContext(unittest.mock.patch.object(config, "get_base_assets_directory", return_value=self.release))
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

    async def test_database_mapping_assets_and_delivery(self):
        self.assertEqual(unit_catalog.get_unit_level_limit_id(132), 1)
        self.assertEqual(unit_catalog.get_unit_level_limit_id(200), 0)
        self.assertEqual(download.get_db_path("unit"), (self.directory / "unit.db_").as_posix())
        packages = unit_catalog.get_update_packages()
        self.assertEqual(len(packages), 2)
        backend = unittest.mock.Mock()
        backend.get_server_version.return_value = (59, 4)
        backend.get_update_files = unittest.mock.AsyncMock(return_value=[])
        backend.get_raw_files = unittest.mock.AsyncMock(
            return_value=[dltype.BaseInfo(url="https://legacy.test/file", size=1, checksums=dltype.Checksum())]
        )
        context = unittest.mock.Mock(request=self.request)
        request = game_download.DownloadUpdateRequest(
            target_os="Android", install_version="59.4", external_version="59.3"
        )
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            unittest.mock.patch.object(config, "inject_server_info", return_value=False),
            unittest.mock.patch.object(download.event_presentation, "protocol_version", return_value=None),
        ):
            result = (await game_download.download_update(context, request)).root
            self.assertEqual([entry.url.rsplit("/", 1)[-1] for entry in result], [path.name for path, _ in packages])
            raw = await download.get_raw_files(
                self.request, idoltype.PlatformType.Android, ["external/" + VIRTUAL, "old.png"]
            )
            self.assertIn("/units/assets/", raw[0].url)
            self.assertEqual(raw[1].url, "https://legacy.test/file")
            backend.get_raw_files.assert_awaited_once_with(self.request, idoltype.PlatformType.Android, ["old.png"])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.core), base_url="https://fixture.test"
        ) as client:
            self.assertEqual((await client.get(raw[0].url)).content, PNG)
            self.assertEqual((await client.get("/game-assets/units/unit.db_")).status_code, 404)
            self.assertEqual(
                (await client.get(f"/game-assets/units/client/update/{self.package.name}")).status_code, 200
            )

    async def test_absent_fallback_and_manifest_declared_missing_fails(self):
        shutil.rmtree(self.directory)
        backend = unittest.mock.Mock()
        backend.get_db_path.return_value = "legacy.db_"
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            self.assertEqual(download.get_db_path("unit"), "legacy.db_")
            self.assertIsNone(unit_catalog.get_unit_level_limit_id(132))
            (self.release / "manifest.json").write_text(json.dumps({"modules": {"units": {}}}))
            with self.assertRaises(unit_catalog.UnitCatalogError):
                download.get_db_path("unit")

    async def test_layered_curves_baseline_rollback_and_corrupt_entries(self):
        base = self.root / "base"
        base_units = base / "units"
        make_bundle(base_units)
        shutil.rmtree(base_units / "client")
        with contextlib.closing(sqlite3.connect(base_units / "unit.db_")) as database, database:
            database.executemany(
                "INSERT INTO unit_level_up_pattern_m VALUES (0, ?, 0, 0, 0, 0, 0, 0, 0, 0)",
                [(level,) for level in range(1, 101)],
            )
        with contextlib.closing(sqlite3.connect(base_units / "unit_catalog.sqlite")) as index, index:
            index.execute("DELETE FROM unit_limit_curves")
            index.execute("UPDATE units SET unit_level_limit_id = NULL")
        metadata_path = base_units / "catalog_meta.json"
        metadata = json.loads(metadata_path.read_bytes())
        metadata["unit_level_limit_ids"] = {}
        metadata_path.write_text(json.dumps(metadata))
        compiled = self.root / "compiled"
        first = compiled / "releases/first"
        second = compiled / "releases/second"
        make_bundle(first / "units")
        second_package = make_bundle(second / "units")
        with contextlib.closing(sqlite3.connect(second / "units/unit.db_")) as database, database:
            database.execute(
                "INSERT INTO unit_level_limit_m SELECT 2, unit_level_limit_group_id, enhanced_max_level, weight "
                "FROM unit_level_limit_m WHERE unit_level_limit_id=1"
            )
            database.execute(
                "INSERT INTO unit_level_limit_pattern_m SELECT 2, unit_level, next_exp, hp_diff, smile_diff, "
                "pure_diff, cool_diff, merge_exp, merge_cost, sale_price "
                "FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=1"
            )
        with contextlib.closing(sqlite3.connect(second / "units/unit_catalog.sqlite")) as index, index:
            index.execute("UPDATE unit_limit_curves SET unit_level_limit_id = 2")
            index.execute("UPDATE units SET unit_level_limit_id = 2 WHERE unit_id = 132")
        second_metadata = second / "units/catalog_meta.json"
        value = json.loads(second_metadata.read_bytes())
        value["unit_level_limit_ids"] = {"132": 2}
        second_metadata.write_text(json.dumps(value))
        second_package.unlink()
        temporary = second / "units/client/update/unit_db_temp.zip"
        write_zip(temporary, {"db/unit/unit.db_": (second / "units/unit.db_").read_bytes()})
        temporary.rename(temporary.with_name(f"unit_db_{hashlib.sha256(temporary.read_bytes()).hexdigest()[:8]}.zip"))
        with (
            unittest.mock.patch.object(config, "get_base_assets_directory", return_value=base),
            unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=compiled),
        ):
            self.assertEqual(unit_catalog.get_unit_level_limit_id(132), 1)
            self.assertEqual(unit_catalog.get_unit_level_limit_id(200), 0)
            self.assertIsNone(unit_catalog.get_unit_db_update_package())
            self.assertEqual(unit_catalog.get_update_packages(), [])
            for generation, curve in ((first, 1), (second, 2), (first, 1)):
                link = compiled / "next"
                link.symlink_to(generation, target_is_directory=True)
                link.replace(compiled / "current")
                self.assertEqual(unit_catalog.get_unit_level_limit_id(132), curve)
                self.assertEqual(unit_catalog.get_unit_db_path(), generation / "units/unit.db_")
            (compiled / "current").unlink()
            self.assertEqual(unit_catalog.get_unit_level_limit_id(132), 1)
            (compiled / "current").symlink_to(base, target_is_directory=True)
            with self.assertRaises(unit_catalog.UnitCatalogError):
                unit_catalog.get_bundle()
            (compiled / "current").unlink()
            (compiled / "current").mkdir()
            (compiled / "current/units").symlink_to(compiled / "missing")
            with self.assertRaises(unit_catalog.UnitCatalogError):
                unit_catalog.get_bundle()
            (compiled / "current/units").unlink()
            (compiled / "current/manifest.json").write_text(json.dumps({"modules": {"units": {}}}))
            with self.assertRaises(unit_catalog.UnitCatalogError):
                unit_catalog.get_bundle()
            (compiled / "current/manifest.json").unlink()
            with contextlib.closing(sqlite3.connect(base_units / "unit.db_")) as database, database:
                database.execute(
                    "DELETE FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=1 AND unit_level=100"
                )
            with self.assertRaises(unit_catalog.UnitCatalogError):
                unit_catalog.get_bundle()

    async def test_asset_manifest_matches_catalog_overrides_and_custom_art(self):
        release = self.root / "custom-release"
        directory = release / "units"
        make_bundle(directory, asset=True, custom=True)
        with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=release):
            bundle = unit_catalog.get_bundle()
            assert bundle is not None
            self.assertEqual(set(bundle.assets.assets), {VIRTUAL, CUSTOM_MAIN, CUSTOM_AWAKENED})
            self.assertEqual(len(unit_catalog.get_update_packages()), 2)
            with unittest.mock.patch.object(download.event_presentation, "protocol_version", return_value=None):
                raw = await download.get_raw_files(
                    self.request,
                    idoltype.PlatformType.Android,
                    ["external/" + CUSTOM_MAIN, "external/" + CUSTOM_AWAKENED],
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app.core), base_url="https://fixture.test"
            ) as client:
                for entry in raw:
                    self.assertEqual((await client.get(entry.url)).content, PNG)

        assets = json.loads((directory / "assets_manifest.json").read_bytes())["assets"]
        variations = {
            "missing-override": {key: value for key, value in assets.items() if key != VIRTUAL},
            "missing-main": {key: value for key, value in assets.items() if key != CUSTOM_MAIN},
            "missing-awakened": {key: value for key, value in assets.items() if key != CUSTOM_AWAKENED},
            "empty": {},
            "extra": {**assets, "assets/image/units/extra.png": assets[VIRTUAL]},
        }
        backend = unittest.mock.Mock()
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            for failure, incomplete in variations.items():
                with self.subTest(failure=failure):
                    damaged = self.root / ("manifest-" + failure)
                    shutil.copytree(directory, damaged / "units")
                    replace_asset_manifest(damaged / "units", incomplete)
                    with (
                        unittest.mock.patch.object(config, "get_base_assets_directory", return_value=damaged),
                        self.assertRaisesRegex(unit_catalog.UnitCatalogError, "manifest differs"),
                    ):
                        download.get_db_path("unit")
            backend.get_db_path.assert_not_called()

    async def test_unit_asset_blob_paths_match_content_digest(self):
        self.assertIsNotNone(unit_catalog.get_bundle())
        backend = unittest.mock.Mock()
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            for index, name in enumerate(("renamed.png", "0" * 64 + ".png", "nested/image.png")):
                with self.subTest(name=name):
                    release = self.root / f"asset-path-{index}"
                    directory = release / "units"
                    shutil.copytree(self.directory, directory)
                    assets = json.loads((directory / "assets_manifest.json").read_bytes())["assets"]
                    record = assets[VIRTUAL]
                    old_path = directory / record["path"]
                    new_path = directory / "assets" / name
                    new_path.parent.mkdir(parents=True, exist_ok=True)
                    old_path.rename(new_path)
                    record["path"] = new_path.relative_to(directory).as_posix()
                    replace_asset_manifest(directory, assets)
                    with (
                        unittest.mock.patch.object(config, "get_base_assets_directory", return_value=release),
                        self.assertRaisesRegex(unit_catalog.UnitCatalogError, "Invalid unit asset record"),
                    ):
                        download.get_db_path("unit")
            backend.get_db_path.assert_not_called()

    async def test_empty_and_single_art_asset_manifests_are_valid_when_complete(self):
        for custom in (False, True):
            with self.subTest(custom=custom):
                release = self.root / f"minimal-{custom}"
                make_bundle(release / "units", custom=custom, awakened=False)
                with unittest.mock.patch.object(config, "get_base_assets_directory", return_value=release):
                    bundle = unit_catalog.get_bundle()
                    assert bundle is not None
                    self.assertEqual(set(bundle.assets.assets), {CUSTOM_MAIN} if custom else set())
                    self.assertEqual(len(unit_catalog.get_update_packages()), 2 if custom else 1)

    async def test_custom_units_require_valid_art_slots(self):
        source = self.root / "custom-source"
        make_bundle(source / "units", custom=True)
        assets = json.loads((source / "units/assets_manifest.json").read_bytes())["assets"]
        variations = {
            "empty": ({}, {}),
            "missing-main": ({"awakened": "fixture"}, {CUSTOM_AWAKENED: assets[CUSTOM_AWAKENED]}),
            "unknown-slot": (
                {"main": "fixture", "extra": "fixture"},
                {
                    CUSTOM_MAIN: assets[CUSTOM_MAIN],
                    f"assets/image/units/custom/{CUSTOM_ID}/extra.png": assets[CUSTOM_MAIN],
                },
            ),
        }
        for failure, (art, manifest) in variations.items():
            with self.subTest(failure=failure):
                release = self.root / ("bad-art-" + failure)
                shutil.copytree(source / "units", release / "units")
                with contextlib.closing(
                    sqlite3.connect(release / "units/unit_catalog.sqlite")
                ) as connection, connection:
                    connection.execute(
                        "UPDATE units SET override_json=? WHERE unit_id=?", (json.dumps({"art": art}), CUSTOM_ID)
                    )
                replace_asset_manifest(release / "units", manifest)
                with (
                    unittest.mock.patch.object(config, "get_base_assets_directory", return_value=release),
                    self.assertRaisesRegex(unit_catalog.UnitCatalogError, "Invalid unit catalog row"),
                ):
                    download.get_db_path("unit")

    async def test_incomplete_manifest_invalidates_cached_bundle(self):
        self.assertIsNotNone(unit_catalog.get_bundle())
        replace_asset_manifest(self.directory, {})
        backend = unittest.mock.Mock()
        with (
            unittest.mock.patch.object(download, "CURRENT_BACKEND", backend),
            self.assertRaisesRegex(unit_catalog.UnitCatalogError, "manifest differs"),
        ):
            download.get_db_path("unit")
        backend.get_db_path.assert_not_called()

    async def test_corruption_never_falls_back(self):
        for failure in (
            "database",
            "schema",
            "catalog",
            "metadata",
            "mapping",
            "pattern",
            "missing-zip",
            "bad-zip",
            "asset",
        ):
            with self.subTest(failure=failure):
                path = self.root / failure
                make_bundle(path / "units", asset=True)
                directory = path / "units"
                if failure == "database":
                    (directory / "unit.db_").write_bytes(b"bad")
                elif failure == "schema":
                    with contextlib.closing(sqlite3.connect(directory / "unit.db_")) as connection, connection:
                        connection.execute("ALTER TABLE unit_m ADD COLUMN unexpected INTEGER")
                elif failure == "catalog":
                    (directory / "unit_catalog.sqlite").write_bytes(b"bad")
                elif failure == "metadata":
                    (directory / "catalog_meta.json").write_text("{}")
                elif failure == "mapping":
                    with contextlib.closing(
                        sqlite3.connect(directory / "unit_catalog.sqlite")
                    ) as connection, connection:
                        connection.execute("UPDATE unit_limit_curves SET unit_level_limit_id=5")
                elif failure == "pattern":
                    with contextlib.closing(sqlite3.connect(directory / "unit.db_")) as connection, connection:
                        connection.execute("DELETE FROM unit_level_limit_pattern_m WHERE unit_level=150")
                elif failure == "missing-zip":
                    next((directory / "client/update").glob("unit_db_*.zip")).unlink()
                elif failure == "bad-zip":
                    next((directory / "client/update").glob("unit_db_*.zip")).write_bytes(b"bad")
                else:
                    next((directory / "assets").glob("*.png")).write_bytes(b"x" * len(PNG))
                with (
                    unittest.mock.patch.object(config, "get_base_assets_directory", return_value=path),
                    self.assertRaises(unit_catalog.UnitCatalogError),
                ):
                    download.get_db_path("unit")

    async def test_incomplete_or_inconsistent_catalog_contents_never_fall_back(self):
        corruptions = {
            "empty-documents": "DELETE FROM catalog_documents",
            "missing-document": "DELETE FROM catalog_documents WHERE name='relationships'",
            "duplicate-document": "INSERT INTO catalog_documents VALUES ('tags', '{}')",
            "invalid-document-json": "UPDATE catalog_documents SET document_json='{' WHERE name='tags'",
            "null-document": "UPDATE catalog_documents SET document_json='null' WHERE name='tags'",
            "nonfinite-document": "UPDATE catalog_documents SET document_json='{\"bad\":NaN}' WHERE name='tags'",
            "null-card": "UPDATE units SET card_json=NULL WHERE unit_id=132",
            "invalid-card": "UPDATE units SET card_json='[]' WHERE unit_id=132",
            "wrong-card-id": "UPDATE units SET card_json='{\"id\":200}' WHERE unit_id=132",
            "null-override": "UPDATE units SET override_json=NULL WHERE unit_id=132",
            "null-native": "UPDATE units SET native_json=NULL WHERE unit_id=132",
            "wrong-native": "UPDATE units SET native_json='{}' WHERE unit_id=132",
            "wrong-facet": "UPDATE units SET rarity='N' WHERE unit_id=132",
            "null-marker": "UPDATE units SET is_custom=NULL WHERE unit_id=132",
            "wrong-marker": "UPDATE units SET is_custom=1 WHERE unit_id=132",
            "orphan-tag": "INSERT INTO unit_tags VALUES (999999, 1)",
            "extra-tag": "INSERT INTO unit_tags VALUES (200, 1)",
            "missing-tag": "DELETE FROM unit_tags WHERE unit_id=132",
            "orphan-album": "INSERT INTO unit_albums VALUES (999999, 2)",
            "missing-album": "DELETE FROM unit_albums WHERE unit_id=132",
            "unknown-tag": "UPDATE catalog_documents SET document_json='{}' WHERE name='tags'",
            "unknown-album": "UPDATE catalog_documents SET document_json='{}' WHERE name='series'",
        }
        backend = unittest.mock.Mock()
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            for failure, statement in corruptions.items():
                with self.subTest(failure=failure):
                    release = self.root / ("catalog-" + failure)
                    shutil.copytree(self.directory, release / "units")
                    with contextlib.closing(
                        sqlite3.connect(release / "units/unit_catalog.sqlite")
                    ) as connection, connection:
                        connection.execute(statement)
                    with (
                        unittest.mock.patch.object(config, "get_base_assets_directory", return_value=release),
                        self.assertRaises(unit_catalog.UnitCatalogError),
                    ):
                        download.get_db_path("unit")
            backend.get_db_path.assert_not_called()

    async def test_containment_and_cache_invalidation(self):
        self.assertIsNotNone(unit_catalog.get_unit_db_path())
        for path in ("units/unit.db_", "units/assets/../unit.db_", "units/catalog_meta.json", "../units/assets/a.png"):
            self.assertIsNone(unit_catalog.resolve_public_file(path))
        asset = next((self.directory / "assets").glob("*.png"))
        timestamp = asset.stat()
        asset.write_bytes(b"x" * timestamp.st_size)
        os.utime(asset, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
        with self.assertRaises(unit_catalog.UnitCatalogError):
            unit_catalog.get_unit_db_path()

    async def test_legacy_rarity_sanitization(self):
        shutil.rmtree(self.directory)
        database = self.root / "legacy.db_"
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE unit_m (unit_id INTEGER, rarity INTEGER)")
            connection.executemany("INSERT INTO unit_m VALUES (?, ?)", [(132, 4), (200, 2)])
        backend = unittest.mock.Mock()
        backend.get_db_path.return_value = str(database)
        with unittest.mock.patch.object(download, "CURRENT_BACKEND", backend):
            self.assertEqual(unit.resolve_unit_level_limit_id(132, 17), 1)
            self.assertEqual(unit.resolve_unit_level_limit_id(200, 17), 0)
            self.assertEqual(unit.resolve_unit_level_limit_id(132, 2), 2)


@unittest.skipUnless(
    os.environ.get("SIF_TEST_UNIT_RELEASE") and os.environ.get("SIF_TEST_UNIT_EDITED_RELEASE"),
    "Set SIF_TEST_UNIT_RELEASE and SIF_TEST_UNIT_EDITED_RELEASE to compiled release directories",
)
class CompiledUnitRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.current = self.root / "current"
        self.baseline = pathlib.Path(os.environ["SIF_TEST_UNIT_RELEASE"]).resolve()
        self.edited = pathlib.Path(os.environ["SIF_TEST_UNIT_EDITED_RELEASE"]).resolve()
        self.legacy = self.root / "legacy"
        self.legacy.mkdir()
        self.switch(self.edited)
        self.enterContext(unittest.mock.patch.object(config, "get_base_assets_directory", return_value=self.current))
        self.backend = unittest.mock.Mock()
        self.backend.get_db_path.return_value = str(self.baseline / "units/unit.db_")
        self.enterContext(unittest.mock.patch.object(download, "CURRENT_BACKEND", self.backend))

    def switch(self, release: pathlib.Path) -> None:
        next_link = self.root / "next"
        next_link.symlink_to(release, target_is_directory=True)
        next_link.replace(self.current)

    async def context(self):
        context = idol.BasicSchoolIdolContext()
        self.addAsyncCleanup(context.db.cleanup)
        return context

    async def test_real_compiled_curves_creation_calculations_and_switches(self):
        mapped = unit_catalog.get_unit_level_limit_id(132)
        self.assertGreaterEqual(mapped, 3)
        context = await self.context()
        native = sqlite3.connect(self.edited / "units/unit.db_")
        self.addCleanup(native.close)
        for level in (101, 150, 500):
            with self.subTest(level=level):
                exp = native.execute(
                    "SELECT next_exp FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=? AND unit_level=?",
                    (mapped, level - 1),
                ).fetchone()[0]
                row = native.execute(
                    "SELECT next_exp, hp_diff, smile_diff, pure_diff, cool_diff FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=? AND unit_level=?",
                    (mapped, level),
                ).fetchone()
                info = await unit.get_unit_info(context, 132)
                for persisted in (0, 1, 2, 99):
                    card = main.Unit(
                        user_id=1,
                        unit_id=132,
                        active=True,
                        favorite_flag=False,
                        is_signed=False,
                        insert_date=0,
                        exp=exp,
                        skill_exp=0,
                        max_level=level,
                        love=0,
                        rank=2,
                        display_rank=2,
                        level_limit_id=persisted,
                        unit_removable_skill_capacity=0,
                    )
                    card.id = 1
                    full, stats = await unit.get_unit_data_full_info(context, card)
                    self.assertEqual((full.level, full.level_limit_id, full.max_level), (level, mapped, level))
                    self.assertEqual(
                        (stats.next_exp, stats.hp, stats.smile, stats.pure, stats.cool),
                        (
                            row[0],
                            info.hp_max - row[1],
                            info.smile_max - row[2],
                            info.pure_max - row[3],
                            info.cool_max - row[4],
                        ),
                    )
                    self.assertEqual(await unit.get_max_exp(context, card), exp)
                    self.assertEqual(card.level_limit_id, persisted)
                created = await unit.create_unit(context, None, 132, True, level=level)
                self.assertEqual((created.level_limit_id, created.exp), (mapped, exp))
                item = await unit.create_unit_item(context, 132, 1, unit_model.UnitExtraData(level=level, rank=2))
                self.assertEqual((item.level_limit_id, item.level, item.exp), (mapped, level, exp))
        profile_data = await profile.to_profile_unit_info(context, card, museum.MuseumParameterData())
        self.assertEqual(profile_data.level_limit_id, mapped)
        full, _ = await unit.get_unit_data_full_info(context, card)
        self.assertEqual(
            game_live.LiveRewardResponseUnitList.from_unit_data(full, position=1, before_love=0).level_limit_id, mapped
        )
        player = types.SimpleNamespace(id=1, name="fixture", level=1, active_award=0)
        with (
            unittest.mock.patch.object(unit, "get_unit_center", unittest.mock.AsyncMock(return_value=card.id)),
            unittest.mock.patch.object(unit, "get_unit", unittest.mock.AsyncMock(return_value=card)),
        ):
            self.assertEqual(
                (await advanced.get_user_guest_party_info(context, player)).center_unit_info.level_limit_id, mapped
            )
        main_session = unittest.mock.Mock()
        main_session.scalars = unittest.mock.AsyncMock(return_value=unittest.mock.Mock(all=lambda: [card]))
        main_session.close = unittest.mock.AsyncMock()
        context.db._mainsession = main_session
        self.assertEqual((await gateway.NPPSGateway(context).cards(1, [card.id]))[0]["level_limit_id"], mapped)
        self.assertEqual((await unit.get_unit_data_full_info(context, card))[1].pure, info.pure_max - row[3])
        snapshot = {
            "deck": {
                "cards": [{"id": card.id, "unit_id": card.unit_id, "level_limit_id": 1}],
                "native_deck_info": {
                    "unit_list": [
                        {
                            "position": 1,
                            "level": 150,
                            "display_rank": 2,
                            "unit_skill_level": 1,
                            "is_rank_max": True,
                            "is_level_max": False,
                        }
                    ]
                },
            }
        }
        earned = {"bond_before": [0], "bond_after": [1]}
        self.assertEqual(
            (await game_festival.bond_page(context, snapshot, earned))["unit_list"][0]["level_limit_id"], mapped
        )
        card.max_level = 150
        card.exp = native.execute(
            "SELECT next_exp FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=? AND unit_level=149",
            (mapped,),
        ).fetchone()[0]
        previous = self.root / ".previous-1"
        previous.symlink_to(self.baseline, target_is_directory=True)
        self.switch(previous.resolve())
        rollback = await self.context()
        self.assertEqual(unit_catalog.get_unit_level_limit_id(132), 1)
        self.assertEqual((await unit.get_unit_data_full_info(rollback, card))[0].level_limit_id, 1)
        self.assertEqual(
            (await game_festival.bond_page(rollback, snapshot, earned))["unit_list"][0]["level_limit_id"], 1
        )
        self.assertEqual((await unit.get_unit_data_full_info(context, card))[0].level_limit_id, mapped)
        self.assertNotEqual(
            (await unit.get_unit_data_full_info(rollback, card))[1].pure,
            (await unit.get_unit_data_full_info(context, card))[1].pure,
        )
        self.switch(self.legacy)
        legacy = await self.context()
        self.assertIsNone(unit_catalog.get_unit_level_limit_id(132))
        self.assertEqual((await unit.get_unit_data_full_info(legacy, card))[0].level_limit_id, 1)
        self.assertEqual(unit.UnitStatsCalculationID.from_unit_data(card).level_limit_id, 1)

    @unittest.skipUnless(os.environ.get("SIF_TEST_UNIT_CUSTOM_RELEASE"), "Set SIF_TEST_UNIT_CUSTOM_RELEASE")
    async def test_real_custom_sidecar_and_client_packages(self):
        source = pathlib.Path(os.environ["SIF_TEST_UNIT_CUSTOM_RELEASE"])
        custom = self.root / "custom"
        shutil.copytree(source / "units", custom / "units")
        self.switch(custom)
        bundle = unit_catalog.get_bundle()
        self.assertGreaterEqual(unit_catalog.get_unit_level_limit_id(1000001), 3)
        self.assertEqual(len(unit_catalog.get_update_packages()), 2)
        self.assertTrue(bundle.assets.assets)
        virtual, asset = next(iter(bundle.assets.assets.items()))
        request = fastapi.Request(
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
        with unittest.mock.patch.object(download.event_presentation, "protocol_version", return_value=None):
            raw = await download.get_raw_files(request, idoltype.PlatformType.Android, ["external/" + virtual])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.core), base_url="https://fixture.test"
        ) as client:
            response = await client.get(raw[0].url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, (bundle.directory / asset.path).read_bytes())
        with zipfile.ZipFile(bundle.package) as archive:
            self.assertIn("db/unit/custom_card_art.json", archive.namelist())
        sidecar = custom / "units/custom_card_art.json"
        value = json.loads(sidecar.read_bytes())
        value["cards"][0]["card_id"] += 1
        sidecar.write_text(json.dumps(value))
        with self.assertRaises(unit_catalog.UnitCatalogError):
            unit_catalog.get_bundle()
