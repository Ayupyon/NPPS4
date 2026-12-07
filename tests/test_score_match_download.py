import copy
import types
import unittest
import unittest.mock

import pydantic

from npps4.system import score_match_delivery as delivery
from npps4 import util


class DownloadResponse(pydantic.RootModel[list[dict[str, str]]]):
    pass


class ScoreMatchDownloadTest(unittest.IsolatedAsyncioTestCase):
    def test_equal_window_boundaries_remain_playable_for_strict_native_descriptor(self) -> None:
        policy = copy.deepcopy(delivery.score_match.POLICY)
        policy.update(enabled=True, open=1795212000, start=1795212000, end=1795471200, close=1795471200)
        before = copy.deepcopy(policy)
        manifest = {"assets": {"banner": {"path": "banner.png"}}}
        event = delivery.descriptor(policy, manifest)
        dates = [event[k + "_date"] for k in ("open", "start", "end", "close")]
        self.assertTrue(all(left < right for left, right in zip(dates, dates[1:])))
        self.assertEqual(event["start_date"], util.timestamp_to_datetime(policy["start"]))
        self.assertEqual(event["end_date"], util.timestamp_to_datetime(policy["end"]))
        self.assertEqual(policy, before)
        context = types.SimpleNamespace(raw_request_data={"score_match_protocol": 1})
        with unittest.mock.patch.object(delivery.score_match, "POLICY", policy):
            for timestamp, visible in [
                (policy["start"] - 1, False),
                (policy["start"], True),
                (policy["end"] - 1, True),
                (policy["end"], False),
            ]:
                with self.subTest(timestamp=timestamp), unittest.mock.patch.object(
                    delivery.score_match, "now", return_value=timestamp
                ):
                    self.assertEqual(delivery.active(context) is not None, visible)
        policy.update(open=policy["start"] - 60, close=policy["end"] + 60)
        event = delivery.descriptor(policy, manifest)
        for key in ("open", "start", "end", "close"):
            self.assertEqual(event[key + "_date"], util.timestamp_to_datetime(policy[key]))

    async def test_package_offer_preserves_connection_scheme_and_requires_acknowledgement(self) -> None:
        binding = dict(package_id=980000001, revision="a" * 32, zip_path="score-match/test.zip", zip_size=1234)
        original = unittest.mock.AsyncMock(return_value=DownloadResponse([dict(url="existing", size="1")]))
        original.__annotations__ = {}
        wrapped = delivery.wrap(original, "download", "event")
        with (
            unittest.mock.patch.object(delivery, "active", return_value={}),
            unittest.mock.patch.object(delivery, "manifest", return_value={"valid": True}),
            unittest.mock.patch.object(delivery, "home_binding", return_value=binding),
            unittest.mock.patch.object(delivery, "descriptor", return_value={}),
            unittest.mock.patch.dict(delivery.pending, clear=True),
            unittest.mock.patch.dict(delivery.sessions, clear=True),
        ):
            for platform in ("Android", "iOS"):
                for scheme in ("https", "http"):
                    with self.subTest(platform=platform, scheme=scheme):
                        url = f"{scheme}://example.test/static/{binding['zip_path']}"
                        context = types.SimpleNamespace(
                            token_text=f"{platform}-{scheme}",
                            request=types.SimpleNamespace(url_for=unittest.mock.Mock(return_value=url)),
                        )
                        request = types.SimpleNamespace(
                            package_type=5, excluded_package_ids=[], os=types.SimpleNamespace(value=platform)
                        )
                        result = await wrapped(context, request)
                        self.assertEqual(result.root, [dict(url="existing", size="1"), dict(url=url, size="1234")])
                        context.request.url_for.assert_called_once_with("static_file", path=binding["zip_path"])
                        key = delivery.key(context)
                        self.assertIn(key, delivery.pending)
                        self.assertNotIn(key, delivery.sessions)
                        request.excluded_package_ids = [binding["package_id"]]
                        self.assertEqual((await wrapped(context, request)).root, [dict(url="existing", size="1")])
                        self.assertNotIn(key, delivery.pending)
                        self.assertEqual(delivery.sessions[key][0], binding["revision"])
