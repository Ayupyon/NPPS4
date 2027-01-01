import gzip
import hashlib
import importlib.util
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build_image.py"
SPEC = importlib.util.spec_from_file_location("build_image", SCRIPT)
build_image = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_image)


def _write_blob(blobs_dir: pathlib.Path, payload: dict) -> dict:
    raw = json.dumps(payload).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    blobs_dir.mkdir(parents=True, exist_ok=True)
    (blobs_dir / digest).write_bytes(raw)
    return {"digest": f"sha256:{digest}", "size": len(raw)}


def _make_oci_layout(
    root: pathlib.Path,
    platforms: list[tuple[str, str, str | None]],
    *,
    include_attestation: bool = False,
    single_manifest: bool = False,
) -> str:
    root.mkdir(parents=True, exist_ok=True)
    blobs = root / "blobs" / "sha256"
    (root / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8")
    if single_manifest:
        os_name, arch, variant = platforms[0]
        cfg = {"os": os_name, "architecture": arch}
        if variant:
            cfg["variant"] = variant
        cfg_desc = _write_blob(blobs, cfg)
        root_desc = _write_blob(blobs, {"schemaVersion": 2, "config": cfg_desc, "layers": []})
    else:
        entries = []
        for os_name, arch, variant in platforms:
            plat = {"os": os_name, "architecture": arch}
            if variant:
                plat["variant"] = variant
            manifest_desc = _write_blob(blobs, {"schemaVersion": 2, "config": {}, "layers": []})
            manifest_desc["platform"] = plat
            entries.append(manifest_desc)
        if include_attestation:
            att = _write_blob(blobs, {"schemaVersion": 2, "config": {}, "layers": []})
            att["platform"] = {"os": "unknown", "architecture": "unknown"}
            att["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
            entries.append(att)
        root_desc = _write_blob(blobs, {"schemaVersion": 2, "manifests": entries})
    (root / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [root_desc]}), encoding="utf-8")
    return root_desc["digest"]


class _FakeProcess:
    def __init__(self, payload: bytes, returncode: int = 0) -> None:
        self.stdout = io.BytesIO(payload)
        self._returncode = returncode

    def wait(self) -> int:
        return self._returncode

    def poll(self) -> int:
        return self._returncode

    def kill(self) -> None:
        pass


class BuildImageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)

    def test_script_has_no_push_or_registry_login(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn('"--push"', text)
        self.assertNotIn("'--push'", text)
        self.assertNotIn("type=registry", text)
        self.assertNotIn('"login"', text)
        self.assertNotIn("ghcr.io", text)

    def test_default_output_streams_gzip_atomically(self) -> None:
        default_out = self.root / "dist" / "npps4-staging.tar.gz"
        payload = b"docker-archive-bytes-" * 100
        seen_cmds: list[list[str]] = []

        def fake_popen(cmd, stdout=None):
            seen_cmds.append(cmd)
            return _FakeProcess(payload, returncode=0)

        with (
            mock.patch.object(build_image, "DEFAULT_OUTPUT", default_out),
            mock.patch.object(build_image.subprocess, "Popen", side_effect=fake_popen),
        ):
            code = build_image.run([])

        self.assertEqual(code, 0)
        self.assertTrue(default_out.is_file())
        self.assertEqual(gzip.decompress(default_out.read_bytes()), payload)
        self.assertEqual(seen_cmds[0][:3], ["docker", "buildx", "build"])
        self.assertIn("PYTHON_VERSION=3.15", seen_cmds[0])
        self.assertIn("type=docker,dest=-", seen_cmds[0])
        self.assertEqual(seen_cmds[0][seen_cmds[0].index("-t") + 1], "npps4:staging")
        self.assertNotIn("--push", seen_cmds[0])

    def test_tar_output_writes_uncompressed_and_cleans_up_on_failure(self) -> None:
        tar_out = self.root / "out" / "image.tar"
        payload = b"raw-tar-data"
        with mock.patch.object(build_image.subprocess, "Popen", return_value=_FakeProcess(payload, 0)):
            self.assertEqual(build_image.run(["--output", str(tar_out), "--tag", "npps4:test"]), 0)
        self.assertEqual(tar_out.read_bytes(), payload)

        failed_out = self.root / "out" / "failed.tar.gz"
        with mock.patch.object(build_image.subprocess, "Popen", return_value=_FakeProcess(b"partial", 2)):
            self.assertEqual(build_image.run(["--output", str(failed_out)]), 1)
        self.assertFalse(failed_out.exists())
        self.assertEqual(list(failed_out.parent.glob(".build-image-*")), [])

    def test_output_with_smoke_test_loads_tests_then_saves(self) -> None:
        archive = self.root / "tested.tgz"
        calls: list[list[str]] = []

        def fake_run(cmd, check=False):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        def fake_popen(cmd, stdout=None):
            calls.append(cmd)
            return _FakeProcess(b"saved-image", 0)

        with (
            mock.patch.object(build_image.subprocess, "run", side_effect=fake_run),
            mock.patch.object(build_image.subprocess, "Popen", side_effect=fake_popen),
        ):
            code = build_image.run(["--output", str(archive), "--tag", "npps4:smoke", "--smoke-test"])

        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertIn("--load", calls[0])
        self.assertEqual(calls[1][:3], ["docker", "run", "--rm"])
        self.assertIn("type=tmpfs,destination=/config", calls[1])
        self.assertIn("--container", calls[1])
        self.assertEqual(calls[2], ["docker", "save", "npps4:smoke"])
        self.assertEqual(gzip.decompress(archive.read_bytes()), b"saved-image")

    def test_output_with_failing_smoke_test_produces_no_archive(self) -> None:
        archive = self.root / "untested.tar.gz"

        def fake_run(cmd, check=False):
            return subprocess.CompletedProcess(cmd, 1 if cmd[1] == "run" else 0)

        with (
            mock.patch.object(build_image.subprocess, "run", side_effect=fake_run),
            mock.patch.object(build_image.subprocess, "Popen") as popen,
        ):
            code = build_image.run(["--output", str(archive), "--smoke-test"])

        self.assertEqual(code, 1)
        popen.assert_not_called()
        self.assertFalse(archive.exists())

    def test_load_forwards_cache_builder_no_cache_and_python_version(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, check=False):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(build_image.subprocess, "run", side_effect=fake_run):
            code = build_image.run(
                [
                    "--load",
                    "--tag",
                    "npps4:ci",
                    "--platform",
                    "linux/amd64",
                    "--python-version",
                    "3.14",
                    "--builder",
                    "custom-builder",
                    "--cache-from",
                    "type=gha",
                    "--cache-from",
                    "type=local,src=/tmp/cache",
                    "--cache-to",
                    "type=gha,mode=max",
                    "--no-cache",
                    "--smoke-test",
                ]
            )
        self.assertEqual(code, 0)
        build_cmd = calls[0]
        self.assertEqual(build_cmd[build_cmd.index("--builder") + 1], "custom-builder")
        self.assertEqual(build_cmd[build_cmd.index("--platform") + 1], "linux/amd64")
        self.assertIn("PYTHON_VERSION=3.14", build_cmd)
        self.assertEqual(build_cmd.count("--cache-from"), 2)
        self.assertEqual(build_cmd.count("--cache-to"), 1)
        self.assertIn("--no-cache", build_cmd)
        self.assertIn("--load", build_cmd)
        self.assertEqual(calls[1][:3], ["docker", "run", "--rm"])

    def test_invalid_flag_combinations_fail_closed(self) -> None:
        for argv in (
            ["--output", str(self.root / "bad.zip")],
            ["--output", str(self.root / "a.tar"), "--platform", "linux/amd64,linux/arm64"],
            ["--load", "--platform", "linux/amd64,linux/arm64"],
            ["--oci-dir", str(self.root / "oci"), "--smoke-test"],
            ["--load", "--digest-file", str(self.root / "digest")],
            ["--output", str(self.root / "a.tar"), "--digest-file", str(self.root / "digest")],
            ["--platform", "linux/amd64,"],
            ["--tag", " "],
            ["--python-version", ""],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(build_image.run(argv), 1)

        with self.assertRaises(SystemExit):
            build_image.run(["--output", str(self.root / "a.tar"), "--load"])
        with self.assertRaises(SystemExit):
            build_image.run(["--oci-dir", str(self.root / "oci"), "--load"])

    def test_oci_dir_verifies_platforms_and_writes_digest_file(self) -> None:
        oci_dir = self.root / "oci"
        digest_file = self.root / "out" / "image.digest"
        expected_holder: list[str] = []

        def fake_run(cmd, check=False):
            self.assertIn(f"type=oci,dest={oci_dir},tar=false", cmd)
            expected_holder.append(
                _make_oci_layout(
                    oci_dir,
                    [("linux", "amd64", None), ("linux", "arm64", "v8")],
                    include_attestation=True,
                )
            )
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(build_image.subprocess, "run", side_effect=fake_run):
            code = build_image.run(
                [
                    "--oci-dir",
                    str(oci_dir),
                    "--platform",
                    "linux/amd64,linux/arm64",
                    "--digest-file",
                    str(digest_file),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(digest_file.read_text(encoding="utf-8").strip(), expected_holder[0])

    def test_oci_verification_rejects_missing_platform_corrupt_blob_and_unsafe_dir(self) -> None:
        missing_dir = self.root / "missing-platform"
        _make_oci_layout(missing_dir, [("linux", "amd64", None)])
        with self.assertRaisesRegex(build_image.BuildImageError, "linux/arm64"):
            build_image.verify_oci_layout(missing_dir, ["linux/amd64", "linux/arm64"])

        corrupt_dir = self.root / "corrupt-blob"
        digest = _make_oci_layout(corrupt_dir, [("linux", "amd64", None)])
        blob = corrupt_dir / "blobs" / "sha256" / digest.removeprefix("sha256:")
        blob.write_bytes(blob.read_bytes() + b"!")
        with self.assertRaisesRegex(build_image.BuildImageError, "size mismatch|digest mismatch"):
            build_image.verify_oci_layout(corrupt_dir, ["linux/amd64"])

        single_dir = self.root / "single"
        single_digest = _make_oci_layout(single_dir, [("linux", "amd64", None)], single_manifest=True)
        self.assertEqual(build_image.verify_oci_layout(single_dir, ["linux/amd64"]), single_digest)

        nonempty = self.root / "nonempty"
        nonempty.mkdir()
        (nonempty / "stale").write_text("x", encoding="utf-8")
        with mock.patch.object(build_image.subprocess, "run") as run_mock:
            self.assertEqual(build_image.run(["--oci-dir", str(nonempty)]), 1)
            run_mock.assert_not_called()

        linked = self.root / "linked"
        linked.symlink_to(self.root / "single", target_is_directory=True)
        with mock.patch.object(build_image.subprocess, "run") as run_mock:
            self.assertEqual(build_image.run(["--oci-dir", str(linked)]), 1)
            run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
