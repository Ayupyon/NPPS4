"""Route shared native actions by event ID."""

from . import schedule
from ... import idol
from ... import util
from .. import marathon
from .. import score_match
from .. import score_match_ranking
from .. import team_duty
from .. import team_duty_rewards
from ..challenge_festival import ranking as challenge_ranking
from ..medley import ranking as medley_ranking


def require(event_id: int) -> schedule.Event:
    event = schedule.current().get(event_id)
    if event is None or event.phase(util.time()) == schedule.EventPhase.HIDDEN:
        raise idol.error.by_code(idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA)
    return event


async def yell(context: idol.SchoolIdolUserParams, request: marathon.CheerRequest) -> None:
    event = require(request.event_id)
    match event.event_type:
        case schedule.EventType.MARATHON:
            await marathon.save_cheer(context, request)
        case schedule.EventType.SCORE_MATCH:
            await score_match.save_cheer(context, request)
        case schedule.EventType.TEAM_DUTY:
            with team_duty.using(event):
                await team_duty.save_cheer(context, request)
        case schedule.EventType.MEDLEY_FESTIVAL:
            from ...game import festival

            await festival.run(
                festival.service(context),
                event.event_id,
                "yell",
                dict(unit_deck_detail=[row.model_dump() for row in request.unit_deck_detail]),
            )


async def ranking(
    context: idol.SchoolIdolUserParams, request: marathon.RankRequest, *, scores: bool = False, friends: bool = False
) -> marathon.Wire:
    event = require(request.event_id)
    match event.event_type:
        case schedule.EventType.MARATHON:
            return await marathon.ranking_response(context, request, "score" if scores else "point", friends)
        case schedule.EventType.SCORE_MATCH:
            response = await score_match_ranking.response(context, request, "rating" if scores else "point", friends)
        case schedule.EventType.TEAM_DUTY:
            with team_duty.using(event):
                response = await team_duty_rewards.ranking(context, request, "score" if scores else "point", friends)
        case schedule.EventType.MEDLEY_FESTIVAL:
            return await medley_ranking.board(context, request, "score" if scores else "pt", friends)
        case schedule.EventType.CHALLENGE_FESTIVAL:
            return await challenge_ranking.board(context, request, scores=scores, friends=friends)
    return marathon.Wire(response.root)


async def ranking_detail(context: idol.SchoolIdolUserParams, request: marathon.DetailRequest) -> marathon.Wire:
    event = require(request.event_id)
    match event.event_type:
        case schedule.EventType.MARATHON:
            return await marathon.rank_detail(context, request)
        case schedule.EventType.SCORE_MATCH:
            response = await score_match_ranking.detail(context, request)
        case schedule.EventType.TEAM_DUTY:
            with team_duty.using(event):
                response = await team_duty_rewards.detail(context, request)
        case schedule.EventType.MEDLEY_FESTIVAL:
            return await medley_ranking.detail(context, request)
        case schedule.EventType.CHALLENGE_FESTIVAL:
            raise idol.error.IdolError(detail="This CF edition has no score details", http_code=409)
    return marathon.Wire(response.root)
