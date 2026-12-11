"""Daily single-attribute random live, using the ordinary LP and reward routines."""

import secrets

import pydantic
import sqlalchemy

from .. import idol, util
from ..config import config
from ..db import live as master, main
from ..idol import database
from ..system import live, live_model, marathon, reward_egg, user
from . import live as game_live


class Draw(pydantic.BaseModel):
    difficulty: int
    attribute: int
    lp_factor: int


class DrawResult(game_live.LivePartyListResponse):
    live_info: live_model.LiveInfo
    token: str
    has_slide_notes: int


class Token(pydantic.BaseModel):
    token: str


class Start(Token):
    party_user_id: int
    unit_deck_id: int
    lp_factor: int


class Finish(game_live.LiveRewardRequest):
    token: str
    live_difficulty_id: int = 0
    is_training: bool = False
    event_id: int | None = None


async def select_chart(context: idol.SchoolIdolUserParams, request: Draw):
    rotation = await live.get_special_live_rotation_difficulty_id(context)
    setting = master.LiveSetting
    candidates = []
    for table in (master.NormalLive, master.SpecialLive):
        query = (
            sqlalchemy.select(table.live_difficulty_id, setting.live_setting_id)
            .join_from(table, setting, table.live_setting_id == setting.live_setting_id)
            .where(
                setting.difficulty == request.difficulty,
                setting.attribute_icon_id == request.attribute,
                table.capital_type == 1,
                table.capital_value == (5, 10, 15, 25)[request.difficulty - 1],
            )
        )
        if table is master.SpecialLive:
            query = query.where(table.live_difficulty_id.in_(list(rotation.values())))
        candidates.extend((await context.db.live.execute(query)).all())
    secrets.SystemRandom().shuffle(candidates)
    for chart_id, setting_id in candidates:
        if marathon.reserved_song(chart_id) or await live.is_live_disabled(context, chart_id, setting_id=setting_id):
            continue
        chart = await live.get_live_setting(context, setting_id)
        if chart is not None and await live.get_live_info(context, chart_id, chart) is not None:
            return chart_id, chart
    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)


async def locked_draw(context: idol.SchoolIdolUserParams, token: str | None = None):
    uid = context.token.user_id
    if token is not None:
        # The ordinary play, settlement, and cancellation handlers take the
        # event mutex before locking the player. Preserve that order here.
        await marathon.lock(context)
    await database.lock_user(context.db.main, uid)
    draw = await context.db.main.get(main.DestinyRandomLive, uid, with_for_update=True)
    if token is not None and (draw is None or draw.token != token):
        raise idol.error.IdolError(detail="Random live draw expired", http_code=409)
    return draw


async def current_run(context: idol.SchoolIdolUserParams):
    return await live.get_live_in_progress(context, await user.get_current(context), for_update=True)


@idol.register("rlive", "lot", batchable=False)
async def lot(context: idol.SchoolIdolUserParams, request: Draw) -> DrawResult:
    day = util.get_days_since_unix()
    anchor = config.CONFIG_DATA.gameplay.random_live_rotation_anchor
    if (
        request.difficulty not in (1, 2, 3, 4)
        or request.attribute not in (1, 2, 3)
        or request.lp_factor not in (1, 2, 3, 4)
        or (anchor is not None and request.attribute != 1 + (day - util.get_days_since_unix(anchor)) % 3)
    ):
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)
    draw = await locked_draw(context)
    if draw and draw.play_response:
        playing = await current_run(context)
        if playing and playing.random_live_token == draw.token:
            raise idol.error.IdolError(detail="A random live is already in progress", http_code=409)
    if (
        draw
        and not draw.play_response
        and (draw.game_day, draw.difficulty, draw.attribute) == (day, request.difficulty, request.attribute)
        and not await live.is_live_disabled(context, draw.chart_id)
    ):
        chart = await live.get_live_setting_from_difficulty_id(context, draw.chart_id)
        if chart is None:
            raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)
        draw.lp_factor = request.lp_factor
    else:
        chart_id, chart = await select_chart(context, request)
        draw = await context.db.main.merge(
            main.DestinyRandomLive(
                user_id=context.token.user_id,
                token=secrets.token_urlsafe(24),
                chart_id=chart_id,
                game_day=day,
                difficulty=request.difficulty,
                attribute=request.attribute,
                lp_factor=request.lp_factor,
            )
        )
    party = await game_live.build_party_list(
        context,
        game_live.LivePartyListRequest(
            live_difficulty_id=draw.chart_id, lp_factor=request.lp_factor, is_training=False
        ),
    )
    return DrawResult(
        **party.model_dump(),
        token=draw.token,
        has_slide_notes=chart.swing_flag,
        live_info=live_model.LiveInfo(
            live_difficulty_id=draw.chart_id, is_random=True, ac_flag=chart.ac_flag, swing_flag=chart.swing_flag
        ),
    )


@idol.register("rlive", "play", batchable=False, xmc_verify=idol.XMCVerifyMode.SHARED_OR_CROSS)
async def play(context: idol.SchoolIdolUserParams, request: Start) -> reward_egg.WireResponse:
    draw = await locked_draw(context, request.token)
    playing = await current_run(context)
    if request.lp_factor != draw.lp_factor:
        raise idol.error.IdolError(detail="Random live LP multiplier changed", http_code=409)
    if draw.play_response:
        if (
            playing
            and playing.random_live_token == draw.token
            and playing.party_user_id == request.party_user_id
            and playing.unit_deck_id == request.unit_deck_id
        ):
            return reward_egg.WireResponse.model_validate_json(draw.play_response)
        raise idol.error.IdolError(detail="Random live start has already been used", http_code=409)
    if playing:
        raise idol.error.IdolError(detail="Another live is in progress", http_code=409)
    response = await game_live.live_play(
        context,
        game_live.LivePlayRequest(
            live_difficulty_id=draw.chart_id, is_training=False, **request.model_dump(exclude={"token"})
        ),
    )
    playing = await current_run(context)
    if playing is None:
        raise RuntimeError("Random live start did not create an active live")
    playing.random_live_token = draw.token
    wire = reward_egg.WireResponse(response.model_dump(exclude_none=True))
    wire.root["live_list"][0]["live_info"]["is_random"] = True
    draw.play_response = wire.model_dump_json()
    return wire


async def require_active(context: idol.SchoolIdolUserParams, draw: main.DestinyRandomLive) -> None:
    playing = await current_run(context)
    if not playing or playing.random_live_token != draw.token:
        raise idol.error.IdolError(detail="Random live is not in progress", http_code=409)


@idol.register("rlive", "reward", batchable=False)
async def reward(context: idol.SchoolIdolUserParams, request: Finish) -> reward_egg.WireResponse:
    draw = await locked_draw(context, request.token)
    if draw.reward_response:
        return reward_egg.live_receipt_replay(reward_egg.WireResponse.model_validate_json(draw.reward_response))
    await require_active(context, draw)
    body = request.model_dump(exclude={"token"}) | {"live_difficulty_id": draw.chart_id, "is_training": False}
    result = await game_live.live_reward(context, game_live.LiveRewardRequest(**body))
    wire = reward_egg.WireResponse(result.model_dump(exclude_none=True))
    draw.reward_response = wire.model_dump_json()
    return wire


@idol.register("rlive", "gameover", batchable=False)
async def gameover(context: idol.SchoolIdolUserParams, request: Token) -> None:
    draw = await locked_draw(context, request.token)
    await require_active(context, draw)
    await game_live.live_gameover(context)
    await context.db.main.delete(draw)
