"""CF instances use the shared schedule; no default historical instance is activated."""

from . import config
from . import engine
from ..events import schedule


def events() -> dict[int, config.Event]:
    return {
        event.event_id: event.rules for event in schedule.current().instances(schedule.EventType.CHALLENGE_FESTIVAL)
    }


def require(event_id: int, now: int) -> config.Event:
    event = events().get(event_id)
    if event is None or event.phase(now) == "hidden":
        raise engine.CFError("CF event is not available")
    return event
