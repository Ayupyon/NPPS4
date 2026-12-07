import hashlib

import pydantic
import sqlalchemy

from .. import idol
from ..db import main
from ..idol import database
from ..system import accessory
from ..system import user

import typing


class Reply(pydantic.RootModel[dict]):
    pass


class Command(pydantic.BaseModel):
    timeStamp: int
    commandNum: int

    @pydantic.field_validator(
        "wear", "remove", "accessory_owning_user_ids", "material_list", mode="before", check_fields=False
    )
    @classmethod
    def empty_table(cls, value: object) -> object:
        return [] if value == {} else value


class Material(pydantic.BaseModel):
    accessory_id: pydantic.PositiveInt
    amount: pydantic.PositiveInt


class Consume(Command):
    accessory_owning_user_ids: list[pydantic.PositiveInt] = []
    material_list: list[Material] = []


class Merge(Consume):
    base_accessory_owning_user_id: pydantic.PositiveInt
    merge_type: typing.Literal[0, 1]


class Create(Command):
    unit_owning_user_ids: list[list[pydantic.PositiveInt]]
    client_timestamp: int | None = None


class Favorite(Command):
    accessory_owning_user_id: pydantic.PositiveInt
    favorite_flag: typing.Literal[0, 1]


class Pair(pydantic.BaseModel):
    accessory_owning_user_id: pydantic.PositiveInt
    unit_owning_user_id: pydantic.PositiveInt


class Wear(Command):
    wear: list[Pair] = []
    remove: list[Pair] = []


@idol.register("unit", "accessoryAll")
async def all_items(context: idol.SchoolIdolUserParams) -> Reply:
    rows = await accessory.inventory(context, context.token.user_id)
    return Reply(
        dict(
            accessory_list=[accessory.status(row) for row in rows.values()],
            wearing_info=[
                dict(accessory_owning_user_id=row.id, unit_owning_user_id=row.unit_id)
                for row in rows.values()
                if row.unit_id is not None
            ],
            especial_create_flag=False,
        )
    )


@idol.register("unit", "accessoryMaterialAll")
async def materials(context: idol.SchoolIdolUserParams) -> Reply:
    query = sqlalchemy.select(main.AccessoryMaterial).where(main.AccessoryMaterial.user_id == context.token.user_id)
    rows = await context.db.main.scalars(query)
    return Reply(dict(accessory_material_list=[dict(accessory_id=row.accessory_id, amount=row.amount) for row in rows]))


@idol.register("unit", "accessoryTab")
async def tabs(context: idol.SchoolIdolUserParams) -> Reply:
    return Reply(dict(tab_list=await accessory.tabs(context)))


async def apply(context: idol.SchoolIdolUserParams, request: Command) -> Reply:
    uid = context.token.user_id
    db = context.db.main
    accessory.require(await database.lock_user(db, uid), "Unknown player")
    key = f"{type(request).__name__}:{request.timeStamp}:{request.commandNum}"
    digest = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
    saved = await db.get(main.AccessoryReceipt, (uid, key))
    if saved:
        accessory.require(saved.request_hash == digest, "Conflicting accessory retry")
        return Reply(saved.response)
    async with db.begin_nested():
        player = await user.get_current(context)
        result = {}
        if isinstance(request, (Create, Consume)):
            before = (await user.get_user_info(context, player)).model_dump(mode="json")
        if isinstance(request, Create):
            await accessory.validate_pool_timestamp(context, request.client_timestamp)
            result = await accessory.craft(context, player, request.unit_owning_user_ids)
        elif isinstance(request, Consume):
            result = await accessory.consume(
                context,
                player,
                request.accessory_owning_user_ids,
                request.material_list,
                request.base_accessory_owning_user_id if isinstance(request, Merge) else None,
                request.merge_type if isinstance(request, Merge) else None,
            )
        elif isinstance(request, Wear):
            await accessory.equip(context, player, request.wear, request.remove)
        elif isinstance(request, Favorite):
            row = await db.get(main.OwnedAccessory, request.accessory_owning_user_id)
            accessory.require(row is not None and row.user_id == uid, "Unknown accessory")
            row.favorite_flag = bool(request.favorite_flag)
        else:
            raise ValueError("Unsupported accessory command")
        if isinstance(request, (Create, Consume)):
            result.update(
                before_user_info=before,
                after_user_info=(await user.get_user_info(context, player)).model_dump(mode="json"),
            )
        db.add(main.AccessoryReceipt(user_id=uid, request_key=key, request_hash=digest, response=result))
    return Reply(result)


@idol.register("unit", "createAccessory", batchable=False)
async def create(context: idol.SchoolIdolUserParams, request: Create) -> Reply:
    return await apply(context, request)


@idol.register("unit", "favoriteAccessory", batchable=False)
async def favorite(context: idol.SchoolIdolUserParams, request: Favorite) -> Reply:
    return await apply(context, request)


@idol.register("unit", "wearAccessory", batchable=False)
async def wear(context: idol.SchoolIdolUserParams, request: Wear) -> Reply:
    return await apply(context, request)


@idol.register("unit", "mergeAccessory", batchable=False)
async def merge(context: idol.SchoolIdolUserParams, request: Merge) -> Reply:
    return await apply(context, request)


@idol.register("unit", "saleAccessory", batchable=False)
async def sale(context: idol.SchoolIdolUserParams, request: Consume) -> Reply:
    return await apply(context, request)
