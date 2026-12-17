import asyncio
import copy
import faulthandler
import json
import pathlib
import random
import tempfile
import unittest

import sqlalchemy
import sqlalchemy.ext.asyncio

from npps4.system.medley import config
from npps4.system.medley import engine
from npps4.system.medley import tables


class FixtureBase(sqlalchemy.orm.DeclarativeBase):
    pass


class Account(FixtureBase):
    __tablename__ = "test_account"
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    lp: sqlalchemy.orm.Mapped[int]
    coin: sqlalchemy.orm.Mapped[int]
    exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    bond: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)


class Gift(FixtureBase):
    __tablename__ = "test_gift"
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True, autoincrement=True)
    user_id: sqlalchemy.orm.Mapped[int]
    data: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class FixtureGateway:
    """SQL-backed synthetic account fixture; not native account/client coverage."""

    def __init__(self, db, card_overrides=None, failure=False):
        self.db = db
        self.overrides = card_overrides or {}
        self.failure = failure

    async def verify_songs(self, songs):
        # Fixture catalog checked separately against local beatmaps by NPPS tests.
        return {}

    async def cards(self, user_id, owning_ids):
        return [
            dict(
                id=i,
                user_id=2 if i == 99 else user_id,
                unit_id=940 if i == 30 else 939,
                active=i != 98,
                valid=i != 97,
                awakened=i == 21,
                **self.overrides.get(i, {}),
            )
            for i in owning_ids
            if i != 96
        ]

    async def deck(self, user_id, deck_id):
        if deck_id == 99:
            return {"cards": []}
        return {"deck_id": deck_id, "cards": await self.cards(user_id, list(range(1, 10)))}

    async def debit(self, user_id, lp, coin, now):
        account = await self.db.get(Account, user_id)
        if account.lp < lp or account.coin < coin:
            raise engine.MFError("insufficient LP or G")
        account.lp -= lp
        account.coin -= coin
        return dict(lp=lp, coin=coin)

    async def grant(self, user_id, reward, reason, *, live_drop=False):
        gift = Gift(user_id=user_id, data=reward)
        self.db.add(gift)
        await self.db.flush()
        if self.failure:
            raise RuntimeError("injected gift failure after database write")
        return dict(id=gift.id, live_drop=live_drop, **reward)

    async def live_rewards(self, user_id, exp, coin, bond, deck, *, clears):
        account = await self.db.get(Account, user_id)
        account.exp += exp
        account.coin += coin
        account.bond += bond
        return dict(exp=exp, coin=coin, bond=bond)

    async def guests(self, user_id):
        return [{"kind": "friend", "user_id": 2}]

    async def live_effort(self, user_id, amount, category):
        return {"effort_point": [], "limited_effort_box": {}}


def load_package(period=1):
    folder = pathlib.Path(__file__).parent / f"fixtures/medley_01/period-{period}"
    return config.Package(
        config.Event.model_validate_json((folder / "event.json").read_text(encoding="utf8")),
        config.Rules.model_validate_json((folder / "rules.json").read_text(encoding="utf8")),
    )


def modified(package, **rule_changes):
    rules = config.Rules.model_validate({**package.rules.model_dump(), **rule_changes})
    event = config.Event.model_validate({**package.event.model_dump(), "template_sha256": config.digest(rules)})
    return config.Package(event, rules)


def perfect(song):
    return dict(
        score=song["score_s"],
        max_combo=song["notes"],
        perfect=song["notes"],
        great=0,
        good=0,
        bad=0,
        miss=0,
        remain_hp=30,
    )


class MFTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = pathlib.Path(self.tmp.name) / "isolated.sqlite3"
        self.dbengine = sqlalchemy.ext.asyncio.create_async_engine(
            "sqlite+aiosqlite:///" + path.as_posix(), connect_args={"timeout": 25, "autocommit": False}
        )
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.dbengine, expire_on_commit=False)
        async with self.dbengine.begin() as conn:
            await conn.run_sync(tables.Base.metadata.create_all)
            await conn.run_sync(FixtureBase.metadata.create_all)
        async with self.sessions.begin() as db:
            db.add_all([Account(id=1, lp=100000, coin=10000000), Account(id=2, lp=100000, coin=10000000)])
        self.package = load_package()
        self.catalog = {self.package.event.instance_id: self.package, 910002: load_package(2)}
        self.serial = 0

    async def asyncTearDown(self):
        await self.dbengine.dispose()
        self.tmp.cleanup()

    async def call(self, action, payload, key=None, now=3000, event=910001, uid=1, failure=False):
        self.serial += 1
        async with self.sessions.begin() as db:
            service = engine.Engine(db, FixtureGateway(db, failure=failure), self.catalog, uid, now, random.Random(4))
            return await service.execute(event, action, key or str(self.serial), payload)

    async def begin(self, difficulties=None, factor=1, **kwargs):
        selected = await self.call("select", dict(difficulties=difficulties or [2, 2, 2], lp_factor=factor), **kwargs)
        started = await self.call(
            "start",
            dict(
                session_id=selected["session_id"], deck_id=1, arrangement_ids=[], pause_assist=False, is_skill_on=True
            ),
            **kwargs,
        )
        return started

    async def complete(self, play, encore="decline", **kwargs):
        sid = play["session_id"]
        for index, song in enumerate(play["songs"]):
            play = await self.call("song", dict(session_id=sid, index=index, result=perfect(song)), **kwargs)
        if play["encore_state"] == "offered":
            if encore == "clear":
                play = await self.call("encore", dict(session_id=sid, decision="accept"), **kwargs)
                play = await self.call(
                    "encore",
                    dict(session_id=sid, decision="clear", result=perfect(play["encore_live_list"][0])),
                    **kwargs,
                )
            else:
                play = await self.call("encore", dict(session_id=sid, decision="decline"), **kwargs)
        return await self.call("finish", {"session_id": sid}, **kwargs)

    async def account(self):
        async with self.sessions() as db:
            a = await db.get(Account, 1)
            return dict(lp=a.lp, coin=a.coin, exp=a.exp, bond=a.bond)

    async def test_one_two_three_mixed_difficulty_all_lp_factors(self):
        for difficulties in ([1], [1, 2], [1, 2, 3], [4, 6], [6]):
            for factor in (1, 2, 3, 4):
                with self.subTest(difficulties=difficulties, factor=factor):
                    before = await self.account()
                    play = await self.begin(difficulties, factor)
                    result = await self.complete(play)
                    self.assertGreater(result["added_pt"], 0)
                    self.assertEqual(result["pt_breakdown"]["total_combo"], sum(s["notes"] for s in play["songs"]))
                    self.assertEqual(
                        before["lp"] - (await self.account())["lp"],
                        sum(self.package.rules.lp[str(d)] for d in difficulties) * factor,
                    )

    async def test_concurrent_start_and_finish_exactly_once(self):
        selected = await self.call("select", {"difficulties": [2], "lp_factor": 1})
        payload = dict(
            session_id=selected["session_id"], deck_id=1, arrangement_ids=[1], pause_assist=True, is_skill_on=True
        )
        before = await self.account()
        replies = await asyncio.gather(*(self.call("start", payload, key="same-start") for _ in range(8)))
        self.assertTrue(all(r == replies[0] for r in replies))
        self.assertEqual(before["coin"] - (await self.account())["coin"], 30000)
        self.assertEqual(before["lp"] - (await self.account())["lp"], 8)
        play = replies[0]
        await self.call("song", dict(session_id=play["session_id"], index=0, result=perfect(play["songs"][0])))
        replies = await asyncio.gather(
            *(self.call("finish", {"session_id": play["session_id"]}, key=f"finish-{i}") for i in range(8))
        )
        self.assertTrue(all(r == replies[0] for r in replies))
        async with self.sessions() as db:
            p = await db.get(tables.Progress, (910001, 1))
            self.assertEqual(p.plays, 1)
            self.assertEqual(
                await db.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(Gift)), len(replies[0]["gifts"])
            )

    async def test_reward_failure_rolls_back_all_and_retry(self):
        play = await self.begin([3])
        sid = play["session_id"]
        await self.call("song", dict(session_id=sid, index=0, result=perfect(play["songs"][0])))
        before = await self.account()
        with self.assertRaisesRegex(RuntimeError, "injected"):
            await self.call("finish", {"session_id": sid}, key="reward", failure=True)
        self.assertEqual(before, await self.account())
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(Gift)), 0)
            self.assertEqual((await db.get(tables.Progress, (910001, 1))).pt, 0)
            self.assertIsNone((await db.get(tables.Session, sid)).response)
        response = await self.call("finish", {"session_id": sid}, key="reward")
        self.assertGreater(response["added_pt"], 0)

    async def test_exact_threshold_multi_tier_multi_reward(self):
        package = modified(
            self.package,
            base_pt={"1": 100, "2": 500, "3": 1000, "4": 1000, "6": 1000},
            count_percent=[100] * 3,
            score_percent=[100] * 5,
            combo_percent=[100] * 5,
            guest_rate=0,
            missions=[
                dict(mission_id=1, metric="clear", target=100, attempts=100, time_limit=0, pt=0, include_encore=False)
            ],
        )
        self.catalog[910001] = package
        first = await self.complete(await self.begin([1]))
        self.assertEqual(first["after_pt"], 100)
        async with self.sessions() as db:
            keys = (await db.scalars(sqlalchemy.select(tables.Ledger.reward_key))).all()
            self.assertIn("pt:p1-100-a", keys)
            self.assertIn("pt:p1-100-b", keys)
        second = await self.complete(await self.begin([3]))
        self.assertEqual(second["after_pt"], 1100)
        member = next(g for g in second["gifts"] if g.get("key") == "p1-1000")
        self.assertTrue(member["live_drop"])
        async with self.sessions() as db:
            keys = (await db.scalars(sqlalchemy.select(tables.Ledger.reward_key))).all()
            self.assertEqual(sum(k.startswith("pt:") for k in keys), 4)

    async def test_yell_ownership_duplicates_and_limit(self):
        for entries in (
            [{"position": 1, "unit_owning_user_id": 99}],
            [{"position": 1, "unit_owning_user_id": 98}],
            [{"position": 1, "unit_owning_user_id": 97}],
            [{"position": 1, "unit_owning_user_id": 96}],
            [{"position": 1, "unit_owning_user_id": 30}],
            [{"position": 1, "unit_owning_user_id": 20}, {"position": 2, "unit_owning_user_id": 20}],
            [{"position": 1, "unit_owning_user_id": 20}, {"position": 1, "unit_owning_user_id": 21}],
            [{"position": i, "unit_owning_user_id": i} for i in range(1, 7)],
        ):
            with self.subTest(entries=entries), self.assertRaises(engine.MFError):
                await self.call("yell", {"unit_deck_detail": entries})
        result = await self.call(
            "yell",
            {
                "unit_deck_detail": [
                    {"position": 1, "unit_owning_user_id": 20},
                    {"position": 2, "unit_owning_user_id": 21},
                ]
            },
        )
        self.assertEqual(result["server_percent"], 250)
        play = await self.begin([1])
        await self.call("yell", {"unit_deck_detail": []})
        async with self.sessions() as db:
            snap = (await db.get(tables.Session, play["session_id"])).snapshot
            self.assertEqual(snap["yell_percent"], 250)
        await self.complete(play)
        self.assertEqual((await self.begin([1]))["yell_percent"], 100)

    async def test_old_cheer_deck_drops_consumed_card_at_home_and_start(self):
        survivor = dict(position=3, unit_owning_user_id=21)
        await self.call("yell", {"unit_deck_detail": [survivor]})
        async with self.sessions.begin() as db:
            progress = await db.get(tables.Progress, (910001, 1))
            progress.yell = [dict(position=1, unit_owning_user_id=96), survivor]
        async with self.sessions() as db:
            service = engine.Engine(db, FixtureGateway(db), self.catalog, 1, 3000, random.Random(4))
            home = await service.top(910001)
            self.assertEqual(home["event_yell_unit_deck_detail"], [survivor])
        play = await self.begin([1])
        self.assertEqual(play["yell_percent"], 200)
        async with self.sessions() as db:
            self.assertEqual((await db.get(tables.Progress, (910001, 1))).yell, [survivor])
        await self.complete(play)

    async def test_two_periods_same_engine_disjoint_state(self):
        await self.call("yell", {"unit_deck_detail": [{"position": 1, "unit_owning_user_id": 20}]})
        first = await self.begin([1, 2, 3])
        await self.complete(first)
        second = await self.begin([1, 2, 3], event=910002)
        self.assertEqual(second["yell_percent"], 100)
        self.assertFalse({s["track_id"] for s in first["songs"]} & {s["track_id"] for s in second["songs"]})
        self.assertNotEqual(first["package_sha256"], second["package_sha256"])
        await self.complete(second, event=910002)
        with self.assertRaises(engine.MFError):
            await self.call("finish", {"session_id": first["session_id"]}, event=910002)

    async def test_redraw_recovers_first_attribute_after_legacy_color_change(self):
        selected = await self.call("select", {"difficulties": [1, 2, 3], "lp_factor": 1})
        sid = selected["session_id"]
        color = selected["songs"][0]["attribute"]
        async with self.sessions.begin() as db:
            session = await db.get(tables.Session, sid)
            other = 1 + color % 3
            songs = [
                next(s.model_dump() for s in self.package.event.songs if s.attribute == other and s.difficulty == d)
                for d in (1, 2, 3)
            ]
            session.snapshot = {**session.snapshot, "songs": songs}
            session.snapshot.pop("initial_attribute", None)
            session.rerolls = 1
        for seed in (1, 5):
            async with self.sessions.begin() as db:
                service = engine.Engine(db, FixtureGateway(db), self.catalog, 1, 3000, random.Random(seed))
                result = await service.execute(910001, "reroll", f"again-{seed}", {"session_id": sid})
            self.assertEqual([song["attribute"] for song in result["songs"]], [color] * 3)
            self.assertEqual([song["difficulty"] for song in result["songs"]], [1, 2, 3])
            self.assertEqual(len({song["track_id"] for song in result["songs"]}), 3)

    async def test_reroll_idempotent_and_limit(self):
        selected = await self.call("select", {"difficulties": [2, 2, 2], "lp_factor": 1})
        before = await self.account()
        one = await self.call("reroll", {"session_id": selected["session_id"]}, key="reroll")
        self.assertEqual(one, await self.call("reroll", {"session_id": selected["session_id"]}, key="reroll"))
        self.assertEqual(before["coin"] - (await self.account())["coin"], 50000)
        for i in range(2):
            await self.call("reroll", {"session_id": selected["session_id"]})
        with self.assertRaises(engine.MFError):
            await self.call("reroll", {"session_id": selected["session_id"]})

    async def test_insufficient_and_exact_resources(self):
        selected = await self.call("select", {"difficulties": [2], "lp_factor": 1})
        payload = dict(
            session_id=selected["session_id"], deck_id=1, arrangement_ids=[1], pause_assist=False, is_skill_on=True
        )
        for lp, coin in ((7, 30000), (8, 29999)):
            async with self.sessions.begin() as db:
                await db.execute(sqlalchemy.update(Account).where(Account.id == 1).values(lp=lp, coin=coin))
            with self.assertRaises(engine.MFError):
                await self.call("start", payload)
            self.assertEqual((await self.account())["lp"], lp)
        async with self.sessions.begin() as db:
            await db.execute(sqlalchemy.update(Account).where(Account.id == 1).values(lp=8, coin=30000))
        await self.call("start", payload)
        self.assertEqual((await self.account())["lp"], 0)
        self.assertEqual((await self.account())["coin"], 0)

    async def test_ended_event_grace_and_recovery(self):
        play = await self.begin([1], now=19999)
        with self.assertRaises(engine.MFError):
            await self.call("select", {"difficulties": [1], "lp_factor": 1}, now=20000, uid=2)
        result = await self.complete(play, now=21000)
        self.assertGreater(result["added_pt"], 0)
        again = await self.call("finish", {"session_id": play["session_id"]}, now=40000)
        self.assertEqual(result, again)

    async def test_expired_session_cannot_award(self):
        play = await self.begin()
        result = await self.call("finish", {"session_id": play["session_id"]}, now=22000)
        self.assertEqual(result["state"], "expired")
        self.assertEqual(result["added_pt"], 0)
        self.assertEqual(result["gifts"], [])

    async def test_resume_after_connection_recreated(self):
        play = await self.begin()
        async with self.sessions() as db:
            service = engine.Engine(db, FixtureGateway(db), {}, 1, 3000)
            recovered = await service.resume(910001, play["session_id"])
            self.assertEqual(play, recovered)
        self.catalog = {}  # Immutable event snapshot still supports completion.
        await self.complete(play)

    async def test_encore_highest_tier_per_song_and_additional(self):
        songs = [s.model_dump() for s in self.package.event.songs if s.difficulty == 2][:3]
        results = [perfect(s) for s in songs]
        self.assertEqual(engine.encore_rate(self.package.rules, songs, results), 50)
        results[0]["perfect"] = 0
        self.assertEqual(engine.encore_rate(self.package.rules, songs, results), 25)
        for s in songs:
            s["difficulty"] = 1
        self.assertEqual(engine.encore_rate(self.package.rules, songs, results), 0)

    async def test_encore_real_content_separate_rewards_and_score(self):
        tiers = [
            dict(main_count=n, rate=100, combo=0, perfect=0, minimum_difficulty=1, minimum_count=1) for n in (1, 2, 3)
        ]
        self.catalog[910001] = modified(self.package, encore_tiers=tiers)
        play = await self.begin([2, 2])
        self.assertEqual(len(play["encore_live_list"]), 1)
        extra = play["encore_live_list"][0]
        self.assertNotIn(extra["track_id"], {s["track_id"] for s in play["songs"]})
        self.assertEqual(extra["difficulty"], 2)
        self.assertEqual(extra["attribute"], play["songs"][0]["attribute"])
        before = await self.account()
        result = await self.complete(play, encore="clear")
        self.assertEqual(result["encore"]["state"], "cleared")
        self.assertEqual(result["encore"]["pt"], 0)
        self.assertEqual(result["pt_breakdown"]["main_score"], sum(s["score_s"] for s in play["songs"]))
        self.assertEqual((await self.account())["lp"], before["lp"])
        self.assertEqual(result["mission"]["outcome"], "success")  # 2 main + encore

    async def test_main_failure_no_rewards_and_attempt_consumed(self):
        play = await self.begin()
        reply = await self.call("abort", {"session_id": play["session_id"]})
        self.assertEqual(reply["added_pt"], 0)
        self.assertEqual(reply["gifts"], [])
        self.assertEqual(reply["mission"]["attempts_used"], 1)

    async def test_invalid_result_and_foreign_session_rejected(self):
        play = await self.begin()
        wrong = perfect(play["songs"][0])
        wrong["perfect"] += 1
        with self.assertRaises(engine.MFError):
            await self.call("song", dict(session_id=play["session_id"], index=0, result=wrong))
        with self.assertRaises(engine.MFError):
            await self.call("abort", {"session_id": play["session_id"]}, uid=2)
        with self.assertRaises(engine.MFError):
            await self.call("song", dict(session_id=play["session_id"], index=1, result=perfect(play["songs"][1])))

    async def test_conflicting_retry_rejected(self):
        await self.call("yell", {"unit_deck_detail": []}, key="x")
        with self.assertRaises(engine.MFError):
            await self.call("yell", {"unit_deck_detail": [{"position": 1, "unit_owning_user_id": 20}]}, key="x")

    async def test_package_mutation_rejected(self):
        await self.call("yell", {"unit_deck_detail": []})
        self.catalog[910001] = modified(self.package, reroll_cost=1)
        with self.assertRaises(engine.MFError):
            await self.call("select", {"difficulties": [1], "lp_factor": 1})

    async def test_ranking_frozen_once_ties_and_no_awards(self):
        await self.complete(await self.begin([1]))
        await self.complete(await self.begin([1], uid=2), uid=2)
        with self.assertRaises(engine.MFError):
            await self.call("freeze", {}, now=21000)
        first = await self.call("freeze", {}, now=22000)
        second = await self.call("freeze", {}, now=23000)
        self.assertEqual(first, second)
        async with self.sessions() as db:
            ranks = (await db.scalars(sqlalchemy.select(tables.Ranking))).all()
            self.assertEqual(len(ranks), 2)
            self.assertEqual([r.pt_rank for r in ranks], [1, 1])
        self.assertFalse(first["rank_rewards_supported"])

    async def test_pool_validation_no_infinite_loop(self):
        event = self.package.event.model_copy(deep=True)
        event.songs = event.songs[:2]
        with self.assertRaises(ValueError):
            config.Package(event, self.package.rules)

    async def test_completed_song_cannot_be_changed_or_invented(self):
        play = await self.begin([2])
        payload = dict(session_id=play["session_id"], index=0, result=perfect(play["songs"][0]))
        await self.call("song", payload)
        payload["result"]["score"] += 1
        with self.assertRaises(engine.MFError):
            await self.call("song", payload)

    async def test_encore_failure_keeps_main_rewards(self):
        tiers = [
            dict(main_count=n, rate=100, combo=0, perfect=0, minimum_difficulty=1, minimum_count=1) for n in (1, 2, 3)
        ]
        self.catalog[910001] = modified(self.package, encore_tiers=tiers)
        play = await self.begin([2])
        sid = play["session_id"]
        await self.call("song", dict(session_id=sid, index=0, result=perfect(play["songs"][0])))
        await self.call("encore", dict(session_id=sid, decision="accept"))
        zero = dict(score=0, max_combo=0, perfect=0, great=0, good=0, bad=0, miss=0, remain_hp=0)
        await self.call("encore", dict(session_id=sid, decision="fail", result=zero))
        response = await self.call("finish", {"session_id": sid})
        self.assertGreater(response["added_pt"], 0)
        self.assertEqual(response["encore"]["state"], "failed")
        self.assertEqual(response["mission"]["measured"], 1)

    async def test_mission_timeout_and_attempt_downgrade(self):
        self.catalog[910001] = modified(
            self.package,
            missions=[
                dict(mission_id=1, metric="clear", target=1, attempts=1, time_limit=10, pt=10, include_encore=True),
                dict(mission_id=2, metric="clear", target=100, attempts=1, time_limit=10, pt=20, include_encore=True),
            ],
        )
        first = await self.complete(await self.begin([1]))
        self.assertEqual(first["mission"]["next_index"], 1)
        play = await self.begin([1])
        second = await self.complete(play, now=3011)
        self.assertTrue(second["mission"]["timed_out"])
        self.assertEqual(second["mission"]["next_index"], 0)
        self.assertEqual(second["mission"]["pt"], 0)

    async def test_invalid_factor_duplicate_arrangement_and_deck(self):
        with self.assertRaises(engine.MFError):
            await self.call("select", {"difficulties": [1], "lp_factor": True})
        selected = await self.call("select", {"difficulties": [1], "lp_factor": 1})
        for deck, items in ((99, []), (1, [1, 1]), (1, [999])):
            with self.assertRaises(engine.MFError):
                await self.call(
                    "start",
                    dict(
                        session_id=selected["session_id"],
                        deck_id=deck,
                        arrangement_ids=items,
                        pause_assist=False,
                        is_skill_on=True,
                    ),
                )

    async def test_in_memory_package_mutation_fails_closed(self):
        self.package.rules.lp["1"] = 0
        with self.assertRaises(engine.MFError):
            await self.call("select", {"difficulties": [1], "lp_factor": 1})

    async def test_expired_actor_can_enter_second_period_without_manual_repair(self):
        old = await self.begin([2])
        p = load_package(2)
        event = p.event.model_copy(
            update={
                k: getattr(p.event, k) + 24000
                for k in ("open_at", "start_at", "end_at", "settle_until", "claim_until", "close_at")
            }
        )
        self.catalog[event.instance_id] = config.Package(event, p.rules)
        new = await self.call("select", dict(difficulties=[1], lp_factor=1), now=27000, event=event.instance_id)
        self.assertNotEqual(old["session_id"], new["session_id"])
        async with self.sessions() as db:
            expired = await db.get(tables.Session, old["session_id"])
            self.assertEqual(expired.state, "expired")
            self.assertEqual(expired.response["added_pt"], 0)
            self.assertEqual((await db.get(tables.Progress, (old["event_id"], 1))).plays, 0)

    async def test_cancel_selected_session_does_not_charge(self):
        before = await self.account()
        selected = await self.call("select", {"difficulties": [1], "lp_factor": 1})
        response = await self.call("abort", {"session_id": selected["session_id"]})
        self.assertEqual(response["state"], "cancelled")
        self.assertEqual(before, await self.account())
        await self.begin([1])


if __name__ == "__main__":
    faulthandler.dump_traceback_later(30)
    unittest.main(verbosity=2)
