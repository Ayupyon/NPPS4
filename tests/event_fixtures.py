"""Published rule snapshots shared by isolated event regression tests."""

import pathlib

from npps4.system.events import schedule

EVENTS = pathlib.Path(__file__).resolve().parents[1] / "resources/events"
KINDS = schedule.EventType


def score_match_rules() -> dict:
    return schedule.read(EVENTS / "score_match_zero_20261121.json")


def score_match_event(rule: dict) -> schedule.Event:
    window = schedule.Window(
        rule["open"],
        rule["start"],
        rule["end"],
        min(rule["close"], rule["end"] + rule["finish_grace_seconds"]),
        rule["close"],
    )
    return schedule.Event(
        KINDS.SCORE_MATCH, rule["event_id"], rule["instance"], window, rule, enabled=rule.get("enabled", True)
    )


def published_duty() -> schedule.Event:
    return schedule.legacy(KINDS.TEAM_DUTY, EVENTS / "team_duty_test.json", {"assets": "team_duty_test_assets.json"})[0]


def duty_event(policy, configuration: dict) -> schedule.Event:
    window = schedule.Window(
        policy.start - 1, policy.start, policy.end, policy.end + policy.finish_grace, policy.end + 86400
    )
    return schedule.Event(KINDS.TEAM_DUTY, policy.event_id, policy.instance, window, policy, configuration)
