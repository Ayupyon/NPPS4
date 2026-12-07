import types
import importlib
import unittest
from unittest.mock import patch

import alembic.migration
import alembic.operations
import sqlalchemy
import test_reward_egg as fixture
from npps4.config import config
from npps4.db import main
from npps4.game import rlive
from npps4.idol.session import BasicSchoolIdolContext
from npps4.system import advanced, live, user


class DailyRandomTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.RewardEggTest.asyncSetUp
    migrate = fixture.RewardEggTest.migrate
    stub_live_resources = fixture.RewardEggTest.stub_live_resources
    post = fixture.RewardEggTest.post
    live_body = fixture.RewardEggTest.live_body

    async def test_released_charts_have_notes_and_correct_cost(self):
        for difficulty, cost in enumerate((5, 10, 15, 25), 1):
            for attribute in (1, 2, 3):
                async with BasicSchoolIdolContext() as context:
                    chart_id, chart = await rlive.select_chart(
                        context, rlive.Draw(difficulty=difficulty, attribute=attribute, lp_factor=4)
                    )
                    info = await live.get_live_info_table(context, chart_id)
                    self.assertEqual((info.capital_type, info.capital_value), (1, cost))
                    self.assertEqual((chart.difficulty, chart.attribute_icon_id), (difficulty, attribute))
                    self.assertTrue((await live.get_live_info(context, chart_id, chart)).notes_list)

    async def test_migration_preserves_existing_live(self):
        revision = importlib.import_module("npps4.alembic.versions.2026_11_18_0900-bd4e8193c07a_random_live")

        def check(connection):
            with alembic.operations.Operations.context(alembic.migration.MigrationContext.configure(connection)):
                revision.downgrade()
                connection.execute(
                    sqlalchemy.text(
                        "INSERT INTO live_in_progress(user_id, party_user_id, lp_factor, unit_deck_id, deck_data) "
                        "VALUES (:u,:u,1,1,X'00')"
                    ),
                    {"u": self.player_id},
                )
                revision.upgrade()
                row = connection.exec_driver_sql("SELECT lp_factor, random_live_token FROM live_in_progress").one()
                self.assertEqual(tuple(row), (1, None))

        async with self.engine.begin() as connection:
            await connection.run_sync(check)

    async def setup_random(self):
        await self.migrate()
        self.stub_live_resources()
        self.enterContext(patch.object(config.CONFIG_DATA.gameplay, "random_live_rotation_anchor", None))
        chart = await live.get_live_setting_from_difficulty_id(None, 6)
        self.enterContext(patch.object(live, "get_live_setting", return_value=chart))
        self.enterContext(patch.object(rlive, "select_chart", return_value=(6, chart)))
        self.enterContext(
            patch.object(
                live,
                "get_live_info_table",
                return_value=types.SimpleNamespace(capital_type=1, capital_value=25, live_setting_id=1),
            )
        )
        self.enterContext(patch.object(advanced, "get_random_user_for_partylist", return_value=[]))
        async with self.sessions.begin() as db:
            player = await db.get_one(main.User, self.player_id)
            player.energy_max = 300
            player.energy_full_time = self.clock.return_value
        self.draw_request = {"attribute": 3, "difficulty": 4, "lp_factor": 4}

    async def energy(self):
        async with self.sessions() as db:
            return user.get_current_energy(await db.get_one(main.User, self.player_id))

    async def draw_and_start(self):
        response = (await self.post("rlive/lot", self.draw_request)).json()["response_data"]
        self.assertEqual(response["live_info"]["live_difficulty_id"], 6)
        self.assertEqual(response["has_slide_notes"], 0)
        self.assertIn("party_list", response)
        token = response["token"]
        self.assertEqual((await self.post("rlive/lot", self.draw_request)).json()["response_data"]["token"], token)
        self.assertEqual(await self.energy(), 300)
        start = dict(party_user_id=self.player_id, unit_deck_id=1, lp_factor=4, token=token, timeStamp=10, commandNum=5)
        self.assertEqual((await self.post("rlive/play", start | {"token": "expired"})).status_code, 409)
        first = (await self.post("rlive/play", start)).json()["response_data"]
        self.assertTrue(first["live_list"][0]["live_info"]["is_random"])
        self.assertEqual(first, (await self.post("rlive/play", start)).json()["response_data"])
        self.assertEqual(await self.energy(), 200)
        return token

    async def test_daily_random_clear(self):
        await self.setup_random()
        token = await self.draw_and_start()
        body = self.live_body(command=7)
        del body["live_difficulty_id"], body["is_training"]
        body.update(token=token, module="rlive", action="reward")
        settled = (await self.post("rlive/reward", body)).json()["response_data"]
        self.assertIn("limited_effort_box", settled)
        async with self.sessions() as db:
            before = (await db.get_one(main.User, self.player_id)).current_live_effort_point
        retry = (await self.post("rlive/reward", body | {"commandNum": 8})).json()["response_data"]
        self.assertEqual(retry, settled | {"sif_live_receipt_replay": True})
        async with self.sessions() as db:
            self.assertEqual((await db.get_one(main.User, self.player_id)).current_live_effort_point, before)
        fresh = (await self.post("rlive/lot", self.draw_request)).json()["response_data"]["token"]
        self.assertNotEqual(fresh, token)

    async def test_daily_random_abandon(self):
        await self.setup_random()
        token = await self.draw_and_start()
        self.assertEqual((await self.post("rlive/gameover", {"token": token})).status_code, 200)
        self.assertNotEqual((await self.post("rlive/lot", self.draw_request)).json()["response_data"]["token"], token)
