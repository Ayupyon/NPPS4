"""Tests for unified event scheduling, v1 compatibility, v2 compilation, and markerless refreshes."""

import contextlib
import copy
import hashlib
import json
import pathlib
import sqlite3
import tempfile
import types
import unittest
import unittest.mock

import sqlalchemy
import sqlalchemy.ext.asyncio

from npps4 import idol
from npps4 import svinfo
from npps4 import util
from npps4.config import config
from npps4.db import main
from npps4.db import team_duty as team_duty_db
from npps4.system import marathon
from npps4.system import score_match
from npps4.system import score_match_delivery
from npps4.system import team_duty
from npps4.system import team_duty_content
from npps4.system import team_duty_rules
from npps4.system.challenge_festival import config as challenge_config
from npps4.system.challenge_festival import tables as challenge_tables
from npps4.system.events import delivery
from npps4.system.events import dispatch
from npps4.system.events import resources
from npps4.system.events import schedule
from npps4.system.events import simplified
from npps4.system.medley import archive as medley_archive
from npps4.system.medley import catalog as medley_catalog
from npps4.system.medley import tables as medley_tables

ROOT = pathlib.Path(config.ROOT_DIR)
EVENTS = ROOT / "tests/fixtures/events"


def _make_event(
    kind: schedule.EventType,
    event_id: int,
    key: str,
    start: int,
    end: int,
    *,
    enabled: bool = True,
    rules: object = None,
    options: dict | None = None,
) -> schedule.Event:
    window = schedule.Window(start - 10, start, end, end + 60, end + 3600)
    return schedule.Event(kind, event_id, key, window, rules or {}, options or {}, enabled=enabled)


def _create_live_db(path: pathlib.Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE normal_live_m (
                live_difficulty_id INTEGER PRIMARY KEY,
                live_setting_id INTEGER NOT NULL,
                capital_value INTEGER NOT NULL
            );
            CREATE TABLE free_live_m (
                live_difficulty_id INTEGER PRIMARY KEY,
                live_setting_id INTEGER NOT NULL
            );
            CREATE TABLE live_setting_m (
                live_setting_id INTEGER PRIMARY KEY,
                live_track_id INTEGER NOT NULL,
                difficulty INTEGER NOT NULL,
                stage_level INTEGER NOT NULL,
                attribute_icon_id INTEGER NOT NULL,
                notes_setting_asset TEXT NOT NULL,
                c_rank_score INTEGER NOT NULL,
                b_rank_score INTEGER NOT NULL,
                a_rank_score INTEGER NOT NULL,
                s_rank_score INTEGER NOT NULL,
                c_rank_combo INTEGER NOT NULL,
                b_rank_combo INTEGER NOT NULL,
                a_rank_combo INTEGER NOT NULL,
                s_rank_combo INTEGER NOT NULL,
                ac_flag INTEGER NOT NULL,
                swing_flag INTEGER NOT NULL
            );
            CREATE TABLE live_track_m (
                live_track_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                sound_asset TEXT NOT NULL
            );
            CREATE TABLE live_time_m (
                live_track_id INTEGER PRIMARY KEY,
                live_time REAL NOT NULL
            );
            INSERT INTO live_track_m VALUES (1, 'Bokura no LIVE', 'assets/sound/music/m_001.mp3');
            INSERT INTO live_track_m VALUES (2, 'Snow halation', 'assets/sound/music/m_002.mp3');
            INSERT INTO live_track_m VALUES (3, 'Natsuiro Egao', 'assets/sound/music/m_003.mp3');
            INSERT INTO live_time_m VALUES (1, 118.4);
            INSERT INTO live_time_m VALUES (2, 120.0);
            INSERT INTO live_time_m VALUES (3, 121.0);
            INSERT INTO live_setting_m VALUES (
                101, 1, 1, 2, 1, 'Live_0001.json',
                10000, 20000, 30000, 40000,
                20, 40, 60, 95, 0, 0
            );
            INSERT INTO live_setting_m VALUES (
                102, 1, 4, 9, 1, 'Live_0002.json',
                100000, 200000, 300000, 400000,
                30, 60, 90, 120, 0, 0
            );
            INSERT INTO normal_live_m VALUES (1001, 101, 5);
            INSERT INTO normal_live_m VALUES (1002, 102, 25);
            INSERT INTO free_live_m VALUES (3001, 101);
            INSERT INTO live_track_m VALUES (99, 'No Duration Track', 'assets/sound/music/m_099.mp3');
            INSERT INTO live_setting_m VALUES (
                199, 99, 1, 2, 1, 'Live_0001.json',
                10000, 20000, 30000, 40000,
                20, 40, 60, 95, 0, 0
            );
            INSERT INTO normal_live_m VALUES (3002, 199, 5);
            """)
        # Populate 3 distinct tracks per attribute across all 5 Medley difficulties (1, 2, 3, 4, 6)
        next_setting = 200
        next_diff = 2000
        for attr in (1, 2, 3):
            for offset in range(3):
                track_id = attr * 10 + offset
                conn.execute(
                    "INSERT INTO live_track_m VALUES (?, ?, ?)",
                    (track_id, f"MF Track {track_id}", f"assets/sound/music/m_{track_id}.mp3"),
                )
                conn.execute("INSERT INTO live_time_m VALUES (?, 120.0)", (track_id,))
                for diff in (1, 2, 3, 4, 6):
                    next_setting += 1
                    next_diff += 1
                    conn.execute(
                        "INSERT INTO live_setting_m VALUES (?, ?, ?, 2, ?, 'Live_0001.json', 10000, 20000, 30000, 40000, 20, 40, 60, 95, 0, 0)",
                        (next_setting, track_id, diff, attr),
                    )
                    conn.execute("INSERT INTO normal_live_m VALUES (?, ?, 5)", (next_diff, next_setting))
        conn.executescript("""
            CREATE TABLE unit_m (unit_id INTEGER PRIMARY KEY);
            INSERT INTO unit_m VALUES (1);
            CREATE TABLE kg_item_m (
                item_id INTEGER PRIMARY KEY,
                item_category_id INTEGER NOT NULL,
                item_sub_category_id INTEGER NOT NULL
            );
            INSERT INTO kg_item_m VALUES (1, 1, 1);
            """)
        conn.commit()


class ScheduleValidationTest(unittest.TestCase):
    def test_default_empty_schedule_and_none_config(self) -> None:
        empty = schedule.load(EVENTS / "schedule.json")
        self.assertEqual(empty.events, ())
        with unittest.mock.patch.object(config.CONFIG_DATA.static_assets, "base_dir", ""):
            self.assertIs(schedule.current(), schedule.EMPTY)

    def test_window_time_order_validation(self) -> None:
        # Valid boundary equalities: open == start < end == settle_until == close
        window = schedule.Window(100, 100, 200, 200, 200)
        self.assertEqual(window.phase(99), schedule.EventPhase.HIDDEN)
        self.assertEqual(window.phase(100), schedule.EventPhase.ACTIVE)
        self.assertEqual(window.phase(200), schedule.EventPhase.HIDDEN)

        for args in (
            (101, 100, 200, 200, 300),
            (100, 200, 200, 200, 300),
            (100, 150, 200, 199, 300),
            (100, 150, 200, 250, 249),
            (-1, 100, 200, 250, 300),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                schedule.Window(*args)

    def test_unique_ids_keys_and_marathon_overlap_validation(self) -> None:
        e1 = _make_event(schedule.EventType.MARATHON, 1, "m1", 1000, 2000)
        e2 = _make_event(schedule.EventType.SCORE_MATCH, 1, "sm1", 1000, 2000)
        with self.assertRaises(ValueError):
            schedule.EventScheduler([e1, e2])

        e3 = _make_event(schedule.EventType.SCORE_MATCH, 2, "m1", 1000, 2000)
        with self.assertRaises(ValueError):
            schedule.EventScheduler([e1, e3])

        # Overlapping active Marathon windows must be rejected
        m_overlap = _make_event(schedule.EventType.MARATHON, 2, "m2", 1999, 3000)
        with self.assertRaises(ValueError):
            schedule.EventScheduler([e1, m_overlap])

        # Adjacent non-overlapping Marathon windows are allowed
        m_adjacent = _make_event(schedule.EventType.MARATHON, 2, "m2", 2000, 3000)
        # Concurrent non-Marathon events are allowed and ordered by (start_at, event_id)
        sm_same = _make_event(schedule.EventType.SCORE_MATCH, 11, "sm11", 1000, 2500)
        mf_earlier = _make_event(schedule.EventType.MEDLEY_FESTIVAL, 39, "mf39", 900, 2500)
        td_same = _make_event(schedule.EventType.TEAM_DUTY, 5, "td5", 1000, 2500)
        scheduler = schedule.EventScheduler([m_adjacent, sm_same, td_same, e1, mf_earlier])
        self.assertEqual([ev.event_id for ev in scheduler.events], [39, 1, 5, 11, 2])

    def test_svinfo_test_instance_reads_schedule_without_env(self) -> None:
        legacy_sched = schedule.load(EVENTS / "schedule.legacy.json")
        with unittest.mock.patch.object(schedule, "current", return_value=legacy_sched):
            self.assertEqual(svinfo.test_instance(), "github-51376")

    def test_cf_can_keep_server_identity_when_medley_stops(self) -> None:
        marker = {"server_info_instance": "github-51376"}
        cf = _make_event(schedule.EventType.CHALLENGE_FESTIVAL, 69, "cf", 1000, 2000, options=marker)
        for enabled in (True, False):
            mf = _make_event(schedule.EventType.MEDLEY_FESTIVAL, 39, "mf", 1000, 2000, options=marker, enabled=enabled)
            with unittest.mock.patch.object(schedule, "current", return_value=schedule.EventScheduler([mf, cf])):
                self.assertEqual(svinfo.test_instance(), "github-51376")

    def test_marathon_current_period_prefers_active_over_results(self) -> None:
        p1 = _make_event(
            schedule.EventType.MARATHON, 1, "m-results", 1000, 2000, rules={"key": "m-results", "event_id": 1}
        )
        p2 = _make_event(
            schedule.EventType.MARATHON, 2, "m-active", 2000, 3000, rules={"key": "m-active", "event_id": 2}
        )
        scheduler = schedule.EventScheduler([p1, p2])
        with unittest.mock.patch.object(schedule, "current", return_value=scheduler):
            # At t=2500: p1 is RESULTS (sorts first), p2 is ACTIVE -> active=False must prefer p2
            with unittest.mock.patch.object(util, "time", return_value=2500):
                self.assertEqual(marathon.current_period(active=False)["key"], "m-active")
                self.assertEqual(marathon.current_period(active=True)["key"], "m-active")
            # At t=3500: both are RESULTS -> active=False falls back to first non-HIDDEN (p1)
            with unittest.mock.patch.object(util, "time", return_value=3500):
                self.assertEqual(marathon.current_period(active=False)["key"], "m-results")
                self.assertIsNone(marathon.current_period(active=True))

    def test_non_int_event_id_raises_value_error_before_sort(self) -> None:
        bad = _make_event(schedule.EventType.MARATHON, "1", "m-bad", 1000, 2000)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            schedule.EventScheduler([bad])


class V1CompatibilityAndMFJsonTest(unittest.TestCase):
    def test_v1_hashes_match_across_all_four_engines(self) -> None:
        schedule.load.cache_clear()
        sched = schedule.load(EVENTS / "schedule.legacy.json")

        # 1. Marathon rule_hash
        m_policy = marathon.load_policy(EVENTS / "marathon_rules.json")
        for period in m_policy["periods"]:
            ev = sched.by_key[period["key"]]
            self.assertEqual(
                hashlib.sha256(marathon.dump(ev.rules).encode()).hexdigest(),
                hashlib.sha256(marathon.dump(period).encode()).hexdigest(),
            )

        # 2. Score Match rule_hash
        sm_raw = json.loads((EVENTS / "score_match_zero_20261121.json").read_text("utf-8"))
        sm_ev = sched.by_key[sm_raw["instance"]]

        def sm_hash(rules: dict) -> str:
            cleaned = {k: v for k, v in rules.items() if k != "enabled"}
            return hashlib.sha256(score_match.dump(cleaned).encode()).hexdigest()

        self.assertEqual(sm_hash(sm_ev.rules), sm_hash(sm_raw))

        # 3. Medley Festival single JSON vs .mfpack package_sha256
        mf_pack, _ = medley_archive.import_package(EVENTS / "medley_51376/jp-037.mfpack")
        mf_json = medley_catalog.load_package(EVENTS / "medley_51376/jp-037.json")
        mf_ev = sched.by_id[mf_pack.event.instance_id]
        self.assertEqual(mf_json.sha256, mf_pack.sha256)
        self.assertEqual(mf_ev.rules.sha256, mf_pack.sha256)
        self.assertEqual(len(mf_json.event.songs), len(mf_pack.event.songs))
        self.assertEqual(len(mf_json.event.rewards), len(mf_pack.event.rewards))

        # 4. Team Duty rule_hash
        td_raw = json.loads((EVENTS / "team_duty_test.json").read_text("utf-8"))
        td_rules = team_duty_rules.Rules.model_validate_json(json.dumps(td_raw["policy"]))
        td_ev = sched.by_key[td_rules.instance]
        self.assertEqual(td_ev.rules.digest(), td_rules.digest())


class V2SimplifiedConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.live_db = self.tmpdir / "live.sqlite3"
        _create_live_db(self.live_db)
        self.enterContext(
            unittest.mock.patch.object(
                marathon,
                "client_database",
                side_effect=lambda name: sqlite3.connect(self.live_db),
            )
        )

    def _base_v2(self, event_type: str, event_id: int, instance_key: str, preset: str) -> dict:
        return {
            "schema_version": 2,
            "event_type": event_type,
            "event_id": event_id,
            "instance_key": instance_key,
            "name": f"Test {event_type}",
            "description": f"Desc {event_type}",
            "member_category": 1,
            "schedule": {
                "open_at": "2026-12-10T00:00:00+00:00",
                "start_at": "2026-12-10T01:00:00+00:00",
                "end_at": "2026-12-15T01:00:00+00:00",
                "settle_until": "2026-12-15T02:00:00+00:00",
                "close_at": "2026-12-17T01:00:00+00:00",
            },
            "client_gate": {},
            "presentation": {},
            "cheer_units": [],
            "rule_preset": str((EVENTS / "presets" / preset).resolve()),
            "rules_override": {},
            "content": {"songs": [{"live_difficulty_id": 1001}, {"live_difficulty_id": 1002}]},
        }

    def test_mf_event_difficulty_id_uses_explicit_master_setting(self) -> None:
        with contextlib.closing(marathon.client_database("live")) as db:
            db.row_factory = sqlite3.Row
            kind = schedule.EventType.MEDLEY_FESTIVAL
            original = simplified.compile_song(db, kind, {"live_difficulty_id": 1001})
            entry = {"live_difficulty_id": 300025, "live_setting_id": original["live_setting_id"]}
            self.assertEqual(simplified.compile_song(db, kind, entry), original | {"live_difficulty_id": 300025})
            with self.assertRaisesRegex(ValueError, "Unknown live_setting_id"):
                simplified.compile_song(db, kind, entry | {"live_setting_id": 99999999})
            with self.assertRaisesRegex(ValueError, "Unknown live_difficulty_id"):
                simplified.compile_song(db, schedule.EventType.SCORE_MATCH, entry)

    def test_compile_all_four_v2_event_types_with_presets_and_live_db(self) -> None:
        # Marathon v2
        m_doc = self._base_v2("marathon", 201, "v2-marathon-1", "marathon_default.json")
        m_doc["presentation"] = {
            "banner_asset": "assets/image/event/m_banner.png",
            "point_icon_asset": "assets/image/event/m_icon.png",
            "point_name": "Token",
        }
        m_doc["rules_override"] = {"normal_point_per_token": 2}
        m_ev = simplified.compile_event(m_doc, self.tmpdir)
        self.assertEqual(m_ev.event_type, schedule.EventType.MARATHON)
        self.assertEqual(m_ev.rules["normal_point_per_token"], 2)
        self.assertEqual([s["setting_id"] for s in m_ev.rules["songs"]], [101, 102])
        self.assertEqual([s["cost"] for s in m_ev.rules["songs"]], [5, 25])

        # Score Match v2
        sm_doc = self._base_v2("score_match", 202, "v2-sm-1", "score_match_default.json")
        sm_doc["presentation"] = {"art_key": "sif006-first-sm-art-r2"}
        sm_doc["rules_override"] = {"initial_rating": 1200}
        sm_ev = simplified.compile_event(sm_doc, self.tmpdir)
        self.assertEqual(sm_ev.event_type, schedule.EventType.SCORE_MATCH)
        self.assertEqual(sm_ev.rules["initial_rating"], 1200)
        self.assertEqual(sm_ev.rules["songs"][0]["name"], "Bokura no LIVE")
        self.assertEqual(sm_ev.rules["songs"][0]["sound_asset"], "assets/sound/music/m_001.mp3")

        # Medley Festival v2
        mf_doc = self._base_v2("medley_festival", 203, "v2-mf-1", "medley_default.json")
        mf_doc["presentation"] = {
            "banner": "assets/image/event/mf_banner.png",
            "background": "assets/image/event/mf_bg.png",
            "title": "assets/image/event/mf_title.png",
            "bgm_id": 1,
            "files": {
                "assets/image/event/mf_banner.png": "0" * 64,
                "assets/image/event/mf_bg.png": "1" * 64,
                "assets/image/event/mf_title.png": "2" * 64,
            },
        }
        mf_doc["rules_override"] = {"reroll_cost": 2500, "encore_enabled": False}
        mf_doc["content"]["songs"] = [{"live_difficulty_id": 2000 + i} for i in range(1, 46)]
        mf_ev = simplified.compile_event(mf_doc, self.tmpdir)
        self.assertEqual(mf_ev.event_type, schedule.EventType.MEDLEY_FESTIVAL)
        self.assertEqual(mf_ev.rules.rules.reroll_cost, 2500)
        self.assertEqual(len(mf_ev.rules.event.songs), 45)
        expected_sha = hashlib.sha256((ROOT / "resources/beatmaps/Live_0001.json").read_bytes()).hexdigest()
        self.assertEqual(mf_ev.rules.event.songs[0].chart_sha256, expected_sha)

        # Team Duty v2 (auto-generates assets_data from live.db + beatmaps)
        td_doc = self._base_v2("team_duty", 204, "v2-td-1", "team_duty_default.json")
        td_doc["presentation"] = {"banner_asset": "assets/image/event/td_banner.png"}
        td_doc["rules_override"] = {"public_wait": 45}
        td_ev = simplified.compile_event(td_doc, self.tmpdir)
        self.assertEqual(td_ev.event_type, schedule.EventType.TEAM_DUTY)
        self.assertEqual(td_ev.rules.public_wait, 45)
        self.assertEqual(td_ev.options["lp_costs"], {"1": 5, "4": 25})
        self.assertEqual(set(td_ev.options["assets_data"].keys()), {"1001", "1002"})
        self.assertEqual(td_ev.options["assets_data"]["1001"]["song"]["name"], "Bokura no LIVE")

        # External v2 file referenced from schedule.json without repeating schema_version on the entry
        v2_file = self.tmpdir / "m_v2.json"
        v2_file.write_text(json.dumps(m_doc), encoding="utf-8")
        sched_file = self.tmpdir / "schedule.json"
        sched_file.write_text(
            json.dumps({"schema_version": 1, "events": [{"path": "m_v2.json"}]}),
            encoding="utf-8",
        )
        schedule.load.cache_clear()
        loaded = schedule.load(sched_file)
        self.assertEqual([ev.event_id for ev in loaded.events], [201])

    def test_v2_preset_mismatch_and_unknown_song_fail(self) -> None:
        bad = self._base_v2("marathon", 205, "v2-bad-1", "score_match_default.json")
        with self.assertRaises(ValueError):
            simplified.compile_event(bad, self.tmpdir)

        missing_song = self._base_v2("marathon", 206, "v2-bad-2", "marathon_default.json")
        missing_song["content"]["songs"] = [{"live_difficulty_id": 999999}]
        with self.assertRaises(ValueError):
            simplified.compile_event(missing_song, self.tmpdir)

    def test_v2_free_live_song_without_capital_value_and_missing_live_time(self) -> None:
        # Marathon with free_live_m chart: explicit cost succeeds; missing cost raises ValueError (not KeyError)
        m_doc = self._base_v2("marathon", 210, "v2-free-m", "marathon_default.json")
        m_doc["presentation"] = {
            "banner_asset": "assets/image/event/m_banner.png",
            "point_icon_asset": "assets/image/event/m_icon.png",
            "point_name": "Token",
        }
        m_doc["content"]["songs"] = [{"live_difficulty_id": 3001, "cost": 15}]
        m_ev = simplified.compile_event(m_doc, self.tmpdir)
        self.assertEqual(m_ev.rules["songs"][0]["cost"], 15)

        m_doc["content"]["songs"] = [{"live_difficulty_id": 3001}]
        with self.assertRaises(ValueError):
            simplified.compile_event(m_doc, self.tmpdir)

        # Team Duty with free_live_m chart: explicit lp succeeds; missing lp raises ValueError (not KeyError)
        td_doc = self._base_v2("team_duty", 211, "v2-free-td", "team_duty_default.json")
        td_doc["presentation"] = {"banner_asset": "assets/image/event/td_banner.png"}
        td_doc["content"]["songs"] = [{"live_difficulty_id": 3001, "lp": 20}]
        td_ev = simplified.compile_event(td_doc, self.tmpdir)
        self.assertEqual(td_ev.rules.songs[0].lp, 20)

        td_doc["content"]["songs"] = [{"live_difficulty_id": 3001}]
        with self.assertRaises(ValueError):
            simplified.compile_event(td_doc, self.tmpdir)

        # Missing live_time_m entry raises ValueError unless duration is explicitly supplied
        td_doc["content"]["songs"] = [{"live_difficulty_id": 3002}]
        with self.assertRaises(ValueError):
            simplified.compile_event(td_doc, self.tmpdir)

        td_doc["content"]["songs"] = [{"live_difficulty_id": 3002, "duration": 125}]
        td_ev2 = simplified.compile_event(td_doc, self.tmpdir)
        self.assertEqual(td_ev2.rules.songs[0].duration, 125)


class MultiEventDispatchAndMarkerlessRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmpdir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = sqlalchemy.ext.asyncio.create_async_engine(
            f"sqlite+aiosqlite:///{tmpdir / 'events.sqlite3'}",
            connect_args={"autocommit": False},
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = sqlalchemy.ext.asyncio.async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(unittest.mock.patch.object(main, "sessionmaker", self.sessions))
        async with self.engine.begin() as conn:
            await conn.run_sync(team_duty_db.metadata.create_all)
            await conn.run_sync(main.DestinyFriendMutex.__table__.create)
            await conn.run_sync(medley_tables.Receipt.__table__.create)
        async with self.sessions.begin() as session:
            session.add(main.DestinyFriendMutex(id=1, revision=0))
            await session.execute(team_duty_db.mutex.insert().values(id=1, revision=0))

        # Build a schedule where all 4 event types are concurrently in RESULTS phase
        base_sched = schedule.load(EVENTS / "schedule.legacy.json")
        self.now = 1800000000
        results_window = schedule.Window(
            self.now - 10000, self.now - 9000, self.now - 2000, self.now - 1000, self.now + 5000
        )

        sm_ev = copy.deepcopy(base_sched.instances(schedule.EventType.SCORE_MATCH)[0])
        sm_rules = copy.deepcopy(sm_ev.rules)
        sm_rules.update(
            open=results_window.open_at,
            start=results_window.start_at,
            end=results_window.end_at,
            close=results_window.close_at,
            finish_grace_seconds=1000,
        )
        self.sm_event = schedule.Event(
            schedule.EventType.SCORE_MATCH, sm_ev.event_id, sm_ev.instance_key, results_window, sm_rules, sm_ev.options
        )

        mf_orig = base_sched.instances(schedule.EventType.MEDLEY_FESTIVAL)[0]
        mf_event_model = mf_orig.rules.event.model_copy(
            update=dict(
                open_at=results_window.open_at,
                start_at=results_window.start_at,
                end_at=results_window.end_at,
                settle_until=results_window.settle_until,
                claim_until=results_window.close_at,
                close_at=results_window.close_at,
            )
        )
        mf_pkg = mf_orig.rules.__class__(mf_event_model, mf_orig.rules.rules)
        self.mf_event = schedule.Event(
            schedule.EventType.MEDLEY_FESTIVAL,
            mf_orig.event_id,
            mf_orig.instance_key,
            results_window,
            mf_pkg,
            mf_orig.options,
        )

        td_orig = base_sched.instances(schedule.EventType.TEAM_DUTY)[0]
        self.td_event = schedule.Event(
            schedule.EventType.TEAM_DUTY,
            td_orig.event_id,
            td_orig.instance_key,
            results_window,
            td_orig.rules,
            copy.deepcopy(td_orig.options),
        )

        self.scheduler = schedule.EventScheduler([self.td_event, self.mf_event, self.sm_event])
        self.enterContext(unittest.mock.patch.object(schedule, "current", return_value=self.scheduler))
        self.enterContext(unittest.mock.patch.object(util, "time", lambda: self.now))

    async def test_concurrent_visibility_and_post_settlement_markerless_refresh_across_restart(self) -> None:
        token = "same-login-session-token"
        async with self.engine.begin() as conn:
            await conn.run_sync(challenge_tables.Base.metadata.create_all)
        window = self.mf_event.window
        rules = challenge_config.load(EVENTS / "challenge_first_0521.json").model_copy(
            update=dict(
                enabled=True,
                start_at=window.start_at,
                end_at=window.end_at,
                settle_until=window.settle_until,
                close_at=window.close_at,
            )
        )
        cf = schedule.Event(schedule.EventType.CHALLENGE_FESTIVAL, rules.event_id, rules.instance_key, window, rules)
        combined = schedule.EventScheduler([*self.scheduler.events, cf])
        self.enterContext(unittest.mock.patch.object(schedule, "current", return_value=combined))
        # 1. Initial login/download acknowledgement with explicit client markers
        async with idol.BasicSchoolIdolContext() as ctx:
            ctx.token = types.SimpleNamespace(user_id=42)
            ctx.token_text = token
            ctx.request = types.SimpleNamespace(
                url_for=lambda _name, path=None, asset_path=None: f"https://test/static/{path or asset_path}"
            )
            ctx.raw_request_data = {
                "score_match_protocol": 1,
                "mf_assets": self.mf_event.rules.event.native_test_revision,
                "cf_assets": rules.revision,
                "team_duty_protocol": 1,
                "team_duty_assets": 10,
            }
            # Offer & acknowledge SM + TD downloads
            await resources.downloads(ctx, "Android", [])
            await resources.acknowledge(ctx)
            # Initial selector call remembers MF & TD capabilities in DB
            initial = await delivery.listings(ctx)
            self.assertEqual([item.descriptor["event_id"] for item in initial], [11, 39, 69, 102])
            self.assertTrue(all(item.home_asset for item in initial))

        # 2. Simulate server restart (no in-memory state) + markerless refresh after settlement without re-login
        async with idol.BasicSchoolIdolContext() as ctx:
            ctx.token = types.SimpleNamespace(user_id=42)
            ctx.token_text = token
            ctx.raw_request_data = [{"module": "banner", "action": "bannerList"}]
            refreshed = await delivery.listings(ctx)
            self.assertEqual([item.descriptor["event_id"] for item in refreshed], [11, 39, 69, 102])
            for item in refreshed:
                home_banner = item.banner(home=True)
                list_banner = item.banner(home=False)
                for banner in (home_banner, list_banner):
                    self.assertEqual(banner["target_id"], item.descriptor["event_id"])
                    self.assertEqual(banner["start_date"], item.descriptor["open_date"])
                    self.assertEqual(banner["end_date"], item.descriptor["close_date"])
                self.assertTrue(home_banner["asset_path"])
                self.assertTrue(list_banner["asset_path"])

    async def test_shared_dispatch_routes_by_event_id_and_rejects_unknown(self) -> None:
        async with idol.BasicSchoolIdolContext() as ctx:
            ctx.token = types.SimpleNamespace(user_id=42)
            req_sm = marathon.RankRequest(event_id=self.sm_event.event_id)
            req_mf = marathon.RankRequest(event_id=self.mf_event.event_id)
            req_td = marathon.RankRequest(event_id=self.td_event.event_id)
            req_unknown = marathon.RankRequest(event_id=99999)

            with (
                unittest.mock.patch.object(
                    dispatch.score_match_ranking,
                    "response",
                    new=unittest.mock.AsyncMock(return_value=marathon.Wire({"engine": "sm"})),
                ) as sm_mock,
                unittest.mock.patch.object(
                    dispatch.medley_ranking,
                    "board",
                    new=unittest.mock.AsyncMock(return_value=marathon.Wire({"engine": "mf"})),
                ) as mf_mock,
                unittest.mock.patch.object(
                    dispatch.team_duty_rewards,
                    "ranking",
                    new=unittest.mock.AsyncMock(return_value=marathon.Wire({"engine": "td"})),
                ) as td_mock,
            ):
                self.assertEqual((await dispatch.ranking(ctx, req_sm)).root, {"engine": "sm"})
                self.assertEqual((await dispatch.ranking(ctx, req_mf, scores=True)).root, {"engine": "mf"})
                self.assertEqual((await dispatch.ranking(ctx, req_td, friends=True)).root, {"engine": "td"})
                sm_mock.assert_awaited_once()
                mf_mock.assert_awaited_once()
                td_mock.assert_awaited_once()

            with self.assertRaises(idol.error.IdolError) as err:
                await dispatch.ranking(ctx, req_unknown)
            self.assertEqual(err.exception.error_code, idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA)

    async def test_multi_instance_team_duty_content_receipts_are_isolated(self) -> None:
        base_pkg = copy.deepcopy(self.td_event.options["content_package"])
        td_a_rules = self.td_event.rules.model_copy(update=dict(event_id=301, instance="td-multi-a"))
        td_b_rules = self.td_event.rules.model_copy(update=dict(event_id=302, instance="td-multi-b"))
        pkg_a = base_pkg | {"instance": "td-multi-a", "revision": "rev-a", "package_id": 910001}
        pkg_b = base_pkg | {"instance": "td-multi-b", "revision": "rev-b", "package_id": 910002}
        ev_a = schedule.Event(
            schedule.EventType.TEAM_DUTY,
            301,
            "td-multi-a",
            self.td_event.window,
            td_a_rules,
            copy.deepcopy(self.td_event.options) | {"content_package": pkg_a},
        )
        ev_b = schedule.Event(
            schedule.EventType.TEAM_DUTY,
            302,
            "td-multi-b",
            self.td_event.window,
            td_b_rules,
            copy.deepcopy(self.td_event.options) | {"content_package": pkg_b},
        )
        multi = schedule.EventScheduler([ev_a, ev_b])
        with (
            unittest.mock.patch.object(schedule, "current", return_value=multi),
            unittest.mock.patch.object(team_duty_content, "validate_archive", return_value=None),
        ):
            async with idol.BasicSchoolIdolContext() as ctx:
                ctx.token = types.SimpleNamespace(user_id=77)
                ctx.token_text = "multi-td-session"
                ctx.request = types.SimpleNamespace(
                    url_for=lambda _name, path=None, asset_path=None: f"https://test/static/{path or asset_path}"
                )
                ctx.raw_request_data = {"team_duty_protocol": 1, "team_duty_assets": 10}
                await resources.downloads(ctx, "Android", [])
                await resources.acknowledge(ctx)
                with team_duty.using(ev_a):
                    self.assertTrue(await team_duty_content.ready(ctx))
                with team_duty.using(ev_b):
                    self.assertTrue(await team_duty_content.ready(ctx))

            # Verify legacy single-instance KIND fallback still works for matching revision
            async with idol.BasicSchoolIdolContext() as ctx:
                ctx.token = types.SimpleNamespace(user_id=78)
                ctx.token_text = "legacy-td-session"
                await team_duty.put_payload(
                    ctx,
                    0,
                    78,
                    team_duty_content.KIND,
                    dict(
                        session_hash=team_duty_content.session_hash(ctx),
                        revision="rev-a",
                        installed=True,
                    ),
                )
                with team_duty.using(ev_a):
                    self.assertTrue(await team_duty_content.ready(ctx))
                with team_duty.using(ev_b):
                    self.assertFalse(await team_duty_content.ready(ctx))


if __name__ == "__main__":
    unittest.main()


def setUpModule():
    from tests import event_fixtures

    event_fixtures.install_resources()
