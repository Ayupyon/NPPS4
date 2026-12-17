import asyncio
import copy
import json
import types
import unittest
import unittest.mock

import npps4.idol as idol
import npps4.system.score_match as sm
import npps4.system.score_match_play as play
import tests.test_score_match as base


class RotationDrawTest(unittest.TestCase):
    def songs(self, count: int) -> list[dict]:
        return [dict(id=i, live_setting_id=i, random_flag=0) for i in range(1, count + 1)]

    def test_complete_cycles_and_no_boundary_repeat_for_real_pool_sizes(self) -> None:
        for size in (1, 2, 17, 18):
            songs = self.songs(size)
            original = copy.deepcopy(songs)
            previous = None
            drawn = []
            for i in range(size * 5):
                song, state = play.rotation_draw(songs, previous)
                if size > 1 and drawn:
                    self.assertNotEqual(song["id"], drawn[-1])
                drawn.append(song["id"])
                self.assertEqual(state["cycle"], i // size + 1)
                previous = json.loads(json.dumps(dict(song=song, song_rotation=state)))
            for offset in range(0, len(drawn), size):
                self.assertEqual(set(drawn[offset : offset + size]), set(range(1, size + 1)))
            self.assertEqual(songs, original)

    def test_upgrade_old_rooms_and_pool_changes_do_not_lock_out_songs(self) -> None:
        songs = self.songs(3)
        previous = dict(song=songs[0])  # Pre-deployment room, no rotation marker.
        song, state = play.rotation_draw(songs, previous)
        self.assertNotEqual(song["id"], 1)
        previous = dict(song=song, song_rotation=state)
        # Reordering an identical pool must not reset the cycle.
        second, next_state = play.rotation_draw(list(reversed(songs)), previous)
        self.assertEqual(next_state["pool_hash"], state["pool_hash"])
        self.assertNotEqual(second["id"], song["id"])
        self.assertEqual(len(next_state["remaining"]), 1)
        previous = dict(song=second, song_rotation=next_state)
        expanded = self.songs(4)
        drawn = []
        for _ in expanded:
            current, state = play.rotation_draw(expanded, previous)
            drawn.append(current["id"])
            previous = dict(song=current, song_rotation=state)
        self.assertEqual(set(drawn), {1, 2, 3, 4})
        current, state = play.rotation_draw([expanded[-1]], previous)
        self.assertEqual(current["id"], 4)
        self.assertEqual(state["remaining"], [])


class RotationMatchingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await base.ScoreMatchTest.asyncSetUp(self)
        self.rule["songs"] = [s for s in self.rule["songs"] if s["difficulty"] == 1][:3] + [
            s for s in self.rule["songs"] if s["difficulty"] == 6
        ][:3]
        self.players = {}
        self.command = 0

        async def player(c):
            return self.players.setdefault(c.token.user_id, types.SimpleNamespace(id=c.token.user_id, energy=10000))

        self.enterContext(unittest.mock.patch.object(sm.user, "get_current", side_effect=player))
        self.enterContext(unittest.mock.patch.object(sm.user, "has_energy", return_value=True))
        self.charge = self.enterContext(unittest.mock.patch.object(sm.user, "sub_energy"))
        self.enterContext(unittest.mock.patch.object(sm.live, "get_live_in_progress", return_value=None))
        self.enterContext(unittest.mock.patch.object(sm.live, "get_live_setting", return_value=None))
        self.enterContext(
            unittest.mock.patch.object(
                sm.live, "get_live_info", return_value=sm.Wire(dict(notes_list=[dict(timing_sec=1)]))
            )
        )
        self.enterContext(unittest.mock.patch.object(sm, "cheer", return_value=(100, [])))
        self.enterContext(unittest.mock.patch.object(sm, "profile", return_value=dict(user_info=dict(user_id=1))))

    async def enter(
        self, uid: int, difficulty: int = 6, *, close: bool = False, abort: bool = False, command: int | None = None
    ):
        self.command += 1
        async with idol.BasicSchoolIdolContext() as c:
            c.token = types.SimpleNamespace(user_id=uid)
            c.raw_request_data = dict(commandNum=command if command is not None else self.command, timeStamp=1)
            result = await sm.matching(
                c, sm.MatchRequest(event_id=self.rule["event_id"], difficulty=difficulty, lp_factor=1)
            )
            rid = result.root["event_battle_room_id"]
            room = await sm.getroom(c, rid)
            if close:
                # Selection tests advance to the next entry without exercising rewards.
                await sm.sql(c, "UPDATE sif006_room SET state='final' WHERE id=:r", r=rid)
                await sm.sql(c, "DELETE FROM sif006_active WHERE room_id=:r", r=rid)
            if abort:
                raise RuntimeError("rollback after room insertion")
            return rid, json.loads(room["snapshot"])

    async def test_persists_cycles_across_request_contexts(self) -> None:
        draws = [await self.enter(1, close=True) for _ in range(9)]
        expected = {s["id"] for s in self.rule["songs"] if s["difficulty"] == 6}
        for offset in (0, 3, 6):
            self.assertEqual({snap["song"]["id"] for _, snap in draws[offset : offset + 3]}, expected)
        self.assertTrue(all(a[1]["song"]["id"] != b[1]["song"]["id"] for a, b in zip(draws, draws[1:])))
        self.assertEqual(draws[-1][1]["song_rotation"]["cycle"], 3)
        self.assertEqual(draws[-1][1]["song_rotation"]["remaining"], [])

    async def test_concurrent_join_and_retries_consume_only_one_per_room(self) -> None:
        results = await asyncio.gather(*(self.enter(uid) for uid in range(1, 9)))
        unique = {rid: snap for rid, snap in results}
        self.assertEqual(len(unique), 2)
        snapshots = list(unique.values())
        self.assertEqual(len({s["song_rotation"]["host_user_id"] for s in snapshots}), 2)
        self.assertEqual([len(s["song_rotation"]["remaining"]) for s in snapshots], [2, 2])
        charges = self.charge.call_count
        first = await self.enter(1, command=9001)
        retry = await self.enter(1, command=9001)
        self.assertEqual(first, retry)
        self.assertEqual(self.charge.call_count, charges)
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual((await sm.sql(c, "SELECT count(*) FROM sif006_room")).scalar(), 2)

    async def test_rollback_does_not_consume_song(self) -> None:
        with unittest.mock.patch.object(play.secrets, "choice", side_effect=lambda candidates: candidates[0]):
            _, first = await self.enter(1, close=True)
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                await self.enter(1, close=True, abort=True)
            _, second = await self.enter(1, close=True)
        self.assertEqual(second["song"]["id"], first["song_rotation"]["remaining"][0])
        self.assertEqual(len(second["song_rotation"]["remaining"]), 1)
        async with idol.BasicSchoolIdolContext() as c:
            self.assertEqual((await sm.sql(c, "SELECT count(*) FROM sif006_room")).scalar(), 2)

    async def test_difficulty_and_event_are_independent(self) -> None:
        _, master = await self.enter(1, close=True)
        _, easy = await self.enter(1, difficulty=1, close=True)
        self.assertEqual(len(easy["song_rotation"]["remaining"]), 2)
        _, next_master = await self.enter(1, close=True)
        self.assertNotEqual(master["song"]["id"], next_master["song"]["id"])
        self.assertEqual(len(next_master["song_rotation"]["remaining"]), 1)
        with unittest.mock.patch.dict(self.rule, instance="rotation-next-event"):
            _, new_event = await self.enter(1, close=True)
        self.assertEqual(new_event["song_rotation"]["cycle"], 1)
        self.assertEqual(len(new_event["song_rotation"]["remaining"]), 2)

    async def test_follower_uses_host_song_without_advancing_own_rotation(self) -> None:
        with unittest.mock.patch.object(play.secrets, "choice", side_effect=lambda candidates: candidates[0]):
            host_room, host = await self.enter(1)
            follower_room, follower = await self.enter(2, close=True)
            self.assertEqual(host_room, follower_room)
            self.assertEqual(host["song"], follower["song"])
            self.assertEqual(follower["song_rotation"]["host_user_id"], 1)
            _, own_first = await self.enter(2, close=True)
            self.assertEqual(own_first["song"]["id"], host["song"]["id"])
            self.assertEqual(len(own_first["song_rotation"]["remaining"]), 2)
            _, host_second = await self.enter(1, close=True)
            self.assertNotEqual(host_second["song"]["id"], host["song"]["id"])
            self.assertEqual(len(host_second["song_rotation"]["remaining"]), 1)
            _, own_second = await self.enter(2, close=True)
            self.assertNotEqual(own_first["song"]["id"], own_second["song"]["id"])
            self.assertEqual(len(own_second["song_rotation"]["remaining"]), 1)


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()
