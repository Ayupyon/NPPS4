import json
import types
import unittest
import unittest.mock

from npps4 import util
from npps4.game import download
from npps4.game import gdpr
from npps4.system.events import delivery
from npps4.system.events import resources
from npps4.system.events import schedule
from tests import test_challenge_festival as fixture


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.ChallengeFestivalTests.asyncSetUp
    asyncTearDown = fixture.ChallengeFestivalTests.asyncTearDown

    async def listing(self, raw, now=1500, token="same-login"):
        rule = self.event
        event = schedule.Event(
            schedule.EventType.CHALLENGE_FESTIVAL,
            rule.event_id,
            rule.instance_key,
            schedule.Window(rule.start_at, rule.start_at, rule.end_at, rule.settle_until, rule.close_at),
            rule,
        )
        scheduler = schedule.EventScheduler([event])
        async with self.sessions.begin() as db:
            context = types.SimpleNamespace(
                db=types.SimpleNamespace(main=db),
                token=types.SimpleNamespace(user_id=1),
                token_text=token,
                raw_request_data=raw,
            )
            with unittest.mock.patch.object(schedule, "current", return_value=scheduler), unittest.mock.patch.object(
                util, "time", return_value=now
            ):
                return await delivery.listings(context)

    async def test_markerless_refresh_both_banners_and_results_survive_new_context(self):
        first = await self.listing({"cf_assets": self.event.revision})
        second = await self.listing({})
        self.assertEqual(first, second)
        self.assertEqual(len(second), 1)
        for home in (True, False):
            banner = second[0].banner(home=home)
            self.assertEqual(banner["target_id"], self.event.event_id)
            self.assertEqual(banner["asset_path"], self.event.banner_asset)
        self.assertEqual(first, await self.listing({}, now=2050))
        self.assertEqual(await self.listing({}, now=2200), [])

    async def test_bad_revision_clears_receipt_and_new_login_does_not_inherit_it(self):
        await self.listing({"cf_assets": self.event.revision})
        self.assertEqual(await self.listing({}, token="new-login"), [])
        self.assertEqual(await self.listing({"cf_assets": "old-cache"}), [])
        self.assertEqual(await self.listing({}), [])
        self.assertEqual(len(await self.listing({"cf_assets": self.event.revision})), 1)

    async def test_conflicting_batch_markers_revoke_saved_revision(self):
        await self.listing({"cf_assets": self.event.revision})
        self.assertEqual(await self.listing([{"cf_assets": self.event.revision}, {"cf_assets": "old"}]), [])
        self.assertEqual(await self.listing({}), [])

    async def test_login_marker_precedes_native_event_download(self):
        rule = self.event
        event = schedule.Event(
            schedule.EventType.CHALLENGE_FESTIVAL,
            rule.event_id,
            rule.instance_key,
            schedule.Window(rule.start_at, rule.start_at, rule.end_at, rule.settle_until, rule.close_at),
            rule,
        )
        body = dict(client_version="59.4", os="iOS", package_type=5, excluded_package_ids=[], commandNum="native")

        def context(db, raw, login):
            return types.SimpleNamespace(
                db=types.SimpleNamespace(main=db),
                token=types.SimpleNamespace(user_id=1),
                token_text=login,
                raw_request_data=json.dumps(raw).encode(),
                request=types.SimpleNamespace(url_for=lambda route, path: "/" + path),
            )

        with (
            unittest.mock.patch.object(schedule, "current", return_value=schedule.EventScheduler([event])),
            unittest.mock.patch.object(util, "time", return_value=1500),
            unittest.mock.patch.object(resources, "challenge_download", return_value=("challenge/entry.zip", 20)),
        ):
            async with self.sessions.begin() as db:
                await gdpr.gdpr_get(context(db, dict(module="gdpr", action="get", cf_assets=rule.revision), "first"))
            for login, expected in (("first", ["/challenge/entry.zip"]), ("second", [])):
                async with self.sessions.begin() as db:
                    response = await download.download_event(
                        context(db, body, login), download.DownloadBatchRequest.model_validate(body)
                    )
                    self.assertEqual([item.url for item in response.root], expected)
