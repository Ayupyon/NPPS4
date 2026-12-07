import asyncio
import base64
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock

import fastapi
import httpx
import sqlalchemy
import sqlalchemy.ext.asyncio

import npps4.app.app as app
import npps4.db.main as main
import npps4.game.login as login
import npps4.idol.core as core
import npps4.idol.session as session
import npps4.release_key as release_key


class LoginWriteLockTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "main.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA journal_mode=WAL")
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            "sqlite+aiosqlite:///" + path.as_posix(), connect_args={"autocommit": False, "timeout": 25}
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        async with self.engine.begin() as db:
            await db.run_sync(main.User.metadata.create_all)
        async with self.sessions.begin() as db:
            user = main.User(key="fixture-key", game_coin=100)
            user.set_passwd("fixture-password")
            db.add(user)
            await db.flush()
            self.user_id = user.id
        self.enterContext(unittest.mock.patch.object(core, "client_check", return_value=None))
        self.enterContext(unittest.mock.patch.object(release_key, "formatted", return_value=[]))
        self.enterContext(unittest.mock.patch.object(login.util, "decrypt_aes", side_effect=lambda key, value: value))
        self.enterContext(unittest.mock.patch.object(login.util, "log"))
        application = fastapi.FastAPI()
        application.include_router(app.main)
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application),
                base_url="http://isolated/main.php/",
                headers={"Client-Version": "59.4", "LANG": "jp", "Platform-Type": "2", "X-Message-Code": "fixture"},
            )
        )

    async def auth_token(self):
        async with session.BasicSchoolIdolContext() as context:
            return await session.encapsulate_token(context, b"s" * 32, b"c" * 32)

    async def post(self, token, password="fixture-password", key="fixture-key"):
        return await self.client.post(
            "login/login",
            headers={"Authorize": "consumerKey=lovelive_test&token=" + token},
            data={
                "request_data": json.dumps(
                    {
                        "login_key": base64.b64encode(key.encode()).decode(),
                        "login_passwd": base64.b64encode(password.encode()).decode(),
                    }
                )
            },
        )

    async def writer(self):
        async with self.sessions.begin() as db:
            await db.execute(
                sqlalchemy.update(main.User)
                .where(main.User.id == self.user_id)
                .values(game_coin=main.User.game_coin + 1)
            )

    async def test_writer_commits_between_account_read_and_session_delete(self):
        token = await self.auth_token()
        find = login.user.find_by_key
        writers = []

        async def interleave(context, key):
            result = await find(context, key)
            task = asyncio.create_task(self.writer())
            writers.append(task)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.15)
            except TimeoutError:
                pass  # Patched login owns the write reservation until its context commits.
            return result

        with unittest.mock.patch.object(login.user, "find_by_key", interleave):
            if os.environ.get("SIF_EXPECT_LOGIN_LOCK_REPRO") == "1":
                with self.assertRaises(sqlalchemy.exc.OperationalError) as caught:
                    await self.post(token)
                self.assertEqual(caught.exception.orig.sqlite_errorcode, sqlite3.SQLITE_BUSY_SNAPSHOT)
                print("REPRODUCED SQLITE_BUSY_SNAPSHOT at original login session DELETE", flush=True)
            else:
                response = await self.post(token)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["response_data"]["user_id"], self.user_id)
        await asyncio.gather(*writers)
        async with self.sessions() as db:
            self.assertEqual((await db.get(main.User, self.user_id)).game_coin, 101)

    async def test_concurrent_logins_and_writer_succeed(self):
        tokens = [await self.auth_token() for _ in range(6)]
        results = await asyncio.gather(*(self.post(t) for t in tokens), self.writer(), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        for response in results[:-1]:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["response_data"]["user_id"], self.user_id)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(main.Session)
                    .where(main.Session.user_id == self.user_id)
                ),
                6,
            )

    async def test_wrong_password_and_unknown_account_do_not_issue_tokens(self):
        for key, password in [("fixture-key", "wrong"), ("unknown", "fixture-password")]:
            response = await self.post(await self.auth_token(), password, key)
            self.assertEqual(response.json()["status_code"], 600)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(main.Session)
                    .where(main.Session.user_id == self.user_id)
                ),
                0,
            )

    async def test_locked_account_stays_rejected(self):
        async with self.sessions.begin() as db:
            await db.execute(sqlalchemy.update(main.User).values(locked=True))
        response = await self.post(await self.auth_token())
        self.assertNotEqual(response.json()["status_code"], 200)

    async def test_failure_after_token_creation_rolls_back(self):
        token = await self.auth_token()
        with unittest.mock.patch.object(login.cache, "clear", side_effect=RuntimeError("fixture failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                await self.post(token)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(main.Session)
                    .where(main.Session.user_id == self.user_id)
                ),
                0,
            )
        self.assertEqual((await self.post(token)).status_code, 200)

    async def test_login_waits_for_existing_writer_before_account_read(self):
        token = await self.auth_token()
        started = asyncio.Event()

        async def held_writer():
            async with self.sessions.begin() as db:
                await db.execute(sqlalchemy.update(main.User).values(game_coin=101))
                started.set()
                await asyncio.sleep(0.15)

        tasks = []

        async def checked_client(*args):
            tasks.append(asyncio.create_task(held_writer()))
            await started.wait()
            return None

        find = login.user.find_by_key

        async def find_after_writer(context, key):
            player = await find(context, key)
            # COMMIT releases SQLite's lock before the writer task finishes its
            # async context cleanup. Observe committed data, not task scheduling.
            self.assertEqual(player.game_coin, 101, "Account read must see the committed writer")
            return player

        try:
            with (
                unittest.mock.patch.object(core, "client_check", checked_client),
                unittest.mock.patch.object(login.user, "find_by_key", find_after_writer),
            ):
                response = await self.post(token)
                self.assertEqual(response.status_code, 200)
        finally:
            await asyncio.gather(*tasks)

    async def test_success_token_authenticates_and_inventory_is_unchanged(self):
        response = await self.post(await self.auth_token())
        self.assertEqual(response.status_code, 200)
        token = response.json()["response_data"]["authorize_token"]
        async with session.BasicSchoolIdolContext() as context:
            decoded = await session.decapsulate_token(context, token)
            self.assertEqual(decoded.user_id, self.user_id)
            player = await context.db.main.get(main.User, self.user_id)
            self.assertEqual(player.game_coin, 100)
            self.assertEqual(player.free_sns_coin, 0)
            self.assertEqual(player.training_energy, 3)
