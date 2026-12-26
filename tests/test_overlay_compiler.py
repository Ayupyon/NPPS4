"""Regression coverage for local overlay compilation and client artifacts."""

import contextlib
import copy
import hashlib
import io
import json
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock
import zipfile

import honkypy
import PIL.Image

import npps4.admin_api.event_release
import npps4.admin_api.events
import npps4.admin_api.item_validation
import npps4.admin_api.members
import npps4.admin_api.song_store
import npps4.download.event_presentation
import npps4.static_assets.compile_events
import npps4.static_assets.compile_items
import npps4.static_assets.compile_songs
import npps4.static_assets.compile_units
import npps4.static_assets.compiler
import npps4.static_assets.compiler_support
import npps4.static_assets.event_artwork
import npps4.static_assets.fetch
import npps4.static_assets.overlay_store
import npps4.system.events.simplified
import npps4.system.item_catalog
import npps4.system.score_match
import npps4.system.song_catalog
import npps4.system.team_duty_drops
import npps4.system.unit_catalog
import tests.item_bundle_fixtures
import tests.item_png_fixtures
import tests.song_overlay_fixtures

compile_items = npps4.static_assets.compile_items
support = npps4.static_assets.compiler_support
event_artwork = npps4.static_assets.event_artwork
item_validation = npps4.admin_api.item_validation
compile_units = npps4.static_assets.compile_units
compiler = npps4.static_assets.compiler
RELEASE = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources"


class CompilerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.base = self.root / "base"
        tests.item_bundle_fixtures.create_bundle(self.base / "items")
        self.store = npps4.static_assets.overlay_store.OverlayStore(self.root / "overlay.sqlite", base_dir=self.base)

    def create_admin_unit_catalog(self) -> None:
        directory = self.base / "units"
        directory.mkdir(parents=True, exist_ok=True)
        rules = {
            "schema_version": 1,
            "base_client_version": "59.4",
            "units": {"3989": [0, "N", 1, 1, [1, 1, 1, 1], -1]},
            "skills": {},
        }
        with contextlib.closing(sqlite3.connect(directory / "unit_catalog.sqlite")) as connection, connection:
            connection.execute("CREATE TABLE units (unit_id INTEGER PRIMARY KEY, is_custom INTEGER)")
            connection.execute("CREATE TABLE catalog_documents (name TEXT PRIMARY KEY, document_json TEXT)")
            connection.execute("INSERT INTO units VALUES (3989, 0)")
            connection.execute("INSERT INTO catalog_documents VALUES (?, ?)", ("editor-rules", json.dumps(rules)))

    def custom_item(self) -> tuple[dict, dict]:
        image = tests.item_png_fixtures.rgba_png(32, 32)
        digest = hashlib.sha256(image).hexdigest()
        virtual = "assets/image/item/custom.png"
        row = item_validation.GeneralItem(item_id=1000001, name="Custom", item_category_id=7, icon_image_asset=virtual)
        buff = item_validation.Buff(
            item_id=1000001, buff_type=1, buff_logic=2, buff_amount=3, limit_logic=0, limit_amount=0
        )
        payload = {
            "origin": "custom",
            "archived": False,
            "item": row.model_dump(by_alias=True),
            "buff": buff.model_dump(),
            "asset_overrides": {virtual: digest},
        }
        entry = {
            "domain": "items",
            "kind": "general",
            "entry_key": "1000001",
            "payload": payload,
            "blob_refs": [digest],
        }
        return entry, {digest: image}

    def test_apply_single_module_and_rollback_to_empty_baseline(self) -> None:
        compiled = self.root / "compiled"
        token = self.root / "restart.token"
        token.write_text("configuration-fingerprint\nassets-revision=old\n")
        first = compiler.apply_overlays(
            self.store, 0, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        release = (compiled / "current").resolve()
        self.assertEqual(json.loads((release / "manifest.json").read_bytes())["modules"], {})
        self.assertEqual(token.read_text(), "configuration-fingerprint\nassets-revision=old\n")
        entry, blobs = self.custom_item()
        self.store.apply_mutations(0, upserts=[entry], blobs=blobs)
        second = compiler.apply_overlays(
            self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        release = (compiled / "current").resolve()
        self.assertEqual(set(json.loads((release / "manifest.json").read_bytes())["modules"]), {"items"})
        self.assertEqual(second["modules"], ["items"])
        self.assertEqual(
            token.read_text().splitlines(), ["configuration-fingerprint", f"assets-revision={second['generation']}"]
        )
        self.assertFalse(any(path.is_symlink() for path in release.rglob("*")))
        restored = compiler.rollback_overlays(
            self.store,
            1,
            first["snapshot_id"],
            base_dir=self.base,
            compiled_dir=compiled,
            restart_token_file=token,
            health_url="",
        )
        self.assertEqual(restored["revision"], 2)
        self.assertEqual(restored["modules"], [])
        self.assertFalse(self.store.get_status()["pending_apply"])
        self.assertEqual(len(list((compiled / "releases").iterdir())), 2)

    def test_health_failure_restores_release_and_clears_gate(self) -> None:
        compiled = self.root / "compiled"
        token = self.root / "restart.token"
        token.write_text("configuration-fingerprint\nassets-revision=\n")
        first = compiler.apply_overlays(
            self.store, 0, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        prior = (compiled / "current").resolve()
        entry, blobs = self.custom_item()
        self.store.apply_mutations(0, upserts=[entry], blobs=blobs)
        response = unittest.mock.Mock(status_code=503)
        with unittest.mock.patch.object(compiler.httpx, "get", return_value=response):
            with self.assertRaisesRegex(compiler.ApplyError, "Health check failed"):
                compiler.apply_overlays(
                    self.store,
                    1,
                    base_dir=self.base,
                    compiled_dir=compiled,
                    restart_token_file=token,
                    health_url="http://invalid.test/health",
                    health_timeout=0.01,
                    health_interval=0.005,
                )
        self.assertEqual((compiled / "current").resolve(), prior)
        self.assertEqual(
            token.read_text().splitlines(), ["configuration-fingerprint", f"assets-revision={first['generation']}"]
        )
        self.assertEqual(json.loads((compiled / "apply-status.json").read_bytes())["state"], "rolled_back")
        self.assertTrue(self.store.get_status()["pending_apply"])
        with unittest.mock.patch.object(npps4.config.config, "get_compiled_assets_directory", return_value=compiled):
            self.assertFalse(npps4.config.config.release_pending())

    def test_failed_validation_preserves_pointers_token_and_staged_changes(self) -> None:
        compiled = self.root / "compiled"
        token = self.root / "restart.token"
        token.write_text("fingerprint\nassets-revision=old\n")
        compiler.apply_overlays(
            self.store, 0, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        prior = (compiled / "current").resolve()
        metadata = json.loads((self.base / "items/catalog_meta.json").read_bytes())
        document = metadata["documents"]["general"]["2"]
        document["archived"] = True
        entry = {"domain": "items", "kind": "general", "entry_key": "2", "payload": document, "blob_refs": []}
        self.store.apply_mutations(0, upserts=[entry])
        with self.assertRaisesRegex(compiler.ApplyError, "protected currency"):
            compiler.apply_overlays(
                self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
            )
        self.assertEqual((compiled / "current").resolve(), prior)
        self.assertFalse((compiled / ".previous-1").exists())
        self.assertEqual(token.read_text(), "fingerprint\nassets-revision=old\n")
        self.assertTrue(self.store.get_status()["pending_apply"])
        self.assertEqual(compiler.discard_overlays(self.store, 1, base_dir=self.base, compiled_dir=compiled), 2)
        self.assertFalse(self.store.get_status()["pending_apply"])

    def test_admin_only_apply_omits_unit_module_and_restart(self) -> None:
        self.create_admin_unit_catalog()
        compiled = self.root / "compiled"
        token = self.root / "restart.token"
        token.write_text("fingerprint\nassets-revision=old\n")
        entry = {
            "domain": "units",
            "kind": "override",
            "entry_key": "3989",
            "payload": {"unitId": 3989, "changes": {}, "metadata": {"note": "draft"}},
            "blob_refs": [],
            "gameplay_affecting": False,
        }
        self.store.apply_mutations(0, upserts=[entry])
        result = compiler.apply_overlays(
            self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        self.assertFalse(result["gameplay_changed"])
        self.assertEqual(result["modules"], [])
        self.assertEqual(token.read_text(), "fingerprint\nassets-revision=old\n")

    def test_symlinked_compiled_root_and_lock_are_rejected(self) -> None:
        target = self.root / "actual"
        target.mkdir()
        compiled = self.root / "compiled"
        compiled.symlink_to(target, target_is_directory=True)
        with self.assertRaises(compiler.ApplyError):
            compiler.apply_overlays(self.store, 0, base_dir=self.base, compiled_dir=compiled, health_url="")
        compiled.unlink()
        compiled.mkdir()
        (compiled / ".apply.lock").symlink_to(target / "lock")
        with self.assertRaises(compiler.ApplyError):
            compiler.apply_overlays(self.store, 0, base_dir=self.base, compiled_dir=compiled, health_url="")

    def test_items_clone_tables_and_emit_exact_hashed_archives(self) -> None:
        entry, blobs = self.custom_item()
        self.store.apply_mutations(0, upserts=[entry], blobs=blobs)
        output = compile_items.compile_items(
            self.base, self.root / "compiled/items", self.store.list_entries("items"), self.store.get_blob, "one"
        )
        database = output / "item.db_"
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0], 22
            )
            self.assertEqual(
                connection.execute("SELECT buff_amount FROM buff_item_m WHERE item_id=1000001").fetchone()[0], 3
            )
        database_digest = support.digest_file(database)
        package = output / "client/update" / f"item_db_{database_digest[:8]}.zip"
        with zipfile.ZipFile(package) as archive:
            self.assertEqual(archive.namelist(), ["db/item/item.db_"])
            self.assertEqual(archive.read(archive.namelist()[0]), database.read_bytes())
        assets = json.loads((output / "assets_manifest.json").read_bytes())["assets"]
        asset_package = (
            output / "client/update" / f"item_assets_{hashlib.sha256(support.json_bytes(assets)).hexdigest()[:8]}.zip"
        )
        with zipfile.ZipFile(asset_package) as archive:
            self.assertEqual(archive.namelist(), list(assets))
        npps4.system.item_catalog._validate_item_files(database, output / "catalog_meta.json", package, database_digest)

    def test_protected_currency_rejected(self) -> None:
        metadata = json.loads((self.base / "items/catalog_meta.json").read_bytes())
        document = metadata["documents"]["general"]["2"]
        document["archived"] = True
        entry = {"domain": "items", "kind": "general", "entry_key": "2", "payload": document, "blob_refs": []}
        with self.assertRaisesRegex(ValueError, "protected currency"):
            compile_items.compile_items(self.base, self.root / "compiled/items", [entry], self.store.get_blob, "one")

    @unittest.skipUnless((RELEASE / "units-bundle.zip").is_file(), "real unit release unavailable")
    def test_real_unit_growth_custom_and_hashed_packages(self) -> None:
        base = self.base / "units"
        base.mkdir(parents=True)
        with zipfile.ZipFile(RELEASE / "units-bundle.zip") as archive:
            for name in ("unit.db_", "unit_catalog.sqlite", "catalog_meta.json"):
                (base / name).write_bytes(archive.read(name))
        with contextlib.closing(sqlite3.connect(base / "unit_catalog.sqlite")) as connection:
            docs = {
                name: json.loads(value)
                for name, value in connection.execute("SELECT name,document_json FROM catalog_documents")
            }
        rules = docs["editor-rules"]["units"]
        edited = next(key for key, rule in rules.items() if rule[3] == 500 and int(key) != 3989)
        unedited = next(key for key, rule in rules.items() if rule[3] == 500 and key != edited)
        base_id = docs["custom-rules"]["bases"]["R.Pure"]
        cap = rules[str(base_id)][3]
        image = tests.item_png_fixtures.rgba_png(512, 720)
        digest = hashlib.sha256(image).hexdigest()
        override = {
            "domain": "units",
            "kind": "override",
            "entry_key": edited,
            "blob_refs": [],
            "payload": {
                "unitId": int(edited),
                "changes": {"stat.1": rules[edited][4][1] + 10},
                "growth": {"mode": "manual", "curve": 1, "levels": [1, 100, 500], "edits": {"manual.101.0": "2"}},
            },
        }
        custom = {
            "domain": "units",
            "kind": "custom",
            "entry_key": "1000001",
            "blob_refs": [digest],
            "payload": {
                "name": "Custom",
                "title": "",
                "baseId": base_id,
                "rarity": "R",
                "color": "Pure",
                "awakenedOnly": False,
                "sid": 0,
                "skillName": "",
                "lead": 0,
                "bonusTag": 0,
                "bonusColor": 1,
                "growth": {"mode": "original", "curve": 1, "levels": [1, cap], "edits": {}},
                "changes": {},
                "art": {"main": digest},
            },
        }
        self.store.apply_mutations(0, upserts=[override, custom], blobs={digest: image})
        output = compile_units.compile_units(
            self.base, self.root / "compiled/units", self.store.list_entries("units"), self.store.get_blob, "generation"
        )
        metadata = json.loads((output / "catalog_meta.json").read_bytes())
        self.assertGreaterEqual(metadata["unit_level_limit_ids"][edited], 3)
        self.assertEqual(metadata["unit_level_limit_ids"][unedited], 1)
        with contextlib.closing(sqlite3.connect(output / "unit.db_")) as database:
            schema = database.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE type IN ('table','index') ORDER BY type,name"
            ).fetchall()
            digest_schema = hashlib.sha256(
                json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode()
            ).hexdigest()
            self.assertEqual(digest_schema, npps4.system.unit_catalog._NATIVE_SCHEMA_SHA256)
            self.assertEqual(
                database.execute(
                    "SELECT COUNT(*) FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=1"
                ).fetchone()[0],
                401,
            )
        package = next((output / "client/update").glob("unit_db_*.zip"))
        self.assertEqual(package.stem, "unit_db_" + support.digest_file(package)[:8])
        with zipfile.ZipFile(package) as archive:
            self.assertEqual(set(archive.namelist()), {"db/unit/unit.db_", "db/unit/custom_card_art.json"})
        assets = json.loads((output / "assets_manifest.json").read_bytes())["assets"]
        self.assertTrue(
            (
                output
                / "client/update"
                / f"unit_assets_{hashlib.sha256(support.json_bytes(assets)).hexdigest()[:8]}.zip"
            ).exists()
        )
        self.assertTrue((output / "custom_card_art.json").is_file())
        invalid = {
            "domain": "units",
            "kind": "override",
            "entry_key": "3989",
            "payload": {"unitId": 3989, "changes": {"stat.0": 10}},
            "blob_refs": [],
        }
        with self.assertRaisesRegex(ValueError, "placeholder"):
            compile_units.compile_units(
                self.base, self.root / "invalid-unit", [invalid], self.store.get_blob, "generation"
            )
        with contextlib.closing(sqlite3.connect(output / "unit_catalog.sqlite")) as connection:
            self.assertIsNotNone(
                connection.execute(
                    "SELECT 1 FROM catalog_documents WHERE name=?", ("original_unit:" + edited,)
                ).fetchone()
            )

    def test_admin_only_unit_is_omitted(self) -> None:
        self.create_admin_unit_catalog()
        entry = {
            "domain": "units",
            "kind": "override",
            "entry_key": "3989",
            "blob_refs": [],
            "payload": {"unitId": 3989, "changes": {}, "metadata": {"note": "draft"}},
        }
        self.assertIsNone(
            compile_units.compile_units(self.base, self.root / "units", [entry], self.store.get_blob, "one")
        )
        self.assertFalse((self.root / "units").exists())

    @unittest.skipUnless((RELEASE / "units-bundle.zip").is_file(), "real unit release unavailable")
    def test_custom_crop_position_change_does_not_restart_or_change_client_zip(self) -> None:
        source = self.base / "units"
        source.mkdir(parents=True)
        with zipfile.ZipFile(RELEASE / "units-bundle.zip") as archive:
            for name in ("unit.db_", "unit_catalog.sqlite", "catalog_meta.json"):
                (source / name).write_bytes(archive.read(name))
        with contextlib.closing(sqlite3.connect(source / "unit_catalog.sqlite")) as connection:
            docs = {
                name: json.loads(value)
                for name, value in connection.execute("SELECT name,document_json FROM catalog_documents")
            }
        base_id = docs["custom-rules"]["bases"]["R.Pure"]
        cap = docs["editor-rules"]["units"][str(base_id)][3]
        image = tests.item_png_fixtures.rgba_png(512, 720)
        digest = hashlib.sha256(image).hexdigest()
        document = {
            "name": "Custom",
            "title": "",
            "baseId": base_id,
            "rarity": "R",
            "color": "Pure",
            "awakenedOnly": False,
            "sid": 0,
            "skillName": "",
            "lead": 0,
            "bonusTag": 0,
            "bonusColor": 1,
            "growth": {"mode": "original", "curve": 1, "levels": [1, cap], "edits": {}},
            "changes": {},
            "art": {"main": digest},
            "frames": {"main": {"mode": "crop", "zoom": 120, "x": 0.2, "y": 0.3, "rendered": digest}},
        }
        entry = {
            "domain": "units",
            "kind": "custom",
            "entry_key": "1000001",
            "payload": document,
            "blob_refs": [digest],
        }
        self.store.apply_mutations(0, upserts=[entry], blobs={digest: image})
        compiled, token = self.root / "compiled", self.root / "restart.token"
        token.write_text("fingerprint\nassets-revision=old\n")
        first = compiler.apply_overlays(
            self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        first_unit = (compiled / "current/units").resolve()
        before = {path.name: path.read_bytes() for path in (first_unit / "client/update").iterdir()}
        changed = copy.deepcopy(document)
        changed["frames"]["main"]["x"] = 0.8
        self.store.apply_mutations(1, upserts=[entry | {"payload": changed}])
        second = compiler.apply_overlays(
            self.store, 2, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        after = {path.name: path.read_bytes() for path in (compiled / "current/units/client/update").iterdir()}
        self.assertTrue(first["gameplay_changed"])
        self.assertFalse(second["gameplay_changed"])
        self.assertEqual(before, after)
        self.assertEqual(token.read_text().splitlines(), ["fingerprint", f"assets-revision={first['generation']}"])

    @unittest.skipUnless((RELEASE / "songs-bundle.zip").is_file(), "real song release unavailable")
    def test_real_song_chart_rotation_assets_and_live_package(self) -> None:
        source = self.base / "songs"
        source.mkdir(parents=True)
        with zipfile.ZipFile(RELEASE / "songs-bundle.zip") as archive:
            archive.extractall(source)
        image = tests.item_png_fixtures.rgba_png(32, 32)
        notes = json.dumps([tests.song_overlay_fixtures.NOTE]).encode()
        image_digest = hashlib.sha256(image).hexdigest()
        chart_digest = hashlib.sha256(notes).hexdigest()
        track = tests.song_overlay_fixtures.track(10001, 50001, 50001, "special")
        virtual = tests.song_overlay_fixtures.ASSET
        track["asset_overrides"] = {virtual: image_digest}
        track["settings"][0]["random_chart"] = {"algorithm": "sm-new-random-v2", "stage_level": 1, "enabled": True}
        track["settings"][0]["entries"][0]["goal_rewards"] = [{"template": "goal-1-rank-1", "overrides": {}}]
        rows = [
            {
                "domain": "songs",
                "kind": "track",
                "entry_key": "10001",
                "payload": {"document": track, "charts": {"Example.json": chart_digest}},
                "blob_refs": [image_digest, chart_digest],
            },
            {
                "domain": "songs",
                "kind": "rotation",
                "entry_key": "custom",
                "payload": {
                    "rotation_group_id": 12345,
                    "live_difficulty_id": 50001,
                    "base_date": "2026-12-25 00:00:00",
                },
                "blob_refs": [],
            },
        ]
        self.store.apply_mutations(0, upserts=rows, blobs={image_digest: image, chart_digest: notes})
        output = npps4.static_assets.compile_songs.compile_songs(
            self.base, self.root / "compiled/songs", self.store.list_entries("songs"), self.store.get_blob, "generation"
        )
        database = output / "live.db_"
        package = output / "client/update" / f"live_db_{support.digest_file(database)[:8]}.zip"
        self.assertTrue(package.is_file())
        with zipfile.ZipFile(package) as archive:
            self.assertEqual(archive.read("db/live/live.db_"), database.read_bytes())
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute("SELECT live_track_id FROM live_track_m WHERE live_track_id=10001").fetchone(),
                (10001,),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM special_live_rotation_m WHERE rotation_group_id=12345"
                ).fetchone(),
                (1,),
            )
            self.assertEqual(
                connection.execute("SELECT count(*) FROM live_goal_reward_m WHERE live_difficulty_id=50001").fetchone(),
                (1,),
            )
        with zipfile.ZipFile(output / "client/live_packages/10001.zip") as archive:
            self.assertEqual(archive.read(virtual), image)
        self.assertEqual(
            (output / "beatmaps/Live_0001.json").stat().st_ino, (source / "beatmaps/Live_0001.json").stat().st_ino
        )
        self.assertFalse(any(path.is_symlink() for path in output.rglob("*")))
        metadata = json.loads((output / "catalog_meta.json").read_bytes())
        self.assertEqual(metadata["random_charts"]["50001"]["algorithm"], "sm-new-random-v2")
        with unittest.mock.patch.object(npps4.system.song_catalog, "module_root", return_value=output.resolve()):
            self.assertEqual(npps4.system.song_catalog.get_live_db_path(), database.resolve())

    @unittest.skipUnless(
        all((RELEASE / f"{name}-bundle.zip").is_file() for name in ("units", "items", "songs", "events")),
        "real resources release unavailable",
    )
    def test_real_event_drafts_stay_private_and_publication_is_pinned(self) -> None:
        for module in ("units", "songs", "events"):
            target = self.base / module
            target.mkdir(parents=True)
            with zipfile.ZipFile(RELEASE / f"{module}-bundle.zip") as archive:
                archive.extractall(target)
        image = tests.item_png_fixtures.rgba_png(1380, 640)
        digest = hashlib.sha256(image).hexdigest()
        identity, draft_id, stroll_id = "a" * 32, "b" * 32, "c" * 32
        event = {
            "k": 1,
            "team": 1,
            "multi": False,
            "focus": [1004],
            "name": "Published event",
            "songs": [["0", "t1"]],
            "song_pool_mode": "merged",
            "times": ["2027-01-02T16:00", "2027-01-09T15:00", "2027-01-09T15:10", "2027-01-16T15:00"],
            "rows": [[0, "100", "0", "u1004", "1"], [1, "1", "100", "general:3", "1"]],
            "art": {"banner": digest, "background": digest},
            "revision": 1,
        }
        event_fields = {key: value for key, value in event.items() if key in npps4.admin_api.events.Event.model_fields}
        timing = npps4.admin_api.event_release.timeline(npps4.admin_api.events.Event.model_validate(event_fields))
        publication = timing | {
            "kind": "score_match",
            "state": "published",
            "event_id": 103,
            "revision": 1,
            "saved_revision": 1,
        }
        draft = event | {"name": "Private draft"}
        stroll = event | {"k": 5, "name": "Adventure Stroll", "songs": [["route", "t1"]], "song_pool_mode": None}
        entries = [
            {"domain": "events", "kind": "event", "entry_key": identity, "payload": event, "blob_refs": [digest]},
            {"domain": "events", "kind": "publication", "entry_key": identity, "payload": publication, "blob_refs": []},
            {
                "domain": "events",
                "kind": "event",
                "entry_key": draft_id,
                "payload": draft,
                "blob_refs": [digest],
                "gameplay_affecting": False,
            },
            {
                "domain": "events",
                "kind": "event",
                "entry_key": stroll_id,
                "payload": stroll,
                "blob_refs": [digest],
                "gameplay_affecting": False,
            },
        ]
        self.store.apply_mutations(0, upserts=entries, blobs={digest: image}, extra_meta={"next_event_id": 104})
        source = self.base / "events/event_catalog.sqlite"
        with contextlib.closing(sqlite3.connect(source)) as connection:
            shared = connection.execute(
                "SELECT key,value FROM catalog_meta WHERE key LIKE 'shared:%' ORDER BY key"
            ).fetchall()
        output = npps4.static_assets.compile_events.compile_events(
            self.base,
            self.root / "compiled/events",
            self.store.list_entries("events"),
            self.store.get_blob,
            "generation",
            next_event_id=104,
        )
        with contextlib.closing(sqlite3.connect(output / "event_catalog.sqlite")) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT key,value FROM catalog_meta WHERE key LIKE 'shared:%' ORDER BY key"
                ).fetchall(),
                shared,
            )
            self.assertEqual(connection.execute("SELECT count(*) FROM events").fetchone()[0], 3)
        installed = json.loads((output / "installed.json").read_bytes())
        schedule = json.loads((output / "schedule.json").read_bytes())
        self.assertEqual(set(installed["entries"]), {identity})
        self.assertEqual(len(schedule["events"]), 1)
        self.assertFalse((output / f"definitions/{draft_id}/assets/banner.png").exists())
        self.assertFalse((output / f"definitions/{stroll_id}/assets/banner.png").exists())
        catalog = json.loads((output / "score_match_presentation.json").read_bytes())
        presentation = npps4.download.event_presentation.Store(output)
        presentation.static = output / "client"
        revision = catalog["bindings"][identity]
        self.assertEqual(presentation.release(revision, catalog)["revision"], revision)
        runtime = json.loads((output / f"definitions/{identity}/runtime.json").read_bytes())
        compiled = npps4.system.events.simplified.compile_event(
            runtime,
            output / f"definitions/{identity}",
            live_database=self.base / "songs/live.db_",
            beatmaps_dir=self.base / "songs/beatmaps",
        )
        self.assertEqual(compiled.instance_key, identity)
        changed = event | {"name": "Private revision", "revision": 2}
        changed_entries = [entries[0] | {"payload": changed}, entries[1], *entries[2:]]
        with self.assertRaisesRegex(ValueError, "pinned saved event revision"):
            npps4.static_assets.compile_events.compile_events(
                self.base,
                self.root / "compiled/rejected",
                changed_entries,
                self.store.get_blob,
                "generation",
                next_event_id=104,
            )
        pinned_publication = publication | {"snapshot": {"document": event}}
        changed_entries[1] = entries[1] | {"payload": pinned_publication, "blob_refs": [digest]}
        pinned = npps4.static_assets.compile_events.compile_events(
            self.base,
            self.root / "compiled/pinned",
            changed_entries,
            self.store.get_blob,
            "generation",
            next_event_id=104,
        )
        self.assertEqual(
            json.loads((pinned / f"definitions/{identity}/runtime.json").read_bytes())["name"], "Published event"
        )
        with contextlib.closing(sqlite3.connect(pinned / "event_catalog.sqlite")) as connection:
            self.assertEqual(
                connection.execute("SELECT name FROM events WHERE event_id=?", (identity,)).fetchone()[0],
                "Private revision",
            )

    @unittest.skipUnless((RELEASE / "manifest.json").is_file(), "real resources release unavailable")
    def test_real_installed_release_round_trip(self) -> None:
        destination = self.root / "official"
        npps4.static_assets.fetch.install_release("resources", "v59.4.0-resources", destination, from_dir=RELEASE)
        base = destination / "current"
        compiled = self.root / "compiled"
        store = npps4.static_assets.overlay_store.OverlayStore(self.root / "full.sqlite", base_dir=base)
        initial = compiler.apply_overlays(store, 0, base_dir=base, compiled_dir=compiled, health_url="")
        with contextlib.closing(sqlite3.connect(base / "units/unit_catalog.sqlite")) as connection:
            rules = json.loads(
                connection.execute("SELECT document_json FROM catalog_documents WHERE name='editor-rules'").fetchone()[
                    0
                ]
            )["units"]
        selected = next(key for key, value in rules.items() if value[3] == 500 and int(key) != 3989)
        unit = {
            "domain": "units",
            "kind": "override",
            "entry_key": selected,
            "payload": {
                "unitId": int(selected),
                "changes": {"stat.1": rules[selected][4][1] + 10},
                "growth": {"mode": "manual", "curve": 1, "levels": [1, 100, 500], "edits": {"manual.101.0": "2"}},
            },
            "blob_refs": [],
        }
        item, item_blobs = self.custom_item()
        notes = json.dumps([tests.song_overlay_fixtures.NOTE]).encode()
        image = tests.item_png_fixtures.rgba_png(32, 32)
        note_digest, image_digest = hashlib.sha256(notes).hexdigest(), hashlib.sha256(image).hexdigest()
        track = tests.song_overlay_fixtures.track(10001, 50001, 50001, "special")
        track["asset_overrides"] = {tests.song_overlay_fixtures.ASSET: image_digest}
        song = {
            "domain": "songs",
            "kind": "track",
            "entry_key": "10001",
            "payload": {"document": track, "charts": {"Example.json": note_digest}},
            "blob_refs": [note_digest, image_digest],
        }
        event_art = tests.item_png_fixtures.rgba_png(1380, 640)
        art_digest = hashlib.sha256(event_art).hexdigest()
        identity = "d" * 32
        event = {
            "domain": "events",
            "kind": "event",
            "entry_key": identity,
            "gameplay_affecting": False,
            "blob_refs": [art_digest],
            "payload": {
                "k": 1,
                "team": 1,
                "multi": False,
                "focus": [int(selected)],
                "name": "Private draft",
                "songs": [["0", "t10001"]],
                "song_pool_mode": "merged",
                "times": ["2027-01-02T16:00", "2027-01-09T15:00", "2027-01-09T15:10", "2027-01-16T15:00"],
                "rows": [[0, "100", "0", f"u{selected}", "1"], [1, "1", "100", "general:3", "1"]],
                "art": {"banner": art_digest, "background": art_digest},
                "revision": 1,
            },
        }
        blobs = item_blobs | {note_digest: notes, image_digest: image, art_digest: event_art}
        store.apply_mutations(0, upserts=[unit, item, song, event], blobs=blobs)
        result = compiler.apply_overlays(store, 1, base_dir=base, compiled_dir=compiled, health_url="")
        self.assertEqual(result["modules"], ["events", "items", "songs", "units"])
        release = (compiled / "current").resolve()
        self.assertFalse(any(path.is_symlink() for path in release.rglob("*")))
        self.assertTrue((release / "events/event_catalog.sqlite").is_file())
        with contextlib.closing(sqlite3.connect(release / "events/event_catalog.sqlite")) as connection:
            self.assertEqual(
                connection.execute("SELECT state FROM events WHERE event_id=?", (identity,)).fetchone(),
                ("unpublished",),
            )
        self.assertEqual((release / "events/schedule.json").read_bytes(), (base / "events/schedule.json").read_bytes())
        with (
            unittest.mock.patch.object(npps4.config.config, "get_compiled_assets_directory", return_value=compiled),
            unittest.mock.patch.object(npps4.config.config, "get_base_assets_directory", return_value=base),
        ):
            self.assertEqual(npps4.system.unit_catalog.get_bundle().directory, release / "units")
            self.assertGreaterEqual(npps4.system.unit_catalog.get_unit_level_limit_id(int(selected)), 3)
            self.assertEqual(npps4.system.item_catalog.get_item_db_path(), release / "items/item.db_")
            self.assertEqual(npps4.system.song_catalog.get_live_db_path(), release / "songs/live.db_")
            self.assertEqual(npps4.download.event_presentation.get_store(base).read_catalog()["bindings"], {})
            restored = compiler.rollback_overlays(
                store, 1, initial["snapshot_id"], base_dir=base, compiled_dir=compiled, health_url=""
            )
            self.assertEqual(restored["modules"], [])
            self.assertEqual(npps4.system.unit_catalog.get_bundle().directory, (base / "units").resolve())
            self.assertEqual(npps4.system.unit_catalog.get_unit_level_limit_id(int(selected)), 1)
            self.assertEqual(npps4.system.item_catalog.get_item_db_path(), (base / "items/item.db_").resolve())
            self.assertEqual(npps4.system.song_catalog.get_live_db_path(), (base / "songs/live.db_").resolve())
        self.assertFalse(store.get_status()["pending_apply"])
        token = self.root / "restart.token"
        token.write_text("fingerprint\nassets-revision=keep\n")
        draft_event = event | {"payload": event["payload"] | {"songs": [["0", "t1"]]}}
        store.apply_mutations(2, upserts=[draft_event], blobs={art_digest: event_art})
        draft_only = compiler.apply_overlays(
            store, 3, base_dir=base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        self.assertEqual(draft_only["modules"], ["events"])
        self.assertFalse(draft_only["gameplay_changed"])
        self.assertEqual(token.read_text(), "fingerprint\nassets-revision=keep\n")

    def test_event_artwork_encrypts_and_matches_runtime_manifest(self) -> None:
        image = PIL.Image.new("RGBA", (1380, 640), (20, 40, 80, 255))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        content = buffer.getvalue()
        key = "a" * 32
        base = f"definitions/{key}"
        files = {f"{base}/assets/banner.png": content, f"{base}/assets/background.png": content}
        catalogs = {"schema_version": 1, "bindings": {}, "releases": {}}
        binding, assets = event_artwork.package(files, key, {"name": "Example Event"}, "score_match", catalogs)
        revision = binding["revision"]
        self.assertEqual(
            revision, hashlib.sha256(support.json_bytes({"name": "Example Event"}) + content + content).hexdigest()[:32]
        )
        root = f"client/event-presentations/releases/{revision}"
        manifest = json.loads(files[f"{root}/manifest.json"])
        npps4.download.event_presentation.validate_manifest(manifest)
        self.assertEqual(len(manifest["files"]), 28)
        self.assertEqual(set(assets), {"banner", "background", "navi", "info", "token"})
        texture_name = next(name for name in manifest["files"] if name.endswith(".texb") and not name.startswith("en/"))
        encrypted = files[f"{root}/files/{texture_name}"]
        context, _ = honkypy.decrypt_setup_probe(pathlib.PurePosixPath(texture_name).name, encrypted[:16])
        decoded = context.decrypt_block(encrypted[context.HEADER_SIZE :])
        self.assertEqual(decoded[:4], b"TEXB")
        self.assertIn(b"TIMG", decoded)
        package_path = "client/" + binding["zip_path"]
        with zipfile.ZipFile(io.BytesIO(files[package_path])) as archive:
            self.assertEqual(set(archive.namelist()), set(manifest["files"]))
            self.assertTrue(all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist()))
        for name, data in files.items():
            target = self.root / "events" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        store = npps4.download.event_presentation.Store(self.root / "events")
        store.static = self.root / "events/client"
        self.assertEqual(store.release(revision, catalogs)["revision"], revision)

    def test_token_validation_and_rollback_clear_gate(self) -> None:
        compiled = self.root / "compiled"
        token = self.root / "restart.token"
        token.write_text("fingerprint\nassets-revision=old\n")
        first = compiler.apply_overlays(
            self.store, 0, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        prior = (compiled / "current").resolve()
        entry, blobs = self.custom_item()
        self.store.apply_mutations(0, upserts=[entry], blobs=blobs)

        # Empty restart token must fail before writing "checking" or swapping current.
        token.write_text("")
        with self.assertRaisesRegex(compiler.ApplyError, "configuration fingerprint"):
            compiler.apply_overlays(
                self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
            )
        self.assertEqual((compiled / "current").resolve(), prior)
        self.assertEqual(json.loads((compiled / "apply-status.json").read_bytes())["state"], "active")

        # Post-swap token write error must still clear caches, mark rolled_back, and remove staging dir.
        token.write_text("fingerprint\nassets-revision=old\n")
        with (
            unittest.mock.patch.object(compiler, "_update_token", side_effect=OSError("disk full")) as update_token,
            unittest.mock.patch.object(npps4.system.score_match, "refresh_shared_rules") as refresh_sm,
            unittest.mock.patch.object(npps4.system.team_duty_drops, "refresh_table") as refresh_duty,
        ):
            with self.assertRaisesRegex(compiler.ApplyError, "disk full"):
                compiler.apply_overlays(
                    self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
                )
        self.assertEqual(update_token.call_count, 1)
        self.assertGreaterEqual(refresh_sm.call_count, 2)
        self.assertGreaterEqual(refresh_duty.call_count, 2)
        self.assertEqual((compiled / "current").resolve(), prior)
        self.assertEqual(json.loads((compiled / "apply-status.json").read_bytes())["state"], "rolled_back")
        self.assertEqual([path.resolve() for path in (compiled / "releases").iterdir()], [prior])
        with unittest.mock.patch.object(npps4.config.config, "get_compiled_assets_directory", return_value=compiled):
            self.assertFalse(npps4.config.config.release_pending())

        # Token restoration failure during health rollback must still clear apply-status.json.
        original_update = compiler._update_token
        calls = 0

        def fail_on_restore(path: pathlib.Path, generation: str | None) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("restore failed")
            original_update(path, generation)

        response = unittest.mock.Mock(status_code=503)
        with (
            unittest.mock.patch.object(compiler, "_update_token", side_effect=fail_on_restore),
            unittest.mock.patch.object(compiler.httpx, "get", return_value=response),
        ):
            with self.assertRaisesRegex(compiler.ApplyError, "restore failed"):
                compiler.apply_overlays(
                    self.store,
                    1,
                    base_dir=self.base,
                    compiled_dir=compiled,
                    restart_token_file=token,
                    health_url="http://invalid.test/health",
                    health_timeout=0.01,
                    health_interval=0.005,
                )
        self.assertEqual((compiled / "current").resolve(), prior)
        self.assertEqual(json.loads((compiled / "apply-status.json").read_bytes())["state"], "rolled_back")
        self.assertEqual([path.resolve() for path in (compiled / "releases").iterdir()], [prior])
        with unittest.mock.patch.object(npps4.config.config, "get_compiled_assets_directory", return_value=compiled):
            self.assertFalse(npps4.config.config.release_pending())

    def test_failed_rollback_preserves_staged_entries_and_blobs(self) -> None:
        compiled = self.root / "compiled"
        token = self.root / "restart.token"
        token.write_text("fingerprint\nassets-revision=\n")
        first = compiler.apply_overlays(
            self.store, 0, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        entry, blobs = self.custom_item()
        digest = next(iter(blobs))
        self.store.apply_mutations(0, upserts=[entry], blobs=blobs)
        second = compiler.apply_overlays(
            self.store, 1, base_dir=self.base, compiled_dir=compiled, restart_token_file=token, health_url=""
        )
        prior = (compiled / "current").resolve()

        # Invalid health timing must be rejected before touching the store.
        with self.assertRaises(ValueError):
            compiler.rollback_overlays(
                self.store,
                1,
                first["snapshot_id"],
                base_dir=self.base,
                compiled_dir=compiled,
                restart_token_file=token,
                health_timeout=-1.0,
            )

        # Stage another blob that is NOT in first["snapshot_id"].
        extra_image = tests.item_png_fixtures.rgba_png(16, 16)
        extra_digest = hashlib.sha256(extra_image).hexdigest()
        virtual = "assets/image/item/extra.png"
        extra_row = item_validation.GeneralItem(
            item_id=1000002, name="Extra", item_category_id=7, icon_image_asset=virtual
        )
        extra_entry = {
            "domain": "items",
            "kind": "general",
            "entry_key": "1000002",
            "payload": {
                "origin": "custom",
                "archived": False,
                "item": extra_row.model_dump(by_alias=True),
                "asset_overrides": {virtual: extra_digest},
            },
            "blob_refs": [extra_digest],
        }
        self.store.apply_mutations(1, upserts=[extra_entry], blobs={extra_digest: extra_image})

        response = unittest.mock.Mock(status_code=503)
        with unittest.mock.patch.object(compiler.httpx, "get", return_value=response):
            with self.assertRaisesRegex(compiler.ApplyError, "Health check failed"):
                compiler.rollback_overlays(
                    self.store,
                    2,
                    first["snapshot_id"],
                    base_dir=self.base,
                    compiled_dir=compiled,
                    restart_token_file=token,
                    health_url="http://invalid.test/health",
                    health_timeout=0.01,
                    health_interval=0.005,
                )
        self.assertEqual((compiled / "current").resolve(), prior)
        self.assertEqual(self.store.get_meta("staged_revision"), 2)
        self.assertEqual(self.store.get_meta("applied_generation"), second["generation"])
        self.assertEqual({item["entry_key"] for item in self.store.list_entries()}, {"1000001", "1000002"})
        self.assertEqual(self.store.get_blob(extra_digest), extra_image)
        self.assertEqual(self.store.get_blob(digest), blobs[digest])
        self.assertEqual(json.loads((compiled / "apply-status.json").read_bytes())["state"], "rolled_back")

    def test_item_defaults_alias_recovery_subtable_and_canonical_key(self) -> None:
        # Omitted origin/archived/asset_overrides and encryption_release_id field name normalize cleanly.
        entry = {
            "domain": "items",
            "kind": "general",
            "entry_key": "1000005",
            "payload": {
                "item": {
                    "item_id": 1000005,
                    "name": "Normalized",
                    "item_category_id": 7,
                    "encryption_release_id": 42,
                }
            },
            "blob_refs": [],
        }
        output = compile_items.compile_items(self.base, self.root / "items-norm", [entry], self.store.get_blob, "one")
        metadata = json.loads((output / "catalog_meta.json").read_bytes())
        saved = metadata["documents"]["general"]["1000005"]
        self.assertEqual(saved["origin"], "custom")
        self.assertFalse(saved["archived"])
        self.assertEqual(saved["asset_overrides"], {})
        self.assertEqual(saved["item"]["_encryption_release_id"], 42)
        with contextlib.closing(sqlite3.connect(output / "item.db_")) as connection:
            self.assertEqual(
                connection.execute("SELECT _encryption_release_id FROM kg_item_m WHERE item_id=1000005").fetchone(),
                (42,),
            )

        # Recovery item with a general sub-table must fail closed.
        bad_recovery = {
            "domain": "items",
            "kind": "recovery",
            "entry_key": "1000006",
            "payload": {
                "item": {
                    "recovery_item_id": 1000006,
                    "name": "Bad Recovery",
                    "description": "Invalid recovery item",
                    "recovery_type": 1,
                    "recovery_value": 10,
                },
                "buff": {
                    "item_id": 1000006,
                    "buff_type": 1,
                    "buff_logic": 2,
                    "buff_amount": 3,
                    "limit_logic": 0,
                    "limit_amount": 0,
                },
            },
            "blob_refs": [],
        }
        with self.assertRaisesRegex(ValueError, "general sub-tables"):
            compile_items.compile_items(
                self.base, self.root / "items-bad-rec", [bad_recovery], self.store.get_blob, "one"
            )

        # Non-canonical leading-zero numeric keys must be rejected.
        bad_key = entry | {"entry_key": "01000005"}
        with self.assertRaisesRegex(ValueError, "Non-canonical"):
            compile_items.compile_items(self.base, self.root / "items-bad-key", [bad_key], self.store.get_blob, "one")

    @unittest.skipUnless((RELEASE / "units-bundle.zip").is_file(), "real unit release unavailable")
    def test_real_unit_override_none_fields_and_baseline_base_id_and_canonical_key(self) -> None:
        source = self.base / "units"
        source.mkdir(parents=True)
        with zipfile.ZipFile(RELEASE / "units-bundle.zip") as archive:
            for name in ("unit.db_", "unit_catalog.sqlite", "catalog_meta.json"):
                (source / name).write_bytes(archive.read(name))
        with contextlib.closing(sqlite3.connect(source / "unit_catalog.sqlite")) as connection:
            docs = {
                name: json.loads(value)
                for name, value in connection.execute("SELECT name,document_json FROM catalog_documents")
            }
            base_id = docs["custom-rules"]["bases"]["R.Pure"]
            baseline_card = json.loads(
                connection.execute("SELECT card_json FROM units WHERE unit_id=?", (base_id,)).fetchone()[0]
            )
            skill_peer = next(
                int(key)
                for key, rule in docs["editor-rules"]["units"].items()
                if rule[0] and int(key) != 3989 and docs["editor-rules"]["skills"].get(str(rule[0]))
            )
        base_rule = docs["editor-rules"]["units"][str(base_id)]
        cap = base_rule[3]
        # Override serialized via model_dump() includes explicit None fields for asset_overrides/skillTemplate/growth/metadata.
        override_payload = npps4.admin_api.members.Override(
            unitId=base_id, changes={"stat.1": base_rule[4][1] + 5}
        ).model_dump()
        self.assertIsNone(override_payload["asset_overrides"])
        self.assertIsNone(override_payload["skillTemplate"])
        skill_col = docs["editor-rules"]["skills"][str(docs["editor-rules"]["units"][str(skill_peer)][0])][3][0]
        skill_value = 1 if skill_col in ("0", "4") else 10
        skill_override_payload = npps4.admin_api.members.Override(
            unitId=skill_peer, changes={f"skill.1.{skill_col}": skill_value}
        ).model_dump()
        image = tests.item_png_fixtures.rgba_png(512, 720)
        digest = hashlib.sha256(image).hexdigest()
        entries = [
            {
                "domain": "units",
                "kind": "override",
                "entry_key": str(base_id),
                "payload": override_payload,
                "blob_refs": [],
            },
            {
                "domain": "units",
                "kind": "override",
                "entry_key": str(skill_peer),
                "payload": skill_override_payload,
                "blob_refs": [],
            },
            {
                "domain": "units",
                "kind": "custom",
                "entry_key": "1000001",
                "blob_refs": [digest],
                "payload": {
                    "name": "From Baseline",
                    "title": "",
                    "baseId": base_id,
                    "rarity": "R",
                    "color": "Pure",
                    "awakenedOnly": False,
                    "sid": 0,
                    "skillName": "",
                    "lead": 0,
                    "bonusTag": 0,
                    "bonusColor": 1,
                    "growth": {"mode": "original", "curve": 1, "levels": [1, cap], "edits": {}},
                    "changes": {},
                    "art": {"main": digest},
                },
            },
        ]
        self.store.apply_mutations(0, upserts=entries, blobs={digest: image})
        output = compile_units.compile_units(
            self.base, self.root / "units-none", self.store.list_entries("units"), self.store.get_blob, "gen"
        )
        with contextlib.closing(sqlite3.connect(output / "unit_catalog.sqlite")) as connection:
            override_json = json.loads(
                connection.execute("SELECT override_json FROM units WHERE unit_id=?", (base_id,)).fetchone()[0]
            )
            self.assertNotIn("asset_overrides", override_json)
            custom_card = json.loads(
                connection.execute("SELECT card_json FROM units WHERE unit_id=1000001").fetchone()[0]
            )
        # Custom unit must derive stats from unmodified baseline baseId card, not the overridden copy.
        self.assertEqual(custom_card["stats"][-1][2], baseline_card["stats"][-1][2])

        # Non-canonical leading-zero key must be rejected.
        bad_key = entries[0] | {"entry_key": "0" + str(base_id)}
        with self.assertRaisesRegex(ValueError, "Non-canonical"):
            compile_units.compile_units(self.base, self.root / "units-bad-key", [bad_key], self.store.get_blob, "gen")

    @unittest.skipUnless((RELEASE / "songs-bundle.zip").is_file(), "real song release unavailable")
    def test_real_song_override_preserves_tech_and_replaces_rotation_schedule(self) -> None:
        source = self.base / "songs"
        source.mkdir(parents=True)
        with zipfile.ZipFile(RELEASE / "songs-bundle.zip") as archive:
            archive.extractall(source)
        metadata = npps4.system.song_catalog.CatalogMetadata.model_validate_json(
            (source / "catalog_meta.json").read_bytes()
        )
        with contextlib.closing(sqlite3.connect(source / "live.db_")) as connection:
            connection.row_factory = sqlite3.Row
            track_id = connection.execute("""
                SELECT s.live_track_id FROM live_setting_m s
                WHERE s.difficulty = 5
                  AND EXISTS (SELECT 1 FROM live_setting_m o WHERE o.live_track_id = s.live_track_id AND o.difficulty != 5)
                LIMIT 1
                """).fetchone()[0]
            tech_settings = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM live_setting_m WHERE live_track_id=? AND difficulty=5 ORDER BY live_setting_id",
                    (track_id,),
                )
            ]
            tech_setting_ids = [row["live_setting_id"] for row in tech_settings]
            tech_entries = {
                table: [
                    dict(row)
                    for row in connection.execute(
                        f'SELECT * FROM "{table}" WHERE live_setting_id IN ({",".join("?" for _ in tech_setting_ids)}) ORDER BY live_difficulty_id',
                        tech_setting_ids,
                    )
                ]
                for table in ("normal_live_m", "special_live_m", "free_live_m")
            }
            tech_diff_ids = [row["live_difficulty_id"] for rows in tech_entries.values() for row in rows]
            tech_rewards = [
                dict(row)
                for row in connection.execute(
                    f'SELECT * FROM live_goal_reward_m WHERE live_difficulty_id IN ({",".join("?" for _ in tech_diff_ids)}) ORDER BY live_goal_reward_id',
                    tech_diff_ids,
                )
            ]
            baseline_rotations = [
                dict(row)
                for row in connection.execute(
                    "SELECT rotation_group_id, live_difficulty_id, base_date FROM special_live_rotation_m ORDER BY rotation_group_id, base_date"
                )
            ]
            all_tracks = npps4.admin_api.song_store._track_rows(connection)
            all_settings = npps4.admin_api.song_store._settings(connection)
            npps4.admin_api.song_store._populate_entries(
                connection, (setting for group in all_settings.values() for setting in group), metadata
            )
            track_row = next(row for row in all_tracks if row["live_track_id"] == track_id)
            settings_for_track = all_settings[track_id]
            for setting in settings_for_track:
                for diff_entry in setting["entries"]:
                    diff_entry["goal_rewards"] = []
                setting["missing_beatmaps"] = [
                    name
                    for name in {setting["notes_setting_asset"], setting.get("notes_setting_asset_en")}
                    if name and not (source / "beatmaps" / name).is_file()
                ]
        track_doc = {
            **track_row,
            "origin": "official",
            "enabled": True,
            "archived": False,
            "name": track_row["name"] + " Edited",
            "asset_overrides": {},
            "settings": settings_for_track,
        }
        removed_rotation = baseline_rotations[0]
        kept_rotations = baseline_rotations[1:]
        entries = [
            {"domain": "songs", "kind": "track", "entry_key": str(track_id), "payload": track_doc, "blob_refs": []},
            {
                "domain": "songs",
                "kind": "rotation",
                "entry_key": "schedule",
                "payload": {"rotations": kept_rotations},
                "blob_refs": [],
            },
        ]
        output = npps4.static_assets.compile_songs.compile_songs(
            self.base, self.root / "songs-tech", entries, self.store.get_blob, "gen"
        )
        with contextlib.closing(sqlite3.connect(output / "live.db_")) as connection:
            connection.row_factory = sqlite3.Row
            after_settings = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM live_setting_m WHERE live_track_id=? AND difficulty=5 ORDER BY live_setting_id",
                    (track_id,),
                )
            ]
            after_entries = {
                table: [
                    dict(row)
                    for row in connection.execute(
                        f'SELECT * FROM "{table}" WHERE live_setting_id IN ({",".join("?" for _ in tech_setting_ids)}) ORDER BY live_difficulty_id',
                        tech_setting_ids,
                    )
                ]
                for table in ("normal_live_m", "special_live_m", "free_live_m")
            }
            after_rewards = [
                dict(row)
                for row in connection.execute(
                    f'SELECT * FROM live_goal_reward_m WHERE live_difficulty_id IN ({",".join("?" for _ in tech_diff_ids)}) ORDER BY live_goal_reward_id',
                    tech_diff_ids,
                )
            ]
            after_rotations = [
                dict(row)
                for row in connection.execute(
                    "SELECT rotation_group_id, live_difficulty_id, base_date FROM special_live_rotation_m ORDER BY rotation_group_id, base_date"
                )
            ]
        self.assertEqual(after_settings, tech_settings)
        self.assertEqual(after_entries, tech_entries)
        self.assertEqual(after_rewards, tech_rewards)
        self.assertNotIn(removed_rotation, after_rotations)
        self.assertEqual(len(after_rotations), len(kept_rotations))

        # Duplicate (rotation_group_id, base_date) in schedule must be rejected.
        dup_entry = {
            "domain": "songs",
            "kind": "rotation",
            "entry_key": "schedule",
            "payload": {"rotations": [kept_rotations[0], kept_rotations[0]]},
            "blob_refs": [],
        }
        with self.assertRaisesRegex(ValueError, "Duplicate rotation"):
            npps4.static_assets.compile_songs.compile_songs(
                self.base, self.root / "songs-dup-rot", [dup_entry], self.store.get_blob, "gen"
            )

        # Non-canonical leading-zero track key must be rejected.
        bad_key = entries[0] | {"entry_key": "0" + str(track_id)}
        with self.assertRaisesRegex(ValueError, "Non-canonical"):
            npps4.static_assets.compile_songs.compile_songs(
                self.base, self.root / "songs-bad-key", [bad_key], self.store.get_blob, "gen"
            )

    @unittest.skipUnless(
        all((RELEASE / f"{name}-bundle.zip").is_file() for name in ("units", "songs", "events")),
        "real resources release unavailable",
    )
    def test_invalid_event_template_raises_value_error(self) -> None:
        for module in ("units", "songs", "events"):
            target = self.base / module
            target.mkdir(parents=True)
            with zipfile.ZipFile(RELEASE / f"{module}-bundle.zip") as archive:
                archive.extractall(target)
        bad_template = {
            "domain": "events",
            "kind": "template",
            "entry_key": "custom-bad",
            "payload": {
                "id": "custom-bad",
                "name": "Bad Template",
                "note": "Invalid reward item",
                "k": 1,
                "v": 1,
                "variant": 0,
                "rows": [[0, "100", "0", "general:99999999", "1"]],
            },
            "blob_refs": [],
        }
        with self.assertRaisesRegex(ValueError, "Invalid event template custom-bad"):
            npps4.static_assets.compile_events.compile_events(
                self.base, self.root / "compiled/bad-template", [bad_template], self.store.get_blob, "gen"
            )
