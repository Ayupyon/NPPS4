import asyncio
import importlib
import json
import pathlib
import tempfile
import unittest
import unittest.mock

import alembic.migration
import alembic.operations
import fastapi
import httpx
import sqlalchemy.ext.asyncio

import npps4.app.app as app
import npps4.db.main as main
import npps4.game  # Register the game routes.
import npps4.idol.core as core
import npps4.idol.session as session
import npps4.release_key as release_key

MIGRATION = importlib.import_module("npps4.alembic.versions.2026_11_27_1047-ce3881a469c0_add_user_stamp_settings")
# Slots from the failed v0.5.5 save on November 27.
EDITED = [1, 101, 20, 103, 6, 105, 7, 108, 10, 110, 11, 112, 25, 114, 15, 116, 18, 117]


class StampSaveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = pathlib.Path(directory) / "main.db"
        engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{path}", connect_args={"autocommit": False}
        )
        self.addAsyncCleanup(engine.dispose)
        sessions = sqlalchemy.ext.asyncio.async_sessionmaker(engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", sessions))

        def migrate(connection):
            main.User.__table__.create(connection)
            context = alembic.migration.MigrationContext.configure(connection)
            with alembic.operations.Operations.context(context):
                MIGRATION.upgrade()

        async with engine.begin() as connection:
            await connection.run_sync(migrate)
        async with sessions.begin() as db:
            db.add_all([main.User(), main.User()])

        async def finalize(context):
            context.token = session.TokenData(user_id=self.player, client_key=b"", server_key=b"")

        self.player = 1
        self.enterContext(unittest.mock.patch.object(session.SchoolIdolUserParams, "finalize", finalize))
        self.enterContext(unittest.mock.patch.object(session, "try_cleanup_tokens"))
        self.enterContext(unittest.mock.patch.object(core, "client_check", return_value=None))
        self.enterContext(unittest.mock.patch.object(release_key, "formatted", return_value=[]))
        application = fastapi.FastAPI()
        application.include_router(app.main)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application),
                base_url="http://test/main.php/stamp/",
                headers={
                    "Authorize": "consumerKey=lovelive_test",
                    "Client-Version": "59.4",
                    "LANG": "jp",
                    "Platform-Type": "2",
                    "X-Message-Code": "test",
                },
            )
        )

    async def post(self, action, payload):
        result = await self.client.post(action, data={"request_data": json.dumps(payload)})
        self.assertEqual(result.status_code, 200)
        return result.json()

    async def info(self):
        result = await self.post("stampInfo", {})
        self.assertEqual(result["status_code"], 200)
        return result["response_data"]

    @staticmethod
    def payload(kind, preset, active, ids):
        return {
            "module": "stamp",
            "action": "set",
            "stamp_type": kind,
            "stamp_setting_id": preset,
            "main_flag": active,
            "stamp_list": [{"position": i, "stamp_id": x} for i, x in enumerate(ids, 1)],
        }

    async def save(self, payload):
        self.assertEqual((await self.post("set", payload))["status_code"], 200)

    async def test_reported_save_retry_and_account_isolation(self):
        baseline = await self.info()
        payload = self.payload(1, 1, 1, EDITED)
        await self.save(payload)
        await self.save(payload)
        changed = await self.info()
        self.assertEqual(changed["stamp_setting"][0]["setting_list"][0]["stamp_list"], payload["stamp_list"])
        self.player = 2
        self.assertEqual(await self.info(), baseline)

    async def test_concurrent_presets_and_message_main(self):
        one = self.payload(1, 3, 1, EDITED)
        two = self.payload(1, 5, 0, EDITED[::-1])
        await asyncio.gather(self.save(one), self.save(two))
        words = self.payload(2, 4, 1, list(range(1009, 1000, -1)))
        await self.save({**words, "stamp_list": words["stamp_list"][::-1]})
        groups = [g["setting_list"] for g in (await self.info())["stamp_setting"]]
        self.assertEqual([[s["stamp_setting_id"] for s in g if s["main_flag"]] for g in groups], [[3], [4]])
        for group, request in [(groups[0], one), (groups[0], two), (groups[1], words)]:
            self.assertEqual(group[request["stamp_setting_id"] - 1]["stamp_list"], request["stamp_list"])

    async def test_invalid_save_preserves_previous_setting(self):
        good = self.payload(1, 1, 1, EDITED)
        await self.save(good)
        before = await self.info()
        for payload, code in [
            ({**good, "stamp_type": 99}, 6100),
            ({**good, "stamp_setting_id": 0}, 6101),
            ({**good, "main_flag": 3}, 6108),
            ({**good, "stamp_list": []}, 6103),
            (self.payload(1, 1, 1, [1001] + EDITED[1:]), 6104),
            ({**good, "stamp_list": good["stamp_list"][1:] + good["stamp_list"][1:2]}, 6105),
            (self.payload(1, 1, 1, [101] + EDITED[1:]), 6106),
            (self.payload(1, 1, 1, [-1] + EDITED[1:]), 6107),
        ]:
            with self.subTest(code=code):
                response = await self.post("set", payload)
                self.assertEqual(response["status_code"], 600)
                self.assertEqual(response["response_data"]["error_code"], code)
        self.assertEqual(await self.info(), before)
