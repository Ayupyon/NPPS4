"""Native request validation and matching/bonus contracts for the duty adapters."""

import collections.abc

import pydantic

from . import team_duty_rules as rules

from typing import Annotated, Literal

Positive = Annotated[int, pydantic.Field(strict=True, gt=0)]
Count = Annotated[int, pydantic.Field(strict=True, ge=0, le=10000)]
Score = Annotated[int, pydantic.Field(strict=True, ge=0, le=100000000)]


class EventRequest(rules.Model):
    event_id: Positive


class MatchRequest(EventRequest):
    difficulty: Literal[1, 2, 3, 4, 6]
    lp_factor: Annotated[int, pydantic.Field(strict=True, ge=1, le=4)]


class RoomRequest(EventRequest):
    room_id: Positive


class PrepareRequest(RoomRequest):
    deck_id: Annotated[int, pydantic.Field(strict=True, ge=1, le=100)]
    chat_id: int | str = 0


class EndRequest(RoomRequest):
    score_smile: Score
    score_cute: Score
    score_cool: Score
    max_combo: Count
    love_cnt: Count
    perfect_cnt: Count
    great_cnt: Count
    good_cnt: Count
    bad_cnt: Count
    miss_cnt: Count
    remain_hp: Annotated[int, pydantic.Field(strict=True, ge=0, le=100000)]

    def submission(self, *, failed: bool = False) -> rules.Submission:
        return rules.Submission(
            score=self.score_smile + self.score_cute + self.score_cool,
            perfect=self.perfect_cnt,
            great=self.great_cnt,
            good=self.good_cnt,
            bad=self.bad_cnt,
            miss=self.miss_cnt,
            max_combo=self.max_combo,
            failed=failed,
        )


def matching_response(view: dict, decks: collections.abc.Sequence[rules.PreparedDeck]) -> dict:
    """Fields consumed by TeamEventModel.saveMatchingInfo and getDeckBonus."""
    song = rules.Song.model_validate_json(rules.dump(view["song"]))
    if view["state"] in ("cancelled", "private_lobby", "evicted"):
        raise ValueError("private lobby/cancelled room has no matching response")
    if view["mission"] not in ("score", "perfect"):
        raise ValueError("unknown mission type")
    if len({deck.deck_id for deck in decks}) != len(decks):
        raise ValueError("duplicate deck bonus")
    return {
        "room_id": view["room_id"],
        "live_list": [{"live_difficulty_id": song.live_difficulty_id}],
        "event_team_duty": {
            "mission_type": 1 if view["mission"] == "score" else 4,
            "mission_goal": song.score_target if view["mission"] == "score" else song.perfect_target,
        },
        "deck_bonus_list": [{"deck_id": d.deck_id, "event_team_duty_base_point": d.microphones} for d in decks],
    }


def support_response(view: dict) -> list[dict[str, int]]:
    """liveStart.event_team_duty uses a bonus array, unlike matching's mission object."""
    support = view.get("support")
    if support is None:
        raise ValueError("room support is not frozen")
    return [
        dict(duty_bonus_type=2020, event_team_duty_bonus_value=support["score_percent"]),
        dict(duty_bonus_type=2030, event_team_duty_bonus_value=support["perfect_support"]),
    ]


def result_response(wire: dict) -> dict:
    """Complete the native room-result contract, including already settled cached rewards.

    room_result.lua calls next(mission_reward) even when there is no mission item.
    Repair only presentation fields: replaying settlement would award a user twice.
    """
    result = dict(wire)
    # TeamEventModel.getRewardCache replaces live_info with live_list before
    # LiveInfo.showJacket consumes it. The ordinary-live field alone is lost.
    if "live_list" not in result:
        result["live_list"] = result["live_info"]
    result.setdefault("player_num", len(result["matching_user"]))
    mission = dict(result["event_team_duty"])
    mission.setdefault("mission_reward", [])
    # Older receipts duplicated the mission drop in the first-clear dialog's list.
    if mission["mission_reward"] and result.get("special_reward_info") == mission["mission_reward"]:
        result["special_reward_info"] = []
    result["event_team_duty"] = mission
    return result
