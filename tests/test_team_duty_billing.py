"""LP accounting against real User rows in an isolated SQLite database."""

import asyncio
import copy
import pathlib
import tempfile
import types
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

from npps4 import idol, util
from npps4.idol import core
from npps4.db import main
from npps4.db import team_duty as db
from npps4.system import score_match as sm
from npps4.system import team_duty as duty
from npps4.system import team_duty_rooms as rooms
from tests import event_fixtures
from tests import test_team_duty as fixtures


class BillingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{pathlib.Path(directory) / 'billing.sqlite3'}",
            connect_args={"autocommit": False},
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        self.now = 1100
        self.sequence = 0
        self.enterContext(unittest.mock.patch.object(util, "time", lambda: self.now))
        self.policy = fixtures.policy()
        config = copy.deepcopy(event_fixtures.published_duty().options)
        config.update(enabled=True, free_play=False, rewards_enabled=False, minimum_song_asset_revision=0)
        config["lp_costs"] = {"1": 5, "2": 10, "3": 15, "4": 25, "6": 25}
        assets = {
            str(s.live_difficulty_id): dict(
                song=dict(c_rank_score=10, b_rank_score=20, a_rank_score=30, s_rank_score=40, attribute_icon_id=1),
                chart=dict(notes_list=[]),
            )
            for s in self.policy.songs
        }
        config["assets_data"] = assets
        event = event_fixtures.duty_event(self.policy, config)
        self.enterContext(
            unittest.mock.patch.object(duty.schedule, "current", return_value=duty.schedule.EventScheduler([event]))
        )
        self.enterContext(unittest.mock.patch.object(sm.friend, "lock", unittest.mock.AsyncMock()))
        self.enterContext(
            unittest.mock.patch.object(sm.live, "get_live_in_progress", unittest.mock.AsyncMock(return_value=None))
        )
        self.enterContext(unittest.mock.patch.object(sm, "profile", unittest.mock.AsyncMock(return_value={})))
        self.enterContext(
            unittest.mock.patch.object(duty, "deck_list", unittest.mock.AsyncMock(return_value=[fixtures.deck()]))
        )
        self.enterContext(
            unittest.mock.patch.object(
                duty,
                "prepare_deck",
                unittest.mock.AsyncMock(return_value=(fixtures.deck(), dict(deck_id=1, owning_ids=[], stats={}))),
            )
        )
        async with self.engine.begin() as c:
            await c.run_sync(db.metadata.create_all)
            await c.run_sync(main.User.__table__.create)
            await c.execute(
                sqlalchemy.text("CREATE TABLE sif006_active (user_id INTEGER PRIMARY KEY, room_id INTEGER)")
            )
        async with self.sessions.begin() as s:
            await s.execute(db.mutex.insert().values(id=1, revision=0))
            s.add_all([main.User(name=f"test{i}", energy_max=300, energy_full_time=self.now) for i in range(4)])

    async def call(self, uid, action, *, command=None, client=None, token=None, **args):
        self.sequence += 1
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=uid)
            c.token_text = token
            c.raw_request_data = dict(team_duty_protocol=1, team_duty_assets=2) if client is None else client
            raw = dict(event_id=self.policy.event_id, commandNum=command or self.sequence, timeStamp=1100, **args)
            return (await duty.dispatch(c, action, raw)).root

    async def test_native_followup_inherits_only_verified_login_capability(self):
        markerless = dict(module="duty", action="allUserMission")
        with self.assertRaises(idol.error.IdolError):
            await self.call(1, "allUserMission", client=markerless, token="login-one")
        await self.call(1, "dutyInfo", token="login-one")
        expected = await self.call(1, "allUserMission", token="login-one")
        self.assertEqual(expected, await self.call(1, "allUserMission", client=markerless, token="login-one"))
        for uid, token, client in (
            (1, "login-two", markerless),
            (2, "login-one", markerless),
            (1, "login-one", dict(team_duty_protocol=0)),
            (1, "login-one", dict(team_duty_protocol=True)),
            (1, "login-one", "invalid-json"),
        ):
            with self.assertRaises(idol.error.IdolError):
                await self.call(uid, "allUserMission", client=client, token=token)
        restored = await self.call(1, "dutyInfo", client=[dict(module="duty", action="dutyInfo")], token="login-one")
        self.assertEqual(restored["base_info"]["asset_bgm_id"], duty.configuration()["presentation"]["asset_bgm_id"])

    async def test_song_revision_gate_rejects_old_direct_and_cached_clients(self):
        await self.call(1, "dutyInfo", token="old-login")
        duty.configuration()["minimum_song_asset_revision"] = 4
        for client in (
            {},
            dict(team_duty_protocol=1, team_duty_assets=3),
            dict(team_duty_protocol=1, team_duty_assets=True),
        ):
            with self.assertRaises(idol.error.IdolError):
                await self.call(1, "dutyInfo", token="old-login", client=client)
        await self.call(1, "dutyInfo", token="updated-login", client=dict(team_duty_protocol=1, team_duty_assets=4))
        self.assertTrue(await self.call(1, "dutyInfo", token="updated-login", client={}))

    async def test_public_40_second_wire_and_markerless_poll_do_not_loop(self):
        joined = await self.call(1, "matching", difficulty=6, lp_factor=1, token="matching-login")
        rid = joined["room_id"]
        initial = await self.call(1, "startWait", room_id=rid, deck_id=1, token="matching-login")
        self.assertEqual(initial["start_wait_time"], 40)
        for second in (34, 35, 36, 39, 40, 41):
            self.now = 1100 + second
            poll = await self.call(1, "endWait", room_id=rid, token="matching-login", client={})
            self.assertEqual(poll["start_wait_time"], max(40 - second, 0))
            self.assertEqual(poll["start_flag"], second >= 40)
            self.assertEqual(poll["player_num"], 4 if second >= 35 else 1)
        fallback = await self.call(1, "startWait", room_id=rid, deck_id=1, token="matching-login", client={})
        self.assertTrue(fallback["start_flag"])

    async def account(self, uid=1):
        async with self.sessions() as s:
            row = await s.get(main.User, uid)
            return {column.name: getattr(row, column.name) for column in main.User.__table__.columns}

    async def balance(self, uid=1):
        async with self.sessions() as s:
            return sm.user.get_current_energy(await s.get(main.User, uid), self.now)

    async def set_balance(self, value, uid=1):
        async with self.sessions.begin() as s:
            u = await s.get(main.User, uid)
            u.energy_full_time = (
                self.now + max(300 - value, 0) * sm.user.game_mater.GAME_SETTING.live_energy_recoverly_time
            )
            u.over_max_energy = value if value > 300 else 0

    async def count(self, table):
        async with self.sessions() as s:
            return (await s.execute(sqlalchemy.select(sqlalchemy.func.count()).select_from(table))).scalar_one()

    async def test_native_costs_and_single_public_charge_under_retries(self):
        info = await self.call(1, "dutyInfo")
        self.assertEqual([x["capital_value"] for x in info["difficulty_list"]], [5, 10, 15, 25, 25])
        before = await self.account()
        result = await asyncio.gather(
            *[self.call(1, "matching", command=900, difficulty=6, lp_factor=2) for _ in range(4)]
        )
        self.assertEqual(len({r["room_id"] for r in result}), 1)
        self.assertEqual(await self.balance(), 250)
        self.assertEqual(await self.count(db.seat), 1)
        self.assertEqual(await self.count(db.request), 1)
        # A new request number while already in the same room is also a retry.
        await self.call(1, "matching", difficulty=6, lp_factor=2)
        self.assertEqual(await self.balance(), 250)
        after = await self.account()
        for key in before:
            if key not in ("energy_full_time", "update_date"):
                self.assertEqual(before[key], after[key], key)

    async def test_insufficient_lp_rolls_back_room_and_allows_exact_balance_retry(self):
        await self.set_balance(4)
        with self.assertRaises(idol.error.IdolError) as cm:
            await self.call(1, "matching", command=50, difficulty=1, lp_factor=1)
        self.assertEqual(cm.exception.error_code, 3402)
        for table in (db.room, db.seat, db.request, db.payload, db.active):
            self.assertEqual(await self.count(table), 0)
        self.assertEqual(await self.balance(), 4)
        await self.set_balance(5)
        await self.call(1, "matching", command=50, difficulty=1, lp_factor=1)
        await self.call(1, "matching", command=50, difficulty=1, lp_factor=1)
        self.assertEqual(await self.balance(), 0)

    async def test_overflow_then_normal_lp(self):
        await self.set_balance(108251)
        await self.call(1, "matching", difficulty=6, lp_factor=2)
        self.assertEqual(await self.balance(), 108201)
        await self.set_balance(350, 2)
        await self.call(2, "matching", difficulty=6, lp_factor=4)
        self.assertEqual(await self.balance(2), 250)
        self.assertEqual((await self.account(2))["over_max_energy"], 0)

    async def test_failure_after_debit_rolls_back_debit_and_receipt(self):
        with unittest.mock.patch.object(sm, "profile", side_effect=RuntimeError("interrupted response")):
            with self.assertRaises(RuntimeError):
                await self.call(1, "matching", difficulty=6, lp_factor=2)
        self.assertEqual(await self.balance(), 300)
        self.assertEqual(await self.count(db.payload), 0)
        self.assertEqual(await self.count(db.room), 0)

    async def test_private_waiting_is_free_then_each_player_pays_once(self):
        private = await self.call(1, "privateCreate", difficulty=6, lp_factor=2)
        rid = private["room_id"]
        await self.call(2, "privateJoin", entry_token=private["entry_token"], lp_factor=4)
        self.assertEqual(await self.balance(), 300)
        self.assertEqual(await self.balance(2), 300)
        await self.call(1, "privateMakeMatch", room_id=rid)
        await self.call(1, "privateMakeMatch", room_id=rid)
        self.assertEqual(await self.balance(), 250)
        self.assertEqual(await self.balance(2), 300)
        await self.call(2, "startWait", room_id=rid, deck_id=1)
        self.assertEqual(await self.balance(2), 200)
        await self.call(2, "privateJoinMatch", room_id=rid)
        await self.call(2, "privateJoinMatch", room_id=rid)
        self.assertEqual(await self.balance(2), 200)
        for uid in (1, 2):
            await self.call(uid, "startWait", room_id=rid, deck_id=1)
        self.now += 5
        for uid in (1, 2):
            first = await self.call(uid, "liveStart", room_id=rid)
            self.assertFalse(first["test_free_play"])
            self.assertEqual(first, await self.call(uid, "liveStart", room_id=rid))
        self.assertEqual(await self.balance(), 250)
        self.assertEqual(await self.balance(2), 200)

    async def test_private_close_and_leave_do_not_debit(self):
        private = await self.call(1, "privateCreate", difficulty=6, lp_factor=2)
        rid = private["room_id"]
        await self.call(2, "privateJoin", entry_token=private["entry_token"], lp_factor=4)
        await self.call(2, "privateLeave", room_id=rid)
        await self.call(1, "privateClose", room_id=rid)
        self.assertEqual(await self.balance(), 300)
        self.assertEqual(await self.balance(2), 300)

    async def rejected_private_join(self, uid, token, code, **args):
        before = await self.account(uid)
        counts = [await self.count(table) for table in (db.seat, db.active, db.request, db.payload)]
        with self.assertRaises(idol.error.IdolError) as caught:
            await self.call(uid, "privateJoin", entry_token=token, lp_factor=1, **args)
        data, status, http = core.assemble_response_data(caught.exception)
        self.assertEqual((http, status, data["error_code"]), (200, 200, code))
        self.assertEqual(await self.account(uid), before)
        self.assertEqual([await self.count(table) for table in (db.seat, db.active, db.request, db.payload)], counts)

    async def add_fifth_player(self):
        async with self.sessions.begin() as s:
            s.add(main.User(name="fifth", energy_max=300, energy_full_time=self.now))

    async def test_private_full_rejection_preserves_players_and_allows_retry_elsewhere(self):
        await self.add_fifth_player()
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        for uid in (2, 3, 4):
            await self.call(uid, "privateJoin", command=100 + uid, entry_token=room["entry_token"], lp_factor=1)
        for _ in range(2):
            await self.rejected_private_join(5, room["entry_token"], 3451, command=105)
        replay = await self.call(4, "privateJoin", command=104, entry_token=room["entry_token"], lp_factor=1)
        self.assertEqual(replay["room_id"], room["room_id"])
        for uid in (1, 2, 3, 4):
            await self.call(uid, "privateMakeMatch" if uid == 1 else "privateJoinMatch", room_id=room["room_id"])
            await self.call(uid, "startWait", room_id=room["room_id"], deck_id=1)
            self.assertEqual(await self.balance(uid), 275)
        # Once selection has finished, the old number is unavailable, also recoverably.
        await self.rejected_private_join(5, room["entry_token"], 3450)
        other = await self.call(5, "privateCreate", difficulty=6, lp_factor=1)
        self.assertNotEqual(other["room_id"], room["room_id"])
        self.assertEqual(await self.balance(5), 300)

    async def test_private_missing_invalid_closed_and_expired_are_recoverable(self):
        for token in ("", None, "123", "abcdef", "１２３４５６", "000000"):
            await self.rejected_private_join(2, token, 3450)
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        await self.call(1, "privateClose", room_id=room["room_id"])
        await self.rejected_private_join(2, room["entry_token"], 3450)
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        self.now += self.policy.private_wait
        await self.rejected_private_join(2, room["entry_token"], 3450)

    async def test_private_manual_launch_rejects_late_join_without_restarting(self):
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        await self.call(2, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        await self.call(1, "privateMakeMatch", room_id=room["room_id"])
        await self.rejected_private_join(3, room["entry_token"], 3456)

    async def test_private_host_can_confirm_deck_when_selection_ack_was_missing(self):
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=2)
        rid = room["room_id"]
        for uid in (2, 3, 4):
            await self.call(uid, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        # Full rooms auto-open selection. A real native cached branch can reach
        # startWait without repeating privateJoinMatch for this room.
        for _ in range(2):
            wire = await self.call(1, "startWait", room_id=rid, deck_id=1)
            self.assertEqual(wire["room_id"], rid)
            self.assertEqual(await self.balance(), 250)

    async def test_private_deck_confirmation_rolls_back_new_charge_if_deck_invalid(self):
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=2)
        for uid in (2, 3, 4):
            await self.call(uid, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        with unittest.mock.patch.object(duty, "prepare_deck", side_effect=rooms.DutyError("invalid deck")):
            with self.assertRaises(idol.error.IdolError):
                await self.call(1, "startWait", room_id=room["room_id"], deck_id=1)
        self.assertEqual(await self.balance(), 300)
        async with self.sessions() as s:
            charge = (await s.execute(sqlalchemy.select(db.payload).where(db.payload.c.kind == "lp_charge"))).first()
            self.assertIsNone(charge)
        await self.set_balance(49)
        with self.assertRaises(idol.error.IdolError) as caught:
            await self.call(1, "startWait", room_id=room["room_id"], deck_id=1)
        self.assertEqual(caught.exception.error_code, 3402)
        self.assertEqual(await self.balance(), 49)

    async def test_private_host_offline_does_not_cancel_prepared_guests(self):
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        rid = room["room_id"]
        for uid in (2, 3, 4):
            await self.call(uid, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        for uid in (2, 3, 4):
            await self.call(uid, "privateJoinMatch", room_id=rid)
            await self.call(uid, "startWait", room_id=rid, deck_id=1)
        self.now += self.policy.public_wait
        for uid in (2, 3, 4):
            wire = await self.call(uid, "endWait", room_id=rid)
            self.assertTrue(wire["start_flag"])
            self.assertEqual(wire["player_num"], 4)
            self.assertTrue(await self.call(uid, "liveStart", room_id=rid))
            self.assertEqual(await self.balance(uid), 275)
        self.assertEqual(await self.balance(1), 300)
        for action, args in (("endWait", {}), ("privateJoinMatch", {}), ("startWait", dict(deck_id=1))):
            with self.assertRaises(idol.error.IdolError) as caught:
                await self.call(1, action, room_id=rid, **args)
            data, status, http = core.assemble_response_data(caught.exception)
            self.assertEqual((http, status, data["error_code"]), (200, 600, 3450))
        other = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        self.assertNotEqual(other["room_id"], rid)

    async def test_private_waiting_requires_launch_and_preserves_original_timeout(self):
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        rid = room["room_id"]
        with self.assertRaises(idol.error.IdolError) as caught:
            await self.call(1, "privateMakeMatch", room_id=rid)
        self.assertEqual(core.assemble_response_data(caught.exception)[1:], (600, 200))
        self.assertEqual(caught.exception.error_code, 3452)
        await self.call(2, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        for action, args in (("privateJoinMatch", {}), ("startWait", dict(deck_id=1))):
            with self.assertRaises(idol.error.IdolError) as caught:
                await self.call(2, action, room_id=rid, **args)
            self.assertEqual(caught.exception.http_code, 200)
            self.assertEqual(caught.exception.status_code, 600)
            self.assertEqual(caught.exception.error_code, 3456)
        self.now += self.policy.private_wait - 1
        wire = await self.call(2, "privateStartWait", room_id=rid)
        self.assertFalse(wire["start_flag"])
        self.assertEqual(wire["start_wait_time"], 1)
        self.now += 1
        with self.assertRaises(idol.error.IdolError) as caught:
            await self.call(2, "privateStartWait", room_id=rid)
        self.assertEqual(caught.exception.error_code, 3450)
        self.assertEqual(caught.exception.http_code, 200)
        self.assertEqual(await self.balance(1), 300)
        self.assertEqual(await self.balance(2), 300)

    async def test_private_close_racing_with_auto_selection_is_recoverable(self):
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        rid = room["room_id"]
        for uid in (2, 3, 4):
            await self.call(uid, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        for uid, action, code in ((1, "privateClose", 3453), (2, "privateLeave", 3453), (2, "privateMakeMatch", 3460)):
            with self.assertRaises(idol.error.IdolError) as caught:
                await self.call(uid, action, room_id=rid)
            data, status, http = core.assemble_response_data(caught.exception)
            self.assertEqual((http, status, data["error_code"]), (200, 600, code))
        wire = await self.call(1, "privateStartWait", room_id=rid)
        self.assertTrue(wire["start_flag"])
        self.assertEqual(wire["player_num"], 4)
        self.assertEqual(await self.balance(), 300)

    async def test_private_last_seat_concurrent_join_has_one_recoverable_rejection(self):
        await self.add_fifth_player()
        room = await self.call(1, "privateCreate", difficulty=6, lp_factor=1)
        for uid in (2, 3):
            await self.call(uid, "privateJoin", entry_token=room["entry_token"], lp_factor=1)
        results = await asyncio.gather(
            *[self.call(uid, "privateJoin", entry_token=room["entry_token"], lp_factor=1) for uid in (4, 5)],
            return_exceptions=True,
        )
        failures = [r for r in results if isinstance(r, Exception)]
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], idol.error.IdolError)
        data, status, http = core.assemble_response_data(failures[0])
        self.assertEqual((http, status, data["error_code"]), (200, 200, 3451))
        self.assertEqual(await self.count(db.seat), 4)
        self.assertEqual(await self.count(db.active), 4)
        self.assertEqual(await self.count(db.request), 4)
        for uid in (4, 5):
            self.assertEqual(await self.balance(uid), 300)

    async def test_private_insufficient_balance_after_wait_does_not_launch(self):
        private = await self.call(1, "privateCreate", difficulty=6, lp_factor=2)
        await self.call(2, "privateJoin", entry_token=private["entry_token"], lp_factor=1)
        await self.set_balance(49)
        with self.assertRaises(idol.error.IdolError) as cm:
            await self.call(1, "privateMakeMatch", room_id=private["room_id"])
        self.assertEqual(cm.exception.error_code, 3402)
        async with self.sessions() as s:
            state = (await s.execute(sqlalchemy.select(db.room.c.state))).scalar_one()
            self.assertEqual(state, "private_lobby")
        self.assertEqual(await self.balance(), 49)

    async def test_billing_terms_are_frozen_when_config_changes(self):
        private = await self.call(1, "privateCreate", difficulty=6, lp_factor=2)
        await self.call(2, "privateJoin", entry_token=private["entry_token"], lp_factor=1)
        duty.configuration()["lp_costs"]["6"] = 50
        await self.call(1, "privateMakeMatch", room_id=private["room_id"])
        self.assertEqual(await self.balance(), 250)

    async def test_existing_free_room_is_not_charged_retroactively(self):
        async with idol.BasicSchoolIdolContext() as c:
            view = await rooms.Rooms(c, self.policy).enter(1, 6, 2, "legacy", self.now)
        rid = view["room_id"]
        await self.call(1, "matching", difficulty=6, lp_factor=2)
        await self.call(1, "startWait", room_id=rid, deck_id=1)
        self.now += self.policy.public_wait + self.policy.countdown
        await self.call(1, "startWait", room_id=rid, deck_id=1)
        self.now += self.policy.countdown
        result = await self.call(1, "liveStart", room_id=rid)
        self.assertTrue(result["test_free_play"])
        self.assertEqual(await self.balance(), 300)

    async def test_public_abandon_does_not_refund_or_charge_again(self):
        view = await self.call(1, "matching", difficulty=6, lp_factor=2)
        async with idol.BasicSchoolIdolContext() as c:
            await rooms.Rooms(c, self.policy).abandon(view["room_id"], 1, self.now)
        self.assertEqual(await self.balance(), 250)
        await self.call(1, "matching", difficulty=6, lp_factor=2)
        self.assertEqual(await self.balance(), 200)

    async def test_native_room_status_is_an_object_before_and_after_selection(self):
        host = await self.call(1, "matching", difficulty=6, lp_factor=1)
        await self.call(2, "matching", difficulty=6, lp_factor=1)
        wire = await self.call(1, "startWait", room_id=host["room_id"], deck_id=1)
        self.assertEqual(wire["player_num"], 2)
        selected, waiting = [row["room_user_status"] for row in wire["matching_user"]]
        self.assertEqual(selected, dict(has_selected_deck=True, event_team_duty_base_point=10))
        self.assertEqual(waiting, dict(has_selected_deck=False, event_team_duty_base_point=1))
        self.now += self.policy.public_wait + self.policy.countdown
        wire = await self.call(1, "startWait", room_id=host["room_id"], deck_id=1)
        self.assertEqual(wire["player_num"], 4)
        for row in wire["matching_user"]:
            self.assertIsInstance(row["room_user_status"], dict)
            self.assertTrue(row["room_user_status"]["has_selected_deck"])
            self.assertRegex(row["chat_id"], r"^\d+-\d+$")
