"""NPPS4 account adapter; uses the existing context and never commits."""

import functools
import hashlib
import json
import pathlib

import sqlalchemy

from . import engine
from ... import const
from ... import idol
from ...config import config as server_config
from ...db import main
from .. import achievement
from .. import advanced
from .. import album
from .. import effort
from .. import item_model
from .. import live
from .. import museum
from .. import reward
from .. import song_catalog
from .. import unit
from .. import user


class NPPSGateway:
    def __init__(self, context: idol.BasicSchoolIdolContext):
        self.context = context

    async def cards(self, user_id: int, owning_ids: list[int]) -> list[dict]:
        rows = (
            await self.context.db.main.scalars(
                sqlalchemy.select(main.Unit).where(main.Unit.id.in_(owning_ids), main.Unit.user_id == user_id)
            )
        ).all()
        values = []
        for row in rows:
            info = await unit.get_unit_info(self.context, row.unit_id)
            values.append(
                {
                    "id": row.id,
                    "user_id": row.user_id,
                    "unit_id": row.unit_id,
                    "active": row.active,
                    "valid": info is not None,
                    "awakened": info is not None and row.rank == info.rank_max,
                    "rank": row.rank,
                    "exp": row.exp,
                    "skill_exp": row.skill_exp,
                    "love": row.love,
                    "max_level": row.max_level,
                    "level_limit_id": (
                        unit.resolve_unit_level_limit_id(
                            row.unit_id, row.level_limit_id, info.rarity, context=self.context
                        )
                        if info is not None
                        else 0
                    ),
                }
            )
        return values

    async def deck(self, user_id: int, deck_id: int) -> dict:
        account = await self.context.db.main.get(main.User, user_id, populate_existing=True)
        if account is None:
            raise engine.MFError("account missing")
        loaded = await unit.load_unit_deck(self.context, account, deck_id)
        if loaded is None or 0 in loaded[1]:
            raise engine.MFError("incomplete deck")
        cards = {c["id"]: c for c in await self.cards(user_id, loaded[1])}
        if len(cards) != 9:
            raise engine.MFError("missing deck cards")
        player_units = [await self.context.db.main.get(main.Unit, i) for i in loaded[1]]
        calculator = advanced.TeamStatCalculator(self.context)
        base, full = await calculator.get_base_team_stats(player_units)
        for info in full:
            cards[info.unit_owning_user_id]["is_signed"] = info.is_signed
        with_bond = calculator.add_live_deck_stats_list(base, await calculator.apply_bond_to_stat(player_units))
        sis = await calculator.apply_sis_stats(player_units, with_bond)
        with_sis = calculator.add_live_deck_stats_list(with_bond, sis)
        museum_data = await museum.get_museum_info_data(self.context, account)
        with_museum = calculator.add_live_deck_stats_list(
            with_sis, calculator.apply_museum_stats(museum_data.parameter)
        )
        leader = await calculator.apply_leader_stats(player_units, with_museum, player_units[4])
        final = calculator.add_live_deck_stats_list(with_museum, leader)
        total = functools.reduce(advanced.LiveDeckStats.__add__, final)
        native = advanced.LiveDeckInfo(
            unit_deck_id=deck_id,
            total_smile=total.smile,
            total_cute=total.cute,
            total_cool=total.cool,
            total_hp=total.hp,
            total_status=total,
            center_bonus=functools.reduce(advanced.LiveDeckStats.__add__, leader),
            si_bonus=functools.reduce(advanced.LiveDeckStats.__add__, sis),
            unit_list=await calculator.construct_live_deck_unit_attribute(player_units, full, final),
        )
        return {
            "deck_id": deck_id,
            "cards": [cards[i] for i in loaded[1]],
            "native_deck_info": native.model_dump(mode="json"),
            "native_client_verified": False,
        }

    async def verify_songs(self, songs: list[dict]) -> dict[str, list[dict]]:
        charts = {}
        for song in songs:
            setting = await live.get_live_setting(self.context, song["live_setting_id"])
            if setting is None or (setting.live_track_id, setting.difficulty, setting.attribute_icon_id) != (
                song["track_id"],
                song["difficulty"],
                song["attribute"],
            ):
                raise engine.MFError("song does not match NPPS4 master data")
            folder = (pathlib.Path(server_config.ROOT_DIR) / "resources/beatmaps").resolve()
            parts = song_catalog._relative_parts(setting.notes_setting_asset)
            if parts is None:
                raise engine.MFError("missing local beatmap")
            path = song_catalog.get_beatmap_path(setting.notes_setting_asset)
            if path is None:
                path = song_catalog._module_file(folder, parts)
                if path is None:
                    raise engine.MFError("missing local beatmap")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != song["chart_sha256"] or len(json.loads(raw)) != song["notes"]:
                raise engine.MFError("beatmap changed since package creation")
            charts[str(song["live_setting_id"])] = json.loads(raw)
        return charts

    async def debit(self, user_id: int, lp: int, coin: int, now: int) -> dict:
        account = await self.context.db.main.get(main.User, user_id, populate_existing=True)
        if account is None or account.locked or coin < 0 or lp < 0:
            raise engine.MFError("invalid account or charge")
        if not user.has_energy(account, lp, t=now):
            raise idol.error.by_code(idol.error.ERROR_CODE_LIVE_NOT_ENOUGH_CURRENT_ENERGY)
        if account.game_coin < coin:
            raise idol.error.by_code(idol.error.ERROR_CODE_NOT_ENOUGH_GAME_COIN)
        before = {"lp": user.get_current_energy(account, now), "coin": account.game_coin}
        before_user_info = (await user.get_user_info(self.context, account)).model_dump(mode="json")
        user.sub_energy(account, lp, t=now)
        account.game_coin -= coin
        await self.context.db.main.flush()
        return {
            "lp": lp,
            "coin": coin,
            "before": before,
            "before_user_info": before_user_info,
            "after_user_info": (await user.get_user_info(self.context, account)).model_dump(mode="json"),
            "after": {"lp": user.get_current_energy(account, now), "coin": account.game_coin},
        }

    async def grant(self, user_id: int, data: dict, reason: str, *, live_drop: bool = False) -> dict:
        account = await self.context.db.main.get(main.User, user_id)
        add_types = {
            "coin": const.ADD_TYPE.GAME_COIN,
            "loveca": const.ADD_TYPE.LOVECA,
            "social": const.ADD_TYPE.SOCIAL_POINT,
            "unit": const.ADD_TYPE.UNIT,
            "item": const.ADD_TYPE.ITEM,
            "sticker": const.ADD_TYPE.EXCHANGE_POINT,
            "recovery": const.ADD_TYPE.RECOVER_LP_ITEM,
        }
        kind = data["kind"]
        if kind not in add_types or data["amount"] <= 0:
            raise engine.MFError("invalid reward")
        base = item_model.BaseItem(add_type=add_types[kind], item_id=data["item_id"], amount=data["amount"])
        resolved = await advanced.deserialize_item_data(self.context, base)
        if live_drop and kind == "unit":
            delivered = await reward.deliver_live_item(self.context, account, resolved, reason, reason)
            rows = [row.model_dump(mode="json", exclude_none=True) for row, _ in delivered]
            delivery = dict(
                kind=kind, item_id=data["item_id"], amount=data["amount"], unit_rewards=rows, destination="inventory"
            )
            # If capacity runs out, the remaining copies share a single incentive.
            overflow = delivered[-1][1]
            if overflow is not None:
                delivery.update(incentive_id=overflow, destination="presentbox" if len(rows) == 1 else "mixed")
            return delivery
        receipt = await reward.add_item(self.context, account, resolved, reason, reason, expire=0)
        return {
            "incentive_id": receipt.id,
            "kind": kind,
            "item_id": data["item_id"],
            "amount": data["amount"],
            "destination": "presentbox",
        }

    async def live_rewards(
        self, user_id: int, exp: int, coin: int, bond: int, deck: dict, *, clears: list[tuple[dict, dict]]
    ) -> dict:
        account = await self.context.db.main.get(main.User, user_id)
        before_info = (await user.get_user_info(self.context, account)).model_dump(mode="json")
        levels = await user.add_exp(self.context, account, exp)
        account.game_coin += coin
        # Award bond to frozen instances, never to a deck edited after liveStart.
        rows = []
        caps = []
        awakened_caps = []
        for frozen in deck["cards"]:
            row = await self.context.db.main.get(main.Unit, frozen["id"])
            if row is None or row.user_id != user_id:
                raise engine.MFError("frozen performance card removed; settlement requires recovery")
            info = await unit.get_unit_info(self.context, row.unit_id)
            rarity = await unit.get_unit_rarity(self.context, info.rarity)
            rows.append(row)
            awakened_caps.append(rarity.after_love_max)
            caps.append(rarity.after_love_max if row.rank == info.rank_max else rarity.before_love_max)
        before = [r.love for r in rows]
        after, unused = unit._get_added_love(bond, before, caps)
        # Card bars stop at their current caps. Overflow still contributes to profile bond.
        profile_values, _ = unit._get_added_love(unused, after, unit.MAX_LOVE_ADD)
        album_updates = []
        for row, old, value, profile_value, max_love in zip(
            rows, before, after, profile_values, awakened_caps, strict=True
        ):
            row.love = value
            album_updates.append((row.unit_id, value >= max_love, profile_value - old))
        await album.update_live_bond(self.context, account, album_updates)
        unit_ids, unit_types = await unit.tupleize_unit_id_and_type(
            self.context, [card["unit_id"] for card in deck["cards"]]
        )
        updates = []
        for song, result in clears:
            setting = await live.get_live_setting(self.context, song["live_setting_id"])
            updates.append(
                achievement.AchievementUpdateLiveClear(
                    live_track_id=song["track_id"],
                    difficulty=song["difficulty"],
                    attribute=song["attribute"],
                    score_rank=5 - engine.achieved_rank([song], result["score"], "score_limits"),
                    combo_rank=5 - engine.achieved_rank([song], result["max_combo"], "combo_limits"),
                    swing=bool(setting.swing_flag),
                    team_unit_ids=unit_ids,
                    team_unit_type_ids=unit_types,
                )
            )
        goals = await achievement.check(self.context, account, *updates, daily_only=True)

        async def daily_rewards(records):
            prizes = [await achievement.get_achievement_rewards(self.context, goal) for goal in records]
            return await advanced.fixup_achievement_reward(self.context, account, prizes)

        completed = await daily_rewards(goals.accomplished)
        added = await daily_rewards(goals.new)
        await achievement.process_achievement_reward(self.context, account, goals.accomplished, completed)
        daily = achievement.AchievementMixin(
            accomplished_achievement_list=await achievement.to_game_representation(
                self.context, goals.accomplished, completed
            ),
            unaccomplished_achievement_cnt=await achievement.get_achievement_count(self.context, account, False),
            added_achievement_list=await achievement.to_game_representation(self.context, goals.new, added),
            new_achievement_cnt=len(goals.new),
        )
        return {
            "daily": daily.model_dump(mode="json", exclude_none=True),
            "exp": exp,
            "coin": coin,
            "bond": bond,
            "before_user_info": before_info,
            "after_user_info": (await user.get_user_info(self.context, account)).model_dump(mode="json"),
            "bond_before": before,
            "bond_after": after,
            "levels": [v.model_dump() for v in levels],
        }

    async def effort(self, user_id: int, amount: int, category: int) -> list[dict]:
        return (await self.live_effort(user_id, amount, category))["effort_point"]

    async def live_effort(self, user_id: int, amount: int, category: int) -> dict:
        account = await self.context.db.main.get(main.User, user_id)
        boxes, offer = await effort.settle_live(self.context, account, amount, category)
        await effort.grant_box_rewards(self.context, account, boxes, "MF 演出奖励", "MF Live Show")
        return {
            "effort_point": [box.model_dump(mode="json") for box in boxes],
            "limited_effort_box": offer,
        }

    async def guests(self, user_id: int) -> list[dict]:
        found = await self.context.db.main.scalar(
            sqlalchemy.text("SELECT name FROM sqlite_master WHERE type='table' AND name='destiny_friend_pair'")
        )
        if not found:
            return []
        # Optional integration with the deployed social_friends extension. No schema
        # creation or rewriting of its relationships from MF.
        rows = (
            (
                await self.context.db.main.execute(
                    sqlalchemy.text(
                        "SELECT u.id, u.name, u.center_unit_owning_user_id FROM destiny_friend_pair p JOIN user u "
                        "ON u.id=CASE WHEN p.user_a=:uid THEN p.user_b ELSE p.user_a END "
                        "WHERE (p.user_a=:uid OR p.user_b=:uid) AND p.accepted=1 AND u.locked=0 ORDER BY u.id"
                    ),
                    {"uid": user_id},
                )
            )
            .mappings()
            .all()
        )
        candidates = []
        for row in rows:
            card = await self.context.db.main.get(main.Unit, row["center_unit_owning_user_id"])
            if card and card.active and card.user_id == row["id"]:
                master = await unit.get_unit_info(self.context, card.unit_id)
                if master:
                    center = dict(
                        unit_id=card.unit_id,
                        rank=card.rank,
                        display_rank=card.display_rank,
                        is_rank_max=card.rank == master.rank_max,
                    )
                    candidates.append(
                        dict(
                            kind="friend",
                            user_id=row["id"],
                            unit_id=card.unit_id,
                            name=row["name"],
                            center_unit_info=center,
                        )
                    )
        return candidates
