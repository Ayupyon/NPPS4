"""First CF points board. This historical edition has no score board."""

import sqlalchemy

from . import catalog
from . import tables
from ... import idol
from ... import util
from ...db import main
from .. import friend
from .. import marathon
from .. import reward
from .. import user


async def board(
    context: idol.SchoolIdolUserParams, request: marathon.RankRequest, *, scores: bool, friends: bool
) -> marathon.Wire:
    event = catalog.require(request.event_id, util.time())
    if request.id and request.rank or request.page and (request.id or request.rank):
        raise idol.error.IdolError(detail="ambiguous CF ranking cursor", http_code=422)
    if scores:
        raise idol.error.IdolError(detail="This CF edition has no score leaderboard", http_code=409)
    db, current = context.db.main, await user.get_current(context)
    state = await db.get(tables.Instance, event.event_id)
    source = tables.Ranking if state and state.ranking_frozen else tables.Progress
    place = (
        source.pt_rank
        if source is tables.Ranking
        else sqlalchemy.func.row_number().over(order_by=(source.pt.desc(), source.user_id))
    )
    ranked = (
        sqlalchemy.select(source.user_id, source.pt.label("score"), place.label("place"))
        .where(source.event_id == event.event_id, source.pt > 0)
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
    own = await db.scalar(sqlalchemy.select(visible.c.place).where(visible.c.user_id == current.id))
    page = request.page or 0
    anchor = request.rank
    if request.id:
        anchor = await db.scalar(sqlalchemy.select(visible.c.place).where(visible.c.user_id == request.id))
        if anchor is None:
            raise idol.error.IdolError(detail="player not on CF board", http_code=404)
    if anchor:
        page = (
            await db.scalar(
                sqlalchemy.select(sqlalchemy.func.count()).select_from(visible).where(visible.c.place < anchor)
            )
        ) // 20
    start, end = max(0, page * 20 + min(request.buff, 0)), (page + 1) * 20 + max(request.buff, 0)
    rows = await db.execute(sqlalchemy.select(visible).order_by(visible.c.place).offset(start).limit(end - start))
    items = []
    for row in rows:
        profile = await marathon.rank_profile(context, row.user_id)
        if profile:
            items.append(dict(rank=row.place, score=row.score, **profile))
    return marathon.Wire(
        dict(
            items=items,
            page=page,
            rank=own or 0,
            total_cnt=total,
            present_cnt=await reward.count_presentbox(context, current),
            server_timestamp=util.time(),
        )
    )
