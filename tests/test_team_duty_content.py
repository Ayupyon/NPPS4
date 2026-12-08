"""A song-pool update requires the download receipt for this authenticated login."""

import types
import unittest
import unittest.mock

from npps4 import idol
from npps4.system import team_duty as duty
from npps4.system import team_duty_content as content
from tests import test_team_duty_billing as fixture


class ContentTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.BillingTest.asyncSetUp(self)
        self.package = dict(
            instance=self.policy.instance,
            revision="round-one",
            package_id=900000001,
            zip_path="team-duty/test.zip",
            zip_size=1,
            zip_sha256="0" * 64,
        )
        self.enterContext(unittest.mock.patch.dict(duty.configuration(), content_package=self.package))
        self.enterContext(unittest.mock.patch.object(content, "validate_archive"))

    async def action(self, action, uid=1, token="login-one", excluded=(), rollback=False):
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=uid)
            c.token_text = token
            c.raw_request_data = dict(team_duty_protocol=1, team_duty_assets=4)
            if action == "offer":
                result = await content.offer(c, list(excluded))
            elif action == "login":
                result = await content.confirm_login(c)
            else:
                result = await duty.session_capable(c, remember=True)
            if rollback:
                raise RuntimeError("rollback")
            return result

    async def test_pending_download_cannot_enter_until_login_completes(self):
        self.assertFalse(await self.action("ready"))
        self.assertEqual(await self.action("offer"), self.package)
        self.assertFalse(await self.action("ready"))
        await self.action("login")
        self.assertTrue(await self.action("ready"))

    async def test_excluded_receipt_is_accepted_only_for_current_session(self):
        self.assertIsNone(await self.action("offer", excluded=[self.package["package_id"]]))
        self.assertTrue(await self.action("ready"))
        self.assertFalse(await self.action("ready", uid=2))
        self.assertFalse(await self.action("ready", token="login-two"))

    async def test_login_without_offer_does_not_authorize(self):
        await self.action("login")
        self.assertFalse(await self.action("ready"))

    async def test_old_receipt_and_new_revision_require_download(self):
        self.assertEqual(await self.action("offer", excluded=[900000002]), self.package)
        await self.action("login")
        self.package["revision"] = "next-content"
        self.assertFalse(await self.action("ready"))

    async def test_failed_offer_or_login_transaction_cannot_authorize(self):
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            await self.action("offer", excluded=[self.package["package_id"]], rollback=True)
        self.assertFalse(await self.action("ready"))
        await self.action("offer")
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            await self.action("login", rollback=True)
        self.assertFalse(await self.action("ready"))
