import asyncio
import json
import pathlib
import tempfile
import unittest
import unittest.mock

import pydantic
import sqlalchemy
import sqlalchemy.ext.asyncio

import npps4.db.main as main
import npps4.db.team_duty as schema
import npps4.idol as idol
import npps4.system.team_duty_rooms as rooms
import npps4.system.team_duty_rules as rules
import npps4.system.team_duty_protocol as protocol

ACCOUNT_METADATA = sqlalchemy.MetaData()
accounts = sqlalchemy.Table(
    "test_account",
    ACCOUNT_METADATA,
    sqlalchemy.Column("id", sqlalchemy.Integer, primary_key=True),
    sqlalchemy.Column("lp", sqlalchemy.Integer, nullable=False),
)


def policy() -> rules.Rules:
    return rules.Rules(
        instance="duty-test",
        event_id=501,
        start=1000,
        end=10000,
        songs=tuple(
            rules.Song(
                live_difficulty_id=600000 + i,
                live_setting_id=i,
                difficulty=difficulty,
                notes=10,
                duration=100,
                lp=5,
                base_points=100,
                score_target=4000,
                perfect_target=40,
            )
            for i, difficulty in ((1, 1), (2, 1), (3, 1), (4, 6))
        ),
        mission_types=("score",),
        contribution_rates=(125, 115, 105, 100),
        failure_points=10,
        bot_score=1000,
        bot_perfect_percent=90,
        bot_microphones=2,
    )


def deck(index: int = 1, microphones: int = 10) -> rules.PreparedDeck:
    return rules.PreparedDeck(deck_id=index, microphones=microphones, snapshot_hash=f"{index:064x}")


def submission(score: int = 1000, failed: bool = False) -> rules.Submission:
    return rules.Submission(score=score, perfect=10, great=0, good=0, bad=0, miss=0, max_combo=10, failed=failed)


class RuleTest(unittest.TestCase):
    def test_native_result_translation_and_strict_input(self) -> None:
        payload = dict(
            event_id=501,
            room_id=1,
            score_smile=500,
            score_cute=200,
            score_cool=300,
            max_combo=10,
            love_cnt=0,
            perfect_cnt=10,
            great_cnt=0,
            good_cnt=0,
            bad_cnt=0,
            miss_cnt=0,
            remain_hp=30,
        )
        parsed = protocol.EndRequest.model_validate(payload)
        self.assertEqual(parsed.submission(), submission())
        self.assertTrue(parsed.submission(failed=True).failed)
        with self.assertRaises(pydantic.ValidationError):
            protocol.EndRequest.model_validate(payload | {"score_smile": -1})
        with self.assertRaises(pydantic.ValidationError):
            protocol.EndRequest.model_validate(payload | {"user_id": 2})

    def test_native_grade_boundaries(self) -> None:
        for value, grade, native_id, rate in (
            (0, "D", 5, 100),
            (299, "D", 5, 100),
            (300, "C", 4, 105),
            (499, "C", 4, 105),
            (500, "B", 3, 110),
            (699, "B", 3, 110),
            (700, "A", 2, 115),
            (999, "A", 2, 115),
            (1000, "S", 1, 125),
            (1199, "S", 1, 125),
            (1200, "SS", 6, 135),
            (1499, "SS", 6, 135),
            (1500, "SSS", 7, 145),
        ):
            self.assertEqual(rules.mission_rank(value, 1000), (grade, native_id, rate))

    def test_competition_ties(self) -> None:
        self.assertEqual(rules.contribution_ranks([100, 100, 90, 80]), [1, 1, 3, 4])
        self.assertEqual(rules.contribution_ranks([1, 1, 1, 1]), [1, 1, 1, 1])

    def test_reject_invalid_rules_and_untrusted_values(self) -> None:
        for changes in (
            {"end": 1000},
            {"songs": ()},
            {"mission_types": ()},
            {"bot_microphones": 11},
            {"contribution_rates": (100, 200, 100, 100)},
            {"start": True},
        ):
            with self.assertRaises(pydantic.ValidationError):
                rules.Rules.model_validate(policy().model_dump() | changes)
        with self.assertRaises(pydantic.ValidationError):
            rules.Rules.model_validate(policy().model_dump() | {"songs": (policy().songs[0],) * 2})
        with self.assertRaises(pydantic.ValidationError):
            rules.PreparedDeck(deck_id=1, microphones=100, snapshot_hash="a" * 64)
        with self.assertRaises(pydantic.ValidationError):
            rules.Submission.model_validate(submission().model_dump() | {"score": True})

    def test_chart_validation(self) -> None:
        song = policy().songs[0]
        submission().check_chart(song)
        for changes in ({"perfect": 9}, {"perfect": 11}, {"max_combo": 11}):
            with self.assertRaises(ValueError):
                rules.Submission.model_validate(submission().model_dump() | changes).check_chart(song)


class RoomTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = pathlib.Path(directory) / "duty.sqlite3"
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{path}", connect_args={"autocommit": False, "timeout": 25}
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        async with self.engine.begin() as connection:
            await connection.run_sync(schema.metadata.create_all)
            await connection.run_sync(ACCOUNT_METADATA.create_all)
        async with self.sessions.begin() as session:
            await session.execute(schema.mutex.insert().values(id=1, revision=0))
            await session.execute(accounts.insert(), [dict(id=uid, lp=100) for uid in range(1, 21)])
        self.rule = policy()
        self.counter = 0

    async def invoke(self, method: str, *args, **kwargs):
        async with idol.BasicSchoolIdolContext() as context:
            return await getattr(rooms.Rooms(context, self.rule), method)(*args, **kwargs)

    async def enter(self, uid: int, difficulty: int = 1, factor: int = 1, now: int = 1100, **kwargs):
        self.counter += 1
        return await self.invoke("enter", uid, difficulty, factor, str(self.counter), now, **kwargs)

    async def charge(self, context, uid: int, cost: int) -> None:
        changed = await context.db.main.execute(
            accounts.update().where(accounts.c.id == uid, accounts.c.lp >= cost).values(lp=accounts.c.lp - cost)
        )
        if changed.rowcount != 1:
            raise rooms.DutyError("not enough LP")

    async def balance(self, uid: int) -> int:
        async with self.sessions() as session:
            return (await session.execute(sqlalchemy.select(accounts.c.lp).where(accounts.c.id == uid))).scalar_one()

    async def count(self, table) -> int:
        async with self.sessions() as session:
            return (await session.execute(sqlalchemy.select(sqlalchemy.func.count()).select_from(table))).scalar_one()

    async def solo(self, uid: int = 1, factor: int = 1):
        entered = await self.enter(uid, factor=factor)
        rid = entered["room_id"]
        await self.invoke("prepare", rid, uid, deck(), 1101)
        frozen = await self.invoke("poll", rid, uid, 1130)
        return rid, frozen

    async def test_concurrent_public_capacity_and_single_host(self) -> None:
        joined = await asyncio.gather(*(self.enter(uid) for uid in range(1, 9)))
        ids = {j["room_id"] for j in joined}
        self.assertEqual(len(ids), 2)
        for rid in ids:
            members = [uid for uid, j in enumerate(joined, 1) if j["room_id"] == rid]
            self.assertEqual(len(members), 4)
            view = await self.invoke("poll", rid, members[0], 1101)
            self.assertEqual(len(view["players"]), 4)
            self.assertIn(view["host_id"], members)
        self.assertEqual(await self.count(schema.active), 8)

    async def test_entry_idempotency_conflicts_and_retries_after_end(self) -> None:
        args = (1, 1, 1, "same", 1100)
        joined = await asyncio.gather(*(self.invoke("enter", *args) for _ in range(4)))
        self.assertEqual({j["room_id"] for j in joined}, {1})
        self.assertEqual(await self.count(schema.seat), 1)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("enter", 1, 1, 2, "same", 1100)
        await self.invoke("leave", 1, 1)
        replay = await self.invoke("enter", 1, 1, 1, "same", 10001)
        self.assertEqual(replay["state"], "cancelled")
        self.assertEqual(await self.count(schema.room), 1)

    async def test_prepared_public_timeout_bots_and_support_freeze(self) -> None:
        rid, view = await self.solo()
        self.assertEqual(view["state"], "ready")
        self.assertEqual(sum(p["user_id"] is None for p in view["players"]), 3)
        self.assertEqual(view["support"], dict(microphones=16, score_percent=16, perfect_support=16))
        self.assertEqual(await self.balance(1), 100)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("prepare", rid, 1, deck(2), 1131)

    async def test_public_host_unready_cancels_without_charge(self) -> None:
        joined = await self.enter(1)
        await self.enter(2)
        await self.invoke("prepare", joined["room_id"], 2, deck(), 1101)
        self.assertIsNone(await self.invoke("recover", 1, 1130))
        self.assertEqual(await self.count(schema.active), 0)
        self.assertEqual(await self.balance(2), 100)

    async def test_unprepared_guest_eviction_commits(self) -> None:
        joined = await self.enter(1)
        await self.enter(2)
        rid = joined["room_id"]
        await self.invoke("prepare", rid, 1, deck(), 1101)
        self.assertEqual((await self.invoke("poll", rid, 2, 1130))["state"], "evicted")
        self.assertIsNone(await self.invoke("recover", 2, 1131))
        self.assertEqual((await self.invoke("recover", 1, 1131))["state"], "ready")

    async def test_private_host_permissions_and_token_invalidation(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        token = first["entry_token"]
        with self.assertRaises(rooms.DutyError):
            await self.invoke("prepare", rid, 1, deck(), 1101)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("launch_private", rid, 1, 1102)
        second = await self.enter(2, private=True, token=token)
        self.assertEqual(second["room_id"], rid)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("launch_private", rid, 2, 1102)
        view = await self.invoke("launch_private", rid, 1, 1102)
        self.assertEqual(view["state"], "lobby")
        self.assertIsNone(view["entry_token"])
        await self.invoke("prepare", rid, 1, deck(), 1103)
        view = await self.invoke("prepare", rid, 2, deck(), 1103)
        self.assertEqual(view["state"], "ready")
        with self.assertRaises(rooms.DutyError):
            await self.enter(3, private=True, token=token)

    async def test_full_room_freezes_only_after_every_deck(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        for uid in (2, 3, 4):
            await self.enter(uid, private=True, token=first["entry_token"])
        for uid in (1, 2, 3):
            self.assertEqual((await self.invoke("prepare", rid, uid, deck(), 1101))["state"], "lobby")
        view = await self.invoke("prepare", rid, 4, deck(), 1101)
        self.assertEqual(view["state"], "ready")
        self.assertEqual(view["support"]["microphones"], 40)

    async def test_private_leave_and_reuse_position_and_host_close(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        token = first["entry_token"]
        await self.enter(2, private=True, token=token)
        await self.invoke("leave", rid, 2)
        await self.invoke("leave", rid, 2)
        view = await self.enter(3, private=True, token=token)
        self.assertEqual([p["position"] for p in view["players"]], [1, 2])
        await self.invoke("leave", rid, 1)
        self.assertEqual(await self.count(schema.active), 0)
        with self.assertRaises(rooms.DutyError):
            await self.enter(4, private=True, token=token)

    async def test_private_expiry_does_not_autostart(self) -> None:
        first = await self.enter(1, private=True)
        view = await self.invoke("poll", first["room_id"], 1, 1400)
        self.assertEqual(view["state"], "cancelled")
        self.assertEqual(await self.balance(1), 100)

    async def test_private_missing_host_is_replaced_and_guests_can_settle(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        for uid in (2, 3, 4):
            await self.enter(uid, private=True, token=first["entry_token"])
        for uid in (2, 3, 4):
            await self.invoke("prepare", rid, uid, deck(), 1101)
        ready = await self.invoke("poll", rid, 2, 1130)
        self.assertEqual(ready["state"], "ready")
        self.assertEqual(ready["players"][0]["user_id"], None)
        self.assertIsNone(await self.invoke("recover", 1, 1130))
        for uid in (2, 3, 4):
            await self.invoke("start", rid, uid, 1130, self.charge)
        for uid in (2, 3, 4):
            result = await self.invoke("submit", rid, uid, submission(), 1230)
        self.assertEqual(result["state"], "settled")
        self.assertEqual(await self.count(schema.progress), 3)
        self.assertEqual(await self.balance(1), 100)

    async def test_private_host_returning_home_during_selection_preserves_guests(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        await self.enter(2, private=True, token=first["entry_token"])
        await self.invoke("launch_private", rid, 1, 1100)
        await self.invoke("prepare", rid, 2, deck(), 1101)
        await self.invoke("abandon", rid, 1, 1102)
        self.assertIsNone(await self.invoke("recover", 1, 1102))
        guest = await self.invoke("poll", rid, 2, 1130)
        self.assertEqual(guest["state"], "ready")
        self.assertEqual(sum(p["user_id"] is None for p in guest["players"]), 3)

    async def test_private_selection_without_any_ready_member_cancels(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        await self.enter(2, private=True, token=first["entry_token"])
        await self.invoke("launch_private", rid, 1, 1100)
        self.assertEqual((await self.invoke("poll", rid, 2, 1130))["state"], "cancelled")
        self.assertEqual(await self.count(schema.active), 0)
        self.assertEqual(await self.balance(1), 100)

    async def test_lp_start_is_atomic_and_idempotent(self) -> None:
        rid, view = await self.solo(factor=4)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("start", rid, 1, 1129, self.charge)
        for _ in range(3):
            await self.invoke("start", rid, 1, 1135, self.charge)
        self.assertEqual(await self.balance(1), 80)
        self.assertTrue((await self.invoke("recover", 1, 1136))["players"][0]["started"])

    async def test_bots_ready_before_timer_expires_without_extra_countdown(self) -> None:
        joined = await self.enter(1)
        rid = joined["room_id"]
        await self.invoke("prepare", rid, 1, deck(), 1101)
        waiting = await self.invoke("poll", rid, 1, 1124)
        self.assertEqual(waiting["state"], "lobby")
        ready = await self.invoke("poll", rid, 1, 1125)
        self.assertEqual(len(ready["players"]), 4)
        self.assertEqual(ready["ready_at"], 1130)
        # Repeated/simultaneous polls must not duplicate bots or move the deadline.
        polled = await asyncio.gather(*(self.invoke("poll", rid, 1, 1126) for _ in range(3)))
        self.assertTrue(all(len(v["players"]) == 4 and v["ready_at"] == 1130 for v in polled))
        self.assertNotEqual((await self.enter(2, now=1126))["room_id"], rid)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("start", rid, 1, 1129, self.charge)
        self.assertEqual((await self.invoke("start", rid, 1, 1130, self.charge))["state"], "playing")

    async def test_delayed_poll_can_start_immediately_at_original_deadline(self) -> None:
        joined = await self.enter(1)
        rid = joined["room_id"]
        await self.invoke("prepare", rid, 1, deck(), 1101)
        view = await self.invoke("poll", rid, 1, 1132)
        self.assertEqual(view["ready_at"], 1132)
        self.assertEqual(len(view["players"]), 4)
        await self.invoke("start", rid, 1, 1132, self.charge)

    async def test_operational_wait_does_not_change_published_rules(self) -> None:
        self.rule = self.rule.model_copy(update={"public_wait": 60})
        async with idol.BasicSchoolIdolContext() as c:
            engine = rooms.Rooms(c, self.rule, public_wait=30)
            joined = await engine.enter(1, 1, 1, "short-wait", 1100)
            self.assertEqual(joined["deadline"], 1130)
            event = await engine._one(schema.event, schema.event.c.instance == self.rule.instance)
            self.assertEqual(event["rule_hash"], self.rule.digest())
            private = await engine.enter(2, 1, 1, "private-wait", 1100, private=True)
            self.assertEqual(private["deadline"], 1400)
            await engine.enter(3, 1, 1, "private-join", 1100, private=True, token=private["entry_token"])
            selection = await engine.launch_private(private["room_id"], 2, 1100)
            self.assertEqual(selection["deadline"], 1160)

    async def test_lp_and_start_roll_back_together(self) -> None:
        rid, _ = await self.solo()
        with self.assertRaises(RuntimeError):
            async with idol.BasicSchoolIdolContext() as context:
                await rooms.Rooms(context, self.rule).start(rid, 1, 1135, self.charge)
                raise RuntimeError("simulate handler failure")
        self.assertEqual(await self.balance(1), 100)
        self.assertFalse((await self.invoke("recover", 1, 1136))["players"][0]["started"])
        await self.invoke("start", rid, 1, 1136, self.charge)
        self.assertEqual(await self.balance(1), 95)

    async def test_parallel_start_debits_once(self) -> None:
        rid, _ = await self.solo()
        await asyncio.gather(*(self.invoke("start", rid, 1, 1135, self.charge) for _ in range(4)))
        self.assertEqual(await self.balance(1), 95)

    async def test_settlement_rollback_preserves_pending_receipt(self) -> None:
        rid, _ = await self.solo()
        await self.invoke("start", rid, 1, 1135, self.charge)
        with self.assertRaises(RuntimeError):
            async with idol.BasicSchoolIdolContext() as context:
                await rooms.Rooms(context, self.rule).submit(rid, 1, submission(), 1235)
                raise RuntimeError("simulate downstream settlement failure")
        self.assertEqual(await self.count(schema.progress), 0)
        self.assertIsNone((await self.invoke("recover", 1, 1236))["receipt"])
        self.assertEqual((await self.invoke("submit", rid, 1, submission(), 1236))["receipt"]["points"], 156)

    async def test_event_cutoff_and_inflight_finish_grace(self) -> None:
        self.rule = rules.Rules.model_validate(self.rule.model_dump() | {"end": 1140})
        rid, view = await self.solo()
        await self.invoke("start", rid, 1, 1135, self.charge)
        with self.assertRaises(rooms.DutyError):
            await self.enter(2, now=1140)
        result = await self.invoke("submit", rid, 1, submission(), 1235)
        self.assertEqual(result["state"], "settled")
        self.assertLessEqual(view["deadline"], 1140 + self.rule.finish_grace)

    async def test_insufficient_lp_leaves_room_unpaid(self) -> None:
        rid, _ = await self.solo()
        async with self.sessions.begin() as session:
            await session.execute(accounts.update().where(accounts.c.id == 1).values(lp=0))
        with self.assertRaises(rooms.DutyError):
            await self.invoke("start", rid, 1, 1135, self.charge)
        self.assertFalse((await self.invoke("recover", 1, 1136))["players"][0]["started"])

    async def test_success_receipt_persisted_once_across_contexts_and_ack(self) -> None:
        rid, _ = await self.solo(factor=4)
        await self.invoke("start", rid, 1, 1135, self.charge)
        result = await self.invoke("submit", rid, 1, submission(), 1235)
        self.assertEqual(result["state"], "settled")
        self.assertEqual(result["result"]["grade"], "S")
        self.assertEqual(result["receipt"]["rank"], 1)
        self.assertEqual(result["receipt"]["points"], 625)
        for _ in range(3):
            repeated = await self.invoke("submit", rid, 1, submission(), 1300)
            self.assertEqual(repeated["receipt"], result["receipt"])
            self.assertEqual((await self.invoke("recover", 1, 1300))["receipt"], result["receipt"])
        async with self.sessions() as session:
            row = (await session.execute(sqlalchemy.select(schema.progress))).mappings().one()
            self.assertEqual((row["points"], row["played"], row["best_score"]), (625, 1, 1000))
        with self.assertRaises(rooms.DutyError):
            await self.invoke("submit", rid, 1, submission(999), 1300)
        await self.invoke("acknowledge", rid, 1)
        await self.invoke("acknowledge", rid, 1)
        self.assertIsNone(await self.invoke("recover", 1, 1301))

    async def test_partial_failure_and_unstarted_timeout(self) -> None:
        rid, _ = await self.solo()
        await self.invoke("start", rid, 1, 1135, self.charge)
        failed = rules.Submission(score=20, perfect=1, great=0, good=0, bad=0, miss=1, max_combo=1, failed=True)
        result = await self.invoke("submit", rid, 1, failed, 1140)
        self.assertEqual(result["receipt"]["points"], 10)
        await self.invoke("acknowledge", rid, 1)
        rid2, view = await self.solo(2)
        expired = await self.invoke("poll", rid2, 2, view["deadline"])
        self.assertEqual(expired["receipt"]["points"], 0)
        self.assertFalse(expired["receipt"]["paid"])
        self.assertEqual(await self.count(schema.progress), 1)

    async def test_settlement_waits_for_partner_and_times_out_once(self) -> None:
        first = await self.enter(1, private=True)
        rid = first["room_id"]
        await self.enter(2, private=True, token=first["entry_token"])
        await self.invoke("launch_private", rid, 1, 1101)
        for uid in (1, 2):
            await self.invoke("prepare", rid, uid, deck(), 1101)
        view = await self.invoke("poll", rid, 1, 1102)
        for uid in (1, 2):
            await self.invoke("start", rid, uid, 1107, self.charge)
        pending = await self.invoke("submit", rid, 1, submission(), 1207)
        self.assertIsNone(pending["receipt"])
        settled = await self.invoke("poll", rid, 1, view["deadline"])
        self.assertEqual(settled["state"], "settled")
        recovered = await self.invoke("recover", 2, view["deadline"] + 1)
        self.assertTrue(recovered["receipt"]["result"]["failed"])
        self.assertEqual(recovered["receipt"]["points"], 10)
        self.assertEqual(await self.count(schema.progress), 2)

    async def test_reject_unpaid_foreign_early_and_invalid_results(self) -> None:
        rid, _ = await self.solo()
        for method, args in (
            ("poll", (rid, 2, 1135)),
            ("start", (rid, 2, 1135, self.charge)),
            ("submit", (rid, 1, submission(), 1235)),
            ("acknowledge", (rid, 1)),
        ):
            with self.assertRaises(rooms.DutyError):
                await self.invoke(method, *args)
        await self.invoke("start", rid, 1, 1135, self.charge)
        with self.assertRaises(rooms.DutyError):
            await self.invoke("submit", rid, 1, submission(), 1234)
        bad = rules.Submission.model_validate(submission().model_dump() | {"perfect": 11})
        with self.assertRaises(ValueError):
            await self.invoke("submit", rid, 1, bad, 1235)
        self.assertIsNone((await self.invoke("recover", 1, 1235))["receipt"])

    async def test_host_rotation_followers_do_not_advance_their_bag(self) -> None:
        first = await self.enter(1)
        rid = first["room_id"]
        joined = await self.enter(2)
        self.assertEqual(first["song"], joined["song"])
        await self.invoke("leave", rid, 1)
        seen = [first["song"]["live_difficulty_id"]]
        for _ in range(5):
            view = await self.enter(1)
            seen.append(view["song"]["live_difficulty_id"])
            await self.invoke("leave", view["room_id"], 1)
        self.assertEqual(len(set(seen[:3])), 3)
        self.assertEqual(len(set(seen[3:])), 3)
        self.assertTrue(all(a != b for a, b in zip(seen, seen[1:])))
        view = await self.enter(2)
        async with self.sessions() as session:
            saved = (
                await session.execute(
                    sqlalchemy.select(schema.room.c.snapshot).where(schema.room.c.id == view["room_id"])
                )
            ).scalar_one()
        self.assertEqual(len(json.loads(saved)["remaining"]), 2)

    async def test_controlled_pool_update_restarts_bag_and_preserves_old_room(self) -> None:
        first = await self.enter(1)
        await self.invoke("leave", first["room_id"], 1)
        retained = next(s for s in self.rule.songs if s.live_difficulty_id == first["song"]["live_difficulty_id"])
        added = retained.model_copy(update={"live_difficulty_id": 600099, "live_setting_id": 99})
        self.rule = self.rule.model_copy(update={"songs": (retained, added)})
        # Simulate the explicit maintenance migration, with no active rooms.
        async with self.sessions.begin() as session:
            await session.execute(
                schema.event.update().values(rule_hash=self.rule.digest(), rules=self.rule.model_dump_json())
            )
        second = await self.enter(1)
        self.assertEqual(second["song"]["live_difficulty_id"], added.live_difficulty_id)
        await self.invoke("leave", second["room_id"], 1)
        third = await self.enter(1)
        self.assertEqual(third["song"]["live_difficulty_id"], retained.live_difficulty_id)
        async with idol.BasicSchoolIdolContext() as context:
            old = await rooms.Rooms(context, self.rule)._view(first["room_id"], 1)
        self.assertEqual(old["song"], first["song"])

    async def test_entry_rollback_does_not_consume_rotation_or_request(self) -> None:
        with self.assertRaises(RuntimeError):
            async with idol.BasicSchoolIdolContext() as context:
                await rooms.Rooms(context, self.rule).enter(1, 1, 1, "aborted", 1100)
                raise RuntimeError("aborted")
        self.assertEqual(await self.count(schema.room), 0)
        self.assertEqual(await self.count(schema.request), 0)
        view = await self.invoke("enter", 1, 1, 1, "aborted", 1100)
        self.assertEqual(view["room_id"], 1)

    async def test_event_identity_difficulty_isolation_and_close_boundary(self) -> None:
        first = await self.enter(1)
        other = await self.enter(2, difficulty=6)
        self.assertNotEqual(first["room_id"], other["room_id"])
        with self.assertRaises(rooms.DutyError):
            await self.enter(1, difficulty=6)
        with self.assertRaises(rooms.DutyError):
            await self.enter(3, now=10000)
        self.rule = rules.Rules.model_validate(self.rule.model_dump() | {"failure_points": 11})
        with self.assertRaises(rooms.DutyError):
            await self.enter(3)

    async def test_perfect_mission_uses_judgements_not_score(self) -> None:
        self.rule = rules.Rules.model_validate(self.rule.model_dump() | {"mission_types": ("perfect",)})
        rid, _ = await self.solo()
        await self.invoke("start", rid, 1, 1135, self.charge)
        result = await self.invoke("submit", rid, 1, submission(999999), 1235)
        self.assertEqual(result["result"]["total"], 37)
        self.assertEqual(result["result"]["grade"], "A")

    async def test_four_parallel_completions_have_one_atomic_settlement(self) -> None:
        first = await self.enter(1)
        rid = first["room_id"]
        for uid in (2, 3, 4):
            await self.enter(uid)
        for uid in (1, 2, 3, 4):
            await self.invoke("prepare", rid, uid, deck(), 1101)
        for uid in (1, 2, 3, 4):
            await self.invoke("start", rid, uid, 1106, self.charge)
        await asyncio.gather(*(self.invoke("submit", rid, uid, submission(), 1206) for uid in (1, 2, 3, 4)))
        self.assertEqual(await self.count(schema.progress), 4)
        for uid in (1, 2, 3, 4):
            result = await self.invoke("recover", uid, 1207)
            self.assertEqual(result["receipt"]["points"], 156)
            self.assertEqual(await self.balance(uid), 95)

    async def test_returning_player_can_reenter_without_cancelling_peers(self) -> None:
        first = await self.enter(1)
        rid = first["room_id"]
        for uid in (2, 3, 4):
            await self.enter(uid)
        for uid in (1, 2, 3, 4):
            await self.invoke("prepare", rid, uid, deck(), 1101)
            # Start only after every deck is frozen below.
        for uid in (1, 2, 3, 4):
            await self.invoke("start", rid, uid, 1106, self.charge)
        await self.invoke("abandon", rid, 1, 1107)
        self.assertIsNone(await self.invoke("recover", 1, 1108))
        new = await self.enter(1, now=1108)
        self.assertNotEqual(new["room_id"], rid)
        for uid in (2, 3, 4):
            result = await self.invoke("submit", rid, uid, submission(), 1206)
        self.assertEqual(result["state"], "settled")
        abandoned = next(p for p in result["result"]["players"] if p["user_id"] == 1)
        self.assertTrue(abandoned["result"]["failed"])
        self.assertGreater(result["receipt"]["points"], abandoned["points"])
        await self.invoke("abandon", rid, 1, 1207)
        async with self.sessions() as session:
            active_room = (
                await session.execute(sqlalchemy.select(schema.active.c.room_id).where(schema.active.c.user_id == 1))
            ).scalar_one()
        self.assertEqual(active_room, new["room_id"])


if __name__ == "__main__":
    unittest.main()
