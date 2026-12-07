import asyncio
import contextlib

import sqlalchemy

from . import score_match
from . import team_duty
from . import team_duty_rewards
from .. import idol
from .. import util
from ..db import team_duty as db

from typing import Any


async def ticker() -> None:
    while True:
        await asyncio.sleep(2)
        if not team_duty.CONFIG["enabled"]:
            continue
        try:
            async with idol.BasicSchoolIdolContext() as c:
                await score_match.friend.lock(c)
                engine = team_duty.make_rooms(c)
                await engine._lock()
                rows = (
                    (
                        await c.db.main.execute(
                            sqlalchemy.select(db.room)
                            .where(
                                db.room.c.instance == team_duty.POLICY.instance,
                                db.room.c.state.in_(("private_lobby", "lobby", "ready", "playing")),
                                sqlalchemy.or_(
                                    db.room.c.deadline <= util.time(),
                                    sqlalchemy.and_(
                                        db.room.c.state == "lobby",
                                        db.room.c.deadline <= util.time() + team_duty.POLICY.countdown,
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
                if team_duty.CONFIG.get("rewards_enabled"):
                    await team_duty_rewards.settle_pending(c, engine)
        except Exception as error:
            util.log("Team Duty sweep failed: " + str(error))


def install(application: Any) -> None:
    previous = application.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app: Any):
        async with previous(app) as state:
            task = asyncio.create_task(ticker())
            try:
                yield state
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    application.router.lifespan_context = lifespan
