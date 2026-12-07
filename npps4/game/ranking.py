import pydantic

from . import models
from .. import idol
from .. import util
from ..system import common
from ..system import marathon
from ..system import score_match
from ..system import score_match_ranking
from ..system import team_duty
from ..system import team_duty_rewards
from ..system.medley import catalog as medley_catalog
from ..system.medley import ranking as medley_ranking
from ..system import ranking
from ..system import reward
from ..system import unit
from ..system import user


class PageableMixin(pydantic.BaseModel):
    page: int = 0


class RankingLiveRequest(PageableMixin):
    live_difficulty_id: int


class RankingPlayerRequest(PageableMixin):
    id: int = 0  # if nonzero, get current player position
    term: int = 1  # Always 1
    daily_index: int = 1  # 1 = today, 2 = yesterday
    rank: int | None = None


class RankingUserData(pydantic.BaseModel):
    user_id: int
    name: str
    level: int


class RankingData(pydantic.BaseModel):
    rank: int
    score: int
    user_data: models.UserData
    center_unit_info: common.CenterUnitInfo
    setting_award_id: int


class RankingResponse(common.TimestampMixin, PageableMixin):
    rank: int | None
    items: list[RankingData]
    total_cnt: int
    present_cnt: int


@idol.register("ranking", "live")
async def ranking_live(context: idol.SchoolIdolUserParams, request: RankingLiveRequest) -> RankingResponse:
    current_user = await user.get_current(context)
    if request.page < 0:
        raise idol.error.by_code(idol.error.ERROR_CODE_OUT_OF_RANG)
    total_cnt, player_scores = await ranking.get_live_ranking(context, request.live_difficulty_id, request.page)

    if request.page > 0 and request.page * ranking.QUERY_PER_PAGE >= total_cnt:
        raise idol.error.by_code(idol.error.ERROR_CODE_OUT_OF_RANG)

    rank_player_scores: list[RankingData] = []
    for i, (user_id, score) in enumerate(player_scores, request.page * ranking.QUERY_PER_PAGE + 1):
        # TODO: Deduplicate with partyInfo code
        target_user = await user.get(context, user_id)
        if target_user is None:
            continue

        # Get unit center info
        unit_center = await unit.get_unit_center(context, target_user)
        if unit_center is None:
            continue

        unit_data = await unit.get_unit(context, unit_center)
        unit.validate_unit(target_user, unit_data)
        unit_info = await unit.get_unit_info(context, unit_data.unit_id)
        if unit_info is None:
            continue

        removable_skills = await unit.get_unit_removable_skills(context, unit_data)
        unit_full_data, unit_stats = await unit.get_unit_data_full_info(context, unit_data)

        rank_player_scores.append(
            RankingData(
                rank=i,
                score=score,
                user_data=models.UserData(user_id=user_id, name=target_user.name, level=target_user.level),
                center_unit_info=common.CenterUnitInfo(
                    unit_id=unit_data.unit_id,
                    level=unit_full_data.level,
                    rank=unit_data.rank,
                    love=unit_data.love,
                    display_rank=unit_data.display_rank,
                    unit_skill_exp=unit_data.skill_exp,
                    unit_removable_skill_capacity=unit_data.unit_removable_skill_capacity,
                    smile=unit_stats.smile,
                    cute=unit_stats.pure,
                    cool=unit_stats.cool,
                    is_love_max=unit_full_data.is_love_max,
                    is_level_max=unit_full_data.is_level_max,
                    is_rank_max=unit_full_data.is_rank_max,
                    removable_skill_ids=removable_skills,
                ),
                setting_award_id=target_user.active_award,
            )
        )

    return RankingResponse(
        page=request.page,
        rank=None,
        items=rank_player_scores,
        total_cnt=total_cnt,
        present_cnt=await reward.count_presentbox(context, current_user),
    )


@idol.register("ranking", "player", xmc_verify=idol.XMCVerifyMode.SHARED_OR_CROSS)
async def ranking_player(context: idol.SchoolIdolUserParams, request: RankingPlayerRequest) -> RankingResponse:
    current_user = await user.get_current(context)
    if (
        request.page < 0
        or request.id < 0
        or request.term != 1
        or request.daily_index not in (1, 2)
        or (request.rank is not None and request.rank < 1)
    ):
        raise idol.error.by_code(idol.error.ERROR_CODE_OUT_OF_RANG)
    page = (request.rank - 1) // ranking.QUERY_PER_PAGE if request.rank is not None else request.page

    if request.id > 0:
        result = await ranking.get_daily_ranking_by_user(context, request.id, request.daily_index == 2)

        if result is None:
            raise idol.error.by_code(idol.error.ERROR_CODE_USER_NOT_EXIST)

        rankings, page = result
    else:
        rankings = await ranking.get_daily_ranking(context, page, request.daily_index == 2)

    total_count = await ranking.count_daily_ranking(context, request.daily_index == 2)

    if total_count == 0:
        return RankingResponse(
            page=0,
            rank=None,
            items=[],
            total_cnt=0,
            present_cnt=await reward.count_presentbox(context, current_user),
        )
    if page * ranking.QUERY_PER_PAGE >= total_count:
        raise idol.error.by_code(idol.error.ERROR_CODE_OUT_OF_RANG)

    items: list[RankingData] = []
    current_rank: int | None = None

    for i, rank in enumerate(rankings, page * ranking.QUERY_PER_PAGE + 1):
        target_user = await user.get(context, rank.user_id)
        if target_user is None:
            continue

        if rank.user_id == current_user.id:
            current_rank = i

        # Get unit center info
        unit_center = await unit.get_unit_center(context, target_user)
        if unit_center is None:
            continue

        unit_data = await unit.get_unit(context, unit_center)
        unit.validate_unit(target_user, unit_data)
        unit_info = await unit.get_unit_info(context, unit_data.unit_id)
        if unit_info is None:
            continue

        removable_skills = await unit.get_unit_removable_skills(context, unit_data)
        unit_full_data, unit_stats = await unit.get_unit_data_full_info(context, unit_data)

        items.append(
            RankingData(
                rank=i,
                score=rank.score,
                user_data=models.UserData(user_id=rank.user_id, name=target_user.name, level=target_user.level),
                center_unit_info=common.CenterUnitInfo(
                    unit_id=unit_data.unit_id,
                    level=unit_full_data.level,
                    rank=unit_data.rank,
                    love=unit_data.love,
                    display_rank=unit_data.display_rank,
                    unit_skill_exp=unit_data.skill_exp,
                    unit_removable_skill_capacity=unit_data.unit_removable_skill_capacity,
                    smile=unit_stats.smile,
                    cute=unit_stats.pure,
                    cool=unit_stats.cool,
                    is_love_max=unit_full_data.is_love_max,
                    is_level_max=unit_full_data.is_level_max,
                    is_rank_max=unit_full_data.is_rank_max,
                    removable_skill_ids=removable_skills,
                ),
                setting_award_id=target_user.active_award,
            )
        )

    return RankingResponse(
        page=page,
        rank=current_rank,
        items=items,
        total_cnt=total_count,
        present_cnt=await reward.count_presentbox(context, current_user),
    )


@idol.register("ranking", "eventPlayer", batchable=False)
async def ranking_rank_point(context: idol.SchoolIdolUserParams, request: marathon.RankRequest) -> marathon.Wire:
    if request.event_id in medley_catalog.PACKAGES:
        return await medley_ranking.board(context, request, "pt")
    if team_duty.POLICY and request.event_id == team_duty.POLICY.event_id:
        return marathon.Wire((await team_duty_rewards.ranking(context, request, "point")).root)
    if score_match.handles(request.event_id):
        return marathon.Wire((await score_match_ranking.response(context, request, "point", False)).root)
    return await marathon.rank_point(context, request)


@idol.register("ranking", "eventLive", batchable=False)
async def ranking_rank_score(context: idol.SchoolIdolUserParams, request: marathon.RankRequest) -> marathon.Wire:
    if request.event_id in medley_catalog.PACKAGES:
        return await medley_ranking.board(context, request, "score")
    if team_duty.POLICY and request.event_id == team_duty.POLICY.event_id:
        return marathon.Wire((await team_duty_rewards.ranking(context, request, "score")).root)
    if score_match.handles(request.event_id):
        return marathon.Wire((await score_match_ranking.response(context, request, "rating", False)).root)
    return await marathon.rank_score(context, request)


@idol.register("ranking", "eventLiveDetail", batchable=False)
async def ranking_rank_detail(context: idol.SchoolIdolUserParams, request: marathon.DetailRequest) -> marathon.Wire:
    if request.event_id in medley_catalog.PACKAGES:
        return await medley_ranking.detail(context, request)
    if team_duty.POLICY and request.event_id == team_duty.POLICY.event_id:
        return marathon.Wire((await team_duty_rewards.detail(context, request)).root)
    if score_match.handles(request.event_id):
        return marathon.Wire((await score_match_ranking.detail(context, request)).root)
    return await marathon.rank_detail(context, request)


@idol.register("ranking", "eventFriendPlayer", batchable=False)
async def ranking_rank_friend_point(context: idol.SchoolIdolUserParams, request: marathon.RankRequest) -> marathon.Wire:
    if request.event_id in medley_catalog.PACKAGES:
        return await medley_ranking.board(context, request, "pt", True)
    if team_duty.POLICY and request.event_id == team_duty.POLICY.event_id:
        return marathon.Wire((await team_duty_rewards.ranking(context, request, "point", True)).root)
    if score_match.handles(request.event_id):
        return marathon.Wire((await score_match_ranking.response(context, request, "point", True)).root)
    return await marathon.rank_friend_point(context, request)


@idol.register("ranking", "eventFriendLive", batchable=False)
async def ranking_rank_friend_score(context: idol.SchoolIdolUserParams, request: marathon.RankRequest) -> marathon.Wire:
    if request.event_id in medley_catalog.PACKAGES:
        return await medley_ranking.board(context, request, "score", True)
    if team_duty.POLICY and request.event_id == team_duty.POLICY.event_id:
        return marathon.Wire((await team_duty_rewards.ranking(context, request, "score", True)).root)
    if score_match.handles(request.event_id):
        return marathon.Wire((await score_match_ranking.response(context, request, "rating", True)).root)
    return await marathon.rank_friend_score(context, request)
