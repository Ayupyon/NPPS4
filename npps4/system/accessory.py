import collections

import sqlalchemy

from . import exchange
from . import item_model
from . import unit
from .. import const
from .. import idol
from .. import util
from ..db import main
from ..idol import database

import typing


class MaterialInput(typing.Protocol):
    accessory_id: int
    amount: int


def require(condition: bool, detail: str) -> None:
    if not condition:
        # Native accessory forms handle this as a recoverable stale-selection
        # error. HTTP 409 instead enters the transport/maintenance path.
        raise idol.error.IdolError(idol.error.ERROR_CODE_ACCESSORY_LOTTERY_LIST_HAS_DIFFERENCE, 600, detail)


async def receive(context: idol.BasicSchoolIdolContext, player: main.User, prize: item_model.Item) -> bool:
    """Receive configured rewards; capacity rejection makes the caller retain the gift."""
    require(prize.amount > 0, "Invalid accessory quantity")
    require(await database.lock_user(context.db.main, player.id), "Unknown player")
    info = await master(context, prize.item_id)
    if info.is_material:
        row = await context.db.main.get(main.AccessoryMaterial, (player.id, prize.item_id))
        if row is None:
            row = main.AccessoryMaterial(user_id=player.id, accessory_id=prize.item_id, amount=0)
            context.db.main.add(row)
        row.amount += prize.amount
        await context.db.main.flush()
        return True
    capacity = await context.db.unit.scalar(
        sqlalchemy.text("SELECT owning_capacity FROM accessory_base_setting_m WHERE accessory_base_setting_id=1")
    )
    count = await context.db.main.scalar(
        sqlalchemy.select(sqlalchemy.func.count())
        .select_from(main.OwnedAccessory)
        .where(main.OwnedAccessory.user_id == player.id)
    )
    if count + prize.amount > capacity:
        return False
    rows = []
    for _ in range(prize.amount):
        row = main.OwnedAccessory(user_id=player.id, accessory_id=prize.item_id, max_level=info.default_max_level)
        context.db.main.add(row)
        rows.append(row)
    await context.db.main.flush()
    # The generic reward serializer retains extra fields, so each instance is
    # available to clients while accessoryAll remains the source of inventory.
    prize.accessory_id = prize.item_id
    prize.accessory_list = [status(row) for row in rows]
    if len(rows) == 1:
        for key, value in status(rows[0]).items():
            setattr(prize, key, value)
    return True


def status(row: main.OwnedAccessory) -> dict:
    return dict(
        accessory_owning_user_id=row.id,
        accessory_id=row.accessory_id,
        level=row.level,
        max_level=row.max_level,
        exp=row.exp,
        rank_up_count=row.rank_up_count,
        favorite_flag=row.favorite_flag,
        insert_date=util.timestamp_to_datetime(row.insert_date),
    )


async def master(context: idol.BasicSchoolIdolContext, accessory_id: int, level: int = 1):
    query = sqlalchemy.text("""
        SELECT a.rarity, a.default_max_level, a.max_level, a.is_material, a.effect_type,
               a.smile_max-l.smile_diff AS smile, a.pure_max-l.pure_diff AS cute,
               a.cool_max-l.cool_diff AS cool, l.grant_exp, l.merge_cost, l.sale_price
        FROM accessory_m a JOIN accessory_level_m l USING(accessory_id)
        WHERE a.accessory_id=:id AND l.level=:level
    """)
    row = (await context.db.unit.execute(query, dict(id=accessory_id, level=level))).one_or_none()
    require(row is not None, "Unknown accessory or level")
    return row


async def inventory(context: idol.BasicSchoolIdolContext, uid: int) -> dict[int, main.OwnedAccessory]:
    query = (
        sqlalchemy.select(main.OwnedAccessory)
        .where(main.OwnedAccessory.user_id == uid)
        .order_by(main.OwnedAccessory.id)
    )
    return {row.id: row for row in await context.db.main.scalars(query)}


async def tabs(context: idol.BasicSchoolIdolContext) -> list[dict]:
    # The list sprites follow release order. The last four Liella! members were added after Nijigasaki.
    groups = [
        ("μ’s", range(1, 10), 1),
        ("Aqours", range(101, 110), 10),
        ("虹咲", [*range(201, 210), 212, 213, 214], 24),
        ("Liella!", range(301, 310), 19),
    ]
    ids = set(
        await context.db.unit.scalars(
            sqlalchemy.text("SELECT DISTINCT u.unit_type_id FROM accessory_special_m s JOIN unit_m u USING(unit_id)")
        )
    )
    result = []
    for title, members, start in groups:
        assets = []
        for index, member in enumerate(members, start):
            if member in ids:
                sprite = member - 270 if member >= 306 else index
                assets.append(dict(unit_type_id=member, asset_path=f"assets/image/accessory/list/list_{sprite}.png"))
        if assets:
            result.append(dict(tab_name=title, asset_list=assets))
    return result


async def choose(context: idol.BasicSchoolIdolContext, pair: list[main.Unit]) -> int:
    if pair[0].unit_id == pair[1].unit_id:
        special = await context.db.unit.scalar(
            sqlalchemy.text("SELECT accessory_id FROM accessory_special_m WHERE unit_id=:id"), dict(id=pair[0].unit_id)
        )
        if special is not None:
            return special
    costs = (
        await context.db.unit.execute(
            sqlalchemy.text("SELECT status_type,from_value,to_value,cost_value FROM accessory_lottery_cost_m")
        )
    ).all()
    score = 0
    for card in pair:
        info, _ = await unit.get_unit_data_full_info(context, card)
        values = {1: info.unit_rarity_id, 2: info.level, 3: info.unit_skill_level}
        score += sum(cost for kind, low, high, cost in costs if low <= values[kind] <= high)
    now = util.datetime().strftime("%Y/%m/%d %H:%M:%S")
    pool = (
        await context.db.unit.execute(
            sqlalchemy.text("""
        SELECT l.accessory_id,l.weight FROM accessory_lottery_group_m g
        JOIN accessory_lottery_list_m l USING(accessory_lottery_group_id)
        WHERE :score BETWEEN g.from_cost AND g.to_cost AND l.weight>0
          AND (l.start_date IS NULL OR l.start_date<=:now) AND (l.end_date IS NULL OR l.end_date>=:now)
    """),
            dict(score=score, now=now),
        )
    ).all()
    require(bool(pool), "No eligible accessory recipe")
    return util.SYSRAND.choices([r.accessory_id for r in pool], weights=[r.weight for r in pool])[0]


async def validate_pool_timestamp(context: idol.BasicSchoolIdolContext, client_timestamp: int | None) -> None:
    if client_timestamp is None:
        return
    try:
        viewed = util.datetime(client_timestamp).strftime("%Y/%m/%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        require(False, "Invalid accessory list timestamp")
    now = util.datetime().strftime("%Y/%m/%d %H:%M:%S")
    query = sqlalchemy.text("""
        SELECT accessory_lottery_group_id, accessory_id, weight
        FROM accessory_lottery_list_m WHERE weight > 0
        AND (start_date IS NULL OR start_date <= :time)
        AND (end_date IS NULL OR end_date >= :time)
    """)
    before = set((await context.db.unit.execute(query, {"time": viewed})).all())
    current = set((await context.db.unit.execute(query, {"time": now})).all())
    require(before == current, "Accessory lottery list changed")


async def craft(context: idol.SchoolIdolUserParams, player: main.User, pairs: list[list[int]]) -> dict:
    ids = [value for pair in pairs for value in pair]
    require(
        bool(pairs) and all(len(pair) == 2 for pair in pairs) and len(set(ids)) == len(ids), "Select distinct pairs"
    )
    cards = {}
    price = 0
    for value in ids:
        card = await unit.get_unit(context, value)
        unit.validate_unit(player, card)
        require(
            card.active and not card.favorite_flag and card.id != player.center_unit_owning_user_id, "Protected unit"
        )
        cards[value] = card
        _, stats = await unit.get_unit_data_full_info(context, card)
        price += stats.merge_cost
    if player.game_coin < price:
        raise idol.error.by_code(idol.error.ERROR_CODE_NOT_ENOUGH_GAME_COIN)
    player.game_coin -= price
    created = []
    for left, right in pairs:
        item_id = await choose(context, [cards[left], cards[right]])
        data = await master(context, item_id)
        require(not data.is_material, "Invalid recipe output")
        prize = item_model.Item(add_type=const.ADD_TYPE.ACCESSORY, item_id=item_id)
        if await receive(context, player, prize):
            created.append(dict(prize.accessory_list[0], reward_box_flag=False))
        else:
            # Import locally: reward -> advanced -> accessory is an existing
            # dependency chain. All writes share the request transaction.
            from . import reward

            await reward.add_item(context, player, prize, "制作饰品", "制作饰品")
            created.append(
                dict(
                    accessory_id=item_id,
                    reward_box_flag=True,
                    level=1,
                    max_level=data.default_max_level,
                    exp=0,
                    rank_up_count=0,
                    favorite_flag=False,
                    accessory_owning_user_id=0,
                    insert_date=util.timestamp_to_datetime(util.time()),
                )
            )
    stickers = collections.Counter()
    for card in cards.values():
        if await exchange.should_give_sticker(context, card.unit_id):
            kind = await unit.get_exchange_point_id_by_unit_id(context, card.unit_id)
            if kind > 0:
                stickers[kind] += 1
        await unit.remove_unit(context, player, card)
    for kind, amount in stickers.items():
        await exchange.add_exchange_point(context, player, kind, amount)
    await context.db.main.flush()
    skills = await unit.get_removable_skill_info_request(context, player)
    return dict(
        use_game_coin=price,
        created_accessory=created,
        unit_removable_skill=skills.model_dump(mode="json"),
        get_exchange_point_list=[dict(rarity=k, exchange_point=v) for k, v in stickers.items()],
    )


async def equip(context: idol.SchoolIdolUserParams, player: main.User, wear: list, remove: list) -> None:
    owned = await inventory(context, player.id)
    require(len(wear) <= 1, "Only one accessory can be equipped at a time")
    for pair in remove:
        row = owned.get(pair.accessory_owning_user_id)
        require(row is not None and row.unit_id == pair.unit_owning_user_id, "Equipment changed")
        row.unit_id = None
    await context.db.main.flush()
    for pair in wear:
        card = await unit.get_unit(context, pair.unit_owning_user_id)
        unit.validate_unit(player, card)
        row = owned.get(pair.accessory_owning_user_id)
        require(
            card.active
            and row is not None
            and row.unit_id is None
            and all(item.unit_id != card.id for item in owned.values()),
            "Invalid accessory swap",
        )
        info = await unit.get_unit_info(context, card.unit_id)
        require(not info.disable_rank_up and bool(info.default_unit_skill_id), "Member cannot equip accessories")
        # Native AccessoryModel.getSortedOwningList checks the exact card until
        # the accessory reaches its final level, then allows the same character.
        restriction = (
            await context.db.unit.execute(
                sqlalchemy.text("""
            SELECT s.unit_id,source.unit_type_id,target.unit_type_id,a.max_level
            FROM accessory_special_m s JOIN accessory_m a USING(accessory_id)
            JOIN unit_m source ON source.unit_id=s.unit_id
            JOIN unit_m target ON target.unit_id=:target
            WHERE s.accessory_id=:item
        """),
                dict(target=card.unit_id, item=row.accessory_id),
            )
        ).one_or_none()
        if restriction is not None:
            exact, source_type, target_type, cap = restriction
            require(
                card.unit_id == exact or (row.level == cap and source_type == target_type),
                "Wrong member for special accessory",
            )
        row.unit_id = card.id


async def consume(
    context: idol.SchoolIdolUserParams,
    player: main.User,
    ids: list[int],
    materials: collections.abc.Sequence[MaterialInput],
    base_id: int | None,
    mode: int | None,
) -> dict:
    db = context.db.main
    owned = await inventory(context, player.id)
    require(bool(ids or materials) and len(set(ids)) == len(ids) and base_id not in ids, "Invalid ingredients")
    selected = []
    for key in ids:
        item = owned.get(key)
        require(
            item is not None and not item.favorite_flag and item.unit_id is None, "Protected or unavailable accessory"
        )
        selected.append((item, await master(context, item.accessory_id, item.level)))
    if base_id is None:
        require(not materials, "Only accessory instances can be sold")
        total = sum(data.sale_price for _, data in selected)
        player.game_coin += total
        result = dict(total=total, reward_box_flag=False)
    else:
        require(mode in (0, 1), "Unknown enhancement mode")
        base = owned.get(base_id)
        require(base is not None, "Unknown enhancement target")
        before = status(base)
        info = await master(context, base.accessory_id, base.level)
        price = sum(data.merge_cost for _, data in selected)
        gain = sum(data.grant_exp for _, data in selected)
        ranks = len(selected)
        if mode == 1:
            require(
                all(item.accessory_id == base.accessory_id for item, _ in selected), "Different breakthrough accessory"
            )
        require(len({m.accessory_id for m in materials}) == len(materials), "Repeated material")
        for m in materials:
            stock = await db.get(main.AccessoryMaterial, (player.id, m.accessory_id))
            require(stock is not None and stock.amount >= m.amount, "Insufficient materials")
            data = await master(context, m.accessory_id)
            require(data.is_material and data.effect_type == mode + 1, "Wrong material")
            price += data.merge_cost * m.amount
            if mode == 0:
                gain += data.grant_exp * m.amount
            else:
                need = await context.db.unit.scalar(
                    sqlalchemy.text(
                        "SELECT amount FROM accessory_level_limit_over_m WHERE base_rarity=:b AND material_rarity=:m"
                    ),
                    dict(b=info.rarity, m=data.rarity),
                )
                require(bool(need) and m.amount % need == 0, "Incomplete breakthrough group")
                ranks += m.amount // need
            stock.amount -= m.amount
            if not stock.amount:
                await db.delete(stock)
        if player.game_coin < price:
            raise idol.error.by_code(idol.error.ERROR_CODE_NOT_ENOUGH_GAME_COIN)
        if mode == 1:
            require(
                0 < ranks <= 4 - base.rank_up_count and base.max_level + ranks <= info.max_level, "Breakthrough limit"
            )
            base.max_level += ranks
            base.rank_up_count += ranks
        else:
            require(base.level < base.max_level and gain > 0, "Cannot gain EXP")
            thresholds = list(
                await context.db.unit.scalars(
                    sqlalchemy.text(
                        "SELECT next_exp FROM accessory_level_m WHERE accessory_id=:id AND level<:cap ORDER BY level"
                    ),
                    dict(id=base.accessory_id, cap=base.max_level),
                )
            )
            require(len(thresholds) == base.max_level - 1 and min(thresholds) > 0, "Incomplete level table")
            base.exp = min(base.exp + gain, thresholds[-1])
            base.level = 1 + sum(base.exp >= limit for limit in thresholds)
        player.game_coin -= price
        result = dict(before=before, after=status(base), use_game_coin=price)
    for item, _ in selected:
        await db.delete(item)
    return result
