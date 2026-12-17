import copy
import types
import unittest
import unittest.mock

from npps4 import util
from npps4.system import score_match_delivery as delivery
from npps4.system.events import resources
from npps4.system.events import schedule
from tests import event_fixtures
from tests import test_score_match


class ScoreMatchDownloadTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_score_match.ScoreMatchTest.asyncSetUp

    def test_equal_window_boundaries_remain_playable_for_strict_native_descriptor(self) -> None:
        policy = event_fixtures.score_match_rules()
        before = copy.deepcopy(policy)
        manifest = {"assets": {"banner": {"path": "banner.png"}}}
        event = delivery.descriptor(policy, manifest)
        dates = [event[k + "_date"] for k in ("open", "start", "end", "close")]
        self.assertTrue(all(left < right for left, right in zip(dates, dates[1:])))
        self.assertEqual(event["start_date"], util.timestamp_to_datetime(policy["start"]))
        self.assertEqual(event["end_date"], util.timestamp_to_datetime(policy["end"]))
        self.assertEqual(policy, before)
        instance = event_fixtures.score_match_event(policy)
        self.assertEqual(instance.phase(policy["start"] - 1), schedule.EventPhase.HIDDEN)
        self.assertEqual(instance.phase(policy["start"]), schedule.EventPhase.ACTIVE)
        self.assertEqual(instance.phase(policy["end"] - 1), schedule.EventPhase.ACTIVE)
        self.assertEqual(instance.phase(policy["end"]), schedule.EventPhase.HIDDEN)

    async def test_package_offer_preserves_connection_scheme_and_requires_acknowledgement(self) -> None:
        from npps4 import idol

        binding = dict(package_id=980000001, revision="a" * 32, zip_path="score-match/test.zip", zip_size=1234)
        with unittest.mock.patch.object(delivery, "resources", return_value=({}, binding)):
            for platform in ("Android", "iOS"):
                for scheme in ("https", "http"):
                    with self.subTest(platform=platform, scheme=scheme):
                        url = f"{scheme}://example.test/static/{binding['zip_path']}"
                        async with idol.BasicSchoolIdolContext() as context:
                            context.token = types.SimpleNamespace(user_id=1)
                            context.token_text = f"{platform}-{scheme}"
                            context.raw_request_data = {"score_match_protocol": 1}
                            context.request = types.SimpleNamespace(url_for=unittest.mock.Mock(return_value=url))
                            self.assertEqual(await resources.downloads(context, platform, []), [(url, 1234)])
                            context.request.url_for.assert_called_once_with(
                                "static_asset_file", asset_path="events/client/" + binding["zip_path"]
                            )
                            self.assertFalse((await delivery.receipt(context, self.instance, binding))["ready"])
                            self.assertEqual(await resources.downloads(context, platform, [binding["package_id"]]), [])
                            self.assertTrue((await delivery.receipt(context, self.instance, binding))["ready"])
