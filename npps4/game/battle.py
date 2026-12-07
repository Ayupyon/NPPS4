from .. import idol
from ..system import score_match


@idol.register("battle", "battleInfo", batchable=False)
async def battle_battle_info(context: idol.SchoolIdolUserParams) -> score_match.ListWire:
    return await score_match.battle_info(context)


@idol.register("battle", "top", batchable=False)
async def battle_top(context: idol.SchoolIdolUserParams, request: score_match.EventRequest) -> score_match.Wire:
    return await score_match.top(context, request)


@idol.register("battle", "matching", batchable=False)
async def battle_matching(context: idol.SchoolIdolUserParams, request: score_match.MatchRequest) -> score_match.Wire:
    return await score_match.matching(context, request)


@idol.register("battle", "startWait", batchable=False)
async def battle_start_wait(context: idol.SchoolIdolUserParams, request: score_match.RoomRequest) -> score_match.Wire:
    return await score_match.start_wait(context, request)


@idol.register("battle", "liveStart", batchable=False)
async def battle_live_start(context: idol.SchoolIdolUserParams, request: score_match.StartRequest) -> score_match.Wire:
    return await score_match.live_start(context, request)


@idol.register("battle", "liveEnd", batchable=False)
async def battle_live_end(context: idol.SchoolIdolUserParams, request: score_match.EndRequest) -> score_match.Wire:
    return await score_match.live_end(context, request)


@idol.register("battle", "gameover", batchable=False)
async def battle_gameover(context: idol.SchoolIdolUserParams, request: score_match.EndRequest) -> score_match.Wire:
    return await score_match.gameover(context, request)


@idol.register("battle", "endWait", batchable=False)
async def battle_end_wait(context: idol.SchoolIdolUserParams, request: score_match.RoomRequest) -> score_match.Wire:
    return await score_match.end_wait(context, request)


@idol.register("battle", "endRoom", batchable=False)
async def battle_end_room(context: idol.SchoolIdolUserParams, request: score_match.RoomRequest) -> score_match.Wire:
    return await score_match.end_room(context, request)


@idol.register("battle", "recover", batchable=False)
async def battle_recover(context: idol.SchoolIdolUserParams, request: score_match.RecoverRequest) -> score_match.Wire:
    return await score_match.recover_login(context, request)
