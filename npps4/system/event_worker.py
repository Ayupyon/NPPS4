"""Advance scheduled activity state under the request transaction manager."""

import asyncio
import contextlib

import fastapi

from . import marathon
from . import score_match
from . import score_match_ranking
from . import team_duty
from . import team_duty_worker
from .events import schedule
from .medley import engine as medley_engine
from ..config import config
from .. import idol
from .. import util


async def advance() -> None:
    scheduler = schedule.current()
    kinds = schedule.EventType
    for kind in (kinds.SCORE_MATCH, kinds.TEAM_DUTY, kinds.MARATHON, kinds.MEDLEY_FESTIVAL):
        instances = scheduler.instances(kind) if kind != kinds.MARATHON else scheduler.by_type[kind]
        # Score Match and Marathon engines sweep persisted history in one transaction per engine.
        if kind in (kinds.SCORE_MATCH, kinds.MARATHON):
            instances = instances[:1]
        for event in instances:
            try:
                async with idol.BasicSchoolIdolContext() as context:
                    match kind:
                        case schedule.EventType.SCORE_MATCH:
                            await score_match.lock(context)
                            for active in scheduler.instances(kind):
                                if (
                                    "download" in active.options
                                    and active.window.open_at <= util.time() < active.window.close_at
                                ):
                                    await score_match_ranking.register_event(context, active.rules)
                            await score_match.sweep(context)
                            await score_match_ranking.settle_due(context)
                        case schedule.EventType.TEAM_DUTY:
                            if event.window.open_at > util.time():
                                continue
                            with team_duty.using(event):
                                await team_duty_worker.advance(context)
                        case schedule.EventType.MARATHON:
                            await marathon.lock(context)
                            await marathon.finalize_due(context)
                        case schedule.EventType.MEDLEY_FESTIVAL:
                            if event.window.settle_until <= util.time():
                                await medley_engine.freeze_registered(context.db.main, event.rules)
            except Exception as error:
                util.log(f"{kind} worker failed for {event.instance_key}: {error}")


async def ticker() -> None:
    while True:
        await asyncio.sleep(2)
        if not config.release_pending():
            await advance()


def install(application: fastapi.FastAPI) -> None:
    previous = application.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app: fastapi.FastAPI):
        async with previous(app) as state:
            task = asyncio.create_task(ticker())
            try:
                yield state
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    application.router.lifespan_context = lifespan
