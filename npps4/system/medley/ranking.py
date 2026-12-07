"""Native MF points and main-song score boards, including accepted friends."""

import sqlalchemy

from ... import idol
from ... import util
from ...db import main
from .. import friend
from .. import live
from .. import marathon
from .. import reward
from .. import unit
from .. import user
from . import catalog
from . import tables


async def detail(context: idol.SchoolIdolUserParams, request: marathon.DetailRequest) -> marathon.Wire:
    if catalog.PACKAGES[request.event_id].phase(util.time()) == "hidden":
        raise idol.error.by_code(idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA)
    session = tables.Session
    score = session.response["pt_breakdown"]["main_score"].as_integer()
    row = (
        await context.db.main.execute(
            sqlalchemy.select(score, session.snapshot["songs"], session.snapshot["deck"], session.main_results)
            .where(session.event_id == request.event_id, session.user_id == request.user_id, session.state == "settled")
            .order_by(score.desc(), session.started_at, session.id)
            .limit(1)
        )
    ).first()
    if row is None:
        raise idol.error.IdolError(detail="尚无活动歌曲成绩", http_code=404)
    best, songs, frozen, results = row
    deck = frozen["native_deck_info"]
    # MF freezes level-limit and experience as well as the flat member stats.
    # Use those exact inputs even if the player has since trained or replaced a card.
    for member in deck["unit_list"]:
        card = frozen["cards"][member["position"] - 1]
        fields = ("unit_id", "exp", "max_level", "level_limit_id")
        if "total_status" not in member and all(field in card for field in fields):
            stats_key = unit.UnitStatsCalculationID(**{field: card[field] for field in fields})
            stats = await unit.get_unit_stats_from_unit_data(context, stats_key)
            member["total_status"] = dict(smile=member["smile"], cute=member["cute"], cool=member["cool"], hp=stats.hp)
    entries = []
    for song in songs:
        setting = await live.get_live_setting(context, song["live_setting_id"])
        entries.append(
            dict(
                live_info=dict(
                    live_difficulty_id=song["live_difficulty_id"],
                    is_random=False,
                    ac_flag=setting.ac_flag,
                    swing_flag=setting.swing_flag,
                ),
                deck_info=dict(deck, live_difficulty_id=song["live_difficulty_id"]),
            )
        )
    info = {key + "_cnt": sum(r[key] for r in results) for key in ("perfect", "great", "good", "bad", "miss")}
    info.update(score=best, max_combo=sum(r["max_combo"] for r in results))
    data = dict(user_id=request.user_id, score=best, score_info=info, live_list=entries)
    return marathon.Wire(await marathon.ranking_detail_with_members(context, data))


async def board(
    context: idol.SchoolIdolUserParams, request: marathon.RankRequest, metric: str, friends: bool = False
) -> marathon.Wire:
    if catalog.PACKAGES[request.event_id].phase(util.time()) == "hidden":
        raise idol.error.by_code(idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA)
    if request.id and request.rank or request.page and (request.id or request.rank):
        raise idol.error.IdolError(detail="ambiguous MF ranking cursor", http_code=422)

    db = context.db.main
    current = await user.get_current(context)
    state = await db.get(tables.EventState, request.event_id)
    if state and state.frozen:
        source = tables.Ranking
        score = source.pt if metric == "pt" else source.score
        place = source.pt_rank if metric == "pt" else source.score_rank
        eligible = sqlalchemy.true()
    else:
        source = tables.Progress
        score = source.pt if metric == "pt" else source.best_score
        place = sqlalchemy.func.rank().over(order_by=score.desc())
        eligible = source.plays > 0
    ranked = (
        sqlalchemy.select(source.user_id, score.label("score"), place.label("place"))
        .where(source.event_id == request.event_id, eligible)
        .subquery()
    )
    selection = sqlalchemy.select(ranked)
    if friends:
        pair = main.DestinyFriendPair
        other = sqlalchemy.case((pair.user_a == current.id, pair.user_b), else_=pair.user_a)
        accepted = sqlalchemy.select(other).where(friend.list_condition(current.id, 0))
        selection = selection.where(sqlalchemy.or_(ranked.c.user_id == current.id, ranked.c.user_id.in_(accepted)))
    visible = selection.subquery()
    total = await db.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(visible))
    own_place = await db.scalar(sqlalchemy.select(visible.c.place).where(visible.c.user_id == current.id))
    page = request.page or 0
    if request.id:
        anchor = (await db.execute(sqlalchemy.select(visible).where(visible.c.user_id == request.id))).one_or_none()
        if anchor is None:
            raise idol.error.IdolError(detail="player not on MF board", http_code=404)
        before = sqlalchemy.or_(
            visible.c.place < anchor.place,
            sqlalchemy.and_(visible.c.place == anchor.place, visible.c.user_id < anchor.user_id),
        )
        page = (await db.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(visible).where(before))) // 20
    elif request.rank:
        page = (
            await db.scalar(
                sqlalchemy.select(sqlalchemy.func.count()).select_from(visible).where(visible.c.place < request.rank)
            )
        ) // 20
    start = max(0, page * 20 + min(request.buff, 0))
    end = (page + 1) * 20 + max(request.buff, 0)
    rows = await db.execute(
        sqlalchemy.select(visible).order_by(visible.c.place, visible.c.user_id).offset(start).limit(end - start)
    )
    items = []
    for row in rows:
        profile = await marathon.rank_profile(context, row.user_id)
        if profile:
            items.append(dict(rank=row.place, score=row.score, **profile))
    return marathon.Wire(
        dict(
            items=items,
            page=page,
            rank=own_place or 0,
            total_cnt=total,
            present_cnt=await reward.count_presentbox(context, current),
            server_timestamp=util.time(),
        )
    )
