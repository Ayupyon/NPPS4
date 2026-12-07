import json
import types
import unittest
import unittest.mock

import fastapi
import httpx
import pydantic

import npps4.app.app as app
import npps4.config.config as config
import npps4.idol.core as core
import npps4.idol.session as session
import npps4.release_key as release_key
import npps4.util as util

from typing import Any


class EchoRequest(pydantic.BaseModel):
    value: int


class EchoResponse(pydantic.BaseModel):
    value: int


class BatchRequestTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.observed_raw: list[bytes] = []
        self.client_key = b"a" * 32
        self.server_key = b"b" * 32

        async def enter(context: session.SchoolIdolUserParams) -> session.SchoolIdolUserParams:
            return context

        async def leave(
            context: session.SchoolIdolUserParams,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: types.TracebackType | None,
        ) -> None:
            pass

        async def finalize(context: session.SchoolIdolUserParams) -> None:
            context.token = session.TokenData(user_id=1, client_key=self.client_key, server_key=self.server_key)

        async def echo(context: session.SchoolIdolUserParams, request: EchoRequest) -> EchoResponse:
            self.observed_raw.append(context.raw_request_data)
            return EchoResponse(value=request.value)

        self.enterContext(unittest.mock.patch.object(session.SchoolIdolUserParams, "__aenter__", enter))
        self.enterContext(unittest.mock.patch.object(session.SchoolIdolUserParams, "__aexit__", leave))
        self.enterContext(unittest.mock.patch.object(session.SchoolIdolUserParams, "finalize", finalize))
        self.enterContext(unittest.mock.patch.object(config.CONFIG_DATA.advanced, "verify_xmc", True))
        self.enterContext(unittest.mock.patch.object(config, "is_maintenance", return_value=False))
        self.enterContext(unittest.mock.patch.object(release_key, "formatted", return_value=[]))
        self.enterContext(
            unittest.mock.patch.object(core.cache, "load_response", new=unittest.mock.AsyncMock(return_value=None))
        )
        self.enterContext(unittest.mock.patch.object(core.cache, "store_response", new=unittest.mock.AsyncMock()))
        endpoint = core.Endpoint(session.SchoolIdolUserParams, EchoRequest, echo, False, False, False)
        self.enterContext(unittest.mock.patch.dict(core.API_ROUTER_MAP, {("test", "echo"): endpoint}, clear=True))
        application = fastapi.FastAPI()
        application.include_router(app.main)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application),
                base_url="http://test/main.php/",
                headers={
                    "Authorize": "consumerKey=lovelive_test",
                    "Client-Version": "59.4",
                    "LANG": "jp",
                    "Platform-Type": "2",
                },
            )
        )

    async def send(self, payload: Any, valid_signature: bool = True) -> tuple[httpx.Response, bytes]:
        raw = json.dumps(payload, separators=(",", ":"))
        signature = util.hmac_sha1(raw.encode(), util.xorbytes(self.client_key, self.server_key)).hex().upper()
        response = await self.client.post(
            "api", data={"request_data": raw}, headers={"X-Message-Code": signature if valid_signature else "invalid"}
        )
        return response, raw.encode()

    async def test_standard_list_preserves_action_fields(self) -> None:
        response, raw = await self.send([{"module": "test", "action": "echo", "value": 4}])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["response_data"][0]["result"], {"value": 4})
        self.assertEqual(self.observed_raw, [raw])

    async def test_score_match_numbered_object_orders_numerically_and_preserves_signature(self) -> None:
        payload = {str(i): {"module": "test", "action": "echo", "value": i} for i in reversed(range(1, 13))}
        payload["score_match_protocol"] = 1
        response, raw = await self.send(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["result"]["value"] for r in response.json()["response_data"]], list(range(1, 13)))
        self.assertEqual(self.observed_raw, [raw] * 12)

    async def test_numbered_object_still_rejects_invalid_signature(self) -> None:
        response, _ = await self.send(
            {"1": {"module": "test", "action": "echo", "value": 1}, "score_match_protocol": 1}, False
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.observed_raw, [])

    async def test_malformed_numbered_objects_return_422_without_dispatch(self) -> None:
        item = {"module": "test", "action": "echo", "value": 1}
        for payload in [
            {"1": item},
            {"0": item, "score_match_protocol": 1},
            {"1": item, "3": item, "score_match_protocol": 1},
            {"01": item, "score_match_protocol": 1},
            {"1": item, "unexpected": 1, "score_match_protocol": 1},
            {"1": item, "score_match_protocol": True},
            {"1": item, "score_match_protocol": 2},
            {"1": {"action": "echo"}, "score_match_protocol": 1},
        ]:
            with self.subTest(payload=payload):
                response, _ = await self.send(payload)
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.observed_raw, [])

    async def test_empty_batch_formats(self) -> None:
        for payload in [[], {"score_match_protocol": 1}]:
            with self.subTest(payload=payload):
                response, _ = await self.send(payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["response_data"], [])


if __name__ == "__main__":
    unittest.main()
