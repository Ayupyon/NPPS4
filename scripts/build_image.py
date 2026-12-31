#!/usr/bin/env python3
"""Build, smoke-test, and export NPPS4 container images without publishing."""

import argparse
import collections.abc
import gzip
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "npps4-staging.tar.gz"
DEFAULT_TAG = "npps4:staging"
DEFAULT_PYTHON_VERSION = "3.15"
STREAM_CHUNK_SIZE = 1024 * 1024
DIGEST_RE = re.compile(r"sha256:([0-9a-f]{64})\Z")
PLATFORM_RE = re.compile(r"[a-z0-9]+/[a-z0-9]+(?:/[a-z0-9._-]+)?\Z")
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar")


class BuildImageError(RuntimeError):
    """Raised when image building, verification, or export fails."""


def _is_gzip_output(path: pathlib.Path) -> bool:
    name = path.name.lower()
    return name.endswith((".tar.gz", ".tgz"))


def _validate_output_path(path: pathlib.Path) -> pathlib.Path:
    if not path.name.lower().endswith(ARCHIVE_SUFFIXES):
        raise BuildImageError(f"Output path must end with one of {', '.join(ARCHIVE_SUFFIXES)}: {path}")
    return path


def _parse_platforms(raw: str | None) -> list[str]:
    if raw is None:
        return []
    platforms = [part.strip() for part in raw.split(",")]
    if not platforms or any(not part or not PLATFORM_RE.fullmatch(part) for part in platforms):
        raise BuildImageError(f"Invalid --platform value: {raw!r}")
    return list(dict.fromkeys(platforms))


def _canonical_platform(platform: str) -> str:
    if platform == "linux/arm64/v8":
        return "linux/arm64"
    return platform


def _descriptor_digest_and_size(descriptor: object, label: str) -> tuple[str, str, int]:
    if not isinstance(descriptor, dict):
        raise BuildImageError(f"Invalid OCI {label} descriptor")
    digest = descriptor.get("digest")
    size = descriptor.get("size")
    if not isinstance(digest, str):
        raise BuildImageError(f"Missing OCI {label} digest")
    match = DIGEST_RE.fullmatch(digest)
    if match is None:
        raise BuildImageError(f"Unsupported or invalid OCI {label} digest: {digest!r}")
    if type(size) is not int or size < 0:
        raise BuildImageError(f"Invalid OCI {label} size: {size!r}")
    return digest, match.group(1), size


def _read_verified_blob(blobs_dir: pathlib.Path, descriptor: object, label: str) -> tuple[str, dict]:
    digest, hex_digest, expected_size = _descriptor_digest_and_size(descriptor, label)
    blob_path = blobs_dir / hex_digest
    if blob_path.is_symlink() or not blob_path.is_file():
        raise BuildImageError(f"Missing OCI {label} blob: {digest}")
    hasher = hashlib.sha256()
    size = 0
    chunks: list[bytes] = []
    with blob_path.open("rb") as stream:
        while chunk := stream.read(STREAM_CHUNK_SIZE):
            size += len(chunk)
            hasher.update(chunk)
            chunks.append(chunk)
    if size != expected_size:
        raise BuildImageError(f"OCI {label} blob size mismatch for {digest}: expected {expected_size}, got {size}")
    if hasher.hexdigest() != hex_digest:
        raise BuildImageError(f"OCI {label} blob digest mismatch for {digest}")
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise BuildImageError(f"Invalid JSON in OCI {label} blob {digest}: {error}") from error
    if not isinstance(payload, dict):
        raise BuildImageError(f"Expected JSON object in OCI {label} blob {digest}")
    return digest, payload


def _platform_from_dict(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    os_name = value.get("os")
    arch = value.get("architecture")
    if not isinstance(os_name, str) or not os_name or os_name == "unknown":
        return None
    if not isinstance(arch, str) or not arch or arch == "unknown":
        return None
    variant = value.get("variant")
    if isinstance(variant, str) and variant:
        return f"{os_name}/{arch}/{variant}"
    return f"{os_name}/{arch}"


def verify_oci_layout(oci_dir: pathlib.Path, requested_platforms: collections.abc.Sequence[str]) -> str:
    """Validate an exported OCI layout directory and verify every requested platform."""
    if oci_dir.is_symlink() or not oci_dir.is_dir():
        raise BuildImageError(f"OCI layout directory is missing or unsafe: {oci_dir}")
    layout_path = oci_dir / "oci-layout"
    index_path = oci_dir / "index.json"
    blobs_dir = oci_dir / "blobs" / "sha256"
    if layout_path.is_symlink() or not layout_path.is_file():
        raise BuildImageError("OCI layout is missing oci-layout file")
    if index_path.is_symlink() or not index_path.is_file():
        raise BuildImageError("OCI layout is missing index.json file")
    if blobs_dir.is_symlink() or not blobs_dir.is_dir():
        raise BuildImageError("OCI layout is missing blobs/sha256 directory")
    try:
        layout = json.loads(layout_path.read_text(encoding="utf-8"))
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise BuildImageError(f"Invalid OCI metadata: {error}") from error
    if not isinstance(layout, dict) or layout.get("imageLayoutVersion") != "1.0.0":
        raise BuildImageError("Unsupported OCI imageLayoutVersion")
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list) or len(manifests) != 1:
        raise BuildImageError("OCI index.json must contain exactly one root manifest descriptor")

    root_digest, root_payload = _read_verified_blob(blobs_dir, manifests[0], "root manifest")
    found_platforms: set[str] = set()

    if isinstance(root_payload.get("manifests"), list):
        for entry in root_payload["manifests"]:
            if not isinstance(entry, dict):
                raise BuildImageError("Invalid entry in OCI image index")
            annotations = entry.get("annotations")
            if isinstance(annotations, dict) and annotations.get("vnd.docker.reference.type") == "attestation-manifest":
                continue
            platform_raw = _platform_from_dict(entry.get("platform"))
            if platform_raw is None:
                continue
            _read_verified_blob(blobs_dir, entry, f"manifest ({platform_raw})")
            found_platforms.add(platform_raw)
            found_platforms.add(_canonical_platform(platform_raw))
    elif isinstance(root_payload.get("config"), dict):
        _, config_payload = _read_verified_blob(blobs_dir, root_payload["config"], "image config")
        platform_raw = _platform_from_dict(config_payload)
        if platform_raw is not None:
            found_platforms.add(platform_raw)
            found_platforms.add(_canonical_platform(platform_raw))
    else:
        raise BuildImageError(f"Root OCI object {root_digest} is neither an image index nor an image manifest")

    if requested_platforms:
        missing = [
            platform
            for platform in requested_platforms
            if platform not in found_platforms and _canonical_platform(platform) not in found_platforms
        ]
        if missing:
            raise BuildImageError(
                f"OCI layout is missing requested platform(s): {', '.join(missing)} "
                f"(found: {', '.join(sorted(found_platforms)) or 'none'})"
            )
    elif not found_platforms:
        raise BuildImageError("OCI layout did not contain any valid image platforms")

    return root_digest


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        prefix=".digest-",
        suffix=".tmp",
        mode="w",
        encoding="utf-8",
        newline="\n",
        delete=False,
    ) as stream:
        temporary = pathlib.Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _write_archive_from_command(command: collections.abc.Sequence[str], output_path: pathlib.Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    gzip_output = _is_gzip_output(output_path)
    temporary: pathlib.Path | None = None
    process: subprocess.Popen[bytes] | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_path.parent,
            prefix=".build-image-",
            suffix=".tmp",
            delete=False,
        ) as raw_target:
            temporary = pathlib.Path(raw_target.name)
            process = subprocess.Popen(list(command), stdout=subprocess.PIPE)
            assert process.stdout is not None
            if gzip_output:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw_target, mtime=0) as compressed:
                    while chunk := process.stdout.read(STREAM_CHUNK_SIZE):
                        compressed.write(chunk)
            else:
                while chunk := process.stdout.read(STREAM_CHUNK_SIZE):
                    raw_target.write(chunk)
            process.stdout.close()
            returncode = process.wait()
            if returncode != 0:
                raise BuildImageError(f"Command failed with exit status {returncode}: {' '.join(command)}")
            raw_target.flush()
            os.fsync(raw_target.fileno())
        os.replace(temporary, output_path)
        temporary = None
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _reject_csv_delimiter(path: pathlib.Path, label: str) -> None:
    if "," in str(path):
        raise BuildImageError(f"{label} must not contain commas: {path}")


def _run_smoke_test(tag: str) -> None:
    scripts_dir = (REPO_ROOT / ".github" / "scripts").resolve(strict=True)
    _reject_csv_delimiter(scripts_dir, "Scripts directory path")
    with tempfile.TemporaryDirectory(prefix="npps4-smoke-config-") as smoke_config:
        _reject_csv_delimiter(pathlib.Path(smoke_config), "Temporary smoke config path")
        command = [
            "docker",
            "run",
            "--rm",
            "--mount",
            f"type=bind,source={smoke_config},target=/config",
            "--mount",
            f"type=bind,source={scripts_dir},target=/app/.github/scripts,readonly",
            tag,
            "/opt/venv/bin/python",
            "/app/.github/scripts/smoke_startup.py",
            "--container",
        ]
        result = subprocess.run(command, check=False)
        if result.returncode != 0:
            raise BuildImageError(f"Container smoke test failed with exit status {result.returncode}")


def _buildx_base_command(
    *,
    builder: str | None,
    platforms: collections.abc.Sequence[str],
    python_version: str,
    cache_from: collections.abc.Sequence[str],
    cache_to: collections.abc.Sequence[str],
    no_cache: bool,
) -> list[str]:
    command = ["docker", "buildx", "build"]
    if builder:
        command.extend(["--builder", builder])
    if platforms:
        command.extend(["--platform", ",".join(platforms)])
    command.extend(["--build-arg", f"PYTHON_VERSION={python_version}"])
    for spec in cache_from:
        command.extend(["--cache-from", spec])
    for spec in cache_to:
        command.extend(["--cache-to", spec])
    if no_cache:
        command.append("--no-cache")
    return command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--output", type=pathlib.Path, help="Export image archive (.tar, .tar.gz, .tgz)")
    mode.add_argument("--load", action="store_true", help="Load the built single-platform image into Docker")
    mode.add_argument("--oci-dir", type=pathlib.Path, help="Export OCI layout directory (supports multi-platform)")
    parser.add_argument("--tag", default=DEFAULT_TAG, help=f"Image tag for --output/--load (default: {DEFAULT_TAG})")
    parser.add_argument("--platform", help="Target platform or comma-separated platforms (multi-platform: --oci-dir)")
    parser.add_argument(
        "--python-version",
        default=DEFAULT_PYTHON_VERSION,
        help=f"PYTHON_VERSION build arg (default: {DEFAULT_PYTHON_VERSION})",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Run .github/scripts/smoke_startup.py --container against the built image",
    )
    parser.add_argument(
        "--digest-file",
        type=pathlib.Path,
        help="Write the verified root OCI digest (only with --oci-dir)",
    )
    parser.add_argument("--cache-from", action="append", default=[], help="Repeatable buildx cache-from spec")
    parser.add_argument("--cache-to", action="append", default=[], help="Repeatable buildx cache-to spec")
    parser.add_argument("--no-cache", action="store_true", help="Disable Docker build cache")
    parser.add_argument("--builder", help="Optional Docker Buildx builder name")
    return parser


def run(argv: collections.abc.Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if not args.tag or not args.tag.strip():
            raise BuildImageError("--tag must be non-empty")
        if not args.python_version or not args.python_version.strip():
            raise BuildImageError("--python-version must be non-empty")
        platforms = _parse_platforms(args.platform)

        is_oci = args.oci_dir is not None
        is_load = bool(args.load)
        output_path: pathlib.Path | None = None
        if not is_oci and not is_load:
            output_path = _validate_output_path(args.output if args.output is not None else DEFAULT_OUTPUT)

        if len(platforms) > 1 and not is_oci:
            raise BuildImageError("Multiple platforms are supported only with --oci-dir")
        if is_oci and args.smoke_test:
            raise BuildImageError("--smoke-test cannot be combined with --oci-dir")
        if args.digest_file is not None and not is_oci:
            raise BuildImageError("--digest-file is supported only with --oci-dir")

        base_cmd = _buildx_base_command(
            builder=args.builder,
            platforms=platforms,
            python_version=args.python_version,
            cache_from=args.cache_from,
            cache_to=args.cache_to,
            no_cache=bool(args.no_cache),
        )

        if is_oci:
            oci_dir = args.oci_dir
            _reject_csv_delimiter(oci_dir, "--oci-dir")
            if oci_dir.is_symlink():
                raise BuildImageError(f"--oci-dir must not be a symlink: {oci_dir}")
            if oci_dir.exists():
                if not oci_dir.is_dir():
                    raise BuildImageError(f"--oci-dir must be a directory: {oci_dir}")
                if any(oci_dir.iterdir()):
                    raise BuildImageError(f"--oci-dir must be empty: {oci_dir}")
            else:
                oci_dir.mkdir(parents=True, exist_ok=True)
            command = [*base_cmd, "--output", f"type=oci,dest={oci_dir},tar=false", str(REPO_ROOT)]
            result = subprocess.run(command, check=False)
            if result.returncode != 0:
                raise BuildImageError(f"docker buildx build failed with exit status {result.returncode}")
            root_digest = verify_oci_layout(oci_dir, platforms)
            if args.digest_file is not None:
                _atomic_write_text(args.digest_file, f"{root_digest}\n")
            print(root_digest)
            return 0

        if is_load:
            command = [*base_cmd, "-t", args.tag, "--load", str(REPO_ROOT)]
            result = subprocess.run(command, check=False)
            if result.returncode != 0:
                raise BuildImageError(f"docker buildx build failed with exit status {result.returncode}")
            if args.smoke_test:
                _run_smoke_test(args.tag)
            return 0

        assert output_path is not None
        if args.smoke_test:
            build_cmd = [*base_cmd, "-t", args.tag, "--load", str(REPO_ROOT)]
            result = subprocess.run(build_cmd, check=False)
            if result.returncode != 0:
                raise BuildImageError(f"docker buildx build failed with exit status {result.returncode}")
            _run_smoke_test(args.tag)
            _write_archive_from_command(["docker", "save", args.tag], output_path)
        else:
            build_cmd = [*base_cmd, "-t", args.tag, "--output", "type=docker,dest=-", str(REPO_ROOT)]
            _write_archive_from_command(build_cmd, output_path)
        print(f"Exported image archive: {output_path}")
        return 0
    except (BuildImageError, OSError, subprocess.SubprocessError) as error:
        print(f"build_image: {error}", file=sys.stderr)
        return 1


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
