import asyncio
import copy
import gzip
import json
import unittest.mock

import sqlalchemy

import npps4.db.main as main
import npps4.game.live as game_live
import npps4.idol.error as error
import npps4.system.reward_egg as reward_egg

import test_reward_egg


class LiveRetryTest(test_reward_egg.RewardEggTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.migrate()
        self.enterContext(unittest.mock.patch.object(game_live, "settle_live_reward", self.settlement))
        await self.start_run()

    async def start_run(self):
        async with self.sessions.begin() as database:
            database.add(
                main.LiveInProgress(
                    user_id=self.player_id, party_user_id=self.player_id, lp_factor=1, unit_deck_id=1, deck_data=b"{}"
                )
            )

    async def settlement(self, context, request):
        active = await context.db.main.scalar(
            sqlalchemy.select(main.LiveInProgress).where(main.LiveInProgress.user_id == self.player_id)
        )
        if active is None:
            raise error.IdolError(detail="attempt to finish live show without playing", http_code=403)
        player = await context.db.main.get_one(main.User, self.player_id)
        player.game_coin += 100
        await context.db.main.delete(active)
        return reward_egg.WireResponse({"gold": player.game_coin, "event_info": {"event_id": 7}})

    async def assert_gold(self, expected):
        async with self.sessions() as database:
            self.assertEqual((await database.get_one(main.User, self.player_id)).game_coin, expected)

    def bodies(self):
        first = self.live_body(command="login-key.10.18")
        retry = first | {"timeStamp": 46, "commandNum": "login-key.46.19"}
        return first, retry

    async def test_replay_marker_is_not_stored_or_added_to_fresh_award(self):
        first, _ = self.bodies()
        original = (await self.post("live/reward", first)).json()["response_data"]
        self.assertNotIn("sif_live_receipt_replay", original)
        replay = (await self.post("live/reward", first)).json()["response_data"]
        self.assertEqual(replay, original | {"sif_live_receipt_replay": True})
        async with self.sessions() as database:
            receipts = (await database.scalars(sqlalchemy.select(main.DestinyRewardEggReceipt))).all()
            for receipt in receipts:
                saved = json.loads(receipt.response)
                self.assertNotIn("sif_live_receipt_replay", saved)
                if receipt.action == "live_retry":
                    self.assertEqual(saved["response"], original)
                else:
                    self.assertEqual(saved, original)
        await self.assert_gold(100)

    async def test_changed_native_identity_replays_persisted_response(self):
        first, retry = self.bodies()
        expected = await self.post("live/reward", first)
        actual = await self.post("live/reward", retry)
        self.assertEqual(actual.status_code, 200)
        self.assertEqual(
            actual.json()["response_data"], expected.json()["response_data"] | {"sif_live_receipt_replay": True}
        )
        await self.assert_gold(100)

    async def test_concurrent_new_command_retry_pays_once(self):
        first, retry = self.bodies()
        a, b = await asyncio.gather(self.post("live/reward", first), self.post("live/reward", retry))
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(
            a.json()["response_data"] | {"sif_live_receipt_replay": True},
            b.json()["response_data"] | {"sif_live_receipt_replay": True},
        )
        self.assertEqual(sum(r.json()["response_data"].get("sif_live_receipt_replay", False) for r in (a, b)), 1)
        await self.assert_gold(100)

    async def test_modified_gameplay_is_not_replayed(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        for field, value in [
            ("score_smile", 101),
            ("live_difficulty_id", 9),
            ("max_combo", 2),
            ("is_training", True),
            ("precise_score_log", {"random_seed": 3}),
        ]:
            result = await self.post("live/reward", retry | {field: value})
            self.assertEqual(result.status_code, 403, field)
        await self.assert_gold(100)

    async def test_new_live_can_have_identical_result(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        await self.start_run()
        result = await self.post("live/reward", retry)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["response_data"]["gold"], 200)
        self.assertNotIn("sif_live_receipt_replay", result.json()["response_data"])
        await self.assert_gold(200)

    async def test_exact_old_retry_does_not_consume_new_live(self):
        first, _ = self.bodies()
        await self.post("live/reward", first)
        await self.start_run()
        await self.post("live/reward", first)
        async with self.sessions() as database:
            self.assertIsNotNone(await database.scalar(sqlalchemy.select(main.LiveInProgress)))
        await self.assert_gold(100)

    async def test_latest_receipt_expires(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        self.clock.return_value += 901
        self.assertEqual((await self.post("live/reward", retry)).status_code, 403)
        await self.assert_gold(100)

    async def test_previous_game_does_not_replace_latest_result(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        await self.start_run()
        await self.post("live/reward", retry | {"score_smile": 102})
        old_retry = retry | {"timeStamp": 47, "commandNum": "login-key.47.20"}
        self.assertEqual((await self.post("live/reward", old_retry)).status_code, 403)
        await self.assert_gold(200)

    async def test_receipts_are_scoped_to_player(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        async with self.sessions.begin() as database:
            other = main.User()
            database.add(other)
            await database.flush()
            self.player_id = other.id
        self.assertEqual((await self.post("live/reward", retry)).status_code, 403)
        await self.assert_gold(0)

    async def test_numbered_batch_can_replay_direct_request(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        result = await self.post(
            "api", {"1": retry | {"module": "live", "action": "reward"}, "score_match_protocol": 1}
        )
        self.assertEqual(result.json()["response_data"][0]["result"]["gold"], 100)
        await self.assert_gold(100)

    async def test_failure_rolls_back_reward_and_retry_receipt(self):
        async def fail(context, request):
            await self.settlement(context, request)
            await context.db.main.flush()
            raise error.IdolError(detail="injected failure", http_code=409)

        first, retry = self.bodies()
        with unittest.mock.patch.object(game_live, "settle_live_reward", fail):
            self.assertEqual((await self.post("live/reward", first)).status_code, 409)
        await self.assert_gold(0)
        async with self.sessions() as database:
            self.assertIsNone(
                await database.get(main.DestinyRewardEggReceipt, (self.player_id, "live_retry", "latest"))
            )
        self.assertEqual((await self.post("live/reward", retry)).status_code, 200)
        await self.assert_gold(100)

    async def remove_new_retry_record(self) -> None:
        """Simulate a database written by the pre-retry-fix server."""
        async with self.sessions.begin() as database:
            await database.execute(
                sqlalchemy.delete(main.DestinyRewardEggReceipt).where(
                    main.DestinyRewardEggReceipt.user_id == self.player_id,
                    main.DestinyRewardEggReceipt.action == "live_retry",
                )
            )

    async def test_pre_upgrade_result_recovers_after_relogin_without_granting(self):
        first, retry = self.bodies()
        expected = await self.post("live/reward", first)
        await self.remove_new_retry_record()
        self.clock.return_value += 3600
        retry |= {"timeStamp": 3610, "commandNum": "new-login-key.3610.1"}
        with unittest.mock.patch.object(
            game_live, "settle_live_reward", side_effect=AssertionError("must not settle again")
        ):
            result = await self.post("live/reward", retry)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.json()["response_data"], expected.json()["response_data"] | {"sif_live_receipt_replay": True}
        )
        await self.assert_gold(100)
        # The recovered response is now persisted under the fresh native request identity too.
        self.assertEqual(
            (await self.post("live/reward", retry)).json()["response_data"],
            expected.json()["response_data"] | {"sif_live_receipt_replay": True},
        )
        async with self.sessions() as database:
            self.assertIsNotNone(
                await database.get(main.DestinyRewardEggReceipt, (self.player_id, "live", "3610:new-login-key.3610.1"))
            )

    async def test_pre_upgrade_changed_payload_is_rejected(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        await self.remove_new_retry_record()
        for field, value in [
            ("score_smile", 101),
            ("live_difficulty_id", 9),
            ("precise_score_log", {"random_seed": 2}),
        ]:
            self.assertEqual((await self.post("live/reward", retry | {field: value})).status_code, 403)
        await self.assert_gold(100)

    async def test_pre_upgrade_recovery_is_concurrent_and_user_scoped(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        await self.remove_new_retry_record()
        a, b = await asyncio.gather(
            self.post("live/reward", retry),
            self.post("live/reward", retry | {"timeStamp": 47, "commandNum": "login-key.47.20"}),
        )
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        await self.assert_gold(100)
        async with self.sessions.begin() as database:
            other = main.User()
            database.add(other)
            await database.flush()
            self.player_id = other.id
        self.assertEqual((await self.post("live/reward", retry)).status_code, 403)
        await self.assert_gold(0)

    async def test_pre_upgrade_recovery_does_not_replace_a_new_active_live(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        await self.remove_new_retry_record()
        await self.start_run()
        self.assertEqual((await self.post("live/reward", retry)).json()["response_data"]["gold"], 200)
        await self.assert_gold(200)

    async def test_pre_upgrade_only_latest_live_receipt_is_recoverable(self):
        first, retry = self.bodies()
        await self.post("live/reward", first)
        await self.start_run()
        await self.post("live/reward", retry | {"score_smile": 102})
        await self.remove_new_retry_record()
        self.assertEqual(
            (await self.post("live/reward", retry | {"timeStamp": 48, "commandNum": "login-key.48.21"})).status_code,
            403,
        )
        await self.assert_gold(200)

    async def test_pre_upgrade_integer_command_and_native_batch(self):
        first = self.live_body(command=1) | {"module": "live", "action": "reward"}
        await self.post("live/reward", first)
        await self.remove_new_retry_record()
        retry = first | {"timeStamp": 50, "commandNum": "new-login.50.1"}
        result = await self.post("api", {"1": retry, "score_match_protocol": 1})
        self.assertEqual(result.json()["response_data"][0]["result"]["gold"], 100)
        await self.assert_gold(100)

    def native_resume_bodies(self):
        first, retry = self.bodies()
        first |= {"module": "live", "action": "reward", "mgd": 1, "score_match_protocol": 1}
        first["precise_score_log"] = {
            "random_seed": 1794643000,
            "is_skill_on": True,
            "is_log_on": True,
            "live_setting": {"precise_score_auto_update_flag": True},
            "precise_list": [{"timing": 1234.5, "tap": 1240.0}],
            "score_log": [30, 70],
            "trigger_log": [{"position": 1, "activation_rate": 50}],
        }
        retry = copy.deepcopy(first) | {
            "timeStamp": 3610,
            "commandNum": "new-login.3610.1",
            "mgd": 2,
            "score_smile": 135,
        }
        retry["precise_score_log"]["score_log"] = [30, 50, 55]
        retry["precise_score_log"]["trigger_log"] = []
        return first, retry

    async def store_native_replay(self, first):
        stored = copy.deepcopy(first["precise_score_log"]) | {"max_combo": 1, "deck_info": {"unit_deck_id": 1}}
        async with self.sessions.begin() as database:
            database.add(
                main.LiveReplay(
                    user_id=self.player_id,
                    live_difficulty_id=first["live_difficulty_id"],
                    use_skill=True,
                    timestamp=15,
                    notes_crc32=123,
                    notes_sha256=b"x" * 32,
                    precise_log=gzip.compress(json.dumps(stored).encode()),
                )
            )

    async def test_native_recomputed_result_returns_original_without_granting(self):
        first, retry = self.native_resume_bodies()
        expected = await self.post("live/reward", first)
        self.clock.return_value += 3600
        with unittest.mock.patch.object(
            game_live, "settle_live_reward", side_effect=AssertionError("no new settlement")
        ):
            result = await self.post("live/reward", retry)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.json()["response_data"], expected.json()["response_data"] | {"sif_live_receipt_replay": True}
        )
        await self.assert_gold(100)

    async def test_legacy_native_resume_proves_original_hash_with_saved_replay(self):
        first, retry = self.native_resume_bodies()
        expected = await self.post("live/reward", first)
        await self.remove_new_retry_record()
        await self.store_native_replay(first)
        with unittest.mock.patch.object(
            game_live, "settle_live_reward", side_effect=AssertionError("no new settlement")
        ):
            result = await self.post("live/reward", retry)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.json()["response_data"], expected.json()["response_data"] | {"sif_live_receipt_replay": True}
        )
        await self.assert_gold(100)

    async def test_native_resume_rejects_changed_input_and_legacy_hash(self):
        first, retry = self.native_resume_bodies()
        await self.post("live/reward", first)
        await self.store_native_replay(first)
        for legacy in (False, True):
            if legacy:
                await self.remove_new_retry_record()
            for field, value in (("random_seed", 99), ("precise_list", [{"timing": 1234.5, "tap": 1250.0}])):
                changed = copy.deepcopy(retry)
                changed["precise_score_log"][field] = value
                self.assertEqual((await self.post("live/reward", changed)).status_code, 403)
            self.assertEqual((await self.post("live/reward", retry | {"live_difficulty_id": 9})).status_code, 403)
        async with self.sessions.begin() as database:
            receipt = await database.get_one(
                main.DestinyRewardEggReceipt, (self.player_id, "live", "10:login-key.10.18")
            )
            receipt.payload_hash = "0" * 64
        self.assertEqual((await self.post("live/reward", retry)).status_code, 403)
        await self.assert_gold(100)

    async def test_first_retry_patch_receipt_upgrades_to_native_resume(self):
        first, retry = self.native_resume_bodies()
        expected = await self.post("live/reward", first)
        await self.store_native_replay(first)
        async with self.sessions.begin() as database:
            receipt = await database.get_one(main.DestinyRewardEggReceipt, (self.player_id, "live_retry", "latest"))
            saved = json.loads(receipt.response)
            del saved["resume_digest"]
            receipt.response = json.dumps(saved)
        self.clock.return_value += 3600
        result = await self.post("live/reward", retry)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.json()["response_data"], expected.json()["response_data"] | {"sif_live_receipt_replay": True}
        )
        await self.assert_gold(100)
        async with self.sessions() as database:
            receipt = await database.get_one(main.DestinyRewardEggReceipt, (self.player_id, "live_retry", "latest"))
            self.assertIsNotNone(json.loads(receipt.response)["resume_digest"])

    async def test_native_resume_keeps_new_live_and_concurrent_retries_safe(self):
        first, retry = self.native_resume_bodies()
        await self.post("live/reward", first)
        a, b = await asyncio.gather(
            self.post("live/reward", retry), self.post("live/reward", retry | {"commandNum": "another"})
        )
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        await self.assert_gold(100)
        await self.start_run()
        self.assertEqual((await self.post("live/reward", retry)).json()["response_data"]["gold"], 200)
        await self.assert_gold(200)


# Reuse the fixture only; its inherited feature tests run separately in test_reward_egg.py.
for name in vars(test_reward_egg.RewardEggTest):
    if name.startswith("test_") and name not in vars(LiveRetryTest):
        setattr(LiveRetryTest, name, None)
