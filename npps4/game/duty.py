"""Authenticated native cooperative-event endpoints."""

from .. import idol
from ..system import team_duty


def install(action: str) -> None:
    async def endpoint(context: idol.SchoolIdolUserParams, request: team_duty.Request) -> team_duty.Wire:
        if action == "history":
            return await team_duty.history(context, request.root)
        return await team_duty.dispatch(context, action, request.root)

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
