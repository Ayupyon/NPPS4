"""CF transaction tests with synthetic account/asset fixtures, not phone validation."""

import asyncio
import copy
import pathlib
import tempfile
import unittest

import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlalchemy.orm

from npps4.system.challenge_festival import config
from npps4.system.challenge_festival import engine
from npps4.system.challenge_festival import tables


class FixtureBase(sqlalchemy.orm.DeclarativeBase):
    pass


class Account(FixtureBase):
    __tablename__ = "test_cf_account"
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    lp: sqlalchemy.orm.Mapped[int]
    coin: sqlalchemy.orm.Mapped[int]
    exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    loveca: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=10)


class Gift(FixtureBase):
    __tablename__ = "test_cf_gift"
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True, autoincrement=True)
    user_id: sqlalchemy.orm.Mapped[int]
    data: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


def fixture() -> config.Event:
    reward = dict(key="test", threshold=1, kind="coin", item_id=0, amount=1)
    song = dict(
        track_id=1,
        title="Synthetic",
        attribute=1,
        difficulty=4,
        live_setting_id=1,
        live_difficulty_id=1001,
        notes=10,
        score_s=100,
        score_limits=[40, 60, 80, 100],
        combo_limits=[3, 5, 8, 10],
        chart_sha256="0" * 64,
        resource_verified=True,
        asset_background_id=1,
    )
    drops = [dict(grade=g, weight=1, reward=reward) for g in ("bronze", "silver", "gold")]
    course = dict(
        course_id=4,
        lp=25,
        base_pt=[301, 320, 339, 358, 377],
        exp=[83, 93, 103, 113, 123],
        coin=[100] * 5,
        bond=[1] * 5,
        rounds=[[dict(song, live_difficulty_id=1001 + i)] for i in range(5)],
        guest_rate=[0] * 5,
        drops=[drops] * 5,
        boosted_drops=[drops] * 5,
    )
    return config.Event.model_validate(
        dict(
            event_id=67001,
            instance_key="synthetic-cf-only",
            name="Synthetic CF",
            version="test-1",
            start_at=1000,
            end_at=2000,
            settle_until=2100,
            close_at=2200,
            enabled=True,
            source_urls=["fixture://not-historical-data"],
            revision="test",
            bgm_id=1,
            background_asset="fixture",
            banner_asset="fixture",
            navigator_unit_id=1,
            courses=[course],
            lp_factors=[1],
            score_percent=[100, 105, 110, 115, 120],
            combo_percent=[100, 102, 104, 106, 108],
            arrangements=[dict(item_id=2, name="pt", cost=5000, effect="pt", value=10)],
            guests=[
                dict(unit_id=i, member=i, costume="cheer", year=1, group="test", effect="pt", value=5)
                for i in range(1, 4)
            ],
            missions=[],
            rewards=[dict(reward, key="tier", threshold=500, amount=20)],
            rank_rewards=[dict(metric="pt", first=1, last=100, reward=dict(reward, key="rank", amount=50))],
            continue_cost=1,
        )
    )


class Gateway:
    def __init__(self, db, fail=False):
        self.db, self.fail = db, fail

    async def deck(self, uid, deck):
        if deck != 1:
            raise engine.CFError("invalid deck")
        return dict(cards=[dict(id=i) for i in range(9)], native_deck_info=dict(total_hp=9))

    async def verify_songs(self, songs):
        return {str(s["live_setting_id"]): [] for s in songs}

    async def debit(self, uid, lp, coin, now):
        account = await self.db.get(Account, uid)
        if account.lp < lp or account.coin < coin:
            raise engine.CFError("insufficient balance")
        account.lp -= lp
        account.coin -= coin
        return dict(lp=lp, coin=coin)

    async def continue_live(self, uid, cost):
        account = await self.db.get(Account, uid)
        if account.loveca < cost:
            raise engine.CFError("insufficient loveca")
        account.loveca -= cost
        return dict(cost=cost)

    async def recover_lp(self, uid, amount, now):
        account = await self.db.get(Account, uid)
        account.lp += amount
        return dict(lp=amount)

    async def live_clear(self, uid, current, result, bond):
        return dict(bond=bond, deck_id=current["deck"]["native_deck_info"])

    async def settle(self, uid, rounds, failed):
        account = await self.db.get(Account, uid)
        exp = sum(r["earned"]["exp"] for r in rounds) // (2 if failed else 1)
        coin = sum(r["earned"]["coin"] for r in rounds) // (2 if failed else 1)
        account.exp += exp
        account.coin += coin
        return dict(exp=exp, coin=coin)

    async def grant(self, uid, data, reason, *, live_drop=False):
        gift = Gift(user_id=uid, data=data)
        self.db.add(gift)
        await self.db.flush()
        if self.fail:
            raise RuntimeError("injected delivery failure")
        return dict(id=gift.id, live_drop=live_drop)


class ChallengeFestivalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dbengine = sqlalchemy.ext.asyncio.create_async_engine(
            "sqlite+aiosqlite:///" + (pathlib.Path(self.temp.name) / "cf.sqlite3").as_posix(),
            connect_args={"timeout": 25, "autocommit": False},
        )
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.dbengine, expire_on_commit=False)
        async with self.dbengine.begin() as connection:
            await connection.run_sync(tables.Base.metadata.create_all)
            await connection.run_sync(FixtureBase.metadata.create_all)
        async with self.sessions.begin() as db:
            db.add_all([Account(id=i, lp=1000, coin=100000) for i in (1, 2)])
        self.event = fixture()
        self.serial = 0

    async def asyncTearDown(self):
        await self.dbengine.dispose()
        self.temp.cleanup()

    async def call(self, action, payload, key=None, now=1500, uid=1, fail=False):
        self.serial += 1
        async with self.sessions.begin() as db:
            service = engine.Engine(db, Gateway(db, fail), {self.event.event_id: self.event}, uid, now)
            return await service.execute(self.event.event_id, action, key or str(self.serial), payload)

    async def balances(self):
        async with self.sessions() as db:
            a = await db.get(Account, 1)
            return dict(
                lp=a.lp,
                coin=a.coin,
                exp=a.exp,
                loveca=a.loveca,
                gifts=await db.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(Gift)),
            )

    def bound(self, view):
        return dict(session_id=view["session_id"], round=view["round"])

    async def start(self, view):
        return await self.call("proceed", dict(self.bound(view), deck_id=1, arrangement_ids=[], lp_factor=1))

    def score(self, view, failed=False):
        return dict(
            self.bound(view),
            live_difficulty_id=view["current"]["song"]["live_difficulty_id"],
            result=dict(
                score=100,
                max_combo=10 if not failed else 1,
                perfect=10 if not failed else 1,
                great=0,
                good=0,
                bad=0,
                miss=0,
                remain_hp=0 if failed else 9,
            ),
        )

    async def clear(self, view):
        play = await self.start(view)
        return await self.call("checkpoint", self.score(play))

    async def test_five_rounds_defer_and_settle_once(self):
        view = await self.call("init", dict(course_id=4))
        for _ in range(5):
            view = await self.clear(view)
            self.assertEqual((await self.balances())["exp"], 0)
        before = await self.balances()
        result = await self.call("finalize", self.bound(view))
        self.assertEqual(result["added_pt"], sum(engine.percentage(p, 120, 108) for p in [301, 320, 339, 358, 377]))
        self.assertEqual(result["earned"]["exp"], 515)
        self.assertEqual(before["lp"], 875)
        after = await self.balances()
        self.assertEqual(await self.call("finalize", self.bound(view)), result)
        self.assertEqual(after, await self.balances())

    async def test_init_retry_does_not_redraw(self):
        a = await self.call("init", dict(course_id=4))
        self.assertEqual(a, await self.call("init", dict(course_id=4)))

    async def test_parallel_start_single_charge(self):
        view = await self.call("init", dict(course_id=4))
        payload = dict(self.bound(view), deck_id=1, arrangement_ids=[2], lp_factor=1)
        a, b = await asyncio.gather(self.call("proceed", payload, "a"), self.call("proceed", payload, "b"))
        self.assertEqual(a, b)
        self.assertEqual((await self.balances())["coin"], 95000)
        self.assertEqual((await self.balances())["lp"], 975)

    async def test_conflicting_request_id_rolls_back(self):
        await self.call("init", dict(course_id=4), "x")
        with self.assertRaises(engine.CFError):
            await self.call("init", dict(course_id=3), "x")

    async def test_invalid_options_do_not_charge(self):
        view = await self.call("init", dict(course_id=4))
        before = await self.balances()
        for overrides in (
            dict(deck_id=99),
            dict(arrangement_ids=[2, 2]),
            dict(arrangement_ids=[999]),
            dict(lp_factor=4),
        ):
            with self.assertRaises(engine.CFError):
                await self.call(
                    "proceed", dict(self.bound(view), deck_id=1, arrangement_ids=[], lp_factor=1) | overrides
                )
        self.assertEqual(before, await self.balances())

    async def test_insufficient_funds_keep_draw(self):
        view = await self.call("init", dict(course_id=4))
        async with self.sessions.begin() as db:
            (await db.get(Account, 1)).lp = 0
        with self.assertRaises(engine.CFError):
            await self.start(view)
        self.assertEqual(view, await self.call("init", dict(course_id=4)))

    async def test_partial_collection_and_failure_loss(self):
        view = await self.clear(await self.call("init", dict(course_id=4)))
        view = await self.clear(view)
        result = await self.call("gameover", self.score(await self.start(view), failed=True))
        self.assertEqual(sum(r["earned"]["pt"] for r in result["rounds"]), 805)
        self.assertEqual(result["added_pt"], 403)  # Historical failure rule: 402.5 rounds up.
        self.assertEqual(result["earned"]["exp"], 88)
        self.assertEqual(result["drops"], [])
        self.assertEqual((await self.balances())["gifts"], 0)

    async def test_first_round_failure_grants_nothing(self):
        view = await self.start(await self.call("init", dict(course_id=4)))
        result = await self.call("gameover", self.score(view, failed=True))
        self.assertEqual(result["added_pt"], 0)
        self.assertEqual((await self.balances())["exp"], 0)

    async def test_retire_between_rounds_and_cancel_before_start(self):
        view = await self.call("init", dict(course_id=4))
        self.assertEqual((await self.call("retire", self.bound(view)))["state"], "cancelled")
        view = await self.clear(await self.call("init", dict(course_id=4)))
        result = await self.call("retire", self.bound(view))
        self.assertEqual(result["earned"]["exp"], 83)
        self.assertEqual(len(result["drops"]), 3)

    async def test_native_finalize_can_collect_between_rounds(self):
        view = await self.clear(await self.call("init", dict(course_id=4)))
        result = await self.call("finalize", self.bound(view))
        self.assertEqual(result["earned"]["exp"], 83)
        self.assertEqual(len(result["drops"]), 3)

    async def test_stale_cross_user_chart_and_early_finalize(self):
        view = await self.start(await self.call("init", dict(course_id=4)))
        with self.assertRaises(engine.CFError):
            await self.call("checkpoint", self.score(view), uid=2)
        with self.assertRaises(engine.CFError):
            await self.call("checkpoint", self.score(view) | dict(live_difficulty_id=1))
        with self.assertRaises(engine.CFError):
            await self.call("finalize", self.bound(view))
        await self.call("checkpoint", self.score(view))
        with self.assertRaises(engine.CFError):
            await self.call("checkpoint", self.score(view))

    async def test_continue_is_bound_and_idempotent(self):
        view = await self.start(await self.call("init", dict(course_id=4)))
        request = self.score(view, failed=True) | dict(continue_index=0)
        result = await self.call("continue", request, "continue")
        self.assertEqual(result, await self.call("continue", request, "continue"))
        self.assertEqual((await self.balances())["loveca"], 9)
        with self.assertRaises(engine.CFError):
            await self.call("continue", request)

    async def test_zero_hp_cannot_claim_success(self):
        view = await self.start(await self.call("init", dict(course_id=4)))
        payload = self.score(view)
        payload["result"]["remain_hp"] = 0
        with self.assertRaises(engine.CFError):
            await self.call("checkpoint", payload)

    def test_first_event_cannot_silently_omit_two_courses(self):
        with self.assertRaises(ValueError):
            config.Event.model_validate(self.event.model_dump() | dict(historical_number=1))

    async def test_settlement_rollback_does_not_lose_rewards(self):
        view = await self.clear(await self.call("init", dict(course_id=4)))
        before = await self.balances()
        with self.assertRaisesRegex(RuntimeError, "injected"):
            await self.call("retire", self.bound(view), "finish", fail=True)
        self.assertEqual(before, await self.balances())
        self.assertEqual((await self.call("retire", self.bound(view), "finish"))["state"], "settled")

    async def test_rank_claim_and_no_score_ranking(self):
        view = await self.clear(await self.call("init", dict(course_id=4)))
        await self.call("retire", self.bound(view))
        with self.assertRaises(engine.CFError):
            await self.call("claim", {}, now=2099)
        result = await self.call("claim", {}, now=2100)
        self.assertEqual(result["rank"], 1)
        after = await self.balances()
        self.assertEqual(await self.call("claim", {}, now=2101), result)
        self.assertEqual(after, await self.balances())

    async def test_config_mutation_and_closed_round_rejected(self):
        view = await self.call("init", dict(course_id=4))
        with self.assertRaises(engine.CFError):
            await self.call("proceed", dict(self.bound(view), deck_id=1, arrangement_ids=[], lp_factor=1), now=2000)
        self.event = config.Event.model_validate(self.event.model_dump() | dict(name="changed"))
        with self.assertRaises(engine.CFError):
            await self.start(view)

    async def test_deadline_resolves_all_players_before_ranking_freeze(self):
        first = await self.clear(await self.call("init", dict(course_id=4)))
        second = await self.call("init", dict(course_id=4), uid=2)
        second = await self.call("proceed", dict(self.bound(second), deck_id=1, arrangement_ids=[], lp_factor=1), uid=2)
        second = await self.call("checkpoint", self.score(second), uid=2)
        await self.call("proceed", dict(self.bound(second), deck_id=1, arrangement_ids=[], lp_factor=1), uid=2)
        result = await self.call("claim", {}, now=2100)
        self.assertEqual(result["rank"], 1)
        async with self.sessions() as db:
            a = await db.get(tables.Session, first["session_id"])
            b = await db.get(tables.Session, second["session_id"])
            self.assertEqual((a.state, b.state), ("settled", "failed"))
            self.assertTrue(a.response["expired"])
            self.assertEqual(b.response["added_pt"], (a.response["added_pt"] + 1) // 2)
            self.assertIsNone((await db.get(tables.Actor, 2)).active_session)
        before = await self.balances()
        await self.call("claim", {}, now=2101)
        self.assertEqual(before, await self.balances())

    async def test_guest_combo_missions_stack_and_lp_not_scaled(self):
        event = self.event.model_dump()
        event["courses"][0]["guest_rate"] = [10000] * 5
        event["lp_factors"] = [1, 4]
        event["missions"] = [
            dict(
                mission_id=1,
                match="year",
                match_value="1",
                condition="full_hp",
                effect="lp",
                value=20,
                asset_name="test",
            ),
            dict(
                mission_id=2,
                match="costume",
                match_value="cheer",
                condition="score_s",
                effect="gold",
                value=1,
                asset_name="test",
            ),
        ]
        self.event = config.Event.model_validate(event)
        view = await self.call("init", dict(course_id=4))
        play = await self.call("proceed", dict(self.bound(view), deck_id=1, arrangement_ids=[], lp_factor=4))
        done = await self.call("checkpoint", self.score(play), "clear")
        self.assertEqual(done["checkpoint"]["earned"]["pt"], 1806)
        self.assertNotIn("seed", done["checkpoint"])
        self.assertNotIn("seed", done["rounds"][0])
        self.assertEqual(len(done["checkpoint"]["drops"]), 4)
        self.assertEqual((await self.balances())["lp"], 920)
        await self.call("checkpoint", self.score(play), "clear")
        self.assertEqual((await self.balances())["lp"], 920)

    def test_incomplete_historical_rules_cannot_enable(self):
        with self.assertRaises(ValueError):
            config.Event.model_validate(self.event.model_dump() | dict(unresolved=["missing beginner pool"]))
        bad = copy.deepcopy(self.event.model_dump())
        bad["courses"][0]["rounds"][0] = []
        with self.assertRaises(ValueError):
            config.Event.model_validate(bad)


if __name__ == "__main__":
    unittest.main()
