import pydantic
import sqlalchemy

from .. import idol
from ..db import main
from ..idol import database
from ..idol import error
from ..system import user


class StampPosition(pydantic.BaseModel):
    position: int
    stamp_id: int


class StampSetting(pydantic.BaseModel):
    stamp_setting_id: int
    main_flag: int
    stamp_list: list[StampPosition]


class StampSetRequest(StampSetting):
    stamp_type: int


class StampSettingInfo(pydantic.BaseModel):
    stamp_type: int
    setting_list: list[StampSetting]


class StampInfoResponse(pydantic.BaseModel):
    owning_stamp_ids: list[int]
    stamp_setting: list[StampSettingInfo]


MESSAGE_IDS = tuple(range(1001, 1010))
IMAGE_IDS = (
    1,
    2,
    19,
    3,
    4,
    20,
    5,
    6,
    21,
    7,
    8,
    22,
    9,
    10,
    23,
    11,
    12,
    24,
    13,
    14,
    25,
    15,
    16,
    26,
    17,
    18,
    27,
    201,
    101,
    102,
    119,
    103,
    104,
    120,
    105,
    106,
    121,
    107,
    108,
    122,
    109,
    110,
    123,
    111,
    112,
    124,
    113,
    114,
    125,
    115,
    116,
    126,
    117,
    118,
    127,
    301,
)
OWNED_IDS = MESSAGE_IDS + IMAGE_IDS
IDS_BY_TYPE = {1: frozenset(IMAGE_IDS), 2: frozenset(MESSAGE_IDS)}
DEFAULT_SLOTS = {1: (2, 101, 4, 103, 5, 105, 7, 108, 10, 110, 12, 112, 13, 114, 16, 116, 17, 117), 2: MESSAGE_IDS}
PRESET_IDS = range(1, 6)


@idol.register("stamp", "stampInfo")
async def stamp_stampinfo(context: idol.SchoolIdolUserParams) -> StampInfoResponse:
    player = await user.get_current(context)
    saved = await context.db.main.scalars(
        sqlalchemy.select(main.UserStampSettings).where(main.UserStampSettings.user_id == player.id)
    )
    by_type = {row.stamp_type: row for row in saved}
    groups = []
    for stamp_type, default in DEFAULT_SLOTS.items():
        row = by_type.get(stamp_type)
        presets = row.presets if row else {}
        active = row.main_setting_id if row else 1
        settings = []
        for preset_id in PRESET_IDS:
            slots = presets.get(str(preset_id), default)
            settings.append(
                StampSetting(
                    stamp_setting_id=preset_id,
                    main_flag=int(preset_id == active),
                    stamp_list=[StampPosition(position=i, stamp_id=s) for i, s in enumerate(slots, 1)],
                )
            )
        groups.append(StampSettingInfo(stamp_type=stamp_type, setting_list=settings))
    return StampInfoResponse(owning_stamp_ids=list(OWNED_IDS), stamp_setting=groups)


@idol.register("stamp", "set", batchable=False)
async def stamp_set(context: idol.SchoolIdolUserParams, request: StampSetRequest) -> None:
    if request.stamp_type not in DEFAULT_SLOTS:
        raise error.by_code(error.ERROR_CODE_STAMP_TYPE_UNDEFINED)
    if request.stamp_setting_id not in PRESET_IDS:
        raise error.by_code(error.ERROR_CODE_STAMP_SETTING_ID_INVALID)
    if request.main_flag not in (0, 1):
        raise error.by_code(error.ERROR_CODE_STAMP_NO_MAIN)

    count = len(DEFAULT_SLOTS[request.stamp_type])
    ordered = sorted(request.stamp_list, key=lambda slot: slot.position)
    if len(ordered) != count:
        raise error.by_code(error.ERROR_CODE_STAMP_COUNT)
    if [slot.position for slot in ordered] != list(range(1, count + 1)):
        raise error.by_code(error.ERROR_CODE_STAMP_DUPLICATE_POSITION)
    ids = [slot.stamp_id for slot in ordered]
    distinct = set(ids)
    if len(distinct) != count:
        raise error.by_code(error.ERROR_CODE_STAMP_DUPLICATE_STAMP)
    if not distinct.issubset(OWNED_IDS):
        raise error.by_code(error.ERROR_CODE_STAMP_NOT_OWNED)
    if not distinct.issubset(IDS_BY_TYPE[request.stamp_type]):
        raise error.by_code(error.ERROR_CODE_STAMP_TYPE_MISS_MATCH)

    assert context.token is not None
    session = context.db.main
    if not await database.lock_user(session, context.token.user_id):
        raise error.IdolError(detail="Unknown stamp account")
    player = await user.get_current(context)
    saved = await session.get(main.UserStampSettings, (player.id, request.stamp_type))
    if saved is None:
        saved = main.UserStampSettings(user_id=player.id, stamp_type=request.stamp_type)
        session.add(saved)
    saved.presets = {**saved.presets, str(request.stamp_setting_id): ids}
    if request.main_flag:
        saved.main_setting_id = request.stamp_setting_id
