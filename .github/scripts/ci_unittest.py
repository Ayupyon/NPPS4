"""Run the CI regression tests against disposable self-contained server data."""

import pathlib
import subprocess
import sys
import tempfile

import smoke_startup

MODULES = (
    "tests.test_admin_api",
    "tests.test_online_monitor",
    "tests.test_master_overlay",
    "tests.test_postgresql_migration",
    "tests.test_release_fetcher",
    "tests.test_overlay_store",
    "tests.test_overlay_previews",
    "tests.test_overlay_compiler",
    "tests.test_medley_snapshot_artwork",
    "tests.test_overlay_admin_end_to_end",
    "tests.test_overlays_api",
)
ROOT = pathlib.Path(__file__).resolve().parents[2]


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="npps4-ci-") as temporary:
        environment = smoke_startup.prepare_config(pathlib.Path(temporary))
        subprocess.run([sys.executable, "-m", "unittest", *MODULES], cwd=ROOT, env=environment, check=True)


if __name__ == "__main__":
    main()
