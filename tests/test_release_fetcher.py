import asyncio
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import select
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile

import Cryptodome.PublicKey.RSA
import httpx
import pydantic_settings

import npps4.config.config as config
import npps4.config.data as config_data
import npps4.static_assets.fetch as fetch

from npps4 import idoltype
from npps4.download import download
from npps4.system import item_catalog, song_catalog, unit_catalog


class ConfigurationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(unittest.mock.patch.dict(os.environ, {"NPPS4_CONFIG_DOWNLOAD_BACKEND": "none"}))

    def settings(self, contents: str = "", **values: object) -> config_data.ConfigData:
        path = self.root / "config.toml"
        path.write_text(contents)

        class FileSettings(config_data.ConfigData):
            model_config = pydantic_settings.SettingsConfigDict(toml_file=path)

        return FileSettings(**values)

    def test_defaults_and_toml_overrides(self) -> None:
        assets = self.settings().static_assets
        self.assertEqual(
            (assets.overlay_db, assets.compiled_dir, assets.max_applied_snapshots),
            ("data/overlays.sqlite", "data/compiled", 10),
        )
        self.assertEqual((assets.base_dir, assets.restart_token_file, assets.npps4_health_url), ("", "", ""))
        assets = self.settings(
            '[static_assets]\nbase_dir="base"\noverlay_db="overlay"\ncompiled_dir="compiled"\n'
            'restart_token_file="restart"\nnpps4_health_url="http://localhost/health"\n'
            'max_applied_snapshots=3\npublic_asset_base_url="/assets"\n'
            'preview_audio_cache_dir="cache"\npreview_audio_cache_max_mb=0\n'
        ).static_assets
        self.assertEqual(
            assets.model_dump(),
            {
                "base_dir": "base",
                "overlay_db": "overlay",
                "compiled_dir": "compiled",
                "restart_token_file": "restart",
                "npps4_health_url": "http://localhost/health",
                "max_applied_snapshots": 3,
                "public_asset_base_url": "/assets",
                "preview_audio_cache_dir": "cache",
                "preview_audio_cache_max_mb": 0,
            },
        )

    def test_environment_overrides_every_static_field(self) -> None:
        overrides = {
            "BASE_DIR": "base",
            "OVERLAY_DB": "overlays",
            "COMPILED_DIR": "compiled",
            "RESTART_TOKEN_FILE": "restart",
            "NPPS4_HEALTH_URL": "http://localhost/health",
            "MAX_APPLIED_SNAPSHOTS": "7",
            "PUBLIC_ASSET_BASE_URL": "/assets",
            "PREVIEW_AUDIO_CACHE_DIR": "cache",
            "PREVIEW_AUDIO_CACHE_MAX_MB": "2",
        }
        environment = {f"NPPS4_CONFIG_STATIC_ASSETS_{key}": value for key, value in overrides.items()}
        with unittest.mock.patch.dict(os.environ, environment):
            assets = self.settings('[static_assets]\nbase_dir="toml"\n').static_assets
        self.assertEqual(assets.base_dir, "base")
        self.assertEqual(assets.overlay_db, "overlays")
        self.assertEqual(assets.compiled_dir, "compiled")
        self.assertEqual(assets.restart_token_file, "restart")
        self.assertEqual(assets.npps4_health_url, "http://localhost/health")
        self.assertEqual(assets.max_applied_snapshots, 7)
        self.assertEqual(assets.public_asset_base_url, "/assets")
        self.assertEqual(assets.preview_audio_cache_dir, "cache")
        self.assertEqual(assets.preview_audio_cache_max_mb, 2)

    def test_config_path_is_read_from_current_environment(self) -> None:
        path = self.root / "environment.toml"
        path.write_text('[static_assets]\nbase_dir="environment-config"\n')
        with unittest.mock.patch.dict(os.environ, {"NPPS4_CONFIG": str(path)}):
            self.assertEqual(config_data.ConfigData().static_assets.base_dir, "environment-config")
        path.write_text('[static_assets.github]\nrepo="old"\n')
        with unittest.mock.patch.dict(os.environ, {"NPPS4_CONFIG": str(path)}):
            with self.assertRaisesRegex(ValueError, "static_assets.github"):
                config_data.ConfigData()

    def test_deprecated_toml_environment_and_initialization(self) -> None:
        for key, contents in (
            ("dir", '[static_assets]\ndir="old"\n'),
            ("github", '[static_assets.github]\nrepo="old"\n'),
            ("github", "[static_assets.github]\n"),
        ):
            with self.subTest(source="toml", key=key), self.assertRaisesRegex(
                ValueError, f"static_assets.{key}.*base_dir.*overlay_db.*compiled_dir"
            ):
                self.settings(contents, static_assets={"base_dir": "new"})
        for variable, key in (("DIR", "dir"), ("GITHUB_REPO", "github"), ("GITHUB_TOKEN_ENV", "github")):
            with self.subTest(source="environment", key=key), unittest.mock.patch.dict(
                os.environ, {f"NPPS4_CONFIG_STATIC_ASSETS_{variable}": "old"}
            ), self.assertRaisesRegex(ValueError, f"static_assets.{key}"):
                self.settings()
        for key, value in (("dir", "old"), ("github", {"repo": "old"})):
            with self.subTest(source="initialization", key=key), self.assertRaisesRegex(
                ValueError, f"static_assets.{key}"
            ):
                self.settings(static_assets={key: value})
        with unittest.mock.patch.dict(os.environ, {"NPPS4_CONFIG_STATIC_ASSETS": '{"dir": "old"}'}):
            with self.assertRaisesRegex(ValueError, "static_assets.dir"):
                self.settings(static_assets={"base_dir": "new"})
        with self.assertRaisesRegex(ValueError, "static_assets.dir"):
            config_data.StaticAssets(dir="old")
        with self.assertRaises(ValueError):
            self.settings(static_assets={"max_applied_snapshots": 0})

    def test_path_helpers_and_status(self) -> None:
        settings = self.settings(
            static_assets={
                "base_dir": "base",
                "overlay_db": "overlays.db",
                "compiled_dir": "compiled",
                "restart_token_file": "restart",
                "npps4_health_url": "http://localhost/health",
                "max_applied_snapshots": 4,
            }
        )
        with unittest.mock.patch.object(config, "CONFIG_DATA", settings), unittest.mock.patch.object(
            config, "ROOT_DIR", str(self.root)
        ):
            base, compiled = self.root / "base", self.root / "compiled"
            (base / "events").mkdir(parents=True)
            self.assertEqual(config.get_base_assets_directory(), base)
            self.assertEqual(config.get_overlay_db_path(), self.root / "overlays.db")
            self.assertEqual(config.get_compiled_assets_directory(), compiled)
            self.assertEqual(config.get_restart_token_file(), self.root / "restart")
            self.assertEqual(config.get_npps4_health_url(), "http://localhost/health")
            self.assertEqual(config.get_max_applied_snapshots(), 4)
            self.assertEqual(config.get_active_module_directory("events"), base / "events")
            self.assertFalse(config.release_pending())
            (compiled / "releases" / "generation" / "events").mkdir(parents=True)
            (compiled / "current").symlink_to("releases/generation", target_is_directory=True)
            self.assertEqual(config.get_active_compiled_directory(), compiled / "current")
            self.assertEqual(config.event_directory(), compiled / "current" / "events")
            for state, expected in (("checking", True), ("failed", True), ("active", False)):
                (compiled / "apply-status.json").write_text(json.dumps({"state": state}))
                self.assertEqual(config.release_pending(), expected)
            (compiled / "event-status.json").write_text('{"state":"checking"}')
            self.assertFalse(config.release_pending())
            (compiled / "apply-status.json").unlink()
            self.assertTrue(config.release_pending())
            settings.static_assets.overlay_db = str(self.root / "absolute.db")
            self.assertEqual(config.get_overlay_db_path(), self.root / "absolute.db")

    def test_validate_config_cli(self) -> None:
        key = Cryptodome.PublicKey.RSA.generate(1024)
        encrypted_key = self.root / "key.pem"
        encrypted_key.write_bytes(key.export_key(passphrase="secret", pkcs=8, protection="scryptAndAES128-CBC"))
        configuration = self.root / "validation.toml"
        configuration.write_text(
            f'[main]\nserver_private_key="{encrypted_key}"\nserver_private_key_password="secret"\n'
        )
        environment = os.environ.copy()
        environment.pop("NPPS_KEY_PASSWORD", None)
        environment["NPPS4_CONFIG_DOWNLOAD_BACKEND"] = "none"

        def run(path: pathlib.Path, overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "npps4.static_assets.fetch", "--validate-config", str(path)],
                capture_output=True,
                text=True,
                env=environment | (overrides or {}),
                check=False,
            )

        self.assertEqual(run(configuration).returncode, 0)
        self.assertNotEqual(run(configuration, {"NPPS_KEY_PASSWORD": "wrong"}).returncode, 0)
        configuration.write_text('[static_assets]\ndir="old"\n')
        self.assertIn("static_assets.dir", run(configuration).stderr)
        configuration.write_text("not = [valid")
        self.assertNotEqual(run(configuration).returncode, 0)
        configuration.write_text('[main]\nserver_private_key="/missing-key.pem"\n')
        self.assertNotEqual(run(configuration).returncode, 0)
        configuration.write_text(f'[main]\nserver_private_key="{encrypted_key}"\n')
        self.assertEqual(run(configuration, {"NPPS_KEY_PASSWORD": "secret"}).returncode, 0)
        environment["NPPS4_CONFIG"] = str(configuration)
        environment["NPPS_KEY_PASSWORD"] = "secret"
        default = subprocess.run(
            [sys.executable, "-m", "npps4.static_assets.fetch", "--validate-config"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        self.assertEqual(default.returncode, 0, default.stderr)
        encrypted_key.write_bytes(key.public_key().export_key())
        self.assertNotEqual(run(configuration).returncode, 0)
        default = subprocess.run(
            [sys.executable, "-m", "npps4.static_assets.fetch", "--validate-config"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        self.assertNotEqual(default.returncode, 0)


class ReleaseFixture:
    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self.preview = b"unchanged preview content"
        self.preview_digest = hashlib.sha256(self.preview).hexdigest()
        self.preview_name = f"images/{self.preview_digest[:2]}/{self.preview_digest}.webp"

    def zip(self, path: pathlib.Path, files: dict[str, bytes]) -> None:
        with zipfile.ZipFile(path, "w") as archive:
            for name, contents in files.items():
                archive.writestr(name, contents)

    def database(self, name: str) -> bytes:
        path = self.root / f"{name}.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute("CREATE TABLE sample (value INTEGER)")
            database.execute("INSERT INTO sample VALUES (1)")
            database.commit()
        return path.read_bytes()

    def record(self, path: pathlib.Path) -> dict[str, object]:
        return {
            "bundle": path.name,
            "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    def checksums(self, directory: pathlib.Path) -> None:
        assets = sorted(path for path in directory.iterdir() if path.name != "SHA256SUMS")
        (directory / "SHA256SUMS").write_text(
            "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in assets)
        )

    def resources(
        self, tag: str, *, bad_database: bool = False, zip_slip: bool = False, symlink: bool = False
    ) -> pathlib.Path:
        directory = self.root / f"source-{tag}"
        directory.mkdir()
        module_files = {
            "units": {"unit.db_": self.database(f"{tag}-unit"), "unit_catalog.sqlite": self.database(f"{tag}-catalog")},
            "items": {"item.db_": self.database(f"{tag}-item")},
            "songs": {"live.db_": self.database(f"{tag}-live")},
            "events": {"event_catalog.sqlite": self.database(f"{tag}-event")},
        }
        if bad_database:
            module_files["items"]["item.db_"] = b"not a database"
        if zip_slip:
            module_files["items"]["../escape"] = b"escape"
        modules: dict[str, dict[str, object]] = {}
        for module, files in module_files.items():
            path = directory / f"{module}-bundle.zip"
            self.zip(path, files)
            if symlink and module == "items":
                with zipfile.ZipFile(path, "a") as archive:
                    member = zipfile.ZipInfo("bad-link")
                    member.create_system = 3
                    member.external_attr = (stat.S_IFLNK | 0o777) << 16
                    archive.writestr(member, "target")
            modules[module] = self.record(path)
        shard = directory / "previews-shard-001.zip"
        self.zip(shard, {self.preview_name: self.preview})
        shard_record = self.record(shard) | {"files": [self.preview_name]}
        preview_manifest = {"shards": [shard_record]}
        preview_bundle = directory / "previews-bundle.zip"
        self.zip(preview_bundle, {"manifest.json": json.dumps(preview_manifest).encode()})
        modules["previews"] = self.record(preview_bundle) | {"shards": [shard_record]}
        manifest = {"schema_version": 2, "release_tag": tag, "modules": modules}
        (directory / "manifest.json").write_text(json.dumps(manifest))
        self.checksums(directory)
        return directory

    def web(self, tag: str, index: bool = True) -> pathlib.Path:
        directory = self.root / f"web-{tag}"
        directory.mkdir()
        self.zip(directory / "web.zip", {"index.html" if index else "other.html": tag.encode()})
        self.checksums(directory)
        return directory


class ReleaseFetcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fixture = ReleaseFixture(self.root)
        self.destination = self.root / "cache"

    def install(self, kind: str, tag: str, source: pathlib.Path, keep: int = 2) -> None:
        fetch.install_release(kind, tag, self.destination, from_dir=source, keep=keep)

    def test_resources_install_hardlink_and_prune(self) -> None:
        for tag in ("v1-resources", "v2-resources", "v3-resources"):
            source = self.fixture.resources(tag)
            self.install("resources", tag, source)
            self.assertEqual((self.destination / "current").resolve(), (self.destination / "releases" / tag).resolve())
            if tag == "v2-resources":
                first = self.destination / "releases/v1-resources/previews" / self.fixture.preview_name
                second = self.destination / "current/previews" / self.fixture.preview_name
                self.assertEqual(first.stat().st_ino, second.stat().st_ino)
        self.assertEqual({p.name for p in (self.destination / "releases").iterdir()}, {"v2-resources", "v3-resources"})
        self.assertEqual((self.destination / ".previous-1").resolve().name, "v2-resources")
        fetch._check_databases(self.destination / "current")

    def test_hardlink_failure_copies_and_corrupt_cached_image_is_not_reused(self) -> None:
        self.install("resources", "v1-resources", self.fixture.resources("v1-resources"))
        first = self.destination / "current/previews" / self.fixture.preview_name
        first_inode = first.stat().st_ino
        source = self.fixture.resources("v2-resources")
        with unittest.mock.patch.object(fetch.os, "link", side_effect=OSError(errno.EXDEV, "cross-device")) as link:
            self.install("resources", "v2-resources", source)
        second = self.destination / "releases/v2-resources/previews" / self.fixture.preview_name
        self.assertTrue(link.called)
        self.assertNotEqual(first_inode, second.stat().st_ino)
        self.assertEqual(second.read_bytes(), self.fixture.preview)
        second.write_bytes(b"x" * len(self.fixture.preview))
        source = self.fixture.resources("v3-resources")
        self.install("resources", "v3-resources", source)
        third = self.destination / "current/previews" / self.fixture.preview_name
        self.assertEqual(third.read_bytes(), self.fixture.preview)
        self.assertNotEqual(third.stat().st_ino, second.stat().st_ino)

    def test_reuses_an_older_retained_release(self) -> None:
        original = (self.fixture.preview, self.fixture.preview_digest, self.fixture.preview_name)
        for tag in ("v1-resources", "v2-resources", "v3-resources", "v4-resources"):
            if tag == "v4-resources":
                self.fixture.preview, self.fixture.preview_digest, self.fixture.preview_name = original
            elif tag != "v1-resources":
                self.fixture.preview = tag.encode()
                self.fixture.preview_digest = hashlib.sha256(self.fixture.preview).hexdigest()
                self.fixture.preview_name = (
                    f"images/{self.fixture.preview_digest[:2]}/{self.fixture.preview_digest}.webp"
                )
            self.install("resources", tag, self.fixture.resources(tag), keep=4)
        old = self.destination / "releases/v1-resources/previews" / original[2]
        current = self.destination / "current/previews" / original[2]
        self.assertEqual(old.stat().st_ino, current.stat().st_ino)

    def test_preview_shard_may_include_directory_entries(self) -> None:
        archive_path = self.root / "shard.zip"
        prefix = self.fixture.preview_digest[:2]
        self.fixture.zip(
            archive_path,
            {"images/": b"", f"images/{prefix}/": b"", self.fixture.preview_name: self.fixture.preview},
        )
        target = self.root / "previews"
        target.mkdir()
        fetch._extract_zip(archive_path, target, [], [self.fixture.preview_name])
        self.assertEqual((target / self.fixture.preview_name).read_bytes(), self.fixture.preview)

    def test_failures_preserve_current_and_remove_staging(self) -> None:
        initial = self.fixture.resources("v0-resources")
        self.install("resources", "v0-resources", initial)
        original = os.readlink(self.destination / "current")
        for kind in ("checksum", "missing", "database", "tag", "zip-slip", "symlink", "manifest-size", "shard-files"):
            with self.subTest(kind=kind):
                tag = f"v-{kind}-resources"
                source = self.fixture.resources(
                    tag, bad_database=kind == "database", zip_slip=kind == "zip-slip", symlink=kind == "symlink"
                )
                if kind == "checksum":
                    (source / "items-bundle.zip").write_bytes(b"corrupt")
                elif kind == "missing":
                    (source / "previews-shard-001.zip").unlink()
                elif kind in ("tag", "manifest-size", "shard-files"):
                    path = source / "manifest.json"
                    manifest = json.loads(path.read_text())
                    if kind == "tag":
                        manifest["release_tag"] = "wrong"
                    elif kind == "manifest-size":
                        manifest["modules"]["items"]["size"] += 1
                    else:
                        manifest["modules"]["previews"]["shards"][0]["files"] = []
                    path.write_text(json.dumps(manifest))
                    self.fixture.checksums(source)
                with self.assertRaises((ValueError, OSError, zipfile.BadZipFile)):
                    self.install("resources", tag, source)
                self.assertEqual(os.readlink(self.destination / "current"), original)
                self.assertFalse(any(p.name.startswith(".staging-") for p in (self.destination / "releases").iterdir()))
                self.assertFalse((self.root / "escape").exists())

    def test_reject_unsafe_tags_and_filenames(self) -> None:
        source = self.fixture.web("safe")
        for tag in ("", "../bad", "/abs", "a/b", "a\\b", "bad\nname", "a..b", ".staging-bad", "bad\x85name"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.install("web", tag, source)
        (source / "SHA256SUMS").write_text("0" * 64 + "  ../escape\n")
        with self.assertRaises(ValueError):
            self.install("web", "safe", source)

    def test_web_checksum_index_swaps_and_direct_zip(self) -> None:
        first = self.fixture.web("v1")
        self.install("web", "v1", first)
        invalid = self.fixture.web("bad", index=False)
        with self.assertRaisesRegex(ValueError, "index.html"):
            self.install("web", "bad", invalid)
        self.assertEqual((self.destination / "current").resolve().name, "v1")
        corrupt = self.fixture.web("corrupt")
        (corrupt / "web.zip").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.install("web", "corrupt", corrupt)
        for tag in ("v2", "v3"):
            source = self.fixture.web(tag)
            self.install("web", tag, source / "web.zip")
        self.assertEqual({p.name for p in (self.destination / "releases").iterdir()}, {"v2", "v3"})
        self.assertEqual((self.destination / "current/index.html").read_text(), "v3")

    def test_web_without_checksums_and_missing_checksum_entry(self) -> None:
        self.install("web", "current", self.fixture.web("current"))
        current = os.readlink(self.destination / "current")
        source = self.fixture.web("no-checksums")
        (source / "SHA256SUMS").unlink()
        for local_source in (source, source / "web.zip"):
            with self.subTest(source=local_source), unittest.mock.patch.object(
                fetch.httpx, "Client", side_effect=AssertionError("offline")
            ), self.assertRaisesRegex(ValueError, "SHA256SUMS"):
                self.install("web", "no-checksums", local_source)
            self.assertEqual(os.readlink(self.destination / "current"), current)
        source = self.fixture.web("missing-entry")
        (source / "SHA256SUMS").write_text("0" * 64 + "  other.zip\n")
        with self.assertRaisesRegex(ValueError, "SHA256SUMS is missing"):
            self.install("web", "missing-entry", source)
        self.assertEqual(os.readlink(self.destination / "current"), current)

    def test_web_http_release_requires_checksums(self) -> None:
        self.install("web", "current", self.fixture.web("current"))
        current = os.readlink(self.destination / "current")
        source = self.fixture.web("http")
        assets = {name: (source / name).read_bytes() for name in ("web.zip", "SHA256SUMS")}
        listed = ["web.zip"]

        def handle(request: httpx.Request) -> httpx.Response:
            if "/releases/tags/" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "assets": [{"name": name, "url": f"https://api.github.com/assets/{name}"} for name in listed]
                    },
                )
            return httpx.Response(200, content=assets[request.url.path.rsplit("/", 1)[-1]])

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaisesRegex(ValueError, "SHA256SUMS"):
                fetch.install_release("web", "http", self.destination, repo="demo/project", client=client)
            self.assertEqual(os.readlink(self.destination / "current"), current)
            listed.append("SHA256SUMS")
            fetch.install_release("web", "http", self.destination, repo="demo/project", client=client)
        self.assertEqual((self.destination / "current/index.html").read_text(), "http")

    def test_existing_immutable_tag_can_be_reinstalled_or_reactivated(self) -> None:
        first = self.fixture.web("v1")
        self.install("web", "v1", first)
        self.install("web", "v1", first)
        self.assertFalse((self.destination / ".previous-1").exists())
        self.install("web", "v2", self.fixture.web("v2"))
        self.install("web", "v1", first)
        self.assertEqual((self.destination / "current").resolve().name, "v1")
        self.assertEqual((self.destination / ".previous-1").resolve().name, "v2")
        self.fixture.zip(first / "web.zip", {"index.html": b"changed"})
        self.fixture.checksums(first)
        with self.assertRaisesRegex(ValueError, "Installed release differs"):
            self.install("web", "v1", first)
        self.assertEqual((self.destination / "current/index.html").read_text(), "v1")

    def test_http_release_and_token(self) -> None:
        tag = "v-http-resources"
        source = self.fixture.resources(tag)
        assets = {path.name: path.read_bytes() for path in source.iterdir()}
        calls: list[tuple[str, str]] = []

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append((str(request.url), request.headers.get("authorization", "")))
            if "/releases/tags/" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "assets": [{"name": name, "url": f"https://api.github.com/assets/{name}"} for name in assets]
                    },
                )
            return httpx.Response(200, content=assets[request.url.path.rsplit("/", 1)[-1]])

        with unittest.mock.patch.dict(os.environ, {"GITHUB_TOKEN": "test-token"}), httpx.Client(
            transport=httpx.MockTransport(handle), follow_redirects=True
        ) as client:
            fetch.install_release("resources", tag, self.destination, repo="demo/project", client=client)
        self.assertTrue(all(token == "Bearer test-token" for _, token in calls))
        self.assertTrue(any("/releases/tags/" in url for url, _ in calls))
        self.assertEqual((self.destination / "current").resolve().name, tag)

    def test_cache_lock_serializes_processes_and_refreshes_previous(self) -> None:
        self.install("web", "v1", self.fixture.web("v1"))
        source = self.fixture.web("v3")
        lock_path = self.destination / ".fetch.lock"
        self.assertTrue(lock_path.is_file())
        program = """
import fcntl
import pathlib
import sys
import npps4.static_assets.fetch as fetch

original_flock = fcntl.flock
def report_flock(descriptor: int, operation: int) -> None:
    if operation == fcntl.LOCK_EX:
        print('waiting for lock', flush=True)
    return original_flock(descriptor, operation)

fetch.fcntl.flock = report_flock
fetch.install_release('web', 'v3', pathlib.Path(sys.argv[1]), from_dir=pathlib.Path(sys.argv[2]))
"""
        with lock_path.open("r+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            process = subprocess.Popen(
                [sys.executable, "-c", program, str(self.destination), str(source)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            def stop_process() -> None:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)

            self.addCleanup(stop_process)
            try:
                self.assertIsNotNone(process.stdout)
                readable, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(readable, "installer did not request the cache lock")
                self.assertEqual(process.stdout.readline().strip(), "waiting for lock")
                self.assertIsNone(process.poll())

                second_release = self.destination / "releases/v2"
                second_release.mkdir()
                (second_release / "index.html").write_text("v2")
                (self.destination / ".previous-1").symlink_to("releases/v1", target_is_directory=True)
                new_pointer = self.destination / ".test-current"
                new_pointer.symlink_to("releases/v2", target_is_directory=True)
                os.replace(new_pointer, self.destination / "current")
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        _, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual((self.destination / "current").resolve().name, "v3")
        self.assertEqual((self.destination / ".previous-1").resolve().name, "v2")
        self.assertEqual({path.name for path in (self.destination / "releases").iterdir()}, {"v2", "v3"})

    def test_symlinked_releases_directory_is_rejected_before_external_writes(self) -> None:
        source = self.fixture.web("release")
        external = self.root / "external"
        external.mkdir()
        marker = external / "marker.txt"
        marker.write_text("unchanged")
        self.destination.mkdir()
        (self.destination / "releases").symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Releases directory cannot be a symlink"):
            self.install("web", "release", source)
        self.assertEqual({path.name for path in external.iterdir()}, {"marker.txt"})
        self.assertEqual(marker.read_text(), "unchanged")
        self.assertFalse((self.destination / ".fetch.lock").exists())

    def test_symlinked_cache_destination_and_lock_are_rejected(self) -> None:
        source = self.fixture.web("release")
        external = self.root / "external"
        external.mkdir()
        marker = external / "marker.txt"
        marker.write_text("unchanged")
        self.destination.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Cache destination cannot be a symlink"):
            self.install("web", "release", source)
        self.destination.unlink()
        self.destination.mkdir()
        (self.destination / ".fetch.lock").symlink_to(marker)
        with self.assertRaisesRegex(ValueError, "Cache lock cannot be a symlink"):
            self.install("web", "release", source)
        self.assertEqual(marker.read_text(), "unchanged")
        self.assertEqual({path.name for path in external.iterdir()}, {"marker.txt"})

    def test_symlinked_parent_of_cache_destination_is_allowed(self) -> None:
        real_parent = self.root / "real-parent"
        real_parent.mkdir()
        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(real_parent, target_is_directory=True)
        self.destination = linked_parent / "cache"
        self.install("web", "v1", self.fixture.web("v1"))
        self.assertEqual((real_parent / "cache/current/index.html").read_text(), "v1")

    def test_symlinks_inside_releases_are_rejected(self) -> None:
        self.install("web", "v1", self.fixture.web("v1"))
        current = os.readlink(self.destination / "current")
        source = self.fixture.web("v2")
        external = self.root / "external"
        external.mkdir()
        marker = external / "marker.txt"
        marker.write_text("unchanged")
        for parent in (self.destination / "releases", self.destination / "releases/v1"):
            with self.subTest(parent=parent):
                link = parent / "escape"
                link.symlink_to(external, target_is_directory=True)
                try:
                    with self.assertRaisesRegex(ValueError, "Symlink inside release directory"):
                        self.install("web", "v2", source)
                    self.assertEqual(os.readlink(self.destination / "current"), current)
                    self.assertEqual({path.name for path in external.iterdir()}, {"marker.txt"})
                    self.assertEqual(marker.read_text(), "unchanged")
                finally:
                    link.unlink()

    def test_keep_one_preserves_previous_pointer(self) -> None:
        for tag in ("v1", "v2", "v3"):
            self.install("web", tag, self.fixture.web(tag), keep=1)
        self.assertEqual({p.name for p in (self.destination / "releases").iterdir()}, {"v2", "v3"})
        self.assertEqual((self.destination / ".previous-1").resolve().name, "v2")

    def test_failed_pointer_swap_restores_previous(self) -> None:
        for tag in ("v1", "v2"):
            self.install("web", tag, self.fixture.web(tag))
        previous = os.readlink(self.destination / ".previous-1")
        current = os.readlink(self.destination / "current")
        actual_replace = os.replace

        def fail_current(source: pathlib.Path, destination: pathlib.Path) -> None:
            if destination.name == "current":
                raise OSError("simulated swap failure")
            actual_replace(source, destination)

        with unittest.mock.patch.object(fetch.os, "replace", side_effect=fail_current), self.assertRaises(OSError):
            self.install("web", "v3", self.fixture.web("v3"))
        self.assertEqual(os.readlink(self.destination / "current"), current)
        self.assertEqual(os.readlink(self.destination / ".previous-1"), previous)
        self.assertFalse((self.destination / "releases/v3").exists())

    def test_failed_prune_restores_pointers_and_retired_releases(self) -> None:
        for tag in ("v1", "v2", "v3"):
            self.install("web", tag, self.fixture.web(tag), keep=3)
        current = os.readlink(self.destination / "current")
        previous = os.readlink(self.destination / ".previous-1")
        actual_rename = os.rename
        quarantines = 0

        def fail_second_quarantine(source: pathlib.Path, destination: pathlib.Path) -> None:
            nonlocal quarantines
            if destination.name.startswith(".prune-"):
                quarantines += 1
                if quarantines == 2:
                    raise OSError("simulated prune failure")
            actual_rename(source, destination)

        with unittest.mock.patch.object(fetch.os, "rename", side_effect=fail_second_quarantine):
            with self.assertRaisesRegex(OSError, "prune failure"):
                self.install("web", "v4", self.fixture.web("v4"), keep=2)
        self.assertEqual(quarantines, 2)
        self.assertEqual(os.readlink(self.destination / "current"), current)
        self.assertEqual(os.readlink(self.destination / ".previous-1"), previous)
        self.assertEqual({path.name for path in (self.destination / "releases").iterdir()}, {"v1", "v2", "v3"})
        self.assertFalse(any(path.name.startswith(".prune-") for path in self.destination.iterdir()))

    def test_real_release(self) -> None:
        source = pathlib.Path(__file__).resolve().parents[2] / "base-assets/dist/v59.4.0-resources"
        if not source.is_dir():
            self.skipTest("real resources release is unavailable")
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "npps4.static_assets.fetch",
                "resources",
                "--tag",
                "v59.4.0-resources",
                "--from-dir",
                str(source),
                "--dest",
                str(self.destination),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        current = self.destination / "current"
        self.assertTrue(current.is_symlink())
        self.assertEqual(json.loads((current / "manifest.json").read_text())["schema_version"], 2)
        fetch._check_databases(current)
        self.assertTrue((current / "previews/manifest.json").is_file())
        self.assertIsNotNone(next((current / "previews/images").rglob("*.webp"), None))
        with (
            unittest.mock.patch.object(config, "get_base_assets_directory", return_value=current),
            unittest.mock.patch.object(config, "get_compiled_assets_directory", return_value=self.root / "compiled"),
            unittest.mock.patch.object(download, "CURRENT_BACKEND", download.none_backend),
        ):
            bundle = unit_catalog.get_bundle()
            self.assertIsNotNone(bundle)
            self.assertEqual(bundle.database, (current / "units/unit.db_").resolve())
            self.assertIsNone(bundle.package)
            self.assertEqual(len(bundle.limits), 1603)
            self.assertEqual(set(bundle.limits.values()), {1})
            with contextlib.closing(sqlite3.connect(bundle.database)) as database:
                regular = database.execute("SELECT unit_id FROM unit_m WHERE rarity != 4 LIMIT 1").fetchone()[0]
                non_limit_ur = database.execute(
                    "SELECT u.unit_id FROM unit_m AS u WHERE u.rarity = 4 AND "
                    "(SELECT count(*) FROM unit_level_up_pattern_m AS p "
                    "WHERE p.unit_level_up_pattern_id = u.unit_level_up_pattern_id) != 100 LIMIT 1"
                ).fetchone()
            self.assertEqual(unit_catalog.get_unit_level_limit_id(next(iter(bundle.limits))), 1)
            self.assertEqual(unit_catalog.get_unit_level_limit_id(regular), 0)
            self.assertIsNotNone(non_limit_ur)
            self.assertEqual(unit_catalog.get_unit_level_limit_id(non_limit_ur[0]), 0)
            self.assertEqual(item_catalog.get_item_db_path(), (current / "items/item.db_").resolve())
            self.assertEqual(song_catalog.get_live_db_path(), (current / "songs/live.db_").resolve())
            beatmaps = current / "songs/beatmaps"
            beatmap = next(beatmaps.rglob("*.json"))
            self.assertEqual(song_catalog.get_beatmap_path(beatmap.relative_to(beatmaps).as_posix()), beatmap.resolve())
            manifest = song_catalog._load_file_model(
                song_catalog._OfficialPreviewManifest, (current / "previews/manifest.json").resolve()
            )
            english = next(name for name in manifest.items if name.startswith("en/assets/image/live/"))
            reordered = "assets/image/live/en/" + english.removeprefix("en/assets/image/live/")
            first = song_catalog.get_official_preview(english)
            self.assertIsNotNone(first)
            self.assertEqual(song_catalog.get_official_preview(reordered), first)
            self.assertEqual(asyncio.run(download.get_update_files(None, idoltype.PlatformType.Android, (59, 3))), [])
