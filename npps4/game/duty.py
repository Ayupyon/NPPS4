"""Authenticated native cooperative-event endpoints."""

from .. import idol
from .. import util
from ..system import team_duty
from ..system.events import schedule


def install(action: str) -> None:
    async def endpoint(context: idol.SchoolIdolUserParams, request: team_duty.Request) -> team_duty.Wire:
        raw = request.root
        event_id = raw.get("event_id")
        if event_id is None and action == "dutyInfo":
            instances = schedule.current().instances(schedule.EventType.TEAM_DUTY)
            instance = next(
                (event for event in instances if event.phase(util.time()) != schedule.EventPhase.HIDDEN), None
            )
        else:
            instance = team_duty.selected(event_id) if type(event_id) is int else None
        if instance is None:
            raise idol.error.by_code(idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA)
        with team_duty.using(instance):
            if action == "history":
                return await team_duty.history(context, raw)
            return await team_duty.dispatch(context, action, raw)

    endpoint.__name__ = "duty_" + action
    idol.register("duty", action, batchable=action in ("dutyInfo", "top", "allUserMission"))(endpoint)


for action in (
    "dutyInfo",
    "top",
    "matching",
    "startWait",
    "liveStart",
    "liveEnd",
    "gameover",
    "endWait",
    "endRoom",
    "allUserMission",
    "history",
    "historyDetail",
    "privateCreate",
    "privateJoin",
    "privateJoinMatch",
    "privateLeave",
    "privateClose",
    "privateMakeMatch",
    "privateStartWait",
):
    install(action)
