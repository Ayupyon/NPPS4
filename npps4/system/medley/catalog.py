"""Read Medley packages and expose the scheduled instances."""

import pathlib

from . import archive
from . import config
from ..events import schedule


def load_package(path: pathlib.Path) -> config.Package:
    if path.suffix == ".mfpack":
        return archive.import_package(path)[0]
    return config.Package.restore(schedule.read(path))


def packages() -> dict[int, config.Package]:
    return {event.event_id: event.rules for event in schedule.current().instances(schedule.EventType.MEDLEY_FESTIVAL)}


def get(event_id: int) -> config.Package | None:
    event = schedule.current().get(event_id, schedule.EventType.MEDLEY_FESTIVAL)
    return event.rules if event else None


def require(event_id: int, now: int) -> config.Package:
    from ... import idol

    package = get(event_id)
    if package is None or package.phase(now) == "hidden":
        raise idol.error.by_code(idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA)
    return package
