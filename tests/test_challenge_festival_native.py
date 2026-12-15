"""Native endpoint/engine integration with isolated synthetic account boundaries."""

import types
import unittest
import unittest.mock

from npps4.game import challenge
from npps4.system.challenge_festival import transport
from npps4.system.events import delivery
from npps4.system.events import schedule
from tests import test_challenge_festival as fixture


class Gateway(fixture.Gateway):
    async def debit(self, uid, lp, coin, now):
        result = await super().debit(uid, lp, coin, now)
        info = dict(energy_full_time=now, over_max_energy=0, game_coin=1000)
        return dict(result, before_user_info=info, after_user_info=info)

    async def verify_songs(self, songs):
        note = dict(timing_sec=1.0, notes_attribute=1, notes_level=1, effect=1, effect_value=1.0, position=1)
        return {str(s["live_setting_id"]): [note] * s["notes"] for s in songs}

    async def live_clear(self, uid, current, result, bond):
        return dict(bond=bond, before_user_info={}, after_user_info={}, daily={})

    async def settle(self, uid, rounds, failed):
        data = await super().settle(uid, rounds, failed)
        return dict(data, before_user_info={}, after_user_info={}, levels=[])


class NativeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.ChallengeFestivalTests.asyncSetUp
    asyncTearDown = fixture.ChallengeFestivalTests.asyncTearDown
    balances = fixture.ChallengeFestivalTests.balances

    def context(self, db):
        return types.SimpleNamespace(
            db=types.SimpleNamespace(main=db),
            token=types.SimpleNamespace(user_id=1),
            token_text="synthetic-login",
            raw_request_data={"cf_assets": self.event.revision},
        )

    async def invoke(self, name, request):
        async with self.sessions.begin() as db:
            context = self.context(db)
            with unittest.mock.patch.object(
                challenge.catalog, "events", return_value={self.event.event_id: self.event}
            ), unittest.mock.patch.object(challenge.util, "time", return_value=1500), unittest.mock.patch.object(
                challenge.gateway, "NPPSGateway", side_effect=lambda c: Gateway(c.db.main)
            ), unittest.mock.patch.object(
                challenge.festival, "bond_page", new=unittest.mock.AsyncMock(return_value={"unit_list": []})
            ), unittest.mock.patch.object(
                challenge.shared_native, "preview_rewards", new=unittest.mock.AsyncMock(return_value=[])
            ):
                response = (
                    await getattr(challenge, name)(context, request)
                    if request is not None
                    else await challenge.info(context)
                )
                return response.root

    def bound(self, view, key):
        return dict(
            event_id=self.event.event_id,
            cf_operation_id=key,
            cf_session_id=view["cf_session_id"],
            cf_round=view["cf_round"],
        )

    async def test_native_five_rounds_and_final_reward_shape(self):
        info = await self.invoke("info", None)
        self.assertFalse(info["challenge_status"]["should_proceed"])
        view = await self.invoke(
            "initialize", transport.Init(event_id=self.event.event_id, cf_operation_id="init", course_id=4)
        )
        for i in range(1, 6):
            payload = self.bound(view, "start:" + str(i))
            start = await self.invoke(
                "proceed", transport.Proceed(**payload, unit_deck_id=1, event_challenge_item_ids=[], lp_factor=1)
            )
            song = start["live_list"][0]["live_info"]
            self.assertEqual(len(song["notes_list"]), 10)
            self.assertIn("bonus_list", start["live_list"][0])
            request = transport.Checkpoint(
                **(payload | dict(cf_operation_id="clear:" + str(i))),
                live_difficulty_id=song["live_difficulty_id"],
                score_smile=100,
                score_cute=0,
                score_cool=0,
                max_combo=10,
                perfect_cnt=10,
                great_cnt=0,
                good_cnt=0,
                bad_cnt=0,
                miss_cnt=0,
                last_hp=9,
                skill_count=0
            )
            view = await self.invoke("checkpoint", request)
            result = view["challenge_result"]
            self.assertEqual(result["rank"], 1)
            self.assertEqual(
                set(result["reward_info"]["reward_rarity_list"]), {"live_clear", "live_score", "live_combo"}
            )
            self.assertEqual(view["can_proceed"], i < 5)
        self.assertTrue((await self.invoke("info", None))["challenge_status"]["should_finalize"])
        result = await self.invoke("finalize", transport.Bound(**self.bound(view, "finish")))
        self.assertEqual(result["base_reward_info"]["player_exp"], 515)
        self.assertTrue(result["cf_terminal"])
        self.assertEqual(len(result["challenge_result"]["live_info"]), 1)

        # Reopen SQLite after settlement and refresh without any revision marker.
        await self.dbengine.dispose()
        rule = self.event
        event = schedule.Event(
            schedule.EventType.CHALLENGE_FESTIVAL,
            rule.event_id,
            rule.instance_key,
            schedule.Window(rule.start_at, rule.start_at, rule.end_at, rule.settle_until, rule.close_at),
            rule,
        )
        async with self.sessions.begin() as db:
            context = self.context(db)
            context.raw_request_data = {}
            with (
                unittest.mock.patch.object(schedule, "current", return_value=schedule.EventScheduler([event])),
                unittest.mock.patch.object(challenge.util, "time", return_value=1620),
            ):
                [listing] = await delivery.listings(context)
                info = await challenge.info(context)
            self.assertEqual(info.root["base_info"]["event_id"], rule.event_id)
            self.assertGreater(info.root["base_info"]["event_point"], 0)
            for home in (True, False):
                banner = listing.banner(home=home)
                self.assertEqual(banner["target_id"], listing.descriptor["event_id"])
                self.assertEqual(banner["asset_path"], rule.banner_asset)

    async def test_cancel_resume_retires_paid_live_with_failure(self):
        view = await self.invoke(
            "initialize", transport.Init(event_id=self.event.event_id, cf_operation_id="init", course_id=4)
        )
        await self.invoke(
            "proceed",
            transport.Proceed(**self.bound(view, "start"), unit_deck_id=1, event_challenge_item_ids=[], lp_factor=1),
        )
        result = await self.invoke("retire", transport.Bound(**self.bound(view, "cancel")))
        self.assertEqual(result["base_reward_info"]["player_exp"], 0)
        self.assertEqual(result["reward_item_list"], [])
        before = await self.balances()
        again = await self.invoke("retire", transport.Bound(**self.bound(view, "cancel-again")))
        self.assertEqual(result, again)
        self.assertEqual(before, await self.balances())

    async def test_disabled_catalog_does_not_access_unmigrated_tables(self):
        with unittest.mock.patch.object(challenge.catalog, "events", return_value={}):
            self.assertEqual((await challenge.info(types.SimpleNamespace())).root, {})
