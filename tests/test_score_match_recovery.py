import json
import types
import unittest
import unittest.mock

import npps4.idol as idol
import npps4.system.score_match as sm
import tests.test_score_match as existing
import tests.test_score_match_scoring as fixtures


class RecoveryTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = existing.ScoreMatchTest.asyncSetUp
    make_room = fixtures.ScoringRoomTest.make_room
    mock_rewards = fixtures.ScoringRoomTest.mock_rewards
    request = fixtures.ScoringRoomTest.request

    async def test_login_skips_unsafe_ui_and_keeps_receipt_and_rewards_once(self) -> None:
        self.mock_rewards()
        for completed in (False, True):
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                submitted = self.request(1).model_dump(exclude={"chat_id", "seed", "key"})
                room = await self.make_room(c, [dict(submitted, is_suspended=False) if completed else None])
                await sm.remember_recovery(c, room["id"])
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                with unittest.mock.patch.object(sm.user, "sub_energy") as charge:
                    self.assertEqual((await sm.recover_login(c, sm.RecoverRequest())).root, dict(pending=False))
                    charge.assert_not_called()
                seat = (await sm.seats(c, room["id"]))[0]
                self.assertTrue(seat["receipt"])
                self.assertEqual(json.loads(seat["submission"])["is_suspended"], not completed)
                progress = await sm.progress(c, 1, self.rule)
                self.assertEqual(progress["points"], 446 if completed else 91)
                self.assertIsNone((await sm.sql(c, "SELECT room_id FROM sif006_active WHERE user_id=1")).scalar())
                grants = self.grant.await_count
                basic = self.basic.await_count
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                self.assertEqual((await sm.recover_login(c, sm.RecoverRequest())).root, dict(pending=False))
                self.assertEqual(await sm.progress(c, 1, self.rule), progress)
                self.assertEqual((await sm.seats(c, room["id"]))[0]["receipt"], seat["receipt"])
                self.assertEqual(self.grant.await_count, grants)
                self.assertEqual(self.basic.await_count, basic)

    async def test_login_waits_for_other_player_before_acknowledging(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            room = await self.make_room(c, [None, None])
            await sm.remember_recovery(c, room["id"])
            result = (await sm.recover_login(c, sm.RecoverRequest())).root
            self.assertTrue(result["pending"])
            self.assertFalse(result["ready"])
            self.assertEqual((await sm.getroom(c, room["id"]))["state"], "playing")
            self.assertTrue(
                (
                    await sm.sql(c, "SELECT response FROM sif006_request WHERE request_key=:k", k=sm.RECOVERY_KEY)
                ).scalar()
            )
            c.token = types.SimpleNamespace(user_id=2)
            await sm.live_end(c, self.request(room["id"]))
            other = await sm.progress(c, 2, self.rule)
            c.token = types.SimpleNamespace(user_id=1)
            self.assertEqual((await sm.recover_login(c, sm.RecoverRequest())).root, dict(pending=False))
            self.assertEqual(await sm.progress(c, 2, self.rule), other)

    async def test_paid_entry_retry_quit_and_new_difficulty_charge_once_each(self) -> None:
        self.mock_rewards()
        current = types.SimpleNamespace(id=1, energy_max=300, over_max_energy=0, energy_full_time=sm.now())
        self.enterContext(unittest.mock.patch.object(sm.util, "time", return_value=sm.now()))
        for name in ("get_current", "get"):
            self.enterContext(
                unittest.mock.patch.object(sm.user, name, new=unittest.mock.AsyncMock(return_value=current))
            )
        self.enterContext(
            unittest.mock.patch.object(sm.live, "get_live_in_progress", new=unittest.mock.AsyncMock(return_value=None))
        )
        self.enterContext(
            unittest.mock.patch.object(sm.live, "get_live_setting", new=unittest.mock.AsyncMock(return_value={}))
        )
        self.enterContext(
            unittest.mock.patch.object(
                sm.live,
                "get_live_info",
                new=unittest.mock.AsyncMock(return_value=sm.Wire(dict(notes_list=[dict(timing_sec=1)] * 10))),
            )
        )
        self.enterContext(
            unittest.mock.patch.object(
                sm, "profile", new=unittest.mock.AsyncMock(return_value=dict(user_info=dict(user_id=1)))
            )
        )
        self.enterContext(unittest.mock.patch.object(sm, "cheer", new=unittest.mock.AsyncMock(return_value=(110, []))))
        charge = self.enterContext(unittest.mock.patch.object(sm.user, "sub_energy", wraps=sm.user.sub_energy))
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            c.raw_request_data = dict(commandNum=1, timeStamp=1)
            request = sm.MatchRequest(event_id=self.rule["event_id"], difficulty=4, lp_factor=4)
            first = (await sm.matching(c, request)).root
            self.assertEqual(sm.user.get_current_energy(current), 200)
            self.assertEqual((await sm.matching(c, request)).root, first)
            self.assertEqual(charge.call_count, 1)
            recovered = (await sm.recover(c, sm.RecoverRequest())).root
            self.assertTrue(recovered["ready"])
            self.assertEqual(sm.user.get_current_energy(current), 200)
            await sm.recover(c, sm.RecoverRequest(acknowledge_room_id=first["event_battle_room_id"]))
            c.raw_request_data = dict(commandNum=2, timeStamp=2)
            second = (
                await sm.matching(c, sm.MatchRequest(event_id=self.rule["event_id"], difficulty=1, lp_factor=1))
            ).root
            self.assertNotEqual(second["event_battle_room_id"], first["event_battle_room_id"])
            self.assertEqual(sm.user.get_current_energy(current), 195)
            self.assertEqual(charge.call_count, 2)
            # A delayed acknowledgement from the previous room cannot erase
            # this newly paid entry's recovery record.
            await sm.acknowledge_recovery(c, first["event_battle_room_id"])
            saved = (
                await sm.sql(c, "SELECT response FROM sif006_request WHERE request_key=:k", k=sm.RECOVERY_KEY)
            ).scalar()
            self.assertEqual(json.loads(saved)["room_id"], second["event_battle_room_id"])

    async def test_failed_cheer_all_factors_and_receipt_retry(self) -> None:
        self.mock_rewards()
        for factor in (1, 2, 3, 4):
            for percent in (100, 110, 150, 200):
                async with idol.BasicSchoolIdolContext() as c:
                    c.token = types.SimpleNamespace(user_id=1)
                    room = await self.make_room(c, [None])
                    await sm.sql(
                        c,
                        "UPDATE sif006_seat SET factor=:f,cheer_percent=:p WHERE room_id=:r",
                        f=factor,
                        p=percent,
                        r=room["id"],
                    )
                    request = self.request(room["id"], failed=True)
                    await sm.gameover(c, request)
                    first = (await sm.end_room(c, request)).root
                    pt = first["event_info"]["event_point_info"]
                    self.assertEqual(pt["base_event_point"], 91 * factor)
                    self.assertEqual(pt["event_point"], (91 * factor * percent + 50) // 100)
                    self.assertEqual(pt["event_yell_rate"], percent / 100)
                    before = await sm.progress(c, 1, self.rule)
                    await sm.gameover(c, request)
                    self.assertEqual((await sm.end_room(c, request)).root, first)
                    self.assertEqual(await sm.progress(c, 1, self.rule), before)
        self.basic.assert_not_awaited()

    async def test_matching_and_live_quit_recover_once_across_transactions(self) -> None:
        self.mock_rewards()
        for started in (False, True):
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                room = await self.make_room(c, [None])
                rid = room["id"]
                await sm.remember_recovery(c, rid)
                await sm.sql(
                    c,
                    "UPDATE sif006_seat SET factor=4,cheer_percent=110,started_at=:t,deck_json=:d WHERE room_id=:r",
                    r=rid,
                    t=sm.now() - 1 if started else None,
                    d=sm.dump(dict(deck_id=3, stats={})) if started else None,
                )
                if not started:
                    await sm.sql(
                        c,
                        "UPDATE sif006_room SET state='waiting',ready_deadline=:t WHERE id=:r",
                        r=rid,
                        t=sm.now() + 20,
                    )
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                with unittest.mock.patch.object(sm.user, "sub_energy") as charge:
                    out = (await sm.recover(c, sm.RecoverRequest())).root
                    self.assertTrue(out["ready"])
                    self.assertEqual(out["deck_id"], 3 if started else 0)
                    self.assertEqual(out["receipt"]["event_info"]["event_point_info"]["event_point"], 400)
                    self.assertEqual(out["receipt"]["matching_user"][-1]["result"]["battle_rank"], 4)
                    self.assertIsNone((await sm.sql(c, "SELECT room_id FROM sif006_active WHERE user_id=1")).scalar())
                    before = await sm.progress(c, 1, self.rule)
                    self.assertEqual((await sm.recover(c, sm.RecoverRequest())).root, out)
                    self.assertEqual(await sm.progress(c, 1, self.rule), before)
                    charge.assert_not_called()
            async with idol.BasicSchoolIdolContext() as c:
                c.token = types.SimpleNamespace(user_id=1)
                self.assertTrue((await sm.recover(c, sm.RecoverRequest())).root["pending"])
                await sm.recover(c, sm.RecoverRequest(acknowledge_room_id=rid))
                self.assertFalse((await sm.recover(c, sm.RecoverRequest())).root["pending"])
                self.assertFalse((await sm.recover(c, sm.RecoverRequest(acknowledge_room_id=rid))).root["pending"])

    async def test_recovery_does_not_end_other_human_matching_or_live(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            room = await self.make_room(c, [None, None])
            await sm.sql(c, "UPDATE sif006_seat SET started_at=NULL WHERE room_id=:r", r=room["id"])
            await sm.sql(
                c, "UPDATE sif006_room SET state='waiting',ready_deadline=:t WHERE id=:r", r=room["id"], t=sm.now() + 20
            )
            out = (await sm.recover(c, sm.RecoverRequest())).root
            self.assertFalse(out["ready"])
            unchanged = await sm.getroom(c, room["id"])
            self.assertEqual(unchanged["state"], "waiting")
            self.assertEqual(unchanged["end_deadline"], room["end_deadline"])
            with self.assertRaises(idol.error.IdolError):
                await sm.recover(c, sm.RecoverRequest(acknowledge_room_id=room["id"]))
            await sm.sql(c, "UPDATE sif006_room SET state='playing' WHERE id=:r", r=room["id"])
            await sm.sql(
                c, "UPDATE sif006_seat SET started_at=:t WHERE room_id=:r AND user_id=2", r=room["id"], t=sm.now() - 50
            )
            c.token = types.SimpleNamespace(user_id=2)
            await sm.live_end(c, self.request(room["id"]))
            normal = (await sm.end_room(c, self.request(room["id"]))).root
            self.assertFalse(normal.get("is_suspended", False))
            c.token = types.SimpleNamespace(user_id=1)
            self.assertTrue((await sm.recover(c, sm.RecoverRequest())).root["ready"])

    async def test_worker_finalizes_before_login_and_success_is_not_replaced(self) -> None:
        self.mock_rewards()
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            room = await self.make_room(c, [None, None], deadline=sm.now() - 1)
            await sm.remember_recovery(c, room["id"])
            await sm.advance(c, room)
            other = await sm.progress(c, 2, self.rule)
            out = (await sm.recover(c, sm.RecoverRequest())).root
            self.assertEqual(out["receipt"]["event_info"]["event_point_info"]["event_point"], 91)
            self.assertEqual(await sm.progress(c, 2, self.rule), other)
            before = await sm.progress(c, 1, self.rule)
            await sm.recover(c, sm.RecoverRequest())
            self.assertEqual(await sm.progress(c, 1, self.rule), before)
            await sm.recover(c, sm.RecoverRequest(acknowledge_room_id=room["id"]))
            done = self.request(1).model_dump(exclude={"chat_id", "seed", "key"}) | dict(is_suspended=False)
            room = await self.make_room(c, [done])
            await sm.remember_recovery(c, room["id"])
            out = (await sm.recover(c, sm.RecoverRequest())).root
            self.assertTrue(out["ready"])
            self.assertFalse(out["is_suspended"])
            self.assertEqual(out["receipt"]["event_info"]["event_point_info"]["event_point"], 446)

    async def test_insufficient_lp_uses_native_error_and_does_not_create_paid_entry(self) -> None:
        current = types.SimpleNamespace(id=1)
        self.enterContext(
            unittest.mock.patch.object(sm.user, "get_current", new=unittest.mock.AsyncMock(return_value=current))
        )
        self.enterContext(
            unittest.mock.patch.object(sm.live, "get_live_in_progress", new=unittest.mock.AsyncMock(return_value=None))
        )
        self.enterContext(unittest.mock.patch.object(sm.user, "has_energy", return_value=False))
        charge = self.enterContext(unittest.mock.patch.object(sm.user, "sub_energy"))
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=1)
            c.raw_request_data = dict(commandNum=1, timeStamp=1)
            with self.assertRaises(idol.error.IdolError) as raised:
                await sm.matching(c, sm.MatchRequest(event_id=self.rule["event_id"], difficulty=4, lp_factor=4))
            self.assertEqual(
                (raised.exception.error_code, raised.exception.status_code, raised.exception.http_code),
                (3402, 600, 200),
            )
            self.assertEqual((await sm.sql(c, "SELECT count(*) FROM sif006_seat")).scalar(), 0)
            self.assertEqual((await sm.sql(c, "SELECT count(*) FROM sif006_request")).scalar(), 0)
            charge.assert_not_called()


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()
