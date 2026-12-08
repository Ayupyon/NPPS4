"""Cheer ownership, immutable paid-play snapshots, LP/PT matrix and retry accounting."""

import itertools
import types
import unittest
import unittest.mock

import sqlalchemy

from npps4 import idol
from npps4.db import main, team_duty as db
from npps4.system import marathon
from npps4.system import unit
from npps4.system.medley import tables as medley
from npps4.system import team_duty as duty, team_duty_rules as rules
from tests import event_fixtures
from tests import test_team_duty as fixtures
from tests import test_team_duty_billing as billing

PUBLISHED = event_fixtures.published_duty()
CURRENT_SONGS = PUBLISHED.rules.songs


class FormulaTest(unittest.TestCase):
    def test_all_charts_factors_grades_and_cheer(self):
        for song, factor, percent, failed in itertools.product(
            CURRENT_SONGS, range(1, 5), (100, 105, 110, 120, 140, 145, 250, 600), (False, True)
        ):
            result = dict(failed=failed, score=song.score_thresholds[-1], max_combo=song.notes)
            value = rules.point_breakdown(PUBLISHED.rules, song, result, factor, 2, 135, cheer_percent=percent)
            numerator = (
                PUBLISHED.rules.failure_points * factor * percent
                if failed
                else song.base_points * factor * 120 * 108 * 105 * 135 * percent
            )
            self.assertEqual(value["points"], numerator // (100 if failed else 100**5))
            self.assertEqual(value["cheer"], percent)
        for percent in (0, 99, 601, 120.0, True):
            with self.assertRaises(ValueError):
                rules.point_breakdown(PUBLISHED.rules, CURRENT_SONGS[0], result, 1, 1, 145, cheer_percent=percent)


class CheerTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = billing.BillingTest.asyncSetUp
    call = billing.BillingTest.call
    balance = billing.BillingTest.balance
    account = billing.BillingTest.account

    async def setup_cards(self):
        duty.configuration()["dynamic_bots"] = False
        duty.configuration()["cheer_units"] = [dict(unit_id=31, amount=5, rank_max_amount=20)]
        async with self.engine.begin() as c:
            await c.run_sync(main.Unit.__table__.create)
        async with self.sessions.begin() as s:
            for uid, unit_id, rank, active in [
                (1, 31, 1, True),
                (1, 31, 2, True),
                (2, 31, 2, True),
                (1, 32, 2, True),
                (1, 31, 2, False),
            ]:
                s.add(
                    main.Unit(
                        user_id=uid,
                        unit_id=unit_id,
                        rank=rank,
                        display_rank=rank,
                        active=active,
                        max_level=100,
                        unit_removable_skill_capacity=8,
                    )
                )

    async def save(self, slots, uid=1, event_id=None):
        from npps4.game.event import event_yell_deck

        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=uid)
            c.token_text = "cheer-session"
            c.raw_request_data = dict(team_duty_protocol=1, team_duty_assets=4)
            await event_yell_deck(
                c, marathon.CheerRequest(event_id=event_id or self.policy.event_id, unit_deck_detail=slots)
            )

    async def selected(self, uid=1):
        async with idol.BasicSchoolIdolContext() as c:
            return await duty.cheer_snapshot(c, uid)

    async def test_current_pt_reward_cards_use_awakening_not_display_rank(self):
        self.assertEqual(
            duty.cheer_units(),
            [
                dict(unit_id=1268, amount=10, rank_max_amount=20, cheer_type=1),
                dict(unit_id=1266, amount=5, rank_max_amount=10, cheer_type=1),
            ],
        )
        async with self.engine.begin() as c:
            await c.run_sync(main.Unit.__table__.create)
        ids = []
        async with self.sessions.begin() as s:
            for unit_id, rank in ((1268, 1), (1268, 2), (1266, 1), (1266, 2)):
                card = main.Unit(
                    user_id=1,
                    unit_id=unit_id,
                    rank=rank,
                    display_rank=3 - rank,
                    active=True,
                    max_level=100,
                    unit_removable_skill_capacity=8,
                )
                s.add(card)
                await s.flush()
                ids.append(card.id)
        for card_id, percent in zip(ids, (110, 120, 105, 110), strict=True):
            await self.save([dict(position=1, unit_owning_user_id=card_id)])
            self.assertEqual((await self.selected())["percent"], percent)
        await self.save([dict(position=i, unit_owning_user_id=ident) for i, ident in enumerate(ids, 1)])
        first = await self.selected()
        self.assertEqual(first["percent"], 145)
        self.assertEqual([slot["amount"] for slot in first["slots"]], [10, 20, 5, 10])
        home = await self.call(1, "top")
        self.assertEqual(home["event_yell_percent"], 145)
        self.assertEqual(home["event_yell_unit_list"], duty.cheer_units())

    async def test_save_ownership_slots_rank_reload_and_instance(self):
        await self.setup_cards()
        slots = [dict(position=2, unit_owning_user_id=1), dict(position=5, unit_owning_user_id=2)]
        await self.save(slots)
        first = await self.selected()
        self.assertEqual(first["percent"], 125)
        self.assertEqual([x["amount"] for x in first["slots"]], [5, 20])
        home = await self.call(1, "top")
        self.assertEqual(home["event_yell_percent"], 125)
        self.assertEqual(home["event_yell_unit_deck_detail"], first["slots"])
        self.assertEqual(home["event_yell_unit_list"], [dict(unit_id=31, amount=5, rank_max_amount=20, cheer_type=1)])
        for invalid in (
            [slots[0], slots[0]],
            [slots[0], dict(position=1, unit_owning_user_id=1)],
            [dict(position=1, unit_owning_user_id=n) for n in (3,)],
            [dict(position=1, unit_owning_user_id=4)],
            [dict(position=1, unit_owning_user_id=5)],
            [dict(position=1, unit_owning_user_id=999)],
        ):
            with self.assertRaises(idol.error.IdolError):
                await self.save(invalid)
            self.assertEqual(await self.selected(), first)
        self.assertEqual((await self.selected(2))["percent"], 100)
        with unittest.mock.patch.object(
            duty, "policy", return_value=self.policy.model_copy(update={"instance": "other"})
        ):
            self.assertEqual((await self.selected())["percent"], 100)
        async with self.sessions.begin() as s:
            await s.execute(sqlalchemy.update(main.Unit).where(main.Unit.id == 1).values(rank=2))
        self.assertEqual((await self.selected())["percent"], 140)
        async with self.sessions.begin() as s:
            await s.execute(sqlalchemy.delete(main.Unit).where(main.Unit.id == 2))
        self.assertEqual((await self.selected())["percent"], 120)
        await self.save([])
        self.assertEqual((await self.selected())["percent"], 100)

    async def test_consumed_cheer_member_removed_from_both_saved_decks_only(self):
        await self.setup_cards()
        survivor = dict(position=2, unit_owning_user_id=2)
        slots = [dict(position=1, unit_owning_user_id=1), survivor]
        await self.save(slots)
        async with self.engine.begin() as connection:
            await connection.run_sync(medley.Progress.__table__.create)
        async with idol.BasicSchoolIdolContext() as c:
            c.db.main.add(medley.Progress(event_id=39, user_id=1, yell=slots))
            await duty.put_payload(c, 17, 1, "cheer_snapshot", dict(slots=slots, percent=125))
            await c.db.main.flush()
            await unit._detach_cheer_card(c, 1, 1)
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual((await c.db.main.get(medley.Progress, (39, 1))).yell, [survivor])
            self.assertEqual((await duty.get_payload(c, 0, 1, duty.cheer_kind()))["slots"], [survivor])
            self.assertEqual(await duty.get_payload(c, 17, 1, "cheer_snapshot"), dict(slots=slots, percent=125))

    async def test_transaction_rollback_and_snapshot_failure(self):
        await self.setup_cards()
        await self.save([dict(position=1, unit_owning_user_id=2)])
        joined = await self.call(1, "matching", difficulty=1, lp_factor=1)
        rid = joined["room_id"]
        await self.call(1, "startWait", room_id=rid, deck_id=1)
        self.now = 1140
        await self.call(1, "endWait", room_id=rid)

        async def no_charge(c, u, cost):
            pass

        async with idol.BasicSchoolIdolContext() as c:
            with unittest.mock.patch.object(
                duty, "cheer_snapshot", unittest.mock.AsyncMock(side_effect=RuntimeError("failure"))
            ):
                with self.assertRaisesRegex(RuntimeError, "failure"):
                    await duty.make_rooms(c).start(rid, 1, self.now, no_charge)
        async with self.sessions() as s:
            self.assertIsNone(
                (
                    await s.execute(
                        sqlalchemy.select(db.seat.c.started_at).where(db.seat.c.room_id == rid, db.seat.c.user_id == 1)
                    )
                ).scalar_one()
            )

    async def test_failure_display_before_and_after_room_settlement(self):
        await self.setup_cards()
        await self.save([dict(position=1, unit_owning_user_id=2)])
        room = await self.call(1, "matching", difficulty=1, lp_factor=4)
        rid = room["room_id"]
        await self.call(2, "matching", difficulty=1, lp_factor=1)
        for uid in (1, 2):
            await self.call(uid, "startWait", room_id=rid, deck_id=1)
        self.now = 1140
        await self.call(1, "endWait", room_id=rid)

        async def no_charge(c, u, cost):
            pass

        async with idol.BasicSchoolIdolContext() as c:
            engine = duty.make_rooms(c)
            for uid in (1, 2):
                await engine.start(rid, uid, self.now, no_charge)
            view = await engine.submit(rid, 1, fixtures.submission(failed=True), self.now)
            self.assertIsNone(view["receipt"])
            info = types.SimpleNamespace(model_dump=lambda **kw: dict(level=675, energy_max=300))
            with unittest.mock.patch.object(duty.sm.user, "get_user_info", unittest.mock.AsyncMock(return_value=info)):
                wire = await duty.gameover_wire(c, 1, view, engine)
                self.assertEqual(wire, await duty.gameover_wire(c, 1, view, engine))
            pt = wire["event_info"]["event_point_info"]
            self.assertEqual((pt["base_event_point"], pt["added_event_point"], pt["event_yell_rate"]), (40, 48, 1.2))
            self.assertEqual((await duty.progress(c, 1))["points"], 0)
            await engine.submit(rid, 2, fixtures.submission(), self.now + 100)
            done = await engine.poll(rid, 1, self.now + 100)
            self.assertEqual(done["receipt"]["points"], 48)
            self.assertEqual((await duty.progress(c, 1))["points"], 48)

    async def test_private_room_freezes_each_players_own_cheer(self):
        await self.setup_cards()
        await self.save([dict(position=1, unit_owning_user_id=2)])
        await self.save([dict(position=1, unit_owning_user_id=3)], uid=2)
        room = await self.call(1, "privateCreate", difficulty=1, lp_factor=4)
        rid = room["room_id"]
        await self.call(2, "privateJoin", entry_token=room["entry_token"], lp_factor=2)
        await self.call(1, "privateMakeMatch", room_id=rid)
        await self.call(2, "privateJoinMatch", room_id=rid)
        for uid in (1, 2):
            await self.call(uid, "startWait", room_id=rid, deck_id=1)
        self.now = 1140
        await self.call(1, "endWait", room_id=rid)

        async def no_charge(c, u, cost):
            pass

        async with idol.BasicSchoolIdolContext() as c:
            engine = duty.make_rooms(c)
            for uid in (1, 2):
                await engine.start(rid, uid, self.now, no_charge)
            for uid in (1, 2):
                await engine.submit(rid, uid, fixtures.submission(failed=True), self.now)
            for uid, factor in ((1, 4), (2, 2)):
                view = await engine.poll(rid, uid, self.now)
                self.assertEqual(view["receipt"]["points"], 10 * factor * 120 // 100)
        self.assertEqual(await self.balance(1), 280)
        self.assertEqual(await self.balance(2), 290)


def matrix_case(difficulty, factor, failed, abort=False):
    async def check(self):
        await self.setup_cards()
        song = next(s for s in CURRENT_SONGS if s.difficulty == difficulty)
        self.policy = self.policy.model_copy(
            update={"songs": (song,), "point_formula": "tables-v1", "contribution_rates": (108, 105, 102, 100)}
        )
        self.enterContext(unittest.mock.patch.object(duty, "policy", return_value=self.policy))
        assets = {
            str(song.live_difficulty_id): dict(
                song=dict(c_rank_score=10, b_rank_score=20, a_rank_score=30, s_rank_score=40, attribute_icon_id=1),
                chart=dict(notes_list=[]),
            )
        }
        await self.save([dict(position=1, unit_owning_user_id=1), dict(position=2, unit_owning_user_id=2)])
        before = await self.balance()
        joined = await self.call(1, "matching", difficulty=difficulty, lp_factor=factor)
        rid = joined["room_id"]
        self.assertEqual(await self.balance(), before - song.lp * factor)
        await self.call(1, "startWait", room_id=rid, deck_id=1)
        self.now = 1140
        await self.call(1, "endWait", room_id=rid)

        async def no_charge(c, u, cost):
            pass  # public matching has already charged the real User row

        async with idol.BasicSchoolIdolContext() as c:
            await duty.make_rooms(c).start(rid, 1, self.now, no_charge)
        await self.save([])
        self.enterContext(unittest.mock.patch.object(duty, "assets", return_value=assets))
        duty.configuration()["cheer_units"] = []
        async with idol.BasicSchoolIdolContext() as c:
            engine = duty.make_rooms(c)
            await engine.start(rid, 1, self.now, no_charge)
            frozen = await duty.get_payload(c, rid, 1, "cheer_snapshot")
            self.assertEqual(frozen["percent"], 125)
            result = rules.Submission(
                score=song.score_thresholds[-1],
                perfect=song.notes,
                great=0,
                good=0,
                bad=0,
                miss=0,
                max_combo=song.notes,
                failed=failed,
            )
            now = self.now + song.duration
            if abort:
                await engine.abandon(rid, 1, now)
                view = await engine.poll(rid, 1, now + 300)
            else:
                view = await engine.submit(rid, 1, result, now)
                self.assertEqual(view, await engine.submit(rid, 1, result, now))
            receipt = view["receipt"]
            expected = (
                self.policy.failure_points * factor * 125 // 100
                if failed
                else song.base_points
                * factor
                * 120
                * 108
                * [108, 105, 102, 100][receipt["rank"] - 1]
                * rules.mission_rank(view["result"]["total"], view["result"]["target"])[2]
                * 125
                // 100**5
            )
            self.assertEqual(receipt["points"], expected)
            own = await duty.progress(c, 1)
            self.assertEqual((own["points"], own["played"]), (expected, 1))
        self.assertEqual(await self.balance(), before - song.lp * factor)

    return check


for _d, _f, _failed in itertools.product((1, 2, 3, 4, 6), range(1, 5), (False, True)):
    setattr(CheerTest, f"test_matrix_{_d}_{_f}_{_failed}", matrix_case(_d, _f, _failed))
CheerTest.test_disconnect = matrix_case(6, 4, True, True)
