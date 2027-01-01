"""Preview generation and layered resolution against synthetic and real releases."""

import concurrent.futures
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import unittest.mock
import zipfile

import PIL.Image

import npps4.static_assets.overlay_store
import npps4.static_assets.previews

store_module = npps4.static_assets.overlay_store
previews = npps4.static_assets.previews
RELEASE = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources"


def image_bytes(size: tuple[int, int], color: tuple[int, ...], image_format: str = "PNG") -> bytes:
    output = io.BytesIO()
    image = PIL.Image.new("RGBA" if len(color) == 4 else "RGB", size, color)
    image.save(output, format=image_format)
    return output.getvalue()


def overlay(domain: str, kind: str, key: str, payload: dict, contents: list[bytes]) -> tuple[dict, dict]:
    blobs = {hashlib.sha256(content).hexdigest(): content for content in contents}
    return {"domain": domain, "kind": kind, "entry_key": key, "payload": payload, "blob_refs": list(blobs)}, blobs


class PreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.base = self.root / "base"
        self.compiled = self.root / "compiled"
        self.store = store_module.OverlayStore(self.root / "overlays.sqlite", base_dir=self.base)
        self.resolver = previews.PreviewResolver(base_dir=self.base, compiled_dir=self.compiled, store=self.store)
        previews.clear_caches()

    def build(self) -> pathlib.Path:
        return previews.rebuild_staged_previews(self.store, self.base, self.compiled)

    def test_three_tiers_deduplicate_and_preserve_webp(self) -> None:
        writer = previews.PreviewWriter(self.root)
        source = image_bytes((1000, 600), (10, 20, 30, 128))
        entry = writer.image(source)
        self.assertEqual(
            [(entry["variants"][name]["width"], entry["variants"][name]["height"]) for name in previews.VARIANT_LIMITS],
            [(200, 120), (512, 307), (1000, 600)],
        )
        self.assertEqual(entry["file"], entry["variants"]["full"]["file"])
        small = writer.image(image_bytes((100, 60), (1, 2, 3)))
        self.assertEqual(len({variant["file"] for variant in small["variants"].values()}), 1)
        webp = image_bytes((90, 45), (40, 50, 60), "WEBP")
        preserved = writer.image(webp)
        self.assertEqual((self.root / preserved["file"]).read_bytes(), webp)
        self.assertIs(writer.image(source), entry)
        self.assertEqual(len(writer.files), 5)

    def test_jpeg_exif_orientation_is_applied_before_scaling(self) -> None:
        image = PIL.Image.new("RGB", (600, 300), (12, 34, 56))
        orientation = PIL.Image.Exif()
        orientation[274] = 6
        source = io.BytesIO()
        image.save(source, format="JPEG", exif=orientation)
        entry = previews.PreviewWriter(self.root).image(source.getvalue())
        self.assertEqual((entry["width"], entry["height"]), (300, 600))
        self.assertEqual((entry["variants"]["thumb"]["width"], entry["variants"]["thumb"]["height"]), (100, 200))

    def test_oversized_image_clamps_webp_tier_to_16383(self) -> None:
        source = image_bytes((16384, 2), (10, 20, 30))
        previews.validate_image_bytes(source)
        entry = previews.PreviewWriter(self.root).image(source)
        self.assertEqual(entry["content_type"], "image/webp")
        self.assertEqual(entry["width"], 16383)
        self.assertLessEqual(max(entry["width"], entry["height"]), 16383)
        with PIL.Image.open(self.root / entry["file"]) as encoded:
            self.assertEqual(encoded.format, "WEBP")
            self.assertEqual(encoded.size, (entry["width"], entry["height"]))

    def test_concurrent_manifest_misses_parse_once(self) -> None:
        base = self.base / "previews"
        base.mkdir(parents=True)
        writer = previews.PreviewWriter(base)
        item = writer.image(image_bytes((20, 20), (10, 30, 50)))
        name = "assets/image/item/concurrent.png"
        (base / "manifest.json").write_text(json.dumps({"schema_version": 1, "items": {name: item}}))
        barrier = threading.Barrier(8)
        original_loads = json.loads

        def slow_loads(value: str | bytes) -> object:
            time.sleep(0.03)
            return original_loads(value)

        def resolve(index: int) -> object:
            barrier.wait()
            return self.resolver.resolve(name)

        with unittest.mock.patch.object(previews.json, "loads", side_effect=slow_loads) as loads:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                self.assertTrue(all(executor.map(resolve, range(8))))
            self.assertEqual(loads.call_count, 1)

    def test_custom_unit_crop_official_shared_aliases_and_event_assets(self) -> None:
        normal = image_bytes((300, 400), (1, 2, 3, 255))
        crop = image_bytes((100, 140), (3, 2, 1, 255))
        icon = image_bytes((64, 64), (100, 5, 9))
        banner = image_bytes((100, 50), (5, 200, 10))
        background = image_bytes((90, 45), (10, 20, 180))
        audio = b"OggS-canonical-sound-source"

        def digest(content: bytes) -> str:
            return hashlib.sha256(content).hexdigest()

        entries, blobs = [], {}
        fixtures = [
            overlay(
                "units",
                "custom",
                "1000001",
                {"art": {"main": digest(normal)}, "frames": {"main": {"mode": "crop", "rendered": digest(crop)}}},
                [normal, crop],
            ),
            overlay("units", "custom", "1000002", {"art": {"main": digest(normal)}}, [normal]),
            overlay(
                "units",
                "override",
                "1",
                {"asset_overrides": {"external/assets/image/shared.png": digest(icon)}},
                [icon],
            ),
            overlay(
                "items",
                "general",
                "3",
                {"asset_overrides": {"assets/image/item/test.png": "icon.png"}, "assets": {"icon.png": digest(banner)}},
                [banner],
            ),
            overlay(
                "songs",
                "track",
                "4",
                {
                    "asset_overrides": {
                        "en/assets/image/live/jacket.png": digest(background),
                        "assets/sound/song.ogg": digest(audio),
                    }
                },
                [background, audio],
            ),
            overlay(
                "events",
                "event",
                "draft",
                {"art": {"banner": digest(banner), "background": digest(background)}, "published": False},
                [banner, background],
            ),
        ]
        for item, sources in fixtures:
            entries.append(item)
            blobs.update(sources)
        (self.base / "units").mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.base / "units/unit_catalog.sqlite")) as connection, connection:
            connection.execute(
                "CREATE TABLE units (unit_id INTEGER, rank_min INTEGER, normal_card_id INTEGER, rank_max_card_id INTEGER, normal_icon_asset TEXT, rank_max_icon_asset TEXT)"
            )
            connection.executemany(
                "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (1, 1, 1, 2, "assets/image/shared.png", "assets/image/other.png"),
                    (2, 1, 3, 4, "external/assets/image/shared.png", "assets/image/other.png"),
                    (3, 2, 5, 6, "assets/image/old.png", "external/assets/image/shared.png"),
                    (4, 1, 7, 7, "assets/image/old.png", "assets/image/shared.png"),
                ],
            )
        self.store.apply_mutations(0, upserts=entries, blobs=blobs)
        directory = self.build()
        items = json.loads((directory / "manifest.json").read_bytes())["items"]
        source_path = "units/custom/1000001/assets/main.png"
        crop_path = "units/custom/1000001/assets/main-crop.png"
        self.assertEqual(items[source_path], items["units/custom/1000002/assets/main.png"])
        self.assertEqual(items[crop_path], items["assets/image/units/custom/1000001/main.png"])
        self.assertNotEqual(items[crop_path], items[source_path])
        for key in (
            "units/official/1/avatar.png",
            "units/official/1/avatar_normal.png",
            "units/official/2/avatar.png",
            "units/official/3/avatar.png",
            "units/official/3/avatar_normal.png",
            "units/official/3/avatar_rank_max.png",
            "units/official/4/avatar_normal.png",
        ):
            self.assertEqual(items[key], items["assets/image/shared.png"], key)
        for key in (
            "assets/image/item/test.png",
            "en/assets/image/live/jacket.png",
            "events/definitions/draft/assets/banner.png",
            "events/definitions/draft/assets/background.png",
        ):
            self.assertIsNotNone(self.resolver.resolve(key), key)
        self.assertEqual(
            self.resolver.resolve("assets/image/live/en/jacket.png"),
            self.resolver.resolve("en/assets/image/live/jacket.png"),
        )
        self.assertEqual(
            len(list((directory / "images").rglob("*.webp"))),
            len({variant["file"] for item in items.values() for variant in item["variants"].values()}),
        )

    def test_deletion_discard_fallback_pruning_and_automatic_rebuild(self) -> None:
        virtual = "assets/image/item/example.png"
        base_content = image_bytes((30, 30), (0, 0, 255))
        override = image_bytes((30, 30), (255, 0, 0))
        base_dir = self.base / "previews"
        base_dir.mkdir(parents=True)
        writer = previews.PreviewWriter(base_dir)
        base_entry = writer.image(base_content)
        (base_dir / "manifest.json").write_text(
            json.dumps({"schema_version": 1, "variant_schema_version": 2, "items": {virtual: base_entry}})
        )
        digest = hashlib.sha256(override).hexdigest()
        item, blobs = overlay("items", "general", "1", {"asset_overrides": {virtual: digest}}, [override])
        self.store.apply_mutations(0, upserts=[item], blobs=blobs)
        first = self.resolver.resolve(virtual)
        self.assertEqual(first.source, "staged-previews")
        staged_file = first.path
        shutil.rmtree(self.compiled / "staged-previews")
        self.assertEqual(self.resolver.resolve(virtual).source, "staged-previews")
        self.store.discard_staged(1)
        self.assertEqual(self.resolver.resolve(virtual).source, "base-previews")
        self.assertFalse(staged_file.exists())
        self.assertEqual(json.loads((self.compiled / "staged-previews/manifest.json").read_bytes())["items"], {})
        self.store.apply_mutations(2, upserts=[item], blobs=blobs)
        self.assertEqual(self.resolver.resolve(virtual).source, "staged-previews")
        self.store.apply_mutations(3, deletes=[("items", "general", "1")])
        self.assertEqual(self.resolver.resolve(virtual).source, "base-previews")
        self.assertFalse(any((self.compiled / "staged-previews/images").rglob("*.webp")))

    def test_database_replacement_with_same_revision_rebuilds_previews(self) -> None:
        virtual = "assets/image/item/changed.png"
        original = image_bytes((20, 20), (10, 20, 30))
        changed = image_bytes((20, 20), (30, 20, 10))
        digest = hashlib.sha256(original).hexdigest()
        item, blobs = overlay("items", "general", "1", {"asset_overrides": {virtual: digest}}, [original])
        self.store.apply_mutations(0, upserts=[item], blobs=blobs)
        first = self.resolver.resolve(virtual)
        replacement = store_module.OverlayStore(self.root / "replacement.sqlite", base_dir=self.base)
        digest = hashlib.sha256(changed).hexdigest()
        item, blobs = overlay("items", "general", "1", {"asset_overrides": {virtual: digest}}, [changed])
        replacement.apply_mutations(0, upserts=[item], blobs=blobs)
        os.replace(replacement.db_path, self.store.db_path)
        second = self.resolver.resolve(virtual)
        self.assertNotEqual(first.sha256, second.sha256)

    def test_base_catalog_replacement_rebuilds_official_aliases(self) -> None:
        directory = self.base / "units"
        directory.mkdir(parents=True)
        catalog = directory / "unit_catalog.sqlite"
        virtual = "assets/image/unit/icon.png"

        def write_catalog(path: pathlib.Path, identity: int) -> None:
            with contextlib.closing(sqlite3.connect(path)) as connection, connection:
                connection.execute(
                    "CREATE TABLE units (unit_id INTEGER, rank_min INTEGER, normal_icon_asset TEXT, rank_max_icon_asset TEXT)"
                )
                connection.execute("INSERT INTO units VALUES (?, 1, ?, ?)", (identity, virtual, virtual))

        write_catalog(catalog, 1)
        content = image_bytes((30, 30), (1, 2, 3))
        digest = hashlib.sha256(content).hexdigest()
        item, blobs = overlay("units", "override", "1", {"asset_overrides": {virtual: digest}}, [content])
        self.store.apply_mutations(0, upserts=[item], blobs=blobs)
        self.assertIsNotNone(self.resolver.resolve("units/official/1/avatar.png"))
        replacement = directory / "replacement.sqlite"
        write_catalog(replacement, 2)
        os.replace(replacement, catalog)
        self.assertIsNone(self.resolver.resolve("units/official/1/avatar.png"))
        self.assertIsNotNone(self.resolver.resolve("units/official/2/avatar.png"))

    def test_compiled_layer_precedes_base_and_rejects_symlinks(self) -> None:
        virtual = "assets/image/item/layered.png"
        entries = []
        for root, color in ((self.base / "previews", (1, 2, 3)), (self.compiled / "current/previews", (3, 2, 1))):
            root.mkdir(parents=True)
            writer = previews.PreviewWriter(root)
            item = writer.image(image_bytes((10, 10), color))
            (root / "manifest.json").write_text(json.dumps({"schema_version": 1, "items": {virtual: item}}))
            entries.append(item)
        found = self.resolver.resolve(virtual)
        self.assertEqual(found.source, "compiled-previews")
        self.assertEqual(found.sha256, entries[1]["sha256"])
        (self.compiled / "current/previews/manifest.json").unlink()
        self.assertEqual(self.resolver.resolve(virtual).source, "base-previews")

    def test_manifest_and_verified_blob_cache_invalidation(self) -> None:
        base = self.base / "previews"
        base.mkdir(parents=True)
        writer = previews.PreviewWriter(base)
        first = writer.image(image_bytes((20, 20), (10, 30, 50)))
        second = writer.image(image_bytes((20, 20), (50, 30, 10)))
        name = "assets/image/live/en/picture.png"
        manifest = base / "manifest.json"
        manifest.write_text(json.dumps({"schema_version": 1, "items": {name: first}}))
        with unittest.mock.patch.object(previews.json, "loads", wraps=json.loads) as loads, unittest.mock.patch.object(
            previews.hashlib, "file_digest", wraps=hashlib.file_digest
        ) as file_digest:
            self.assertIsNotNone(self.resolver.resolve(name))
            self.assertIsNotNone(self.resolver.resolve("en/assets/image/live/picture.png"))
            self.assertEqual(loads.call_count, 1)
            self.assertEqual(file_digest.call_count, 1)
            replacement = base / "replacement.json"
            replacement.write_text(json.dumps({"schema_version": 1, "items": {name: second}}))
            os.replace(replacement, manifest)
            self.assertEqual(self.resolver.resolve(name).sha256, second["sha256"])
            self.assertEqual(loads.call_count, 2)
            self.assertEqual(file_digest.call_count, 2)
        path = base / second["file"]
        path.write_bytes(b"x" * second["size"])
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        self.assertIsNone(self.resolver.resolve(name))

    def test_symlinked_preview_blob_is_rejected(self) -> None:
        base = self.base / "previews"
        base.mkdir(parents=True)
        writer = previews.PreviewWriter(base)
        item = writer.image(image_bytes((20, 20), (10, 10, 10)))
        name = "assets/image/item/test.png"
        (base / "manifest.json").write_text(json.dumps({"schema_version": 1, "items": {name: item}}))
        path = base / item["file"]
        replacement = self.root / "outside.webp"
        replacement.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(replacement)
        self.assertIsNone(self.resolver.resolve(name))

    def test_symlinked_compiled_dir_and_lock_are_rejected(self) -> None:
        target = self.root / "real-compiled"
        target.mkdir()
        linked = self.root / "linked-compiled"
        linked.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            previews.rebuild_staged_previews(self.store, self.base, linked)
        with self.assertRaises(ValueError):
            previews.ensure_staged_previews(self.store, self.base, linked)
        resolver = previews.PreviewResolver(base_dir=self.base, compiled_dir=linked, store=self.store)
        with self.assertRaises(ValueError):
            resolver.resolve("assets/image/item/test.png")
        outside = self.root / "outside.lock"
        self.compiled.mkdir(parents=True, exist_ok=True)
        (self.compiled / ".staged-previews.lock").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse(outside.exists())

    @unittest.skipUnless(
        (RELEASE / "previews-bundle.zip").is_file() and (RELEASE / "units-bundle.zip").is_file(),
        "real release is not present",
    )
    def test_real_release_manifest_cached_and_rank_two_alias(self) -> None:
        (self.base / "units").mkdir(parents=True)
        (self.base / "previews").mkdir()
        with zipfile.ZipFile(RELEASE / "units-bundle.zip") as archive:
            (self.base / "units/unit_catalog.sqlite").write_bytes(archive.read("unit_catalog.sqlite"))
        with zipfile.ZipFile(RELEASE / "previews-bundle.zip") as archive:
            manifest_bytes = archive.read("manifest.json")
        self.assertGreater(len(manifest_bytes), 30 * 1000 * 1000)
        (self.base / "previews/manifest.json").write_bytes(manifest_bytes)
        manifest = json.loads(manifest_bytes)
        selections = list(manifest["items"].items())[:2]
        required = {item["variants"]["full"]["file"] for _, item in selections}
        for shard in sorted(RELEASE.glob("previews-shard-*.zip")):
            with zipfile.ZipFile(shard) as archive:
                names = set(archive.namelist()) & required
                for name in names:
                    target = self.base / "previews" / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(name))
                    required.remove(name)
            if not required:
                break
        self.assertFalse(required)
        with unittest.mock.patch.object(previews.json, "loads", wraps=json.loads) as loads:
            for key, _ in selections:
                self.assertEqual(self.resolver.resolve(key).source, "base-previews")
            self.assertEqual(loads.call_count, 1)
        with contextlib.closing(sqlite3.connect(self.base / "units/unit_catalog.sqlite")) as connection, connection:
            native = json.loads(connection.execute("SELECT native_json FROM units WHERE unit_id=1767").fetchone()[0])
        self.assertEqual(native["rank_min"], 2)
        image = image_bytes((128, 128), (70, 90, 130))
        digest = hashlib.sha256(image).hexdigest()
        icon = native["rank_max_icon_asset"].removeprefix("external/")
        item, blobs = overlay("units", "override", "1767", {"asset_overrides": {icon: digest}}, [image])
        self.store.apply_mutations(0, upserts=[item], blobs=blobs)
        directory = self.build()
        items = json.loads((directory / "manifest.json").read_bytes())["items"]
        self.assertEqual(items["units/official/1767/avatar_normal.png"], items[icon])
        self.assertEqual(items["units/official/1767/avatar.png"], items[icon])


if __name__ == "__main__":
    unittest.main()
