import copy
import functools
import itertools
import json
import math

import pydantic

from .. import const
from .. import idol
from .. import util
from ..config import config
from ..db import main
from ..download import event_presentation
from ..system import achievement
from ..system import advanced
from ..system import class_system as class_system_module
from ..system import common
from ..system import effort
from ..system import item
from ..system import live
from ..system import live_model
from ..system import marathon
from ..system import master_challenge
from ..system import museum
from ..system import ranking
from ..system import reward
from ..system import reward_egg
from ..system import scenario
from ..system import score_match
from ..system import subscenario
from ..system import unit
from ..system import unit_model
from ..system.events import delivery
from ..system.events import schedule
from ..system import user

from typing import Any


class EventInfo(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow")

    event_id: int
    event_category_id: int
    name: str
    open_date: str
    start_date: str
    end_date: str
    close_date: str
    banner_asset_name: str
    description: str
    member_category: int


class LimitedLive(pydantic.BaseModel):
    live_difficulty_id: int
    start_date: str
    end_date: str
    is_random: bool


class LimitedLiveBonus(pydantic.BaseModel):
    live_type: int
    limited_bonus_type: int
    limited_bonus_value: int
    start_date: str
    end_date: str


class RandomLive(pydantic.BaseModel):
    attribute_id: int
    start_date: str
    end_date: str


class TrainingLive(pydantic.BaseModel):
    live_difficulty_id: int
    start_date: str
    is_random: bool


class LiveScheduleResponse(pydantic.BaseModel):
    event_list: list[EventInfo | dict[str, Any]]
    live_list: list[LimitedLive]
    limited_bonus_list: list
    limited_bonus_common_list: list[LimitedLiveBonus]
    random_live_list: list[RandomLive]
    free_live_list: list
    training_live_list: list[TrainingLive]
    event_presentation_protocol: int | None = None


class LiveStatusResponse(pydantic.BaseModel):
    normal_live_status_list: list[live_model.LiveStatus]
    special_live_status_list: list[live_model.LiveStatus]
    training_live_status_list: list[live_model.LiveStatus]
    marathon_live_status_list: list[live_model.LiveStatus]
    free_live_status_list: list
    can_resume_live: bool


class LivePartyListRequest(pydantic.BaseModel):
    live_difficulty_id: int
    is_training: bool
    lp_factor: int


class LivePartyListResponse(common.TimestampMixin):
    party_list: list[advanced.PartyInfo]
    training_energy: int
    training_energy_max: int


class LivePlayRequest(pydantic.BaseModel):
    party_user_id: int
    is_training: bool
    unit_deck_id: int
    live_difficulty_id: int
    lp_factor: int


class LivePlayList(pydantic.BaseModel):
    live_info: live_model.LiveInfoWithNotes
    deck_info: advanced.LiveDeckInfo


class LivePlayRankInfo(pydantic.BaseModel):
    rank: int
    rank_min: int
    rank_max: int


class LivePlayResponse(common.TimestampMixin):
    rank_info: list[LivePlayRankInfo]
    energy_full_time: str
    over_max_energy: int
    available_live_resume: bool = True
    live_list: list[LivePlayList]
    is_marathon_event: bool = False
    marathon_event_id: int | None = None
    no_skill: bool = False
    can_activate_effect: bool = True
    auto_play: bool = False


class LiveRewardPreciseList(pydantic.BaseModel):
    effect: int
    count: int
    tap: float
    note_number: float
    position: int
    accuracy: int
    is_same: bool

    tp: bool | None = None
    tpf: bool | None = None
    first_touch: int | None = None
    release: float | None = None


class LiveRewardTriggerLog(pydantic.BaseModel):
    activation_rate: int
    position: int


# https://github.com/YumeMichi/honoka-chan/blob/6778972c1ff54a8a038ea07b676e6acdbb211f96/handler/live.go#L447
# Along with some asking from other people.
class LivePreciseScore(pydantic.BaseModel):
    has_record: bool = False
    can_replay: bool = False
    live_info: live_model.LiveInfo


class LivePreciseScoreWithData(LivePreciseScore):
    random_seed: int = pydantic.Field(default_factory=util.time)
    max_combo: int
    update_date: str
    precise_list: list[LiveRewardPreciseList] | None = None
    deck_info: advanced.LiveDeckInfo | None = None
    tap_adjust: int | None = None
    trigger_log: list[LiveRewardTriggerLog] | None = None


class LivePreciseScoreRequest(pydantic.BaseModel):
    live_difficulty_id: int


class LivePreciseScoreResponse(common.TimestampMixin):
    rank_info: list[LivePlayRankInfo]
    on: dict[str, Any]  # TODO: Use LivePreciseScore(WithData)
    off: dict[str, Any]  # TODO: Use LivePreciseScore(WithData)
    can_activate_effect: bool = False


class LiveRewardLiveSettingIcon(pydantic.BaseModel):
    slide_id: int
    just_id: int
    normal_id: int


class LiveRewardLiveSetting(pydantic.BaseModel):
    string_size: int
    precise_score_auto_update_flag: bool
    se_id: int
    cutin_brightness: int
    random_value: int
    precise_score_update_type: int
    effect_flag: int
    notes_speed: float
    icon: LiveRewardLiveSettingIcon
    cutin_type: int


class LiveRewardPreciseScore(pydantic.BaseModel):
    live_setting: LiveRewardLiveSetting
    tap_adjust: int
    precise_list: list[LiveRewardPreciseList]
    background_score: advanced.LiveDeckUnitAttribute
    is_log_on: bool
    score_log: list[int]
    is_skill_on: bool
    trigger_log: list[LiveRewardTriggerLog]
    random_seed: int


class LiveRewardRequest(pydantic.BaseModel):
    live_difficulty_id: int
    is_training: bool
    perfect_cnt: int
    great_cnt: int
    good_cnt: int
    bad_cnt: int
    miss_cnt: int
    remain_hp: int
    max_combo: int
    score_smile: int
    score_cute: int
    score_cool: int
    love_cnt: int
    precise_score_log: dict[str, Any]
    event_point: int
    event_id: int | None


class LiveRewardBaseInfo(common.BaseRewardInfo):
    player_exp: int
    player_exp_unit_max: common.BeforeAfter[int]
    player_exp_friend_max: common.BeforeAfter[int]
    player_exp_lp_max: common.BeforeAfter[int]
    social_point: int


class LiveRewardUnitList(pydantic.BaseModel):
    live_clear: list[pydantic.SerializeAsAny[common.AnyItem]] = pydantic.Field(default_factory=list)
    live_rank: list[pydantic.SerializeAsAny[common.AnyItem]] = pydantic.Field(default_factory=list)
    live_combo: list[pydantic.SerializeAsAny[common.AnyItem]] = pydantic.Field(default_factory=list)


class LiveRewardResponseUnitList(pydantic.BaseModel):
    unit_owning_user_id: int
    unit_id: int
    position: int
    level: int
    level_limit_id: int
    display_rank: int
    unit_skill_level: int
    is_rank_max: bool
    is_love_max: bool
    is_level_max: bool
    is_signed: bool
    before_love: int
    love: int
    max_love: int

    @staticmethod
    def from_unit_data(unit_data_full: unit_model.UnitInfoData, *, position: int, before_love: int):
        return LiveRewardResponseUnitList(
            unit_owning_user_id=unit_data_full.unit_owning_user_id,
            unit_id=unit_data_full.unit_id,
            position=position,
            level=unit_data_full.level,
            level_limit_id=unit_data_full.level_limit_id,
            before_love=before_love,
            love=unit_data_full.love,
            max_love=unit_data_full.max_love,
            unit_skill_level=unit_data_full.unit_skill_level,
            display_rank=unit_data_full.display_rank,
            is_rank_max=unit_data_full.is_rank_max,
            is_love_max=unit_data_full.is_love_max,
            is_level_max=unit_data_full.is_level_max,
            is_signed=unit_data_full.is_signed,
        )


class LiveRewardGoalAccomplishedInfo(pydantic.BaseModel):
    achieved_ids: list[int]
    rewards: list[pydantic.SerializeAsAny[common.AnyItem]]


class LiveRewardResponse(achievement.AchievementMixin, common.TimestampMixin, user.UserDiffMixin):
    live_info: list[live_model.LiveInfo]
    rank: int
    combo_rank: int
    total_love: int
    is_high_score: bool
    hi_score: int
    base_reward_info: LiveRewardBaseInfo
    reward_unit_list: LiveRewardUnitList
    unlocked_subscenario_ids: list[int]
    unlocked_multi_unit_scenario_ids: list[int] = pydantic.Field(default_factory=list)  # TODO
    effort_point: list[pydantic.SerializeAsAny[effort.EffortPointInfo]]
    is_effort_point_visible: bool = True
    limited_effort_box: dict[str, int] | list[object] = pydantic.Field(default_factory=list)
    unit_list: list[LiveRewardResponseUnitList]
    next_level_info: list[user.NextLevelInfo]
    goal_accomp_info: LiveRewardGoalAccomplishedInfo
    special_reward_info: list[pydantic.SerializeAsAny[common.AnyItem]]
    event_info: list = pydantic.Field(default_factory=list)  # TODO
    daily_reward_info: list[pydantic.SerializeAsAny[common.AnyItem]] = pydantic.Field(default_factory=list)  # TODO
    can_send_friend_request: bool = False
    using_buff_info: list = pydantic.Field(default_factory=list)  # TODO
    class_system: class_system_module.ClassSystemData = pydantic.Field(
        default_factory=class_system_module.ClassSystemData
    )  # TODO
    museum_info: museum.MuseumInfoData
    present_cnt: int


@idol.register("live", "liveStatus")
async def live_livestatus(context: idol.SchoolIdolUserParams) -> LiveStatusResponse:
    event_status = []
    event_row, event_rule = await marathon.visible_period(context)
    current_user = await user.get_current(context)
    if event_rule and marathon.active_period(event_rule):
        with marathon.live_scope(context):
            marathon.set_live_context(context, event_row, event_rule)
            for song in event_rule["songs"]:
                difficulty_id = song["id"]
                if await live.is_live_disabled(context, difficulty_id, setting_id=song.get("setting_id")):
                    continue
                clear = await live.get_live_clear_data(context, current_user, difficulty_id)
                event_status.append(await live.live_status_from_live_clear(context, difficulty_id, clear))
    return LiveStatusResponse(
        normal_live_status_list=await live.get_normal_live_clear_status(context, current_user),
        special_live_status_list=await live.get_special_live_status(context, current_user),
        training_live_status_list=await live.get_training_live_status(context, current_user),
        marathon_live_status_list=event_status,
        free_live_status_list=[],
        can_resume_live=True,
    )


@idol.register("live", "schedule", exclude_none=True)
async def live_schedule(context: idol.SchoolIdolUserParams) -> LiveScheduleResponse:
    ts = util.time()
    _, event_rule = await marathon.period(context, active=True)
    special_live_rotation = await live.get_special_live_rotation_difficulty_id(context)
    anchor = config.CONFIG_DATA.gameplay.random_live_rotation_anchor
    if anchor is None:
        random_live_list = [
            RandomLive(
                attribute_id=attribute,
                start_date=util.timestamp_to_datetime(0),
                end_date=util.timestamp_to_datetime(2147483647),
            )
            for attribute in range(1, 4)
        ]
    else:
        days_since_anchor = util.get_days_since_unix(ts) - util.get_days_since_unix(anchor)
        random_live_list = [
            RandomLive(
                attribute_id=1 + (days_since_anchor + day) % 3,
                start_date=util.timestamp_to_datetime(util.get_next_day_timestamp(ts, ndays=day)),
                end_date=util.timestamp_to_datetime(util.get_next_day_timestamp(ts, ndays=day + 1) - 1),
            )
            for day in range(7)
        ]

    live_list = [
        LimitedLive(
            live_difficulty_id=live_difficulty_id,
            start_date=util.timestamp_to_datetime(util.get_next_day_timestamp(ts, ndays=0)),
            end_date=util.timestamp_to_datetime(util.get_next_day_timestamp(ts)),
            is_random=False,
        )
        for live_difficulty_id in special_live_rotation.values()
        if not await live.is_live_disabled(context, live_difficulty_id)
    ]
    if event_rule and marathon.active_period(event_rule):
        live_list.extend(
            [
                LimitedLive(
                    live_difficulty_id=song["id"],
                    start_date=util.timestamp_to_datetime(marathon.timestamp(event_rule["start"])),
                    end_date=util.timestamp_to_datetime(marathon.timestamp(event_rule["end"])),
                    is_random=False,
                )
                for song in event_rule["songs"]
                if not await live.is_live_disabled(context, song["id"], setting_id=song.get("setting_id"))
            ]
        )
    events = await delivery.listings(context)
    return LiveScheduleResponse(
        event_list=[item.descriptor for item in events],
        live_list=live_list,
        limited_bonus_list=[],
        limited_bonus_common_list=[],
        random_live_list=random_live_list,
        free_live_list=[],
        training_live_list=[],
        event_presentation_protocol=(
            1
            if any(item.descriptor.get("event_presentation_protocol") for item in events)
            else event_presentation.protocol_version()
        ),
    )


DEBUG_SERVER_SCORE_CALCULATE = False


@idol.register("live", "partyList")
async def live_partylist(context: idol.SchoolIdolUserParams, request: LivePartyListRequest) -> LivePartyListResponse:
    if await live.is_live_disabled(context, request.live_difficulty_id):
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    if marathon.enabled():
        with marathon.live_scope(context):
            await marathon.prepare_party(context, request)
            return await build_party_list(context, request)
    return await build_party_list(context, request)


async def build_party_list(context: idol.SchoolIdolUserParams, request: LivePartyListRequest) -> LivePartyListResponse:
    current_user = await user.get_current(context)
    training_energy, training_energy_max = await master_challenge.get_energy(context, current_user)
    if config.CONFIG_DATA.gameplay.master_challenge_daily_limit is not None:
        if await master_challenge.validate_entry(context, request.live_difficulty_id, request.is_training):
            master_challenge.require_energy(training_energy)

    # Check live info
    live_info = await live.get_live_info_table(context, request.live_difficulty_id)
    if live_info is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    # Check LP
    cap_value = math.ceil(live_info.capital_value * request.lp_factor * config.CONFIG_DATA.gameplay.energy_multiplier)
    match live_info.capital_type:
        case 1:
            if not user.has_energy(current_user, cap_value):
                if current_user.energy_max < cap_value:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_MAX_ENERGY)
                else:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_CURRENT_ENERGY)
        case _:
            # TODO
            raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_EVENT_POINT)

    live_setting = await live.get_live_setting(context, live_info.live_setting_id)
    if live_setting is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    beatmap_data = await live.get_live_info(context, request.live_difficulty_id, live_setting)
    if beatmap_data is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOTES_LIST_NOT_FOUND)

    party_list = [
        await advanced.get_user_guest_party_info(context, u)
        for u in await advanced.get_random_user_for_partylist(context, current_user)
    ]

    # DEBUG live score
    if DEBUG_SERVER_SCORE_CALCULATE:
        guest_center_unit_owning_user_id = await unit.get_unit_center(context, current_user)
        assert guest_center_unit_owning_user_id != 0
        museum_data = await museum.get_museum_info_data(context, current_user)

        for unit_deck_id in await unit.find_all_valid_deck_number_ids(context, current_user):
            deck_data = await unit.load_unit_deck(context, current_user, unit_deck_id)
            if deck_data is None or 0 in deck_data[1]:
                raise idol.error.IdolError(idol.error.ERROR_CODE_LIVE_INVALID_UNIT_DECK)

            calculator = advanced.TeamStatCalculator(context)
            deck_units = [await unit.get_unit(context, i) for i in deck_data[1]]
            stats = await calculator.get_live_stats(
                unit_deck_id,
                deck_units,
                await unit.get_unit(context, guest_center_unit_owning_user_id),
                museum_data.parameter,
            )
            print("===== TEAM STAT CALCULATOR FOR", deck_data[0].name, "=====")
            print(stats)

    return LivePartyListResponse(
        # TODO
        party_list=party_list,
        training_energy=training_energy,
        training_energy_max=training_energy_max,
    )


@idol.register("live", "preciseScore")
async def live_precisescore(
    context: idol.SchoolIdolUserParams, request: LivePreciseScoreRequest
) -> LivePreciseScoreResponse:
    current_user = await user.get_current(context)

    live_setting = await live.get_live_setting_from_difficulty_id(context, request.live_difficulty_id)
    if live_setting is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)
    live_info = await live.get_live_info_without_notes(context, request.live_difficulty_id, live_setting)

    with_skill_record = await live.pull_precise_score_with_beatmap(
        context, current_user, request.live_difficulty_id, True
    )
    without_skill_record = await live.pull_precise_score_with_beatmap(
        context, current_user, request.live_difficulty_id, False
    )

    if with_skill_record is None and without_skill_record is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_PRECISE_LIST_NOT_FOUND)

    if with_skill_record is None:
        on_dict = {"has_record": False, "can_replay": False, "live_info": live_info.model_dump(mode="json")}
    else:
        live_info_json = live_info.model_dump()
        live_info_json["notes_list"] = live.NotesListRoot(with_skill_record[1]).model_dump()
        on_dict = with_skill_record[0]
        on_dict["has_record"] = True
        on_dict["can_replay"] = True
        on_dict["live_info"] = live_info_json
        on_dict["update_date"] = util.timestamp_to_datetime(with_skill_record[2])

    if without_skill_record is None:
        off_dict = {"has_record": False, "can_replay": False, "live_info": live_info.model_dump(mode="json")}
    else:
        live_info_json = live_info.model_dump()
        live_info_json["notes_list"] = live.NotesListRoot(without_skill_record[1]).model_dump()
        off_dict = without_skill_record[0]
        off_dict["has_record"] = True
        off_dict["can_replay"] = True
        off_dict["live_info"] = live_info_json
        off_dict["update_date"] = util.timestamp_to_datetime(without_skill_record[2])

    return LivePreciseScoreResponse(
        rank_info=[
            LivePlayRankInfo(rank=5, rank_min=0, rank_max=live_setting.c_rank_score - 1),
            LivePlayRankInfo(rank=4, rank_min=live_setting.c_rank_score, rank_max=live_setting.b_rank_score - 1),
            LivePlayRankInfo(rank=3, rank_min=live_setting.b_rank_score, rank_max=live_setting.a_rank_score - 1),
            LivePlayRankInfo(rank=2, rank_min=live_setting.a_rank_score, rank_max=live_setting.s_rank_score - 1),
            LivePlayRankInfo(rank=1, rank_min=live_setting.s_rank_score, rank_max=0),
        ],
        on=on_dict,
        off=off_dict,
        can_activate_effect=True,  # TODO
    )


@idol.register("live", "play", xmc_verify=idol.XMCVerifyMode.CROSS)
async def live_play(context: idol.SchoolIdolUserParams, request: LivePlayRequest) -> LivePlayResponse | marathon.Wire:
    if await live.is_live_disabled(context, request.live_difficulty_id):
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    if schedule.current().instances(schedule.EventType.SCORE_MATCH):
        await score_match.lock(context)
        await score_match.sweep(context)
        if (
            await score_match.sql(context, "SELECT 1 FROM sif006_active WHERE user_id=:u", u=context.token.user_id)
        ).scalar():
            score_match.reject("finish Score Match before another live")
    if marathon.enabled():
        with marathon.live_scope(context):
            return await marathon.play(context, request, play_live)
    return await play_live(context, request)


async def play_live(context: idol.SchoolIdolUserParams, request: LivePlayRequest) -> LivePlayResponse:
    limit = config.CONFIG_DATA.gameplay.master_challenge_daily_limit
    if limit is None or not await master_challenge.validate_entry(
        context, request.live_difficulty_id, request.is_training
    ):
        if reward_egg.get_policy() is not None:
            await reward_egg.lock_player(context)
        return await start_live(context, await user.get_current(context), request)

    timestamp = util.time()
    game_day = util.get_days_since_unix(timestamp)
    request_key, payload_hash = master_challenge.request_identity(context, request)
    await master_challenge.lock_player(context)
    async with context.db.main.begin_nested():
        current_user = await user.get_current(context)
        await context.db.main.refresh(current_user)
        playing = await live.get_live_in_progress(context, current_user, for_update=True)
        receipt = await context.db.main.get(
            main.DestinyMasterChallengeStart, (current_user.id, request_key), with_for_update=True
        )
        if receipt is not None:
            if receipt.payload_hash != payload_hash:
                raise idol.error.IdolError(detail="MASTER request identity reused with different data", http_code=409)
            if (
                playing is None
                or playing.id != receipt.live_in_progress_id
                or playing.master_challenge_request_key != request_key
            ):
                raise idol.error.IdolError(detail="This MASTER start has already ended", http_code=409)
            return LivePlayResponse.model_validate_json(receipt.response_json)

        if playing is not None:
            raise idol.error.IdolError(detail="A live is already in progress", http_code=409)
        if request.lp_factor not in (1, 2, 3, 4):
            raise idol.error.IdolError(detail="Invalid MASTER play multiplier", http_code=409)
        await master_challenge.reserve_attempt(context, current_user, game_day, limit)
        response = await start_live(context, current_user, request, master_challenge_request_key=request_key)
        playing = await live.get_live_in_progress(context, current_user)
        if playing is None:
            raise RuntimeError("Successful MASTER start has no active live")
        context.db.main.add(
            main.DestinyMasterChallengeStart(
                user_id=current_user.id,
                request_key=request_key,
                payload_hash=payload_hash,
                game_day=game_day,
                live_difficulty_id=request.live_difficulty_id,
                live_in_progress_id=playing.id,
                started_at=timestamp,
                response_json=response.model_dump_json(exclude_none=True),
            )
        )
        return response


async def start_live(
    context: idol.SchoolIdolUserParams,
    current_user: main.User,
    request: LivePlayRequest,
    *,
    master_challenge_request_key: str | None = None,
) -> LivePlayResponse:
    # Check LP
    live_info = await live.get_live_info_table(context, request.live_difficulty_id)
    if live_info is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    # Check LP
    cap_value = math.ceil(live_info.capital_value * request.lp_factor * config.CONFIG_DATA.gameplay.energy_multiplier)
    match live_info.capital_type:
        case 1:
            if not user.has_energy(current_user, cap_value):
                if current_user.energy_max < cap_value:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_MAX_ENERGY)
                else:
                    raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_CURRENT_ENERGY)
        case _:
            # TODO
            raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_EVENT_POINT)

    # Consume LP
    user.sub_energy(current_user, cap_value)

    live_setting = await live.get_live_setting_from_difficulty_id(context, request.live_difficulty_id)
    if live_setting is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    beatmap_data = await live.get_live_info(context, request.live_difficulty_id, live_setting)
    if beatmap_data is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOTES_LIST_NOT_FOUND)

    deck_data = await unit.load_unit_deck(context, current_user, request.unit_deck_id)
    if deck_data is None or 0 in deck_data[1]:
        raise idol.error.IdolError(idol.error.ERROR_CODE_LIVE_INVALID_UNIT_DECK)

    guest = await user.get(context, request.party_user_id)
    if guest is None:
        raise idol.error.IdolError(idol.error.ERROR_CODE_LIVE_INVALID_PARTY_USER)

    guest_center_unit_owning_user_id = await unit.get_unit_center(context, guest, True)
    if guest_center_unit_owning_user_id == 0:
        raise idol.error.IdolError(idol.error.ERROR_CODE_LIVE_INVALID_PARTY_USER)

    calculator = advanced.TeamStatCalculator(context)
    museum_data = await museum.get_museum_info_data(context, current_user)
    deck_units = util.ensure_no_none(
        await unit.get_units(context, current_user, deck_data[1]), ValueError, "incomplete deck"
    )
    stats = await calculator.get_live_stats(
        request.unit_deck_id,
        deck_units,
        await unit.get_unit(context, guest_center_unit_owning_user_id),
        museum_data.parameter,
    )

    # Register live in progress
    await live.register_live_in_progress(
        context,
        current_user,
        guest,
        request.lp_factor,
        request.unit_deck_id,
        stats.model_dump_json().encode("utf-8"),
        master_challenge_request_key=master_challenge_request_key,
    )
    if reward_egg.get_policy() is not None:
        playing = await live.get_live_in_progress(context, current_user)
        if playing is None:
            raise RuntimeError("Successful Live start has no active Live")
        await reward_egg.bind_live(context, playing, request.live_difficulty_id)

    return LivePlayResponse(
        rank_info=[
            LivePlayRankInfo(rank=5, rank_min=0, rank_max=live_setting.c_rank_score - 1),
            LivePlayRankInfo(rank=4, rank_min=live_setting.c_rank_score, rank_max=live_setting.b_rank_score - 1),
            LivePlayRankInfo(rank=3, rank_min=live_setting.b_rank_score, rank_max=live_setting.a_rank_score - 1),
            LivePlayRankInfo(rank=2, rank_min=live_setting.a_rank_score, rank_max=live_setting.s_rank_score - 1),
            LivePlayRankInfo(rank=1, rank_min=live_setting.s_rank_score, rank_max=0),
        ],
        energy_full_time=util.timestamp_to_datetime(current_user.energy_full_time),
        over_max_energy=current_user.over_max_energy,
        # TODO: Medley Festival
        live_list=[LivePlayList(live_info=beatmap_data, deck_info=stats)],
    )


@idol.register("live", "gameover")
async def live_gameover(context: idol.SchoolIdolUserParams) -> None:
    await marathon.lock(context)
    if reward_egg.get_policy() is not None:
        await reward_egg.lock_player(context)
    current_user = await user.get_current(context)
    await live.clean_live_in_progress(context, current_user)
    await marathon.discard_live(context, current_user.id)


@idol.register("live", "reward")
async def live_reward(
    context: idol.SchoolIdolUserParams, request: LiveRewardRequest
) -> LiveRewardResponse | marathon.Wire | reward_egg.WireResponse:
    event_settlement = await marathon.lock_for_settlement(context)
    historical_event_reward = await marathon.legacy_egg_event_reward(context)
    if historical_event_reward is not None:
        return historical_event_reward
    operation = functools.partial(settle_live_reward, context, request)
    if event_settlement:
        with marathon.live_scope(context):
            return await reward_egg.settle(
                context, "live", functools.partial(marathon.settle, context, request, settle_live_reward)
            )
    return await reward_egg.settle(context, "live", operation)


async def settle_live_reward(context: idol.SchoolIdolUserParams, request: LiveRewardRequest) -> LiveRewardResponse:
    # FIXME: Perform validation to keep cheaters away?
    # FIXME: Modularize this thing for MedFes, ChaFest, Score Match, etc.

    current_user = await user.get_current(context)
    live_in_progress = await live.get_live_in_progress(context, current_user)
    if live_in_progress is None:
        reward_egg.capture_failed_live(context, current_user.id)
        raise idol.error.IdolError(detail="attempt to finish live show without playing", http_code=403)
    trusted_song = reward_egg.get_policy() is not None and await reward_egg.verify_live_binding(
        context, live_in_progress, request.live_difficulty_id
    )

    live_difficulty_info = await live.get_live_info_table(context, request.live_difficulty_id)
    if live_difficulty_info is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    live_setting = await live.get_live_setting_from_difficulty_id(context, request.live_difficulty_id)
    if live_setting is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_FOUND)

    beatmap_data = await live.get_live_info(context, request.live_difficulty_id, live_setting)
    if beatmap_data is None:
        raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOTES_LIST_NOT_FOUND)

    if request.max_combo > len(beatmap_data.notes_list):
        raise idol.error.IdolError(detail="...", http_code=423)

    current_deck = await unit.load_unit_deck(context, current_user, live_in_progress.unit_deck_id)
    if current_deck is None:
        raise idol.error.IdolError(idol.error.ERROR_CODE_LIVE_INVALID_UNIT_DECK)
    # Keep these objects alive for the whole settlement: the ORM identity map uses weak references.
    deck_units = util.ensure_no_none(
        await unit.get_units(context, current_user, current_deck[1]), ValueError, "incomplete deck"
    )

    # Get old data
    live_clear_data = await live.get_live_clear_data(context, current_user, request.live_difficulty_id, True)
    old_live_clear_data = copy.copy(live_clear_data)
    old_user_info = await user.get_user_info(context, current_user)

    # Update live clear data
    score = request.score_smile + request.score_cute + request.score_cool
    live_clear_data.hi_score = max(live_clear_data.hi_score, score)
    live_clear_data.hi_combo_cnt = max(live_clear_data.hi_combo_cnt, request.max_combo)
    live_clear_data.clear_cnt = live_clear_data.clear_cnt + 1

    special_reward: list[common.AnyItem] = []
    if live_clear_data.clear_cnt == 1:
        # First clear. Give loveca only if:
        # * User cleared Easy, Normal, and Hard
        # * User cleared Expert
        # * User cleared Master
        if live_setting.difficulty > 3:
            # User cleared Expert or higher. Give loveca directly.
            special_reward.append(item.loveca(1))
        else:
            # User cleared Easy, Normal, or Hard. Only give loveca if all is cleared.
            enh_list = (await live.get_enh_live_difficulty_ids(context, request.live_difficulty_id)).copy()
            enh_list[live_setting.difficulty] = request.live_difficulty_id
            cleared = True

            for i in range(1, 4):
                adjacent = enh_list.get(i)
                live_clear_data_adjacent = (
                    await live.get_live_clear_data(context, current_user, adjacent) if adjacent is not None else None
                )
                if live_clear_data_adjacent is None or live_clear_data_adjacent.clear_cnt == 0:
                    cleared = False
                    break

            if cleared:
                special_reward.append(item.loveca(1))

    # Get accomplished live goals
    old_live_goals = set(await live.get_achieved_goal_id_list(context, old_live_clear_data))
    new_live_goals = set(await live.get_achieved_goal_id_list(context, live_clear_data))
    accomplished_live_goals = sorted(new_live_goals - old_live_goals)
    live_goal_rewards = await live.get_goal_rewards(context, accomplished_live_goals)
    score_rank, combo_rank, clear_rank = live.get_live_ranks(
        live_difficulty_info, live_setting, score, request.max_combo, live_clear_data.clear_cnt
    )

    # Give live goal rewards
    for reward_data in itertools.chain(live_goal_rewards, special_reward):
        await advanced.add_item(context, current_user, reward_data)

    # This is the intended EXP and G drop
    target_difficulty_index = min(max(live_setting.difficulty, 1), 4) - 1
    given_exp = const.LIVE_EXP_DROP[target_difficulty_index]
    given_g = const.LIVE_GOLD_DROP[target_difficulty_index][score_rank - 1]

    # Roll unit for live clear
    live_unit_drop_protocol = config.get_live_unit_drop_protocol()
    unit_id = await live_unit_drop_protocol.get_live_drop_unit(live_setting.live_setting_id, context)

    # FIXME: Drop different kinds of levels. Currently it's fixed at level 1.
    # FIXME: It does not show a new character screen. There must be a flag for it.
    live_clear_drop = await unit.quick_create_by_unit_add(context, current_user, unit_id)
    if request.max_combo >= live_setting.c_rank_combo:
        unit_id = await live_unit_drop_protocol.get_live_drop_unit(live_setting.live_setting_id, context)
        live_combo_drop = await unit.quick_create_by_unit_add(context, current_user, unit_id)
    else:
        live_combo_drop = None
    if score >= live_setting.c_rank_score:
        unit_id = await live_unit_drop_protocol.get_live_drop_unit(live_setting.live_setting_id, context)
        live_score_drop = await unit.quick_create_by_unit_add(context, current_user, unit_id)
    else:
        live_score_drop = None
        given_exp = math.ceil(given_exp / 2)

    # Add user EXP
    given_exp = given_exp * live_in_progress.lp_factor
    next_level_info = await user.add_exp(context, current_user, given_exp)
    current_user.game_coin = current_user.game_coin + given_g

    # Add units
    unit_expiry = util.time() + const.COMMON_UNIT_EXPIRY
    current_unit_count = await unit.count_units(context, current_user, True)
    for reward_data in (live_clear_drop, live_combo_drop, live_score_drop):
        if reward_data is not None:
            current_unit_count = await unit.process_quick_add(
                context,
                current_user,
                reward_data,
                current_unit_count=current_unit_count,
                reason_jp="FIXME live show reward JP text",
                reason_en="Live Show! Reward",
                expire=unit_expiry,
            )

    # Add bond
    love_count = math.ceil(request.love_cnt * live_in_progress.lp_factor * config.CONFIG_DATA.gameplay.love_multiplier)
    before_after_loves = await unit.add_love_by_deck(context, current_user, live_in_progress.unit_deck_id, love_count)

    # Add live effort
    song_category = None
    if trusted_song:
        song_category = (await live.get_live_track_info(context, live_setting.live_track_id)).member_category
    effort_result, limited_effort_box = await effort.settle_live(
        context, current_user, score * live_in_progress.lp_factor, song_category
    )
    await effort.grant_box_rewards(
        context, current_user, effort_result, "FIXME: Live Show! Clear message for JP", "Live Show! Clear"
    )

    # Get current deck
    subscenario_unlocks: list[int] = []
    assert current_deck is not None
    unit_types_in_deck: set[int] = set()
    unit_deck_full_info: list[unit_model.UnitInfoData] = []
    unit_deck_unit_ids: list[int] = []
    for unit_data in deck_units:
        unit.validate_unit(current_user, unit_data)

        unit_info = await unit.get_unit_info(context, unit_data.unit_id)
        if unit_info is None:
            raise ValueError("invalid unit_info (is db corrupt?)")
        unit_types_in_deck.add(unit_info.unit_type_id)

        # Try to unlock subscenario
        unit_rarity = await unit.get_unit_rarity(context, unit_info.rarity)
        if unit_rarity is None:
            raise ValueError("invalid unit_rarity (is db corrupt?)")

        if unit_data.love >= unit_rarity.after_love_max:
            subscenario_id = await subscenario.get_subscenario_id_of_unit_id(context, unit_data.unit_id)
            if subscenario_id > 0 and await subscenario.unlock(context, current_user, subscenario_id):
                subscenario_unlocks.append(subscenario_id)

        unit_deck_unit_ids.append(unit_data.unit_id)
        unit_deck_full_info.append((await unit.get_unit_data_full_info(context, unit_data))[0])

    # Check achievement
    unit_ids_tuple, unit_type_ids_tuple = await unit.tupleize_unit_id_and_type(context, unit_deck_unit_ids)
    live_ach_update = achievement.AchievementUpdateLiveClear(
        live_track_id=live_setting.live_track_id,
        difficulty=live_setting.difficulty,
        attribute=live_setting.attribute_icon_id,
        score_rank=score_rank,
        combo_rank=combo_rank,
        swing=bool(live_setting.swing_flag),
        team_unit_ids=unit_ids_tuple,
        team_unit_type_ids=unit_type_ids_tuple,
    )
    achievement_update = [
        live_ach_update,
        achievement.AchievementUpdateNewUnit(),
        achievement.AchievementUpdateUnitMaxLove(),
    ]
    if len(next_level_info) > 1:
        achievement_update.append(achievement.AchievementUpdateLevelUp(rank=current_user.level))

    accomplished_achievement = await achievement.check(context, current_user, *achievement_update)
    accomplished_achievement.fix()

    # Process achievement rewards part 1
    accomplished_achievement_rewards = [
        await achievement.get_achievement_rewards(context, ach) for ach in accomplished_achievement.accomplished
    ]
    temp_achievement_rewards = await advanced.fixup_achievement_reward(
        context, current_user, accomplished_achievement_rewards
    )

    # Check achievement part 2
    scenario_updates = []
    unlocked_scenario = await scenario.count(context, current_user)
    for reward_list in temp_achievement_rewards:
        for reward_data in reward_list:
            if reward_data.add_type == const.ADD_TYPE.SCENARIO:
                unlocked_scenario = unlocked_scenario + 1
                scenario_updates.append(
                    achievement.AchievementUpdateItemCollect(
                        add_type=const.ADD_TYPE.SCENARIO, item_id=reward_data.item_id
                    )
                )

    accomplished_achievement.extend(await achievement.check(context, current_user, *scenario_updates))

    # Process achievement rewards part 2
    accomplished_achievement_rewards = [
        await achievement.get_achievement_rewards(context, ach) for ach in accomplished_achievement.accomplished
    ]
    new_achievement_rewards = [
        await achievement.get_achievement_rewards(context, ach) for ach in accomplished_achievement.new
    ]
    accomplished_achievement_rewards = await advanced.fixup_achievement_reward(
        context, current_user, accomplished_achievement_rewards
    )
    new_achievement_rewards = await advanced.fixup_achievement_reward(context, current_user, new_achievement_rewards)

    # Give achievement rewards
    await achievement.process_achievement_reward(
        context, current_user, accomplished_achievement.accomplished, accomplished_achievement_rewards
    )

    # Clean live in progress
    context.db.main.expunge(live_in_progress)
    await live.clean_live_in_progress(context, current_user)

    # Store precise log score
    if request.precise_score_log["live_setting"]["precise_score_auto_update_flag"]:
        request.precise_score_log["deck_info"] = json.loads(live_in_progress.deck_data)
        request.precise_score_log["max_combo"] = request.max_combo
        await live.record_precise_score(
            context,
            current_user,
            request.live_difficulty_id,
            bool(request.precise_score_log["is_skill_on"]),
            beatmap_data.notes_list,
            request.precise_score_log,
        )

    # Log current player ranking
    await ranking.increment_daily_score(context, current_user, score)

    # Create response
    reward_unit_list = LiveRewardUnitList()
    reward_unit_list.live_clear.append(live_clear_drop.as_item_reward)
    if live_combo_drop is not None:
        reward_unit_list.live_combo.append(live_combo_drop.as_item_reward)
    if live_score_drop is not None:
        reward_unit_list.live_rank.append(live_score_drop.as_item_reward)
    user_info = await user.get_user_info(context, current_user)

    return LiveRewardResponse(
        live_info=[await live.get_live_info_without_notes(context, request.live_difficulty_id, live_setting)],
        rank=score_rank,
        combo_rank=combo_rank,
        total_love=love_count,
        is_high_score=live_clear_data.hi_score > old_live_clear_data.hi_score,
        hi_score=live_clear_data.hi_score,
        base_reward_info=LiveRewardBaseInfo(
            player_exp=given_exp,
            player_exp_unit_max=common.BeforeAfter[int](before=old_user_info.unit_max, after=user_info.unit_max),
            player_exp_friend_max=common.BeforeAfter[int](before=old_user_info.friend_max, after=user_info.friend_max),
            player_exp_lp_max=common.BeforeAfter[int](before=old_user_info.energy_max, after=user_info.energy_max),
            game_coin=given_g,
            game_coin_reward_box_flag=False,
            social_point=0,  # TODO: Add actual social point
        ),
        reward_unit_list=reward_unit_list,
        unlocked_subscenario_ids=subscenario_unlocks,
        effort_point=effort_result,
        limited_effort_box=limited_effort_box,
        unit_list=[
            LiveRewardResponseUnitList.from_unit_data(
                unit_data_full, position=i + 1, before_love=before_after_loves.before[i]
            )
            for i, unit_data_full in enumerate(unit_deck_full_info)
        ],
        before_user_info=old_user_info,
        after_user_info=user_info,
        next_level_info=next_level_info,
        goal_accomp_info=LiveRewardGoalAccomplishedInfo(
            achieved_ids=accomplished_live_goals, rewards=live_goal_rewards
        ),
        special_reward_info=special_reward,
        accomplished_achievement_list=await achievement.to_game_representation(
            context, accomplished_achievement.accomplished, accomplished_achievement_rewards
        ),
        unaccomplished_achievement_cnt=await achievement.get_achievement_count(context, current_user, False),
        added_achievement_list=await achievement.to_game_representation(
            context, accomplished_achievement.new, new_achievement_rewards
        ),
        new_achievement_cnt=len(accomplished_achievement.new),
        museum_info=await museum.get_museum_info_data(context, current_user),
        present_cnt=await reward.count_presentbox(context, current_user),
    )
