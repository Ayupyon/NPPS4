import collections.abc
import contextlib
import functools
import gzip
import hashlib
import json
import math
import os
import pathlib
import random
import sqlite3

import pydantic
import sqlalchemy
import sqlalchemy.exc

from . import advanced
from . import award
from . import background
from . import common
from . import effort
from . import item
from . import item_model
from . import unit
from . import user
from .. import const
from .. import idol
from .. import util
from ..config import config
from ..db import main
from ..download import download
from ..idol import database

from typing import Annotated, Any, Literal

_RANDOM = random.SystemRandom()
type Weight = Annotated[float, pydantic.Field(gt=0, allow_inf_nan=False)]
type Action = Literal["live", "lbonus", "select"]


class EggReward(pydantic.BaseModel):
    type: Literal["AWARD", "BACKGROUND", "ITEM", "SCHOOL_IDOL_SKILL", "SOCIAL_POINT", "UNIT"]
    id: pydantic.PositiveInt
    amount: Annotated[int, pydantic.Field(gt=0, strict=True)]
    category: str | None = None
    requires_award: pydantic.PositiveInt | None = None


class WeightedReward(EggReward):
    weight: Weight


class Egg(pydantic.BaseModel):
    member_type_id: pydantic.PositiveInt | None
    weight: Weight
    rewards: dict[int, list[WeightedReward]]


class OfferSelection(pydantic.BaseModel):
    partner_weight: Literal[40]
    center_weight: Literal[40]
    group_weight: Literal[20]
    song_category_group_events: dict[int, int]
    fallback_group_events: tuple[Literal[1], Literal[2]]


class Policy(pydantic.BaseModel):
    mode: Literal["disabled", "fixed_test", "custom_random"]
    eggs: dict[int, Egg]
    offer_selection: OfferSelection
    custom_offer_probability: Annotated[float, pydantic.Field(ge=0, le=1)]
    fixed_event: pydantic.PositiveInt
    fixed_tier: pydantic.PositiveInt | None = None
    test_user_ids: frozenset[pydantic.PositiveInt] = frozenset()
    all_isolated_test_users: bool = False

    @pydantic.model_validator(mode="after")
    def validate_eggs(self):
        if self.eggs.keys() != set(range(1, 21)):
            raise ValueError("Expected 20 reward egg types")
        if self.offer_selection.song_category_group_events != {1: 1, 2: 2}:
            raise ValueError("Invalid reward egg song groups")
        members = [egg.member_type_id for egg in self.eggs.values() if egg.member_type_id is not None]
        if len(set(members)) != 18 or len(members) != 18 or any(self.eggs[event].member_type_id for event in (1, 2)):
            raise ValueError("Expected two group eggs and eighteen distinct personal eggs")
        if self.fixed_event not in self.eggs or self.fixed_tier not in (None, 1, 2, 3, 4, 5):
            raise ValueError("Invalid fixed reward egg")
        for egg in self.eggs.values():
            if egg.rewards.keys() != set(range(1, 6)):
                raise ValueError("Expected five tiers per reward egg")
            for rewards in egg.rewards.values():
                if not any(entry.type in ("SOCIAL_POINT", "ITEM", "UNIT", "SCHOOL_IDOL_SKILL") for entry in rewards):
                    raise ValueError("Repeatable reward egg fallback required")
                if not math.isclose(sum(entry.weight for entry in rewards), 100, abs_tol=1e-8):
                    raise ValueError("Reward egg weights must total 100")
        return self


def _client_database(name: str) -> sqlite3.Connection:
    path = pathlib.Path(download.get_db_path(name)).resolve()
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _validate_resources(policy: Policy) -> None:
    with contextlib.closing(_client_database("effort")) as db:
        assets = set(
            db.execute("SELECT limited_effort_event_id,live_effort_point_box_spec_id FROM limited_effort_box_asset_m")
        )
        if not {(event, tier) for event, egg in policy.eggs.items() for tier in egg.rewards} <= assets:
            raise ValueError("Missing reward egg assets in configured client database")

    with contextlib.closing(_client_database("item")) as db:
        awards = {row[0] for row in db.execute("SELECT award_id FROM award_m")}
        backgrounds = {row[0] for row in db.execute("SELECT background_id FROM background_m")}
        items = {row[0] for row in db.execute("SELECT item_id FROM kg_item_m")}

    with contextlib.closing(_client_database("unit")) as db:
        skills = {row[0] for row in db.execute("SELECT unit_removable_skill_id FROM unit_removable_skill_m")}
        supporters = {row[0] for row in db.execute("SELECT unit_id FROM unit_m WHERE disable_rank_up<>0")}
        personal_skills = set(
            db.execute(
                "SELECT unit_removable_skill_id,target_type FROM unit_removable_skill_m "
                "WHERE target_reference_type=2 AND size=4 AND effect_value=29"
            )
        )

    for event, egg in policy.eggs.items():
        first_group = event == 1 or 3 <= event <= 11
        index = event - 3
        if egg.member_type_id is not None:
            title_ids = {95 + index, 113 + index, 137 + index}
            required_title = {113 + index: 5 + index if first_group else 30 + event - 12}
        else:
            title_ids = {131, 132, 133} if first_group else {134, 135, 136}
            required_title = {132: 131} if first_group else {135: 134}

        for entries in egg.rewards.values():
            for entry in entries:
                if entry.requires_award is not None and (entry.type != "AWARD" or entry.requires_award not in awards):
                    raise ValueError("Invalid reward egg award prerequisite")
                match entry.type:
                    case "AWARD":
                        valid = (
                            entry.id in awards
                            and entry.id in title_ids
                            and entry.amount == 1
                            and entry.requires_award == required_title.get(entry.id)
                        )
                    case "BACKGROUND":
                        room = 65 + event - 3 if 3 <= event <= 11 else 75 + event - 12 if 12 <= event <= 20 else None
                        valid = entry.id == room and entry.id in backgrounds and entry.amount == 1
                    case "SCHOOL_IDOL_SKILL":
                        valid = (
                            entry.id in skills
                            and entry.amount == 1
                            and (entry.category != "personal_gem" or (entry.id, egg.member_type_id) in personal_skills)
                        )
                    case "UNIT":
                        allowed = {632, 383, 384, 385, 386} if first_group else {1142, 1354, 1355, 1356, 1050}
                        valid = entry.id in supporters and entry.id in allowed and entry.amount == 1
                    case "ITEM":
                        valid = entry.id in items and (
                            (entry.id == 15 and entry.amount == 1) or (entry.id == 1000 and 2 <= entry.amount <= 10)
                        )
                    case "SOCIAL_POINT":
                        valid = entry.id == 2 and entry.amount == 1000
                if not valid:
                    raise ValueError(f"Invalid reward egg entry {event}/{entry.type}/{entry.id}")


@functools.lru_cache(maxsize=1)
def _load_policy(path: pathlib.Path) -> Policy:
    policy = Policy.model_validate_json(path.read_bytes())
    if policy.mode == "fixed_test" and "reward-egg-implementation" not in pathlib.Path(config.ROOT_DIR).parts:
        raise ValueError("Fixed reward egg test policy requires an isolated runtime")
    _validate_resources(policy)
    return policy


def get_policy() -> Policy | None:
    path = config.CONFIG_DATA.gameplay.reward_egg_policy
    if path is None:
        return None
    return _load_policy(pathlib.Path(config.ROOT_DIR, path))


class WireResponse(pydantic.RootModel[dict[str, Any]]):
    pass


async def lock_player(context: idol.SchoolIdolUserParams) -> None:
    assert context.token is not None
    try:
        if not await database.lock_user(context.db.main, context.token.user_id):
            raise ValueError("logic error, user is None")
    except sqlalchemy.exc.OperationalError as exc:
        code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        raise idol.error.IdolError(detail="Reward egg update is busy", http_code=409) from exc


def request_body(context: idol.SchoolIdolUserParams, action: Action) -> dict[str, Any]:
    try:
        body = json.loads(context.raw_request_data)
    except (TypeError, ValueError) as exc:
        raise idol.error.IdolError(detail="Invalid reward egg request identity", http_code=409) from exc
    if action == "live" and (isinstance(body, list) or isinstance(body, dict) and "commandNum" not in body):
        rewards = [
            entry
            for entry in (body if isinstance(body, list) else body.values())
            if isinstance(entry, dict) and entry.get("module") == "live" and entry.get("action") == "reward"
        ]
        if len(rewards) == 1:
            body = rewards[0]
    if not isinstance(body, dict) or "timeStamp" not in body or "commandNum" not in body:
        raise idol.error.IdolError(detail="Missing native timeStamp/commandNum", http_code=409)
    return body


def request_identity(context: idol.SchoolIdolUserParams, action: Action) -> tuple[str, str]:
    body = request_body(context, action)
    key = f"{body['timeStamp']}:{body['commandNum']}"
    if len(key) > 255:
        raise idol.error.IdolError(detail="Invalid reward egg request identity", http_code=409)
    # Keep the legacy hash format so retries can replay pre-upgrade responses
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return key, digest


def live_result_digest(context: idol.SchoolIdolUserParams) -> str:
    body = request_body(context, "live")
    # Native result-screen retries can generate a new command number. Keep every gameplay field.
    payload = {key: value for key, value in body.items() if key not in {"timeStamp", "commandNum", "module", "action"}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def live_resume_digest(body: dict[str, Any]) -> str | None:
    """Identify played input, excluding the outputs the native resume simulation regenerates."""
    precise = body.get("precise_score_log")
    if (
        not isinstance(precise, dict)
        or type(precise.get("random_seed")) is not int
        or not isinstance(precise.get("precise_list"), list)
        or not precise["precise_list"]
        or not all(isinstance(note, dict) and note for note in precise["precise_list"])
    ):
        return None
    payload = {
        key: value
        for key, value in body.items()
        if key not in {"timeStamp", "commandNum", "module", "action", "mgd", "score_smile", "score_cute", "score_cool"}
    }
    payload["precise_score_log"] = {
        key: value for key, value in precise.items() if key not in {"score_log", "trigger_log"}
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def capture_failed_live(context: idol.SchoolIdolUserParams, user_id: int) -> None:
    """Opt-in, bounded gameplay-only capture for diagnosing a failed native resume."""
    target = os.environ.get("NPPS4_LIVE_RECOVERY_DIAGNOSTICS")
    if not target or os.environ.get("NPPS4_LIVE_RECOVERY_DIAGNOSTIC_USER") != str(user_id):
        return
    allowed = {
        "module",
        "action",
        "timeStamp",
        "commandNum",
        "live_difficulty_id",
        "is_training",
        "event_id",
        "score_smile",
        "score_cute",
        "score_cool",
        "max_combo",
        "love_cnt",
        "event_point",
        "perfect_cnt",
        "great_cnt",
        "good_cnt",
        "bad_cnt",
        "miss_cnt",
        "remain_hp",
        "precise_score_log",
        "score_match_protocol",
        "mgd",
    }
    try:
        body = request_body(context, "live")
        report = {
            "captured_at": util.time(),
            "user_id": user_id,
            "body_keys": sorted(body),
            "body": {key: value for key, value in body.items() if key in allowed},
            "payload_hash": request_identity(context, "live")[1],
            "result_hash": live_result_digest(context),
        }
        content = json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(content) > 2 * 1024 * 1024:
            return
        path = pathlib.Path(target)
        if not path.is_absolute():
            return
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(path)
    except (OSError, TypeError, ValueError, idol.error.IdolError):
        # Diagnostic storage must never change the API error or transaction outcome.
        return


async def recover_legacy_live_result(context: idol.SchoolIdolUserParams, user_id: int) -> WireResponse | None:
    """Prove an old request's complete hash before replaying its saved response."""
    query = (
        sqlalchemy.select(main.DestinyRewardEggReceipt)
        .where(main.DestinyRewardEggReceipt.user_id == user_id, main.DestinyRewardEggReceipt.action == "live")
        .order_by(main.DestinyRewardEggReceipt.request_key.desc())
        .limit(32)
    )
    candidates = []
    for receipt in (await context.db.main.scalars(query)).all():
        timestamp, separator, command = receipt.request_key.partition(":")
        if separator and timestamp.isascii() and timestamp.isdecimal():
            candidates.append((int(timestamp), command, receipt))
    if not candidates:
        return None
    timestamp, command, receipt = max(candidates, key=lambda entry: (entry[0], entry[1]))
    body = request_body(context, "live").copy()
    commands: list[str | int] = [command]
    if command.isascii() and command.isdecimal():
        commands.append(int(command))
    for original_time in (timestamp, str(timestamp)):
        for original_command in commands:
            body["timeStamp"] = original_time
            body["commandNum"] = original_command
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if digest == receipt.payload_hash:
                return WireResponse.model_validate_json(receipt.response)
    # A native resume replays the original inputs, but may regenerate different score/skill logs.
    # Rebuild the original request from the server's saved replay and require its complete old hash.
    # A song ID, score, or random seed alone never authorizes recovery.
    resume_digest = live_resume_digest(body)
    if resume_digest is None:
        return None
    precise = body["precise_score_log"]
    replay = await context.db.main.scalar(
        sqlalchemy.select(main.LiveReplay).where(
            main.LiveReplay.user_id == user_id,
            main.LiveReplay.live_difficulty_id == body.get("live_difficulty_id"),
            main.LiveReplay.use_skill == precise.get("is_skill_on"),
        )
    )
    if replay is None:
        return None
    try:
        stored = json.loads(gzip.decompress(replay.precise_log))
    except (OSError, EOFError, ValueError):
        return None
    if not isinstance(stored, dict):
        return None
    stored = {key: value for key, value in stored.items() if key not in {"deck_info", "max_combo"}}
    original = body | {"precise_score_log": stored}
    if live_resume_digest(original) != resume_digest:
        return None
    scores = stored.get("score_log")
    if not isinstance(scores, list) or not scores or not all(type(score) is int and score >= 0 for score in scores):
        return None
    total = sum(scores)
    original_scores = [
        {f"score_{name}": total if name == attribute else 0 for name in ("smile", "cute", "cool")}
        for attribute in ("smile", "cute", "cool")
    ]
    # mgd is the native navigation group, not a gameplay result. The hash proves its old value too.
    for score_fields in original_scores:
        variants = [original | score_fields] + [original | score_fields | {"mgd": group} for group in range(5)]
        for candidate in variants:
            for original_time in (timestamp, str(timestamp)):
                for original_command in commands:
                    candidate["timeStamp"] = original_time
                    candidate["commandNum"] = original_command
                    digest = hashlib.sha256(
                        json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()
                    if digest == receipt.payload_hash:
                        return WireResponse.model_validate_json(receipt.response)
    return None


async def lookup_receipt(
    context: idol.SchoolIdolUserParams, user_id: int, action: Action, key: str, digest: str
) -> main.DestinyRewardEggReceipt | None:
    receipt = await context.db.main.get(main.DestinyRewardEggReceipt, (user_id, action, key), with_for_update=True)
    if receipt is not None and receipt.payload_hash != digest:
        raise idol.error.IdolError(detail="Request identity reused with different payload", http_code=409)
    return receipt


def remember(
    context: idol.SchoolIdolUserParams, user_id: int, action: Action, key: str, digest: str, response: str
) -> None:
    context.db.main.add(
        main.DestinyRewardEggReceipt(
            user_id=user_id, action=action, request_key=key, payload_hash=digest, response=response
        )
    )


async def settle[T: pydantic.BaseModel](
    context: idol.SchoolIdolUserParams,
    action: Literal["live", "lbonus"],
    operation: collections.abc.Callable[[], collections.abc.Awaitable[T]],
) -> T | WireResponse:
    if get_policy() is None:
        return await operation()

    key, digest = request_identity(context, action)
    await lock_player(context)
    async with context.db.main.begin_nested():
        current = await user.get_current(context)
        receipt = await lookup_receipt(context, current.id, action, key, digest)
        if receipt is not None:
            response = WireResponse.model_validate_json(receipt.response)
            return live_receipt_replay(response) if action == "live" else response
        retry_receipt = None
        result_digest = None
        resume_digest = None
        recovered = None
        if action == "live":
            result_digest = live_result_digest(context)
            resume_digest = live_resume_digest(request_body(context, "live"))
            retry_receipt = await context.db.main.get(
                main.DestinyRewardEggReceipt, (current.id, "live_retry", "latest")
            )
            if retry_receipt is not None:
                saved = json.loads(retry_receipt.response)
                exact_retry = (
                    retry_receipt.payload_hash == result_digest and 0 <= util.time() - saved["settled_at"] <= 900
                )
                native_resume = resume_digest is not None and saved.get("resume_digest") == resume_digest
                if exact_retry or native_resume:
                    active = await context.db.main.scalar(
                        sqlalchemy.select(main.LiveInProgress.id).where(main.LiveInProgress.user_id == current.id)
                    )
                    if active is None:
                        return live_receipt_replay(WireResponse(saved["response"]))
                if "resume_digest" not in saved:
                    active = await context.db.main.scalar(
                        sqlalchemy.select(main.LiveInProgress.id).where(main.LiveInProgress.user_id == current.id)
                    )
                    if active is None:
                        recovered = await recover_legacy_live_result(context, current.id)
            elif retry_receipt is None:
                active = await context.db.main.scalar(
                    sqlalchemy.select(main.LiveInProgress.id).where(main.LiveInProgress.user_id == current.id)
                )
                if active is None:
                    recovered = await recover_legacy_live_result(context, current.id)
        response = recovered if recovered is not None else await operation()
        wire = WireResponse(response.model_dump(mode="json", exclude_none=True))
        remember(context, current.id, action, key, digest, wire.model_dump_json())
        if result_digest is not None:
            saved_response = json.dumps(
                {"settled_at": util.time(), "response": wire.root, "resume_digest": resume_digest},
                separators=(",", ":"),
            )
            if retry_receipt is None:
                context.db.main.add(
                    main.DestinyRewardEggReceipt(
                        user_id=current.id,
                        action="live_retry",
                        request_key="latest",
                        payload_hash=result_digest,
                        response=saved_response,
                    )
                )
            else:
                retry_receipt.payload_hash = result_digest
                retry_receipt.response = saved_response
        return live_receipt_replay(wire) if recovered is not None else wire


def live_receipt_replay(response: WireResponse) -> WireResponse:
    # The client must refresh authoritative caches instead of applying reward
    # deltas again. Keep the stored receipt and all result-screen fields intact.
    return WireResponse(response.root | {"sif_live_receipt_replay": True})


async def get_state(context: idol.BasicSchoolIdolContext, user_id: int) -> main.DestinyRewardEgg | None:
    return await context.db.main.get(main.DestinyRewardEgg, user_id, with_for_update=True)


async def offer_info(context: idol.BasicSchoolIdolContext, user_id: int) -> dict[str, int] | list[object]:
    if get_policy() is None:
        return []
    state = await get_state(context, user_id)
    if state is None or not state.pending_event:
        # Lua treats a zero event ID as an offer
        return {}
    spec = await effort.get_effort_spec(context, state.pending_spec)
    return {
        "limited_effort_event_id": state.pending_event,
        "live_effort_point_box_spec_id": state.pending_spec,
        "capacity": spec.limited_capacity,
    }


async def select(context: idol.SchoolIdolUserParams, no_agree: int) -> None:
    if get_policy() is None:
        raise idol.error.IdolError(detail="Reward egg policy is disabled", http_code=409)

    key, digest = request_identity(context, "select")
    await lock_player(context)
    current = await user.get_current(context)
    if await lookup_receipt(context, current.id, "select", key, digest) is not None:
        return
    state = await get_state(context, current.id)
    if state is None or not state.pending_event:
        raise idol.error.IdolError(detail="No pending reward egg", http_code=409)
    if current.limited_effort_event_id:
        raise idol.error.IdolError(detail="Reward egg already active", http_code=409)

    if no_agree == 0:
        state.saved_spec = current.live_effort_point_box_spec_id
        current.live_effort_point_box_spec_id = state.pending_spec
        current.limited_effort_event_id = state.pending_event
        current.current_limited_effort_point = 0

    state.pending_event = 0
    state.pending_spec = 0
    state.last_choice = no_agree
    remember(context, current.id, "select", key, digest, "[]")


async def draw_reward(
    context: idol.BasicSchoolIdolContext, current: main.User, policy: Policy, event: int, tier: int
) -> common.AnyItem:
    eligible: list[WeightedReward] = []
    for entry in policy.eggs[event].rewards[tier]:
        if entry.requires_award is not None and not await award.has_award(context, current, entry.requires_award):
            continue
        if entry.type == "AWARD" and await award.has_award(context, current, entry.id):
            continue
        if entry.type == "BACKGROUND" and await background.has_background(context, current, entry.id):
            continue
        eligible.append(entry)
    chosen = _RANDOM.choices(eligible, weights=[entry.weight for entry in eligible], k=1)[0]
    reward = await advanced.deserialize_item_data(
        context, item_model.BaseItem(add_type=const.ADD_TYPE[chosen.type], item_id=chosen.id, amount=chosen.amount)
    )
    return await item.update_item_category_id(context, reward)


async def _member_of_owned_card(
    context: idol.BasicSchoolIdolContext, current: main.User, owning_id: int | None
) -> int | None:
    if not owning_id:
        return None
    card = await context.db.main.get(main.Unit, owning_id)
    if card is None or card.user_id != current.id:
        return None
    info = await unit.get_unit_info(context, card.unit_id)
    return info.unit_type_id if info is not None else None


def offer_weights(
    policy: Policy, partner_member: int | None, center_member: int | None, song_category: int | None
) -> dict[int, int]:
    rule = policy.offer_selection
    member_events = {egg.member_type_id: event for event, egg in policy.eggs.items() if egg.member_type_id is not None}
    weights: dict[int, int] = {}
    group_weight = rule.group_weight
    for member, weight in ((partner_member, rule.partner_weight), (center_member, rule.center_weight)):
        event = member_events.get(member) if member is not None else None
        if event is None:
            group_weight += weight
        else:
            weights[event] = weights.get(event, 0) + weight
    group_event = rule.song_category_group_events.get(song_category) if song_category is not None else None
    if group_event is not None:
        weights[group_event] = group_weight
    else:
        for event in rule.fallback_group_events:
            weights[event] = group_weight // 2
    return weights


async def choose_offer(
    context: idol.BasicSchoolIdolContext, current: main.User, policy: Policy, song_category: int | None
) -> int:
    if policy.mode == "disabled":
        return 0
    if policy.mode == "fixed_test":
        return policy.fixed_event if policy.all_isolated_test_users or current.id in policy.test_user_ids else 0
    if _RANDOM.random() >= policy.custom_offer_probability:
        return 0

    partner = await _member_of_owned_card(context, current, current.center_unit_owning_user_id)
    center_id = await context.db.main.scalar(
        sqlalchemy.select(main.UnitDeck.unit_owning_user_id_5).where(
            main.UnitDeck.user_id == current.id, main.UnitDeck.deck_number == current.active_deck_index
        )
    )
    center = await _member_of_owned_card(context, current, center_id)
    weights = offer_weights(policy, partner, center, song_category)
    return _RANDOM.choices(list(weights), weights=list(weights.values()), k=1)[0]


async def bind_live(
    context: idol.BasicSchoolIdolContext, playing: main.LiveInProgress, live_difficulty_id: int
) -> None:
    binding = await context.db.main.get(main.DestinyRewardEggLive, playing.user_id)
    if binding is None:
        context.db.main.add(
            main.DestinyRewardEggLive(
                user_id=playing.user_id, live_in_progress_id=playing.id, live_difficulty_id=live_difficulty_id
            )
        )
    else:
        binding.live_in_progress_id = playing.id
        binding.live_difficulty_id = live_difficulty_id


async def verify_live_binding(
    context: idol.BasicSchoolIdolContext, playing: main.LiveInProgress, live_difficulty_id: int
) -> bool:
    binding = await context.db.main.get(main.DestinyRewardEggLive, playing.user_id)
    if binding is None or binding.live_in_progress_id != playing.id:
        return False
    if binding.live_difficulty_id != live_difficulty_id:
        raise idol.error.IdolError(detail="Reward song does not match the validated Live start", http_code=409)
    return True
