"""Load developer-selected MF packages for isolated play."""

import os
import pathlib

from . import archive
from . import config

PACKAGES: dict[int, config.Package] = {}


def load(directory: pathlib.Path) -> None:
    packages = {}
    for path in sorted(directory.glob("*/event.json")):
        event = config.Event.model_validate_json(path.read_bytes())
        rules = config.Rules.model_validate_json(path.with_name("rules.json").read_bytes())
        if event.instance_id in packages:
            raise ValueError("duplicate MF event instance")
        packages[event.instance_id] = config.Package(event, rules)
    archive_ids: set[int] = set()
    for path in sorted(directory.glob("*.mfpack")):
        package, _ = archive.import_package(path)
        event_id = package.event.instance_id
        # The editor may keep the editable source beside its exported archive.
        existing = packages.get(event_id)
        if event_id in archive_ids or (existing is not None and existing.sha256 != package.sha256):
            raise ValueError(f"conflicting MF event instance {event_id} in {path.name}")
        packages[event_id] = package
        archive_ids.add(event_id)
    if not packages:
        raise ValueError("no MF event packages in the selected directory")
    PACKAGES.clear()
    PACKAGES.update(packages)


directory = os.environ.get("NPPS4_MF_PACKAGE_DIRECTORY")
if directory:
    load(pathlib.Path(directory))
