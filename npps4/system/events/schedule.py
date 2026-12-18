"""Read and index event instances without changing legacy engine rules."""

import dataclasses
import datetime
import enum
import functools
import json
import pathlib
import re

from ...config import config

from typing import Any


class EventType(enum.StrEnum):
    MARATHON = "marathon"
    SCORE_MATCH = "score_match"
    MEDLEY_FESTIVAL = "medley_festival"
    CHALLENGE_FESTIVAL = "challenge_festival"
    TEAM_DUTY = "team_duty"


class EventPhase(enum.StrEnum):
    HIDDEN = "hidden"
    PREVIEW = "preview"
    ACTIVE = "active"
    SETTLING = "settling"
    RESULTS = "results"


def timestamp(value: int | str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        date = datetime.datetime.fromisoformat(value)
        if date.tzinfo is not None:
            return int(date.timestamp())
    raise ValueError(f"Expected Unix seconds or an ISO-8601 date with timezone: {value!r}")


@dataclasses.dataclass(frozen=True)
class Window:
    open_at: int
    start_at: int
    end_at: int
    settle_until: int
    close_at: int

    def __post_init__(self):
        if not 0 <= self.open_at <= self.start_at < self.end_at <= self.settle_until <= self.close_at:
            raise ValueError(f"Invalid event time order: {self}")

    def phase(self, now: int) -> EventPhase:
        if now < self.open_at or now >= self.close_at:
            return EventPhase.HIDDEN
        if now < self.start_at:
            return EventPhase.PREVIEW
        if now < self.end_at:
            return EventPhase.ACTIVE
        return EventPhase.SETTLING if now < self.settle_until else EventPhase.RESULTS


@dataclasses.dataclass(frozen=True)
class Event:
    event_type: EventType
    event_id: int
    instance_key: str
    window: Window
    rules: Any
    options: dict = dataclasses.field(default_factory=dict)
    enabled: bool = True

    def phase(self, now: int) -> EventPhase:
        return self.window.phase(now) if self.enabled else EventPhase.HIDDEN


class EventScheduler:
    def __init__(self, events: list[Event]):
        if any(
            type(event.event_id) is not int
            or event.event_id <= 0
            or not isinstance(event.instance_key, str)
            or not event.instance_key
            for event in events
        ):
            raise ValueError("Invalid event identity")
        self.events = tuple(sorted(events, key=lambda event: (event.window.start_at, event.event_id)))
        self.by_id = {event.event_id: event for event in self.events}
        self.by_key = {event.instance_key: event for event in self.events}
        if len(self.by_id) != len(events):
            raise ValueError("Duplicate event_id")
        if len(self.by_key) != len(events):
            raise ValueError("Duplicate instance_key")
        self.by_type = {kind: tuple(event for event in self.events if event.event_type == kind) for kind in EventType}
        marathons = self.instances(EventType.MARATHON)
        for previous, following in zip(marathons, marathons[1:]):
            if previous.window.end_at > following.window.start_at:
                raise ValueError("Overlapping active Marathon windows")
        challenges = self.instances(EventType.CHALLENGE_FESTIVAL)
        for previous, following in zip(challenges, challenges[1:]):
            if previous.window.close_at > following.window.open_at:
                raise ValueError("Overlapping visible CF windows conflict with native challengeInfo cache")

    def instances(self, kind: EventType) -> tuple[Event, ...]:
        return tuple(event for event in self.by_type[kind] if event.enabled)

    def get(self, event_id: int, kind: EventType | None = None) -> Event | None:
        event = self.by_id.get(event_id)
        if type(event_id) is int and event and event.enabled and (kind is None or event.event_type == kind):
            return event
        return None


def read(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def marathon_events(policy: dict, options: dict) -> list[Event]:
    selected = policy.get("selected_period_key")
    events = []
    for rule in policy["periods"]:
        opens, start, end, close = (timestamp(rule[field]) for field in ("open", "start", "end", "close"))
        enabled = rule["key"] not in policy.get("hidden_period_keys", []) and selected in (None, rule["key"])
        window = Window(opens, start, end, end + rule["settlement_grace_seconds"], close)
        events.append(Event(EventType.MARATHON, rule["event_id"], rule["key"], window, rule, policy | options, enabled))
    return events


def legacy(kind: EventType, path: pathlib.Path, options: dict) -> list[Event]:
    if kind == EventType.CHALLENGE_FESTIVAL:
        from ..challenge_festival import config as challenge_config

        event = challenge_config.load(path)
        window = Window(
            options.get("open_at", event.start_at), event.start_at, event.end_at, event.settle_until, event.close_at
        )
        return [Event(kind, event.event_id, event.instance_key, window, event, options, event.enabled)]
    if kind == EventType.MEDLEY_FESTIVAL:
        from ..medley import catalog

        package = catalog.load_package(path)
        event = package.event
        window = Window(event.open_at, event.start_at, event.end_at, event.settle_until, event.close_at)
        return [
            Event(
                kind, event.instance_id, options.get("instance_key", str(event.instance_id)), window, package, options
            )
        ]
    if kind == EventType.MARATHON:
        from .. import marathon

        policy = marathon.load_policy(path)
        return marathon_events(policy, options)

    data = read(path)
    if kind == EventType.SCORE_MATCH:
        # Some legacy releases closed the selectors at end while rooms could finish afterward.
        window = Window(
            data["open"],
            data["start"],
            data["end"],
            min(data["close"], data["end"] + data["finish_grace_seconds"]),
            data["close"],
        )
        return [Event(kind, data["event_id"], data["instance"], window, data, options, data["enabled"])]

    from .. import team_duty_rules

    policy = team_duty_rules.Rules.model_validate_json(json.dumps(data["policy"]))
    assets = read(path.parent / options["assets"]) if "assets" in options else {}
    bindings = {"banner_asset": "assets/image/event/art_20261202/coop_banner.png", "assets_data": assets}
    if "content_manifest" in options:
        bindings["content_package"] = read(path.parent / options["content_manifest"])
    window = Window(
        max(0, policy.start - 1), policy.start, policy.end, policy.end + policy.finish_grace, policy.end + 86400
    )
    return [Event(kind, policy.event_id, policy.instance, window, policy, bindings | data | options, data["enabled"])]


@functools.lru_cache(maxsize=8)
def load(path: pathlib.Path, stops: tuple[tuple[str, int], ...] = ()) -> EventScheduler:
    document = read(path)
    if document.get("schema_version") != 1:
        raise ValueError("Unsupported event schedule schema_version")
    events = []
    for entry in document["events"]:
        if not isinstance(entry, dict):
            raise ValueError("Invalid event schedule entry")
        if entry.get("enabled", True) is False:
            continue
        source = path.parent / entry["path"] if "path" in entry else None
        entry_version = entry.get("schema_version")
        if entry_version is not None and entry_version not in (1, 2):
            raise ValueError(f"Unsupported event schema_version: {entry_version!r}")
        if source is not None and source.suffix != ".mfpack" and entry_version != 1:
            loaded = read(source)
            if not isinstance(loaded, dict):
                raise ValueError("Invalid event definition document")
            if loaded.get("instance_key") in dict(stops):
                timing = loaded.get("schedule", loaded)
                end = dict(stops)[loaded["instance_key"]]
                if timing["start_at"] < end < timing["end_at"]:
                    timing["settle_until"] -= timing["end_at"] - end
                    timing["end_at"] = end
                    if entry.get("event_type") == "challenge_festival":
                        from ..challenge_festival import config as challenge_config

                        challenge = challenge_config.Event.model_validate(loaded)
                        window = Window(
                            entry["open_at"], challenge.start_at, end, challenge.settle_until, challenge.close_at
                        )
                        events.append(
                            Event(
                                EventType.CHALLENGE_FESTIVAL,
                                challenge.event_id,
                                challenge.instance_key,
                                window,
                                challenge,
                                entry,
                            )
                        )
                        continue
            file_version = loaded.get("schema_version")
            if file_version == 2:
                data = loaded
            elif entry_version == 2:
                raise ValueError(f"Unsupported event schema_version in {source.name}: {file_version!r}")
            else:
                data = entry
        else:
            data = entry
        version = data.get("schema_version", 1)
        if version == 2:
            from . import simplified

            compiled = simplified.compile_event(data, source.parent if source else path.parent)
            if "server_info_instance" in entry and "server_info_instance" not in compiled.options:
                compiled = dataclasses.replace(
                    compiled, options=compiled.options | {"server_info_instance": entry["server_info_instance"]}
                )
            if "download" in entry:
                compiled.options["download"] = entry["download"]
            events.append(compiled)
        elif version == 1 and source is not None and "event_type" in entry:
            events.extend(legacy(EventType(entry["event_type"]), source, entry))
        else:
            raise ValueError("Unsupported or missing event schema_version or path")
    return EventScheduler(events)


EMPTY = EventScheduler([])


def current() -> EventScheduler:
    path = config.event_directory() / "schedule.json"
    if not path.is_file():
        return EMPTY
    control = config.event_stops()
    stops = tuple(sorted(read(control).items())) if control.is_file() else ()
    return load(path.resolve(strict=True), stops)


def compatible_update(identity: str, previous: dict, updated: dict, fields: set[str]) -> bool:
    """Only static UUID releases allow operational edits to registered rules."""
    if not re.fullmatch("[a-f0-9]{32}", identity):
        return False
    return {k: v for k, v in previous.items() if k not in fields} == {
        k: v for k, v in updated.items() if k not in fields
    }
