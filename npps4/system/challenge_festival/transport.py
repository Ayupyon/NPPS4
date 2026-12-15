"""Native request validation plus explicit durable CF session binding.

The extra cf_* fields require the companion client patch. Never infer a score's
session/round from the current active row: a delayed response may belong to an
older paid round, including a replay of the same chart.
"""

import pydantic

from . import engine


class Request(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    event_id: int = pydantic.Field(gt=0)


class Mutation(Request):
    cf_operation_id: str = pydantic.Field(min_length=1, max_length=160)


class Init(Mutation):
    course_id: int = pydantic.Field(ge=1, le=6)


class Bound(Mutation):
    cf_session_id: str = pydantic.Field(pattern=r"^[0-9a-f]{32}$")
    cf_round: int = pydantic.Field(ge=1, le=5)


class Proceed(Bound):
    unit_deck_id: int = pydantic.Field(gt=0)
    event_challenge_item_ids: list[int] = pydantic.Field(max_length=6)
    lp_factor: int = pydantic.Field(ge=1, le=4)


class Score(Bound):
    live_difficulty_id: int = pydantic.Field(gt=0)
    score_smile: int = pydantic.Field(ge=0)
    score_cute: int = pydantic.Field(ge=0)
    score_cool: int = pydantic.Field(ge=0)
    max_combo: int = pydantic.Field(ge=0)
    perfect_cnt: int = pydantic.Field(ge=0)
    great_cnt: int = pydantic.Field(ge=0)
    good_cnt: int = pydantic.Field(ge=0)
    bad_cnt: int = pydantic.Field(ge=0)
    miss_cnt: int = pydantic.Field(ge=0)


class Checkpoint(Score):
    last_hp: int = pydantic.Field(ge=0)
    skill_count: int = pydantic.Field(ge=0)


class Continue(Score):
    cf_continue_index: int = pydantic.Field(ge=0, le=1000)


class Gameover(Score):
    remain_hp: int = pydantic.Field(ge=0)
    reason: int


MODELS = dict(
    init=Init,
    proceed=Proceed,
    checkpoint=Checkpoint,
    gameover=Gameover,
    retire=Bound,
    finalize=Bound,
    **{"continue": Continue},
)


def decode(action: str, data: dict) -> tuple[int, str, dict]:
    if action not in MODELS:
        raise engine.CFError("unknown native CF mutation")
    request = MODELS[action].model_validate(data)
    if action == "init":
        return request.event_id, request.cf_operation_id, dict(course_id=request.course_id)
    payload = dict(session_id=request.cf_session_id, round=request.cf_round)
    if action == "proceed":
        payload.update(
            deck_id=request.unit_deck_id, arrangement_ids=request.event_challenge_item_ids, lp_factor=request.lp_factor
        )
    if action in ("checkpoint", "continue", "gameover"):
        hp = request.last_hp if action == "checkpoint" else request.remain_hp if action == "gameover" else 0
        payload.update(
            live_difficulty_id=request.live_difficulty_id,
            result=dict(
                score=request.score_smile + request.score_cute + request.score_cool,
                max_combo=request.max_combo,
                remain_hp=hp,
                **{
                    judgement: getattr(request, judgement + "_cnt")
                    for judgement in ("perfect", "great", "good", "bad", "miss")
                },
            ),
        )
    if action == "continue":
        payload["continue_index"] = request.cf_continue_index
    return request.event_id, request.cf_operation_id, payload
