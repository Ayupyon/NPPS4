"""A removed MF instance must never cancel an unrelated ordinary live."""

import types
import unittest
import unittest.mock

from npps4.game import common


class ResumeCatalog(unittest.IsolatedAsyncioTestCase):
    async def test_removed_medley_does_not_fall_through(self) -> None:
        request = common.CommonLiveResumeRequest(cancel=True, mf_event_id=39, mf_session_id="a" * 32)
        with unittest.mock.patch.object(common.catalog, "get", return_value=None) as lookup, unittest.mock.patch.object(
            common.marathon, "lock", new_callable=unittest.mock.AsyncMock
        ) as ordinary:
            await common.common_liveresume(object(), request)
            lookup.assert_called_once_with(39)
            ordinary.assert_not_awaited()

    async def test_ordinary_cancel_uses_original_cleanup(self) -> None:
        context = object()
        player = types.SimpleNamespace(id=123)
        with unittest.mock.patch.object(
            common.marathon, "lock", new_callable=unittest.mock.AsyncMock
        ), unittest.mock.patch.object(common.reward_egg, "get_policy", return_value=None), unittest.mock.patch.object(
            common.user, "get_current", return_value=player
        ), unittest.mock.patch.object(
            common.live, "clean_live_in_progress", new_callable=unittest.mock.AsyncMock
        ) as clear, unittest.mock.patch.object(
            common.marathon, "discard_live", new_callable=unittest.mock.AsyncMock
        ) as discard:
            await common.common_liveresume(context, common.CommonLiveResumeRequest(cancel=True))
            clear.assert_awaited_once_with(context, player)
            discard.assert_awaited_once_with(context, 123)
