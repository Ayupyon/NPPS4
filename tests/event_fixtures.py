"""Published rule snapshots shared by isolated event regression tests."""

import pathlib

from npps4.system.events import schedule

EVENTS = pathlib.Path(__file__).resolve().parents[1] / "tests/fixtures/events"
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


def duty_rewards():
    return schedule.read(EVENTS / "team_duty_rewards_01.json")


def install_resources():
    """Expose historical samples only inside a regression test module."""
    import tempfile
    import unittest
    import unittest.mock

    from npps4.config import config
    from npps4.download import event_presentation
    from npps4.system import score_match, score_match_delivery, team_duty_drops

    root = pathlib.Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    for path in EVENTS.iterdir():
        if path.name != "schedule.json":
            (root / path.name).symlink_to(path)
    for target, field, value in (
        (config, "event_directory", lambda: root),
        (score_match, "SCORING", schedule.read(EVENTS / "score_match_scoring.json")),
        (score_match, "PLAY_OPTIONS", schedule.read(EVENTS / "score_match_play_options.json")),
        (score_match, "_rules_directory", root.resolve()),
        (team_duty_drops, "TABLE", schedule.read(EVENTS / "team_duty_mission_drops.json")),
        (team_duty_drops, "_table_directory", root.resolve()),
        (score_match_delivery.store, "static", root / "client"),
        (score_match_delivery.store, "catalog", root / "score_match_presentation.json"),
    ):
        unittest.enterModuleContext(unittest.mock.patch.object(target, field, value))
    event_presentation.get_store.cache_clear()
    unittest.addModuleCleanup(event_presentation.get_store.cache_clear)
