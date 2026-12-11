import binascii
import collections.abc
import gzip
import hashlib
import json

import sqlalchemy
import pydantic

from . import common
from . import event_song_goal
from . import item
from . import live_model
from . import marathon
from . import song_catalog
from .. import const
from .. import db
from .. import idol
from .. import util
from ..config import config
from ..db import main
from ..db import live

from typing import Any, Literal, cast, overload


async def unlock_normal_live(context: idol.BasicSchoolIdolContext, user: main.User, live_track_id: int):
    q = sqlalchemy.select(main.NormalLiveUnlock).where(
        main.NormalLiveUnlock.user_id == user.id, main.NormalLiveUnlock.live_track_id == live_track_id
    )
    result = await context.db.main.execute(q)
    if result.scalar() is None:
        context.db.main.add(main.NormalLiveUnlock(user_id=user.id, live_track_id=live_track_id))
        await context.db.main.flush()
        return True
    return False


async def init(context: idol.BasicSchoolIdolContext, user: main.User):
    await unlock_normal_live(context, user, 1)  # Bokura no LIVE Kimi to no LIFE

    # Unlock the rest of the live shows.
    unlocked: set[int] = set()
    q = sqlalchemy.select(live.NormalLive).where(live.NormalLive.default_unlocked_flag == 1)
    result = await context.db.live.execute(q)

    for normallive in result.scalars():
        setting_data = await context.db.live.get(live.LiveSetting, normallive.live_setting_id)
        assert setting_data is not None
        if setting_data.live_track_id not in unlocked:
            if await unlock_normal_live(context, user, setting_data.live_track_id):
                unlocked.add(setting_data.live_track_id)

    await context.db.main.flush()


async def _live_clear_storage_id(context: idol.BasicSchoolIdolContext, live_difficulty_id: int) -> int:
    active = context.get_cache("marathon", "period")
    if active is None and marathon.enabled() and marathon.reserved_song(live_difficulty_id):
        active = await marathon.period(context)
    record, rule = active if active is not None else (None, None)
    storage_id = live_difficulty_id
    if record is not None and marathon.song_for(rule, live_difficulty_id) is not None:
        storage_id = -(record["id"] * 100000 + live_difficulty_id)

    return storage_id


@overload
async def get_live_clear_data(
    context: idol.BasicSchoolIdolContext, /, user: main.User, live_difficulty_id: int, ensure: Literal[False] = False
) -> main.LiveClear | None: ...
@overload
async def get_live_clear_data(
    context: idol.BasicSchoolIdolContext, /, user: main.User, live_difficulty_id: int, ensure: Literal[True]
) -> main.LiveClear: ...


async def get_live_clear_data(
    context: idol.BasicSchoolIdolContext, /, user: main.User, live_difficulty_id: int, ensure: bool = False
):
    storage_id = await _live_clear_storage_id(context, live_difficulty_id)

    q = sqlalchemy.select(main.LiveClear).where(
        main.LiveClear.user_id == user.id, main.LiveClear.live_difficulty_id == storage_id
    )
    result = await context.db.main.execute(q)
    live_clear = result.scalar()

    if ensure and live_clear is None:
        live_setting_info = await get_live_setting_from_difficulty_id(context, live_difficulty_id)
        if live_setting_info is None:
            raise ValueError("invalid live_difficulty_id")

        live_clear = main.LiveClear(
            user_id=user.id, live_difficulty_id=storage_id, difficulty=live_setting_info.difficulty
        )
        context.db.main.add(live_clear)
        await context.db.main.flush()

    return live_clear


async def get_all_live_clear_data(
    context: idol.BasicSchoolIdolContext, user: main.User, /
) -> collections.abc.Iterable[main.LiveClear]:
    q = sqlalchemy.select(main.LiveClear).where(main.LiveClear.user_id == user.id)
    result = await context.db.main.execute(q)
    return result.scalars()


async def live_status_from_live_clear(
    context: idol.BasicSchoolIdolContext,
    live_difficulty_id: int,
    /,
    live_clear: main.LiveClear | None,
    *,
    missing_status: int = 1,
):
    if live_clear is None:
        return live_model.LiveStatus(
            live_difficulty_id=live_difficulty_id,
            status=missing_status,
            hi_score=0,
            hi_combo_count=0,
            clear_cnt=0,
            achieved_goal_id_list=[],
        )
    else:
        return live_model.LiveStatus(
            live_difficulty_id=live_difficulty_id,
            status=1 + (live_clear.clear_cnt > 0),
            hi_score=live_clear.hi_score,
            hi_combo_count=live_clear.hi_combo_cnt,
            clear_cnt=live_clear.clear_cnt,
            achieved_goal_id_list=await get_achieved_goal_id_list(context, live_clear),
        )


async def get_normal_live_clear_status(context: idol.BasicSchoolIdolContext, user: main.User):
    q = sqlalchemy.select(main.NormalLiveUnlock.live_track_id).where(main.NormalLiveUnlock.user_id == user.id)
    result = await context.db.main.execute(q)
    live_status_result: list[live_model.LiveStatus] = []
    clear_data = {row.live_difficulty_id: row for row in await get_all_live_clear_data(context, user)}

    catalog = song_catalog.get_metadata()
    for live_track_id in result.scalars():
        if live_track_id in catalog.disabled_track_ids:
            continue
        live_setting_ids = await get_live_setting_ids_from_track_id(context, live_track_id)

        q = sqlalchemy.select(live.NormalLive.live_difficulty_id).where(
            live.NormalLive.live_setting_id.in_(live_setting_ids)
        )
        result = await context.db.live.execute(q)

        for live_difficulty_id in result.scalars():
            if live_difficulty_id in catalog.disabled_difficulty_ids:
                continue
            live_status_result.append(
                await live_status_from_live_clear(context, live_difficulty_id, clear_data.get(live_difficulty_id))
            )

    return live_status_result


async def get_normal_live_clear_status_of_track(
    context: idol.BasicSchoolIdolContext, user: main.User, live_track_id: int
):
    catalog = song_catalog.get_metadata()
    if live_track_id in catalog.disabled_track_ids:
        return []

    live_status_result: list[live_model.LiveStatus] = []
    live_setting_ids = await get_live_setting_ids_from_track_id(context, live_track_id)

    q = sqlalchemy.select(live.NormalLive.live_difficulty_id).where(
        live.NormalLive.live_setting_id.in_(live_setting_ids)
    )
    result = await context.db.live.execute(q)
    for live_difficulty_id in result.scalars():
        if live_difficulty_id in catalog.disabled_difficulty_ids:
            continue
        live_clear = await get_live_clear_data(context, user, live_difficulty_id)
        live_status_result.append(await live_status_from_live_clear(context, live_difficulty_id, live_clear))

    return live_status_result


async def get_live_info_table(context: idol.BasicSchoolIdolContext, live_difficulty_id: int, /):
    active = context.get_cache("marathon", "period")
    rule = active[1] if active is not None else None
    if active is None and marathon.enabled() and marathon.reserved_song(live_difficulty_id):
        current = marathon.current_period()
        if current is not None:
            rule = marathon.event_charts.effective_period(context, current, marathon.get_policy()["periods"])
    song = marathon.song_for(rule, live_difficulty_id)
    if song is not None:
        free = bool(context.get_cache("marathon", "free_token"))
        return live.SpecialLive(
            live_difficulty_id=live_difficulty_id,
            live_setting_id=song["setting_id"],
            capital_type=1 if free else 2,
            capital_value=0 if free else song["cost"],
            c_rank_complete=1,
            b_rank_complete=2,
            a_rank_complete=3,
            s_rank_complete=5,
        )

    return await get_client_live_info(context, live_difficulty_id)


@common.context_cacheable("live_info")
async def get_client_live_info(context: idol.BasicSchoolIdolContext, live_difficulty_id: int, /):
    live_info = await context.db.live.get(live.SpecialLive, live_difficulty_id)
    if live_info is None:
        live_info = await context.db.live.get(live.NormalLive, live_difficulty_id)
    return live_info


@common.context_cacheable("live_setting")
async def get_live_setting(context: idol.BasicSchoolIdolContext, live_setting_id: int, /):
    return await db.get_decrypted_row(context.db.live, live.LiveSetting, live_setting_id)


@common.context_cacheable("live_capital_value")
async def get_live_lp(context: idol.BasicSchoolIdolContext, live_difficulty_id: int, /):
    live_info = await get_live_info_table(context, live_difficulty_id)
    if live_info is None:
        return None

    return live_info.capital_value


@common.context_cacheable("live_setting_from_difficulty")
async def get_live_setting_from_difficulty_id(context: idol.BasicSchoolIdolContext, live_difficulty_id: int, /):
    live_info = await get_live_info_table(context, live_difficulty_id)
    if live_info is None:
        return None

    return await get_live_setting(context, live_info.live_setting_id)


async def is_live_disabled(
    context: idol.BasicSchoolIdolContext, difficulty_id: int, *, setting_id: int | None = None
) -> bool:
    catalog = song_catalog.get_metadata()
    if difficulty_id in catalog.disabled_difficulty_ids:
        return True
    if not catalog.disabled_track_ids:
        return False
    setting = (
        await get_live_setting_from_difficulty_id(context, difficulty_id)
        if setting_id is None
        else await get_live_setting(context, setting_id)
    )
    return setting is not None and setting.live_track_id in catalog.disabled_track_ids


async def get_live_info(context: idol.BasicSchoolIdolContext, live_difficulty_id: int, live_setting: live.LiveSetting):
    issued = context.get_cache("marathon", "issued_notes")
    if issued is not None and issued[0] == live_difficulty_id:
        return live_model.LiveInfoWithNotes(
            live_difficulty_id=live_difficulty_id,
            ac_flag=live_setting.ac_flag,
            swing_flag=live_setting.swing_flag,
            notes_list=[live_model.LiveNote.model_validate(note) for note in issued[1]],
        )

    beatmap_protocol = config.get_beatmap_provider_protocol()
    beatmap_data = await beatmap_protocol.get_beatmap_data(live_setting.notes_setting_asset, context)
    if beatmap_data is None:
        return None

    # TODO: Randomize
    return live_model.LiveInfoWithNotes(
        live_difficulty_id=live_difficulty_id,
        ac_flag=live_setting.ac_flag,
        swing_flag=live_setting.swing_flag,
        notes_list=[
            live_model.LiveNote(
                timing_sec=l.timing_sec,
                notes_attribute=l.notes_attribute,
                notes_level=l.notes_level,
                effect=l.effect,
                effect_value=l.effect_value,
                position=l.position,
                speed=l.speed,
                vanish=l.vanish,
            )
            for l in beatmap_data
        ],
    )


async def get_live_info_without_notes(
    context: idol.BasicSchoolIdolContext, live_difficulty_id: int, live_setting: live.LiveSetting
):
    return live_model.LiveInfo(
        live_difficulty_id=live_difficulty_id,
        ac_flag=live_setting.ac_flag,
        swing_flag=live_setting.swing_flag,
    )


@common.context_cacheable("live_goal_reward")
async def get_goal_list_by_live_difficulty_id(context: idol.BasicSchoolIdolContext, live_difficulty_id: int, /):
    q = sqlalchemy.select(live.LiveGoalReward).where(live.LiveGoalReward.live_difficulty_id == live_difficulty_id)
    result = await context.db.live.execute(q)
    return list(result.scalars())


MAX_INT = 2147483647


def make_rank_range(live_info: live.CommonLive, live_setting: live.LiveSetting):
    return {
        # Note: The ranges are in reverse order
        const.LIVE_GOAL_TYPE.SCORE: [
            range(live_setting.s_rank_score, MAX_INT),
            range(live_setting.a_rank_score, live_setting.s_rank_score),
            range(live_setting.b_rank_score, live_setting.a_rank_score),
            range(live_setting.c_rank_score, live_setting.b_rank_score),
        ],
        const.LIVE_GOAL_TYPE.COMBO: [
            range(live_setting.s_rank_combo, MAX_INT),
            range(live_setting.a_rank_combo, live_setting.s_rank_combo),
            range(live_setting.b_rank_combo, live_setting.a_rank_combo),
            range(live_setting.c_rank_combo, live_setting.b_rank_combo),
        ],
        const.LIVE_GOAL_TYPE.CLEAR: [
            range(live_info.s_rank_complete, MAX_INT),
            range(live_info.a_rank_complete, live_info.s_rank_complete),
            range(live_info.b_rank_complete, live_info.a_rank_complete),
            range(live_info.c_rank_complete, live_info.b_rank_complete),
        ],
    }


def get_index_of_range(
    value: int, seq: collections.abc.Iterable[collections.abc.Sequence[int]], start: int = 0, default: int = -1
):
    for i, r in enumerate(seq, start):
        if value in r:
            return i

    return default


LIVE_GOAL_TYPES = (const.LIVE_GOAL_TYPE.SCORE, const.LIVE_GOAL_TYPE.COMBO, const.LIVE_GOAL_TYPE.CLEAR)


def get_live_ranks(live_info: live.CommonLive, live_setting: live.LiveSetting, score: int, combo: int, clears: int):
    rank_ranges = make_rank_range(live_info, live_setting)
    score_rank = get_index_of_range(score, rank_ranges[const.LIVE_GOAL_TYPE.SCORE], 1, 5)
    combo_rank = get_index_of_range(combo, rank_ranges[const.LIVE_GOAL_TYPE.COMBO], 1, 5)
    clear_rank = get_index_of_range(clears, rank_ranges[const.LIVE_GOAL_TYPE.CLEAR], 1, 5)
    return score_rank, combo_rank, clear_rank


async def get_achieved_goal_id_list(context: idol.BasicSchoolIdolContext, clear_info: main.LiveClear):
    if clear_info.live_difficulty_id < 0:
        return await event_song_goal.achieved(context, clear_info)
    live_info = await get_live_info_table(context, clear_info.live_difficulty_id)
    result: list[int] = []
    if live_info is not None:
        live_setting = await get_live_setting(context, live_info.live_setting_id)
        if live_setting is not None:
            # Sort out the goal rewards
            goal_list = await get_goal_list_by_live_difficulty_id(context, clear_info.live_difficulty_id)
            goal_list_by_type = dict(
                (
                    i,
                    sorted(
                        filter(lambda g: g.live_goal_type == i, goal_list),
                        key=lambda g: g.rank,
                    ),
                )
                for i in const.LIVE_GOAL_TYPE
            )
            score_rank, combo_rank, clear_rank = get_live_ranks(
                live_info, live_setting, clear_info.hi_score, clear_info.hi_combo_cnt, clear_info.clear_cnt
            )
            result.extend(
                g.live_goal_reward_id for g in goal_list_by_type[const.LIVE_GOAL_TYPE.SCORE] if score_rank <= g.rank
            )
            result.extend(
                g.live_goal_reward_id for g in goal_list_by_type[const.LIVE_GOAL_TYPE.COMBO] if combo_rank <= g.rank
            )
            result.extend(
                g.live_goal_reward_id for g in goal_list_by_type[const.LIVE_GOAL_TYPE.CLEAR] if clear_rank <= g.rank
            )

    return result


async def get_goal_rewards(context: idol.BasicSchoolIdolContext, goal_ids: list[int]):
    q = sqlalchemy.select(live.LiveGoalReward).where(live.LiveGoalReward.live_goal_reward_id.in_(goal_ids))
    result = await context.db.live.execute(q)
    return [
        item.item_model.Item(
            add_type=const.ADD_TYPE(k.add_type),
            item_id=k.item_id,
            amount=k.amount,
            item_category_id=k.item_category_id or 0,
            reward_box_flag=False,
        )
        for k in result.scalars()
    ]


@common.context_cacheable("live_setting_ids_from_track")
async def get_live_setting_ids_from_track_id(context: idol.BasicSchoolIdolContext, live_track_id: int, /):
    q = sqlalchemy.select(live.LiveSetting.live_setting_id).where(live.LiveSetting.live_track_id == live_track_id)
    result = await context.db.live.execute(q)
    return list(result.scalars())


async def has_normal_live_unlock(context: idol.BasicSchoolIdolContext, user: main.User, live_track_id: int):
    q = sqlalchemy.select(main.NormalLiveUnlock).where(
        main.NormalLiveUnlock.user_id == user.id, main.NormalLiveUnlock.live_track_id == live_track_id
    )
    result = await context.db.main.execute(q)
    return result.scalar() is not None


async def get_all_normal_live_unlock(
    context: idol.BasicSchoolIdolContext, user: main.User, /
) -> collections.abc.Iterable[int]:
    q = sqlalchemy.select(main.NormalLiveUnlock.live_track_id).where(main.NormalLiveUnlock.user_id == user.id)
    result = await context.db.main.execute(q)
    return result.scalars()


async def get_live_in_progress(context: idol.BasicSchoolIdolContext, user: main.User, *, for_update: bool = False):
    q = sqlalchemy.select(main.LiveInProgress).where(main.LiveInProgress.user_id == user.id)
    if for_update:
        q = q.with_for_update().execution_options(populate_existing=True)
    result = await context.db.main.execute(q)
    return result.scalar()


async def clean_live_in_progress(context: idol.BasicSchoolIdolContext, user: main.User):
    await context.db.main.execute(
        sqlalchemy.delete(main.DestinyRewardEggLive).where(main.DestinyRewardEggLive.user_id == user.id)
    )
    q = sqlalchemy.delete(main.LiveInProgress).where(main.LiveInProgress.user_id == user.id)
    result = cast(sqlalchemy.CursorResult, await context.db.main.execute(q))
    return result.rowcount > 0


async def register_live_in_progress(
    context: idol.BasicSchoolIdolContext,
    user: main.User,
    party_user: main.User,
    lp_factor: int,
    unit_deck_id: int,
    deck_data_bytes: bytes,
    *,
    master_challenge_request_key: str | None = None,
):
    live_in_progress = await get_live_in_progress(context, user)
    if live_in_progress is None:
        wip = main.LiveInProgress(
            user_id=user.id,
            party_user_id=party_user.id,
            lp_factor=lp_factor,
            unit_deck_id=unit_deck_id,
            deck_data=deck_data_bytes,
            master_challenge_request_key=master_challenge_request_key,
        )
        context.db.main.add(wip)
    else:
        if await marathon.live_run(context, user.id) is not None:
            marathon.reject("a Marathon live is already in progress; resume or abandon it")
        await context.db.main.execute(
            sqlalchemy.delete(main.DestinyRewardEggLive).where(main.DestinyRewardEggLive.user_id == user.id)
        )
        live_in_progress.party_user_id = party_user.id
        live_in_progress.lp_factor = lp_factor
        live_in_progress.unit_deck_id = unit_deck_id
        live_in_progress.deck_data = deck_data_bytes
        live_in_progress.master_challenge_request_key = master_challenge_request_key
        live_in_progress.random_live_token = None
    await context.db.main.flush()


async def get_live_track_info(context: idol.BasicSchoolIdolContext, live_track_id: int, /):
    live_track = await db.get_decrypted_row(context.db.live, live.LiveTrack, live_track_id)
    if live_track is None:
        raise ValueError(f"track info of live_track_id {live_track_id} not found")

    return live_track


async def get_special_live_rotation_time_modulo(context: idol.BasicSchoolIdolContext, /):
    q = sqlalchemy.select(live.SpecialLiveRotation)
    result = await context.db.live.execute(q)
    rotation_group_time: dict[int, list[tuple[int, int]]] = {}

    for row in result.scalars():
        group = rotation_group_time.setdefault(row.rotation_group_id, [])
        unix_timestamp = util.datetime_to_timestamp(row.base_date)
        group.append((row.live_difficulty_id, unix_timestamp // 86400))

    return rotation_group_time


async def get_special_live_rotation_difficulty_id(context: idol.BasicSchoolIdolContext, /):
    rotation_group_time = await get_special_live_rotation_time_modulo(context)
    result: dict[int, int] = {}
    current_day = util.get_days_since_unix()

    for group_id, live_list in rotation_group_time.items():
        current_day_modulo = current_day % len(live_list)

        for live_difficulty_id, day_time in live_list:
            if day_time % len(live_list) == current_day_modulo:
                result[group_id] = live_difficulty_id
                break

    return result


async def _live_clear_status_many(
    context: idol.BasicSchoolIdolContext, user: main.User, difficulty_ids: collections.abc.Iterable[int]
) -> list[live_model.LiveStatus]:
    # Fetch player records once; remote PostgreSQL latency otherwise adds up per song.
    clear_data = {row.live_difficulty_id: row for row in await get_all_live_clear_data(context, user)}
    result: list[live_model.LiveStatus] = []
    for difficulty_id in difficulty_ids:
        storage_id = await _live_clear_storage_id(context, difficulty_id)
        result.append(await live_status_from_live_clear(context, difficulty_id, clear_data.get(storage_id)))
    return result


async def get_special_live_status(context: idol.BasicSchoolIdolContext, /, user: main.User):
    today_b_side_rotation = await get_special_live_rotation_difficulty_id(context)
    enabled_difficulty_ids = [
        difficulty_id
        for difficulty_id in today_b_side_rotation.values()
        if not await is_live_disabled(context, difficulty_id)
    ]
    return await _live_clear_status_many(context, user, enabled_difficulty_ids)


@common.context_cacheable("live_training_from_track_id")
async def get_training_live_difficulty_id_from_live_track_id(
    context: idol.BasicSchoolIdolContext, live_track_id: int, /
):
    q = sqlalchemy.select(live.LiveSetting.live_setting_id).where(
        live.LiveSetting.live_track_id == live_track_id,
        live.LiveSetting.difficulty > 5,
        live.LiveSetting.ac_flag == 0,
    )
    result = await context.db.live.execute(q)
    live_setting_ids = list(result.scalars())

    q = sqlalchemy.select(live.SpecialLive.live_difficulty_id).where(
        live.SpecialLive.live_setting_id.in_(live_setting_ids), live.SpecialLive.exclude_clear_count_flag == 0
    )
    result = await context.db.live.execute(q)
    live_difficulty_ids = set(result.scalars())

    # Make sure it's not in special_live_rotation_m
    q = sqlalchemy.select(live.SpecialLiveRotation.live_difficulty_id).where(
        live.SpecialLiveRotation.live_difficulty_id.in_(live_difficulty_ids)
    )
    result = await context.db.live.execute(q)
    return sorted(live_difficulty_ids - set(result.scalars()))


async def get_training_live_clear_status_of_track(
    context: idol.BasicSchoolIdolContext, user: main.User, live_track_id: int
):
    catalog = song_catalog.get_metadata()
    if live_track_id in catalog.disabled_track_ids:
        return []
    difficulty_ids = await get_training_live_difficulty_id_from_live_track_id(context, live_track_id)
    return await _live_clear_status_many(
        context,
        user,
        (difficulty_id for difficulty_id in difficulty_ids if difficulty_id not in catalog.disabled_difficulty_ids),
    )


async def get_training_live_status(context: idol.BasicSchoolIdolContext, /, user: main.User):
    q = sqlalchemy.select(main.NormalLiveUnlock.live_track_id).where(main.NormalLiveUnlock.user_id == user.id)
    result = await context.db.main.execute(q)
    catalog = song_catalog.get_metadata()
    difficulty_ids: list[int] = []
    for live_track_id in result.scalars():
        if live_track_id not in catalog.disabled_track_ids:
            difficulty_ids.extend(
                difficulty_id
                for difficulty_id in await get_training_live_difficulty_id_from_live_track_id(context, live_track_id)
                if difficulty_id not in catalog.disabled_difficulty_ids
            )
    return await _live_clear_status_many(context, user, difficulty_ids)


class NotesListRoot(pydantic.RootModel):
    root: list[live_model.LiveNote]


async def record_notes_list(context: idol.BasicSchoolIdolContext, notes_list: list[live_model.LiveNote], /):
    notes_list_json = NotesListRoot(notes_list).model_dump_json().encode("utf-8")
    sha256 = hashlib.sha256(notes_list_json, usedforsecurity=False).digest()
    crc32 = binascii.crc32(notes_list_json)

    if config.store_backup_of_notes_list():
        q = sqlalchemy.select(main.NotesListBackup).where(
            main.NotesListBackup.crc32 == crc32, main.NotesListBackup.sha256 == sha256
        )
        result = await context.db.main.execute(q)
        backup_notes = result.scalar()

        if backup_notes is None:
            backup_notes = main.NotesListBackup(crc32=crc32, sha256=sha256, notes_list=gzip.compress(notes_list_json))
            context.db.main.add(backup_notes)
            await context.db.main.flush()

    return crc32, sha256


async def record_precise_score(
    context: idol.BasicSchoolIdolContext,
    /,
    user: main.User,
    live_difficulty_id: int,
    use_skill: bool,
    notes_list: list[live_model.LiveNote],
    precise_log_data: dict[str, Any],
):
    # use_skill = bool(precise_log_data.get("is_skill_on", True))
    q = sqlalchemy.select(main.LiveReplay).where(
        main.LiveReplay.user_id == user.id,
        main.LiveReplay.live_difficulty_id == live_difficulty_id,
        main.LiveReplay.use_skill == use_skill,
    )
    result = await context.db.main.execute(q)
    replay = result.scalar()

    if replay is None:
        replay = main.LiveReplay(
            user_id=user.id,
            live_difficulty_id=live_difficulty_id,
            use_skill=use_skill,
            timestamp=0,
            notes_crc32=0,
            notes_sha256=b"",
            precise_log=b"",
        )
        context.db.main.add(replay)

    replay.timestamp = util.time()
    replay.notes_crc32, replay.notes_sha256 = await record_notes_list(context, notes_list)
    replay.precise_log = gzip.compress(json.dumps(precise_log_data).encode("utf-8"))
    await context.db.main.flush()


async def pull_precise_score_with_beatmap(
    context: idol.BasicSchoolIdolContext, /, user: main.User, live_difficulty_id: int, use_skill: bool
):
    q = sqlalchemy.select(main.LiveReplay).where(
        main.LiveReplay.user_id == user.id,
        main.LiveReplay.live_difficulty_id == live_difficulty_id,
        main.LiveReplay.use_skill == use_skill,
    )
    result = await context.db.main.execute(q)
    replay = result.scalar()
    if replay is None:
        return None

    # Get notes cache
    q = sqlalchemy.select(main.NotesListBackup.notes_list).where(
        main.NotesListBackup.crc32 == replay.notes_crc32, main.NotesListBackup.sha256 == replay.notes_sha256
    )
    result = await context.db.main.execute(q)
    notes_list_bytes = result.scalar()
    notes_list = None
    if notes_list_bytes is not None:
        notes_list = NotesListRoot.model_validate_json(gzip.decompress(notes_list_bytes)).root

    if notes_list is None:
        # Try look at current beatmap
        live_setting = await get_live_setting_from_difficulty_id(context, live_difficulty_id)
        if live_setting is None:
            return None

        beatmap_protocol = config.get_beatmap_provider_protocol()
        beatmap_data = await beatmap_protocol.get_beatmap_data(live_setting.notes_setting_asset, context)
        if beatmap_data is None:
            return None

        notes_list_unprocessed = [
            live_model.LiveNote(
                timing_sec=l.timing_sec,
                notes_attribute=l.notes_attribute,
                notes_level=l.notes_level,
                effect=l.effect,
                effect_value=l.effect_value,
                position=l.position,
                speed=l.speed,
                vanish=l.vanish,
            )
            for l in beatmap_data
        ]
        notes_list_bytes = NotesListRoot(notes_list_unprocessed).model_dump_json().encode("utf-8")
        sha256_of_notes = hashlib.sha256(notes_list_bytes, usedforsecurity=False).digest()

        if replay.notes_sha256 == sha256_of_notes:
            notes_list = notes_list_unprocessed

    if notes_list is None:
        return None

    return json.loads(gzip.decompress(replay.precise_log)), notes_list, replay.timestamp


async def get_cleared_live_count(context: idol.BasicSchoolIdolContext, /, user: main.User) -> dict[int, int]:
    q = (
        sqlalchemy.select(main.LiveClear.difficulty, sqlalchemy.func.count())
        .where(main.LiveClear.user_id == user.id, main.LiveClear.clear_cnt > 0)
        .group_by(main.LiveClear.difficulty)
    )
    result = await context.db.main.execute(q)
    return {r[0]: r[1] for r in result}


@common.context_cacheable("adjacent_live_difficulty_id")
async def get_enh_live_difficulty_ids(context: idol.BasicSchoolIdolContext, /, live_difficulty_id: int):
    output: dict[int, int] = {}
    active = context.get_cache("marathon", "period")
    if active is not None and marathon.song_for(active[1], live_difficulty_id) is not None:
        for song in active[1]["songs"]:
            setting = await get_live_setting(context, song["setting_id"])
            if setting is not None:
                output[setting.difficulty] = song["id"]
        return output

    live_info_base = await get_live_info_table(context, live_difficulty_id)
    if live_info_base is None:
        raise ValueError(f"invalid live_difficulty_id {live_difficulty_id}")

    live_setting = await get_live_setting(context, live_info_base.live_setting_id)
    if live_setting is None:
        raise ValueError(f"invalid live_setting_id {live_info_base.live_setting_id}")

    q = sqlalchemy.select(live.LiveSetting).where(
        live.LiveSetting.live_track_id == live_setting.live_track_id, live.LiveSetting.difficulty <= 3
    )
    live_settings = (await context.db.live.execute(q)).scalars().all()
    live_setting_map = {l.live_setting_id: l for l in live_settings}

    live_info_type = type(live_info_base)
    q = sqlalchemy.select(live_info_type).where(
        live_info_type.live_setting_id.in_([l.live_setting_id for l in live_settings])
    )
    live_infos = (await context.db.live.execute(q)).scalars().all()

    for live_info in live_infos:
        output[live_setting_map[live_info.live_setting_id].difficulty] = live_info.live_difficulty_id
        # Also set cache for the retrieved live difficulty ids
        context.set_cache("adjacent_live_difficulty_id", live_info.live_difficulty_id, output)

    return output
