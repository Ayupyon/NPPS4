import asyncio
import contextlib

from . import score_match
from . import score_match_ranking
from .. import idol
from .. import util

from typing import Any


async def ticker() -> None:
    while True:
        await asyncio.sleep(2)
        if score_match.POLICY["enabled"]:
            try:
                async with idol.BasicSchoolIdolContext() as context:
                    await score_match.lock(context)
                    await score_match.sweep(context)
                    await score_match_ranking.settle_due(context)
            except Exception as error:
                util.log("Score Match sweep failed: " + str(error))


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
