import base64
import hashlib
import hmac

import sqlalchemy
import sqlalchemy.dialects.mysql
import sqlalchemy.engine.url
import sqlalchemy.ext.asyncio
import sqlalchemy.orm

from . import common
from .. import idoltype
from .. import util
from ..config import config
from ..system import core

SALT_SIZE = 16


class User(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    key: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None, index=True)
    passwd: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)
    locked: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    transfer_sha1: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None, index=True)

    name: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(default="Kemp")
    bio: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(default="Hello!")
    level: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    previous_exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    next_exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=core.get_next_exp_cumulative(1))
    game_coin: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    free_sns_coin: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    paid_sns_coin: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    social_point: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    unit_max: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=320)
    waiting_unit_max: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1000)
    energy_max: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=25)
    energy_full_time: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default_factory=util.time
    )
    license_live_energy_recoverly_time: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=60)
    energy_full_need_time: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    over_max_energy: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    training_energy: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=3)
    training_energy_max: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=3)
    friend_max: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=10)
    invite_code: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(
        default="", index=True
    )  # Note: We can't mark this field as unique as their computation depends on `id`.
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default_factory=util.time)
    update_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default_factory=util.time, onupdate=util.time
    )
    tutorial_state: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    active_deck_index: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    active_background: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    active_award: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    center_unit_owning_user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    live_effort_point_box_spec_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    limited_effort_event_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    current_live_effort_point: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    current_limited_effort_point: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)

    def set_passwd(self, passwd: str):
        salt = util.randbytes(SALT_SIZE)
        hmac_hash = hmac.new(salt, passwd.encode("UTF-8"), digestmod=hashlib.sha512).digest()
        result = salt + hmac_hash[SALT_SIZE:]
        self.passwd = str(base64.b64encode(result), "UTF-8")

    def check_passwd(self, passwd: str):
        if self.passwd is None:
            return False
        result = base64.b64decode(self.passwd)
        salt = result[:SALT_SIZE]
        hmac_hash = hmac.new(salt, passwd.encode("UTF-8"), digestmod=hashlib.sha512).digest()
        return result[SALT_SIZE:] == hmac_hash[SALT_SIZE:]


class Session(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    token: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(unique=True)
    user_id: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    client_key: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()
    server_key: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()
    last_accessed: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default_factory=util.time, index=True
    )


class RequestCache(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    endpoint: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    nonce: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    response: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, nonce),)


class UserStampSettings(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    stamp_type: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    main_setting_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    # JSON keys are preset IDs. Each value contains the stamp IDs in display order.
    presets: sqlalchemy.orm.Mapped[dict[str, list[int]]] = sqlalchemy.orm.mapped_column(
        sqlalchemy.JSON, default_factory=dict
    )


class Background(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    background_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default_factory=util.time)


class Award(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    award_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default_factory=util.time)


class TOSAgree(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), primary_key=True
    )
    tos_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, tos_id),)


class Unit(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    unit_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    active: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(index=True)
    favorite_flag: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    is_signed: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default_factory=util.time)

    exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    skill_exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    max_level: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    love: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)  # Bond
    rank: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()  # Non-idolized = 1, idolized = 2
    display_rank: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()  # Same as rank
    level_limit_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    unit_removable_skill_capacity: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()


class OwnedAccessory(common.Base, kw_only=True):
    __tablename__ = "owned_accessory"
    __table_args__ = {"sqlite_autoincrement": True}
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    accessory_id: sqlalchemy.orm.Mapped[int]
    max_level: sqlalchemy.orm.Mapped[int]
    level: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    exp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    rank_up_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    favorite_flag: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default_factory=util.time)
    unit_id: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(Unit.id, ondelete="SET NULL"), unique=True, default=None
    )


class AccessoryMaterial(common.Base, kw_only=True):
    __tablename__ = "accessory_material"
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), primary_key=True
    )
    accessory_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    amount: sqlalchemy.orm.Mapped[int]


class AccessoryReceipt(common.Base, kw_only=True):
    __tablename__ = "accessory_receipt"
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), primary_key=True
    )
    request_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(96), primary_key=True)
    request_hash: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(64))
    response: sqlalchemy.orm.Mapped[dict] = sqlalchemy.orm.mapped_column(sqlalchemy.JSON)


class UnitDeck(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    deck_number: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    name: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    unit_owning_user_id_1: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_2: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_3: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_4: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_5: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_6: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_7: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_8: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    unit_owning_user_id_9: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, deck_number),)


class UnitSupporter(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    unit_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    amount: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, unit_id),)


class Album(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    unit_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    rank_max_flag: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False, index=True)
    love_max_flag: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False, index=True)
    rank_level_max_flag: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False, index=True)
    highest_love_per_unit: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    favorite_point: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, index=True)
    sign_flag: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)


class Achievement(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    achievement_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    achievement_type: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)  # for fast lookup
    achievement_filter_category_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        index=True
    )  # for fast lookup
    count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    is_accomplished: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False, index=True)
    is_reward_claimed: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default_factory=util.time, index=True
    )
    update_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default_factory=util.time, onupdate=util.time, index=True
    )
    end_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0, index=True)
    is_new: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=True, index=True)
    reset_type: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    reset_value: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default=0, index=True
    )  # For reset_type > 0

    __table_args__ = (sqlalchemy.UniqueConstraint(achievement_id, user_id),)


_claim_key_type = sqlalchemy.Text().with_variant(
    sqlalchemy.dialects.mysql.VARCHAR(255, collation="utf8mb4_bin"), "mysql", "mariadb"
)
_claim_json_type = sqlalchemy.Text().with_variant(sqlalchemy.dialects.mysql.LONGTEXT(), "mysql", "mariadb")


class DestinyAchievementClaim(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    achievement_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, primary_key=True)
    period_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type, primary_key=True)
    owning_achievement_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    claimed_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    request_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type)
    rewards_json: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_json_type, default="[]")


class DestinyAchievementClaimReceipt(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    action: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32), primary_key=True)
    request_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type, primary_key=True)
    payload_hash: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(64))
    response_json: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_json_type)


class DestinyAchievementClaimReview(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    achievement_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, primary_key=True)
    blocked_period: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type, primary_key=True)
    owning_achievement_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    reason: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    evidence_json: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_json_type)
    created_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    resolved_at: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(common.IDInteger, default=None)


class DestinyAchievementClaimMigration(common.Base, kw_only=True):
    migration_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type, primary_key=True)
    applied_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    report_json: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_json_type)


class DestinyAchievementClaimReviewDecision(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    achievement_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, primary_key=True)
    blocked_period: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type, primary_key=True)
    plan_hash: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(64))
    decision: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(16))
    approved_by: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    evidence: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    plan_json: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_json_type)
    applied_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)

    __table_args__ = (sqlalchemy.CheckConstraint("decision IN ('confirm_paid', 'allow_retry')"),)


class LoginBonus(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    year: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    month: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    day: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, year, month, day),)


class Incentive(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    add_type: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    item_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    amount: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=1)
    message_jp: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(default="")
    message_en: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default_factory=util.time, index=True
    )
    expire_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0, index=True)
    extra_data: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)  # JSON-data
    claimed: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False)
    unit_rarity: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(default=None, index=True)
    unit_attribute: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(default=None, index=True)

    def get_message(self, language: idoltype.Language = idoltype.Language.en):
        if language == idoltype.Language.jp:
            return self.message_jp
        else:
            return self.message_en or self.message_jp


class Scenario(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    scenario_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    completed: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False, index=True)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, scenario_id),)


class SubScenario(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    subscenario_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    completed: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column(default=False, index=True)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, subscenario_id),)


class LiveClear(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    live_difficulty_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    difficulty: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)  # for fast lookup
    hi_score: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0, index=True)
    hi_combo_cnt: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)
    clear_cnt: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0, index=True)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, live_difficulty_id),)


class MuseumUnlock(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    museum_contents_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, museum_contents_id),)


class RemovableSkillInfo(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    unit_removable_skill_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    amount: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)
    insert_date: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, unit_removable_skill_id),)


class UnitRemovableSkill(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    unit_owning_user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(Unit.id), index=True
    )
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )  # for fast lookup
    unit_removable_skill_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()

    __table_args__ = (sqlalchemy.UniqueConstraint(unit_owning_user_id, unit_removable_skill_id),)


class LiveInProgress(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True, unique=True
    )
    party_user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id)
    )
    lp_factor: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    unit_deck_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    deck_data: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()  # JSON-encoded LiveDeckInfo
    master_challenge_request_key: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)
    random_live_token: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)


class DestinyRandomLive(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    token: sqlalchemy.orm.Mapped[str]
    game_day: sqlalchemy.orm.Mapped[int]
    difficulty: sqlalchemy.orm.Mapped[int]
    attribute: sqlalchemy.orm.Mapped[int]
    lp_factor: sqlalchemy.orm.Mapped[int]
    chart_id: sqlalchemy.orm.Mapped[int]
    play_response: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)
    reward_response: sqlalchemy.orm.Mapped[str | None] = sqlalchemy.orm.mapped_column(default=None)


class DestinyMasterChallengeDay(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, primary_key=True, autoincrement=False
    )
    game_day: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    used: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default=sqlalchemy.text("0"))


class DestinyMasterChallengeStart(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, primary_key=True)
    request_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(
        sqlalchemy.String(255).with_variant(sqlalchemy.Text(), "sqlite"), primary_key=True
    )
    payload_hash: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    game_day: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    live_difficulty_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    live_in_progress_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    started_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    response_json: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(
        sqlalchemy.Text().with_variant(sqlalchemy.dialects.mysql.LONGTEXT(), "mysql", "mariadb")
    )

    __table_args__ = (sqlalchemy.Index("destiny_master_challenge_start_day", "user_id", "game_day"),)


class DestinyRewardEgg(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    pending_event: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    pending_spec: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    saved_spec: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    generation: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    last_choice: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(default=None)
    openings: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")


class DestinyRewardEggReceipt(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    action: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32), primary_key=True)
    request_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_key_type, primary_key=True)
    payload_hash: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(64))
    response: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(_claim_json_type)


class DestinyRewardEggLive(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    live_in_progress_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    live_difficulty_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)


class DestinyFriendMutex(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True, autoincrement=False)
    revision: sqlalchemy.orm.Mapped[int]

    __table_args__ = (sqlalchemy.CheckConstraint("id = 1"),)


class DestinyFriendPair(common.Base, kw_only=True):
    user_a: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    user_b: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    requester: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    accepted: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    created_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    updated_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    new_a: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    new_b: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")

    __table_args__ = (
        sqlalchemy.CheckConstraint("user_a < user_b"),
        sqlalchemy.CheckConstraint("requester IN (user_a, user_b)"),
        sqlalchemy.CheckConstraint("accepted IN (0, 1)"),
        sqlalchemy.CheckConstraint("new_a IN (0, 1)"),
        sqlalchemy.CheckConstraint("new_b IN (0, 1)"),
        sqlalchemy.Index("destiny_friend_b", "user_b", "accepted"),
    )


class DestinyMail(common.Base, kw_only=True):
    notice_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    sender_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE")
    )
    receiver_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE")
    )
    message: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.Text)
    created_at: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    replied_notice_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, default=0, server_default="0"
    )
    read_at: sqlalchemy.orm.Mapped[int | None] = sqlalchemy.orm.mapped_column(common.IDInteger, default=None)
    reply_flag: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    sender_deleted: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    receiver_deleted: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0, server_default="0")
    sender_profile: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.Text)
    receiver_profile: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.Text)
    request_key: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(
        sqlalchemy.Text().with_variant(
            sqlalchemy.dialects.mysql.VARCHAR(532, collation="utf8mb4_bin"), "mysql", "mariadb"
        )
    )
    payload_hash: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(64))

    __table_args__ = (
        sqlalchemy.UniqueConstraint("sender_id", "request_key"),
        sqlalchemy.Index("destiny_mail_inbox", "receiver_id", "receiver_deleted", "notice_id"),
        sqlalchemy.Index("destiny_mail_sent", "sender_id", "sender_deleted", "notice_id"),
        sqlalchemy.Index("destiny_mail_rate", "sender_id", "created_at"),
        {"sqlite_autoincrement": True, "mysql_charset": "utf8mb4", "mariadb_charset": "utf8mb4"},
    )


class DailyFriendScout(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    game_day: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(primary_key=True)
    claimed_at_utc: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)


class DestinyScoutAccount(common.Base, kw_only=True):
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, primary_key=True, autoincrement=False
    )
    uid: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32), unique=True)

    __table_args__ = (sqlalchemy.CheckConstraint("length(uid) = 32"),)


class DestinyScoutLog(common.Base, kw_only=True):
    draw_uid: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32), primary_key=True)
    account_uid: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32))
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    nickname: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column()
    drawn_at_utc: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32))
    draw_type: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(sqlalchemy.String(32))
    pool_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    draw_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    cost_type: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    cost_item_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    n_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    r_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    sr_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    ssr_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    ur_count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()

    __table_args__ = (
        sqlalchemy.Index("destiny_scout_log_account_time", "account_uid", "drawn_at_utc"),
        sqlalchemy.CheckConstraint("draw_count > 0"),
        sqlalchemy.CheckConstraint(
            "n_count >= 0 AND r_count >= 0 AND sr_count >= 0 AND ssr_count >= 0 AND ur_count >= 0"
        ),
        sqlalchemy.CheckConstraint("draw_count = n_count + r_count + sr_count + ssr_count + ur_count"),
    )


class Item(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    item_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    amount: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, item_id),)


class RecoveryItem(common.Base, kw_only=True):
    """LP Recovery item"""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    item_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    amount: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, item_id),)


class ExchangePointItem(common.Base, kw_only=True):
    """Sticker Shop item"""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    exchange_point_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)
    amount: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(default=0)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, exchange_point_id),)


class LocalSerialCodeUsage(common.Base, kw_only=True):
    """Per-user serial code issue"""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    serial_code_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)


class GlobalSerialCodeUsage(common.Base, kw_only=True):
    """Server-wide serial code issue"""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    serial_code_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)


class NormalLiveUnlock(common.Base, kw_only=True):
    """Normal live show unlocks"""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    live_track_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(index=True)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, live_track_id),)


class ExchangeItemLimit(common.Base, kw_only=True):
    """Tracks on bought item in sticker shop."""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    exchange_item_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    count: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, default=0)

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, exchange_item_id),)


class NotesListBackup(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)

    crc32: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)  # Fast lookup
    sha256: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column(unique=True)  # Raw SHA256
    notes_list: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()  # GZip compressed notes list


class LiveReplay(common.Base, kw_only=True):
    """Contain live replay data."""

    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(
        common.IDInteger, sqlalchemy.ForeignKey(User.id), index=True
    )
    live_difficulty_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, index=True)
    use_skill: sqlalchemy.orm.Mapped[bool] = sqlalchemy.orm.mapped_column()
    timestamp: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    notes_crc32: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)
    notes_sha256: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()
    precise_log: sqlalchemy.orm.Mapped[bytes] = sqlalchemy.orm.mapped_column()  # GZip compressed precise score log

    __table_args__ = (sqlalchemy.UniqueConstraint(user_id, live_difficulty_id, use_skill),)


class PlayerRanking(common.Base, kw_only=True):
    id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, init=False, primary_key=True)
    user_id: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger, sqlalchemy.ForeignKey(User.id))
    day: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column()
    score: sqlalchemy.orm.Mapped[int] = sqlalchemy.orm.mapped_column(common.IDInteger)

    __table_args__ = (
        sqlalchemy.UniqueConstraint(user_id, day),
        sqlalchemy.Index(None, day, score.desc(), user_id.asc()),
    )


class MigrationFixes(common.Base, kw_only=True):
    revision: sqlalchemy.orm.Mapped[str] = sqlalchemy.orm.mapped_column(primary_key=True)


# Have 0 connection pool with default max_overflow on SQLite3 only
if sqlalchemy.engine.url.make_url(config.get_database_url()).get_backend_name() == "sqlite":
    _poolsize = 0
    _connect_args = {"autocommit": False, "timeout": 25}
else:
    _poolsize = 5
    _connect_args = {}
engine = sqlalchemy.ext.asyncio.create_async_engine(
    config.get_database_url(), pool_size=_poolsize, connect_args=_connect_args
)
sessionmaker = sqlalchemy.ext.asyncio.async_sessionmaker(engine)


def get_sessionmaker():
    global sessionmaker
    return sessionmaker
