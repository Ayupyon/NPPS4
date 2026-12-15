"""Account operations for CF. The request context owns the transaction."""

from . import engine
from ...db import main
from .. import user
from ..medley import gateway as accounts


class NPPSGateway(accounts.NPPSGateway):
    async def continue_live(self, user_id: int, cost: int) -> dict:
        account = await self.context.db.main.get(main.User, user_id, populate_existing=True)
        if account is None or account.locked or cost < 0:
            raise engine.CFError("invalid continue charge")
        before = (await user.get_user_info(self.context, account)).model_dump(mode="json")
        if not user.sub_loveca(account, cost):
            raise engine.CFError("insufficient loveca")
        await self.context.db.main.flush()
        return dict(
            cost=cost,
            before_user_info=before,
            after_user_info=(await user.get_user_info(self.context, account)).model_dump(mode="json"),
        )

    async def recover_lp(self, user_id: int, amount: int, now: int) -> dict:
        account = await self.context.db.main.get(main.User, user_id)
        if account is None or amount < 0:
            raise engine.CFError("invalid LP recovery")
        user.add_energy(account, amount, t=now, overflow=True)
        await self.context.db.main.flush()
        return dict(
            lp=amount, after_user_info=(await user.get_user_info(self.context, account)).model_dump(mode="json")
        )

    async def live_clear(self, user_id: int, current: dict, result: dict, bond: int) -> dict:
        # Each round can use a different deck. Bond/daily clear credit belongs to
        # that completed live; only PT/EXP/G and CF boxes remain at risk.
        return await self.live_rewards(user_id, 0, 0, bond, current["deck"], clears=[(current["song"], result)])

    async def settle(self, user_id: int, rounds: list[dict], failed: bool) -> dict:
        account = await self.context.db.main.get(main.User, user_id)
        if account is None:
            raise engine.CFError("account missing")
        divisor = 2 if failed else 1
        exp = sum(row["earned"]["exp"] for row in rounds) // divisor
        coin = sum(row["earned"]["coin"] for row in rounds) // divisor
        before = (await user.get_user_info(self.context, account)).model_dump(mode="json")
        levels = await user.add_exp(self.context, account, exp)
        account.game_coin += coin
        await self.context.db.main.flush()
        return dict(
            exp=exp,
            coin=coin,
            before_user_info=before,
            after_user_info=(await user.get_user_info(self.context, account)).model_dump(mode="json"),
            levels=[level.model_dump(mode="json") for level in levels],
        )
