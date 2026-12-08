import sqlalchemy

from . import score_match
from . import team_duty
from . import team_duty_rewards
from .. import idol
from .. import util
from ..db import team_duty as db


async def advance(c: idol.BasicSchoolIdolContext) -> None:
    await score_match.friend.lock(c)
    engine = team_duty.make_rooms(c)
    await engine._lock()
    rows = (
        (
            await c.db.main.execute(
                sqlalchemy.select(db.room)
                .where(
                    db.room.c.instance == team_duty.policy().instance,
                    db.room.c.state.in_(("private_lobby", "lobby", "ready", "playing")),
                    sqlalchemy.or_(
                        db.room.c.deadline <= util.time(),
                        sqlalchemy.and_(
                            db.room.c.state == "lobby",
                            db.room.c.deadline <= util.time() + team_duty.policy().countdown,
                        ),
                    ),
                )
                .limit(100)
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        await engine._advance(dict(row), util.time())
    if team_duty.configuration().get("rewards_enabled"):
        await team_duty_rewards.settle_pending(c, engine)
