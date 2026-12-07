"""Selector -> native cooperative entry must share one session capability receipt."""

import json
import types
import unittest

from npps4 import idol
from npps4.system import team_duty as duty
from npps4.system import team_duty_delivery as delivery
from tests import test_team_duty_billing as fixture


class EntryTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.BillingTest.asyncSetUp
    call = fixture.BillingTest.call

    async def select(self, module, raw, token="selector-login", uid=1, rollback=False):
        async def base(c):
            if module == "event":
                return duty.Wire(dict(target_list=[]))
            if module == "live":
                return duty.Wire(dict(event_list=[]))
            return duty.Wire(dict(banner_list=[]))

        action = {"event": "eventList", "live": "schedule", "banner": "bannerList"}[module]
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=uid)
            c.token_text = token
            c.raw_request_data = raw
            value = (await delivery.endpoint(module, action)(base)(c)).root
            if rollback:
                raise RuntimeError("rollback")
            return value

    def markers(self):
        return dict(team_duty_protocol=1, team_duty_assets=4, mf_assets="mf-jp01-r1")

    async def test_all_selectors_enable_first_markerless_duty_info(self):
        duty.CONFIG["minimum_song_asset_revision"] = 4
        for module in ("event", "live", "banner"):
            with self.subTest(module=module):
                token = "selector-" + module
                await self.select(module, self.markers(), token)
                info = await self.call(1, "dutyInfo", token=token, client=dict(module="duty", action="dutyInfo"))
                self.assertEqual(info["base_info"]["event_id"], self.policy.event_id)
                self.assertEqual(info["base_info"]["asset_bgm_id"], duty.CONFIG["presentation"]["asset_bgm_id"])
                self.assertTrue(await self.call(1, "allUserMission", token=token, client={}))

    async def test_parallel_login_batch_and_markerless_duty_info(self):
        duty.CONFIG["minimum_song_asset_revision"] = 4
        batch = [
            dict(module=m, action=a, **self.markers()) for m, a in (("live", "schedule"), ("festival", "festivalInfo"))
        ]
        await self.select("live", json.dumps(batch).encode())
        self.assertTrue(await self.call(1, "dutyInfo", token="selector-login", client={}))
        self.assertTrue(await self.call(1, "top", token="selector-login", client={}))

    async def test_no_capability_from_another_account_or_login(self):
        await self.select("event", self.markers())
        for uid, token in ((2, "selector-login"), (1, "new-login")):
            with self.assertRaises(idol.error.IdolError):
                await self.call(uid, "dutyInfo", client={}, token=token)

    async def test_explicit_incompatible_or_partial_markers_do_not_inherit(self):
        duty.CONFIG["minimum_song_asset_revision"] = 4
        await self.select("live", self.markers())
        for raw in (
            dict(team_duty_protocol=0, team_duty_assets=4),
            dict(team_duty_protocol=True, team_duty_assets=4),
            dict(team_duty_protocol=1, team_duty_assets=3),
            dict(team_duty_protocol=1, team_duty_assets=True),
            dict(team_duty_assets=3),
            [self.markers(), dict(module="live", action="schedule")],
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(idol.error.IdolError):
                    await self.call(1, "dutyInfo", client=raw, token="selector-login")

    async def test_old_client_cannot_create_a_selector_receipt(self):
        duty.CONFIG["minimum_song_asset_revision"] = 4
        for raw in ({}, dict(team_duty_protocol=1, team_duty_assets=3), "invalid-json"):
            value = await self.select("event", raw)
            self.assertEqual(value["target_list"], [])
            with self.assertRaises(idol.error.IdolError):
                await self.call(1, "dutyInfo", client={}, token="selector-login")

    async def test_failed_selector_transaction_does_not_authorize_entry(self):
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            await self.select("event", self.markers(), rollback=True)
        with self.assertRaises(idol.error.IdolError):
            await self.call(1, "dutyInfo", client={}, token="selector-login")
