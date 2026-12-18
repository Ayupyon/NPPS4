"""MF state machine. All writes belong to the caller's existing transaction.

Candidate rules are explicitly custom, pending native-client reconciliation.
The only supported storage dialect in this candidate is SQLite (NPPS4 target).
"""

import copy
import fractions
import random
import uuid

import sqlalchemy
import sqlalchemy.dialects.sqlite
import sqlalchemy.ext.asyncio

from . import config
from . import missions
from . import song_guest
from . import tables
from ..events import schedule

from typing import Any, Protocol


class MFError(ValueError):
    pass


def lp_cost(rules: config.Rules, songs: list[dict], factor: int) -> int:
    return sum(rules.lp[str(song["difficulty"])] for song in songs) * factor


def draw_drop(pool: list[config.Drop], rng: random.Random, gold_boost: int = 0) -> dict:
    weights = [d.weight * (100 + gold_boost if d.grade == "gold" else 100) for d in pool]
    chosen = rng.choices(pool, weights=weights, k=1)[0]
    result = chosen.model_dump(exclude={"unit_pool"})
    if chosen.unit_pool:
        result["reward"]["item_id"] = rng.choice(chosen.unit_pool)
    return result


# Order is bronze, silver, gold. SCORE and COMBO use the published two-box mean.
EXPERT_THREE_BOX_COLORS = {
    False: ((128, 249, 23), (617, 172, 11)),
    True: ((115, 259, 26), (595, 191, 14)),
}
BOX_SOURCES = ("live_clear", "live_rank", "live_combo")


def ordinary_boxes(
    pool: list[config.Drop], boost: int, rng: random.Random, existing: tuple[dict, ...] | list[dict] = ()
) -> list[dict]:
    return [
        dict(existing[i] if i < len(existing) else draw_drop(pool, rng, boost), source=source)
        for i, source in enumerate(BOX_SOURCES)
    ]


def earned_boxes(session: tables.Session, rules: config.Rules, rng: random.Random) -> list[dict]:
    snap = session.snapshot
    drops = snap["drops"]
    if rules.song_guest_policy != "festival_2017_v1":
        return drops
    if any("source" not in d and "guest_song" not in d for d in drops):
        # Already-paid sessions from before named score/combo slots. Keep every existing roll.
        base = [d for d in drops if "guest_song" not in d]
        boost = sum(a["value"] for a in snap["arrangements"] if a["effect"] == "drop")
        mission = snap.get("mission_bonus")
        if mission and mission["code"] == 10:
            boost += mission["value"] - 100
        drops = ordinary_boxes(rules.drops, boost, rng, base) + [d for d in drops if "guest_song" in d]
    # Encore can improve PT and mission grades. Only the main set earns rank boxes.
    eligible = {"live_clear"}
    for source, field, limits in (("live_rank", "score", "score_limits"), ("live_combo", "max_combo", "combo_limits")):
        total = sum(row[field] for row in session.main_results)
        if achieved_rank(snap["songs"], total, limits) >= 1:
            eligible.add(source)
    return [d for d in drops if "guest_song" in d or d["source"] in eligible]


def draw_expert_three_boxes(pool: list[config.Drop], upgraded: bool, rng: random.Random) -> list[dict]:
    clear, other = EXPERT_THREE_BOX_COLORS[upgraded]
    result = []
    for source, weights in (("live_clear", clear), ("live_rank", other), ("live_combo", other)):
        grade = rng.choices(("bronze", "silver", "gold"), weights=weights, k=1)[0]
        result.append(dict(draw_drop([d for d in pool if d.grade == grade], rng), source=source))
    return result


class Gateway(Protocol):
    async def verify_songs(self, songs: list[dict]) -> dict[str, list[dict]]: ...
    async def cards(self, user_id: int, owning_ids: list[int]) -> list[dict]: ...
    async def deck(self, user_id: int, deck_id: int) -> dict: ...
    async def debit(self, user_id: int, lp: int, coin: int, now: int) -> dict: ...
    async def grant(self, user_id: int, reward: dict, reason: str, *, live_drop: bool = False) -> dict: ...

    async def live_rewards(
        self, user_id: int, exp: int, coin: int, bond: int, deck: dict, *, clears: list[tuple[dict, dict]]
    ) -> dict: ...

    async def guests(self, user_id: int) -> list[dict]: ...
    async def live_effort(self, user_id: int, amount: int, category: int) -> dict: ...


def integer(value: Any, name: str, low: int = 0, high: int = 2147483647) -> int:
    if type(value) is not int or not low <= value <= high:
        raise MFError(f"invalid {name}")
    return value


def result_for(song: dict, result: dict, failed: bool = False) -> dict:
    allowed = {"score", "max_combo", "perfect", "great", "good", "bad", "miss", "remain_hp"}
    if set(result) != allowed:
        raise MFError("per-song result fields do not match contract")
    value = {key: integer(v, key) for key, v in result.items() if key != "remain_hp" or v is not None}
    value.setdefault("remain_hp", None)  # Per-track HP is absent from native score_by_song.
    count = sum(value[k] for k in ("perfect", "great", "good", "bad", "miss"))
    if count > song["notes"] or (not failed and count != song["notes"]):
        raise MFError("judgement count does not match frozen chart")
    if value["max_combo"] > value["perfect"] + value["great"]:
        raise MFError("impossible combo")
    if not failed and value["remain_hp"] == 0:
        raise MFError("cleared song has zero HP")
    return value


def encore_rate(rules: config.Rules, songs: list[dict], results: list[dict]) -> int:
    if not rules.encore_enabled or len(songs) != len(results):
        return 0
    for tier in sorted(rules.encore_tiers, key=lambda t: -t.rate):
        if tier.main_count != len(songs):
            continue
        if not all(
            r["max_combo"] * 100 >= s["notes"] * tier.combo and r["perfect"] * 100 >= s["notes"] * tier.perfect
            for s, r in zip(songs, results)
        ):
            continue
        qualified = sum(
            s["difficulty"] >= tier.minimum_difficulty
            and r["max_combo"] * 100 >= s["notes"] * tier.additional_combo
            and r["perfect"] * 100 >= s["notes"] * tier.additional_perfect
            for s, r in zip(songs, results)
        )
        if qualified >= tier.minimum_count:
            return tier.rate
    return 0


def rank_index(value: int, maximum: int) -> int:
    # Candidate thresholds S=100%, A=80%, B=60%, C=40%, else none.
    return next((i for i, percent in enumerate((100, 80, 60, 40)) if value * 100 >= maximum * percent), 4)


def chart_rank_limits(songs: list[dict], field: str) -> list[int]:
    if all(s.get(field) for s in songs):
        return [sum(s[field][i] for s in songs) for i in range(4)]
    maximum = sum(s["score_s" if field == "score_limits" else "notes"] for s in songs)
    return [(maximum * rate + 99) // 100 for rate in (40, 60, 80, 100)]


def achieved_rank(songs: list[dict], value: int, limits_field: str) -> int:
    # The mission scale increases from 0 (unranked) to 4 (S).
    return sum(value >= threshold for threshold in chart_rank_limits(songs, limits_field))


def calculate_pt(snapshot: dict, results: list[dict], cleared_encore: dict | None = None) -> dict:
    package = config.Package.restore(snapshot["package"])
    rules = package.rules
    songs = snapshot["songs"]
    score = sum(r["score"] for r in results)
    combo = sum(r["max_combo"] for r in results)
    rank_score, rank_combo = score, combo
    if rules.encore_counts_for_pt_rank and cleared_encore is not None:
        rank_score += cleared_encore["score"]
        rank_combo += cleared_encore["max_combo"]
    score_index = 4 - achieved_rank(songs, rank_score, "score_limits")
    combo_index = 4 - achieved_rank(songs, rank_combo, "combo_limits")
    base = sum(rules.base_pt[str(s["difficulty"])] for s in songs)
    arrangement = sum(a["value"] for a in snapshot["arrangements"] if a["effect"] == "pt")
    guest = 0 if rules.song_guest_policy else snapshot["guest"]["pt_percent"]
    if rules.song_guest_policy == "festival_2017_v1":
        guest = sum(slot["value"] for slot in snapshot.get("song_guests", []) if slot and slot["effect"] == "pt")
    factors = [
        rules.count_percent[len(songs) - 1],
        rules.score_percent[score_index],
        rules.combo_percent[combo_index],
        100 + arrangement + guest,
        snapshot["yell_percent"],
    ]
    modern = rules.rounding == "chart_base_multiply_round_half_up_v2"
    if modern:
        if rules.position_base_pt:
            base = sum(rules.position_base_pt[str(song["difficulty"])][i] for i, song in enumerate(songs))
        else:
            base += (len(songs) - 1) * sum(rules.live_count_add_pt[str(s["difficulty"])] for s in songs)
        factors = [
            rules.score_percent[score_index],
            rules.combo_percent[combo_index],
            100 + arrangement,
            100 + guest,
            snapshot["yell_percent"],
        ]
    value = fractions.Fraction(base * snapshot["lp_factor"])
    for factor in factors:
        value *= fractions.Fraction(factor, 100)
    return {
        "base": base,
        "factors_percent": factors,
        "lp_factor": snapshot["lp_factor"],
        "exact_numerator": value.numerator,
        "exact_denominator": value.denominator,
        "main_pt": int(value + fractions.Fraction(1, 2)) if modern else int(value),
        "score_percent": rules.score_percent[score_index],
        "combo_percent": rules.combo_percent[combo_index],
        "arrangement_percent": 100 + arrangement,
        "guest_percent": 100 + guest,
        "yell_percent": snapshot["yell_percent"],
        "main_score": score,
        "total_combo": rank_combo,
        "score_rank": score_index + 1,
        "combo_rank": combo_index + 1,
        "formula": rules.rounding,
        "provenance": rules.provenance,
    }


class Engine:
    def __init__(
        self,
        db: sqlalchemy.ext.asyncio.AsyncSession,
        gateway: Gateway,
        catalog: dict[int, config.Package],
        user_id: int,
        now: int,
        rng: random.Random | None = None,
    ):
        self.db = db
        self.gateway = gateway
        self.catalog = catalog
        self.user_id = integer(user_id, "user", 1)
        self.now = now
        self.rng = rng or random.SystemRandom()

    async def _lock(self, event_id: int) -> tuple[tables.EventState, tables.Actor, config.Package]:
        if self.db.bind.dialect.name != "sqlite":
            raise MFError("candidate supports SQLite only")
        package = self.catalog.get(event_id)
        if package:
            if config.digest(package.snapshot()) != package.sha256:
                raise MFError("in-memory activity package was modified after validation")
            stmt = (
                sqlalchemy.dialects.sqlite.insert(tables.EventState)
                .values(
                    event_id=event_id,
                    package_sha256=package.sha256,
                    snapshot=package.snapshot(),
                    frozen=False,
                    revision=0,
                )
                .on_conflict_do_nothing(index_elements=["event_id"])
            )
            await self.db.execute(stmt)
        # Lock before reads. SQLite serializes writers; no SELECT-then-write race.
        locked = await self.db.execute(
            sqlalchemy.update(tables.EventState)
            .where(tables.EventState.event_id == event_id)
            .values(revision=tables.EventState.revision + 1)
        )
        if locked.rowcount != 1:
            raise MFError("unknown activity instance")
        state = await self.db.get(tables.EventState, event_id, populate_existing=True)
        if package and package.sha256 != state.package_sha256:
            prior = config.Package.restore(state.snapshot)
            operational = package.rules == prior.rules and schedule.compatible_update(
                package.event.historical_period,
                prior.event.model_dump(mode="json"),
                package.event.model_dump(mode="json"),
                {"name", "end_at", "settle_until", "claim_until", "close_at", "assets"},
            )
            if not operational and not package.can_replace_guest_template(prior):
                raise MFError("activity instance is immutable; use a new instance ID")
            state.package_sha256 = package.sha256
            state.snapshot = package.snapshot()
        package = config.Package.restore(state.snapshot)
        await self.db.execute(
            sqlalchemy.dialects.sqlite.insert(tables.Actor)
            .values(user_id=self.user_id, revision=0)
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        await self.db.execute(
            sqlalchemy.update(tables.Actor)
            .where(tables.Actor.user_id == self.user_id)
            .values(revision=tables.Actor.revision + 1)
        )
        actor = await self.db.get(tables.Actor, self.user_id, populate_existing=True)
        return state, actor, package

    async def _progress(self, event_id: int) -> tables.Progress:
        progress = await self.db.get(tables.Progress, (event_id, self.user_id))
        if progress is None:
            progress = tables.Progress(event_id=event_id, user_id=self.user_id, mission_started=self.now)
            self.db.add(progress)
            await self.db.flush()
        return progress

    async def execute(self, event_id: int, action: str, request_id: str, payload: dict) -> dict:
        """Stable operation ID required. Native protocol translation must preserve it.

        Exceptions must escape the context owner; callers MUST NOT catch and commit.
        """
        integer(event_id, "event", 1)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 120:
            raise MFError("stable request ID is required")
        handlers = {
            "select": self._select,
            "reroll": self._reroll,
            "configure": self._configure,
            "claim": self._claim,
            "yell": self._yell,
            "start": self._start,
            "song": self._song,
            "encore": self._encore,
            "finish": self._finish,
            "abort": self._abort,
            "freeze": self._freeze,
        }
        if action not in handlers:
            raise MFError("unsupported action")
        state, actor, package = await self._lock(event_id)
        key = (self.user_id, event_id, action, request_id)
        request_hash = config.digest(payload)
        receipt = await self.db.get(tables.Receipt, key)
        if receipt:
            if receipt.request_sha256 != request_hash:
                raise MFError("operation ID reused with different request")
            return copy.deepcopy(receipt.response)
        progress = await self._progress(event_id)
        response = await handlers[action](state, actor, package, progress, payload)
        self.db.add(
            tables.Receipt(
                user_id=self.user_id,
                event_id=event_id,
                action=action,
                request_id=request_id,
                request_sha256=request_hash,
                response=response,
            )
        )
        await self.db.flush()
        return copy.deepcopy(response)

    def _active(self, package: config.Package) -> None:
        if package.phase(self.now) != "active":
            raise MFError("activity is not accepting new play")

    async def _session(self, package: config.Package, payload: dict) -> tables.Session:
        sid = payload.get("session_id")
        if not isinstance(sid, str):
            raise MFError("session ID required; never infer the latest play for a reward")
        session = await self.db.get(tables.Session, sid)
        if not session or session.user_id != self.user_id or session.event_id != package.event.instance_id:
            raise MFError("unknown or foreign session")
        return session

    def _choose(self, package: config.Package, difficulties: list[int], *, attribute: int | None = None) -> list[dict]:
        if attribute is None:
            attribute = self.rng.choice(sorted({s.attribute for s in package.event.songs}))
        used = set()
        picked = []
        for difficulty in difficulties:
            available = [
                s
                for s in package.event.songs
                if s.attribute == attribute and s.difficulty == difficulty and s.track_id not in used
            ]
            if not available:
                raise MFError("insufficient song pool")
            song = self.rng.choice(available)
            used.add(song.track_id)
            picked.append(song.model_dump())
        # Random redraw may legitimately return the same track; fixed fee pays for
        # another draw, not a guarantee of change. No retry loop.
        return picked

    async def release_expired(self, actor: tables.Actor) -> None:
        if not actor.active_session:
            return
        old = await self.db.get(tables.Session, actor.active_session)
        if old is None:
            raise MFError("active MF session missing")
        previous = config.Package.restore(old.snapshot["package"])
        if old.state == "selected" and self.now >= previous.event.end_at:
            old.state = "cancelled"
            old.response = {"session_id": old.id, "state": "cancelled", "added_pt": 0}
            actor.active_session = None
        elif old.started_at is not None and old.response is None and self.now >= previous.event.settle_until:
            state = await self.db.get(tables.EventState, old.event_id)
            progress = await self._progress(old.event_id)
            await self._finish(state, actor, previous, progress, {"session_id": old.id})

    async def _select(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        self._active(package)
        await self.release_expired(actor)
        if actor.active_session:
            raise MFError("finish or cancel the existing session first")
        difficulties = payload.get("difficulties")
        if not isinstance(difficulties, list) or not 1 <= len(difficulties) <= 3:
            raise MFError("select 1 to 3 songs")
        for difficulty in difficulties:
            integer(difficulty, "difficulty", 1, 6)
            if str(difficulty) not in package.rules.lp:
                raise MFError("difficulty unavailable")
        factor = integer(payload.get("lp_factor"), "LP factor", 1, 4)
        if factor not in package.rules.lp_factors:
            raise MFError("LP factor unavailable")
        session = tables.Session(
            id=uuid.uuid4().hex,
            user_id=self.user_id,
            event_id=package.event.instance_id,
            state="selected",
            encore_roll=self.rng.randint(1, 100),
            snapshot={
                "package": package.snapshot(),
                "package_sha256": package.sha256,
                "songs": self._choose(package, difficulties),
                "lp_factor": factor,
            },
        )
        self.db.add(session)
        actor.active_session = session.id
        await self.db.flush()
        return self._public(session)

    async def _configure(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        """Select charts for the tracks already shown by liveSetList."""
        self._active(package)
        session = await self._session(package, payload)
        if session.state != "selected":
            raise MFError("difficulty is fixed after liveStart")
        previous = session.snapshot["songs"]
        difficulties = payload.get("difficulties")
        if type(difficulties) is not list or len(difficulties) != len(previous):
            raise MFError("one difficulty per selected track required")
        factor = integer(payload.get("lp_factor"), "LP factor", 1, 4)
        if factor not in package.rules.lp_factors:
            raise MFError("unsupported LP factor")
        by_track = {(s.track_id, s.difficulty): s for s in package.event.songs}
        charts = []
        for song, diff in zip(previous, difficulties):
            chart = by_track.get((song["track_id"], integer(diff, "difficulty", 1, 6)))
            if chart is None:
                raise MFError("selected track does not have this difficulty")
            charts.append(chart.model_dump())
        session.snapshot = {**session.snapshot, "songs": charts, "lp_factor": factor}
        return self._public(session)

    async def _reroll(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        self._active(package)
        session = await self._session(package, payload)
        frozen = config.Package.restore(session.snapshot["package"])
        if session.state != "selected" or session.rerolls >= frozen.rules.reroll_limit:
            raise MFError("redraw unavailable")
        previous = session.snapshot["songs"]
        attribute = session.snapshot.get("initial_attribute")
        if attribute is None and session.rerolls:
            # Older versions could change color. Recover the first draw for an unfinished set.
            original = await self.db.scalar(
                sqlalchemy.select(tables.Receipt.response).where(
                    tables.Receipt.user_id == self.user_id,
                    tables.Receipt.event_id == session.event_id,
                    tables.Receipt.action == "select",
                    tables.Receipt.response["session_id"].as_string() == session.id,
                )
            )
            if original:
                attribute = original["songs"][0]["attribute"]
        if attribute is None:
            attribute = previous[0]["attribute"]
        songs = self._choose(frozen, [s["difficulty"] for s in previous], attribute=attribute)
        price_rules = package.rules if package.rules.version in config.DISCOUNTED_VERSIONS else frozen.rules
        cost = price_rules.reroll_cost
        debit = await self.gateway.debit(self.user_id, 0, cost, self.now)
        session.snapshot = {**session.snapshot, "songs": songs, "initial_attribute": attribute}
        session.rerolls += 1
        return {**self._public(session), "redraw_charge": debit}

    async def _yell_snapshot(
        self, package: config.Package, entries: list[dict], *, saved: bool = False
    ) -> tuple[list[dict], int]:
        if not isinstance(entries, list) or len(entries) > 5:
            raise MFError("support deck has at most five members")
        positions = []
        ids = []
        for entry in entries:
            if set(entry) != {"position", "unit_owning_user_id"}:
                raise MFError("invalid support member fields")
            positions.append(integer(entry["position"], "support position", 1, 5))
            ids.append(integer(entry["unit_owning_user_id"], "owned card", 1))
        if len(set(positions)) != len(positions) or len(set(ids)) != len(ids):
            raise MFError("duplicate support slot or owned card")
        if not ids:
            return [], 100
        cards = {c["id"]: c for c in await self.gateway.cards(self.user_id, ids)}
        candidates = {y.unit_id: y for y in package.event.yell}
        snapshot = []
        percent = 100
        for entry in sorted(entries, key=lambda x: x["position"]):
            card = cards.get(entry["unit_owning_user_id"])
            # Old saved decks can reference consumed cards. Explicit edits must still reject invalid IDs.
            if not card or card["user_id"] != self.user_id or not card["valid"]:
                if saved:
                    continue
                raise MFError("support card is missing, invalid, or belongs to another player")
            if not card["active"] and not package.rules.allow_waiting_yell:
                if saved:
                    continue
                raise MFError("waiting-room support cards are disabled in this template")
            bonus = candidates.get(card["unit_id"])
            if bonus is None:
                if saved:
                    continue
                raise MFError("card is not eligible for this activity")
            amount = bonus.rank_max_amount if card["awakened"] else bonus.amount
            snapshot.append({**entry, "unit_id": card["unit_id"], "awakened": card["awakened"], "amount": amount})
            percent += amount
        if percent > package.rules.max_yell_percent:
            raise MFError("support multiplier exceeds template limit")
        return snapshot, percent

    @staticmethod
    def _yell_slots(snapshot: list[dict]) -> list[dict]:
        return [{"position": c["position"], "unit_owning_user_id": c["unit_owning_user_id"]} for c in snapshot]

    async def _yell(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        self._active(package)
        entries = payload.get("unit_deck_detail")
        snapshot, percent = await self._yell_snapshot(package, entries)
        progress.yell = self._yell_slots(snapshot)
        return {
            "event_id": package.event.instance_id,
            "event_yell_unit_deck_detail": progress.yell,
            "server_percent": percent,
        }

    async def _start(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        session = await self._session(package, payload)
        if session.state != "selected":
            # Even a different retry token cannot debit twice. Changed start options
            # are rejected, rather than silently replacing an immutable play.
            if session.snapshot.get("start_request") == payload:
                return self._public(session)
            raise MFError("session already started or closed")
        self._active(package)
        # The cheer deck locks at liveStart, even for sets drawn before the roster was published.
        cheer_package = package
        discounted = {}
        if package.rules.version in config.DISCOUNTED_VERSIONS:
            discounted = {a.item_id: a.cost for a in package.rules.arrangements}
        package = config.Package.restore(session.snapshot["package"])
        if type(payload.get("pause_assist")) is not bool or type(payload.get("is_skill_on")) is not bool:
            raise MFError("pause_assist and is_skill_on must be boolean")
        deck_id = integer(payload.get("deck_id"), "deck", 1, 100)
        deck = await self.gateway.deck(self.user_id, deck_id)
        if len(deck.get("cards", [])) != 9 or len({c["id"] for c in deck["cards"]}) != 9:
            raise MFError("performance deck requires nine different owned instances")
        if any(c["user_id"] != self.user_id or not c["valid"] or not c["active"] for c in deck["cards"]):
            raise MFError("invalid performance card")
        yell, percent = await self._yell_snapshot(cheer_package, progress.yell, saved=True)
        progress.yell = self._yell_slots(yell)
        ids = payload.get("arrangement_ids", [])
        if not isinstance(ids, list) or any(type(i) is not int for i in ids) or len(ids) != len(set(ids)):
            raise MFError("invalid or duplicate arrangement")
        menu = {a.item_id: a for a in package.rules.arrangements}
        if any(i not in menu for i in ids):
            raise MFError("unknown arrangement")
        arrangements = [menu[i].model_dump() for i in ids]
        for item in arrangements:
            item["cost"] = discounted.get(item["item_id"], item["cost"])
        lp = lp_cost(package.rules, session.snapshot["songs"], session.snapshot["lp_factor"])
        coin = sum(a["cost"] for a in arrangements)
        # Select all randomness before returning; a retry cannot reroll it.
        songs = session.snapshot["songs"]
        encore = None
        if package.rules.encore_enabled:
            pool = [
                s
                for s in package.event.songs
                if s.attribute == songs[0]["attribute"]
                and s.difficulty == songs[-1]["difficulty"]
                and s.track_id not in {v["track_id"] for v in songs}
            ]
            if not pool:
                raise MFError("no usable encore song")
            encore = self.rng.choice(pool).model_dump()
        chart_notes = await self.gateway.verify_songs(songs + ([encore] if encore else []))
        guest = {"kind": "none", "pt_percent": 0}
        guest_rate = max([package.rules.guest_rate] + [a["value"] for a in arrangements if a["effect"] == "guest"])
        if package.rules.song_guest_policy:
            slots = song_guest.draw(
                len(songs),
                guest_rate,
                await self.gateway.guests(self.user_id),
                deck["native_deck_info"]["total_hp"],
                self.rng,
                weighted=package.rules.song_guest_policy == "festival_2017_v1",
            )
        elif self.rng.randint(1, 100) <= guest_rate:
            candidates = await self.gateway.guests(self.user_id)
            guest = {
                **(self.rng.choice(candidates) if candidates else {"kind": "academy", "unit_id": 0}),
                "pt_percent": (
                    package.rules.academy_pt_percent
                    if not candidates and package.rules.academy_pt_percent is not None
                    else package.rules.guest_pt_percent
                ),
            }
        drop_boost = sum(a["value"] for a in arrangements if a["effect"] == "drop")
        mission_data = {}
        bonus = None
        if package.rules.mission_table:
            mission_row = await missions.state(self, session.event_id)
            missions.refresh(mission_row, self.now, self.rng)
            bonus = mission_row.pending
            mission_data = dict(active_mission=mission_row.current, mission_bonus=bonus)
            mission_row.pending = None
        mission_drop = bonus["value"] - 100 if bonus and bonus["code"] == 10 else 0
        if package.rules.song_guest_policy == "festival_2017_v1" and [s["difficulty"] for s in songs] == [4, 4, 4]:
            # Only one upgraded colour distribution is documented for three EXPERT charts.
            drops = draw_expert_three_boxes(package.rules.drops, bool(drop_boost or mission_drop), self.rng)
        elif package.rules.song_guest_policy == "festival_2017_v1":
            drops = ordinary_boxes(package.rules.drops, drop_boost + mission_drop, self.rng)
        else:
            drops = [draw_drop(package.rules.drops, self.rng, drop_boost + mission_drop) for _ in songs]
        if package.rules.song_guest_policy:
            for index, slot in enumerate(slots):
                if slot and slot["effect"] == "box":
                    pool = [drop for drop in package.rules.drops if drop.grade == slot["grade"]]
                    drops.append(dict(draw_drop(pool, self.rng), guest_song=index))
        debit = await self.gateway.debit(self.user_id, lp, coin, self.now)
        session.snapshot = {
            **session.snapshot,
            "start_request": copy.deepcopy(payload),
            **mission_data,
            "deck": deck,
            "yell": yell,
            "yell_percent": percent,
            "arrangements": arrangements,
            "guest": guest,
            **({"song_guests": slots} if package.rules.song_guest_policy else {}),
            "drops": drops,
            "encore_song": encore,
            "chart_notes": chart_notes,
            "charge": debit,
            "pause_assist": payload["pause_assist"],
            "is_skill_on": payload["is_skill_on"],
            "hp_policy": "reset_each_song",
            "combo_policy": "sum_main_song_max_combo",
        }
        session.state = "playing"
        session.started_at = self.now
        return self._public(session)

    async def _song(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        session = await self._session(package, payload)
        index = integer(payload.get("index"), "song index", 0, 2)
        songs = session.snapshot["songs"]
        if index >= len(songs):
            raise MFError("invalid song index")
        value = result_for(songs[index], payload.get("result", {}))
        if index < len(session.main_results):
            if session.main_results[index] != value:
                raise MFError("already recorded song has a different result")
            return self._public(session)
        if session.state != "playing" or index != len(session.main_results):
            raise MFError("song result out of order")
        if self.now >= package.event.settle_until:
            raise MFError("settlement deadline passed; expire session without rewards")
        session.main_results = [*session.main_results, value]
        if len(session.main_results) == len(songs):
            rate = encore_rate(package.rules, songs, session.main_results)
            if session.snapshot["encore_song"] and session.encore_roll <= rate:
                session.encore_state = "offered"
            else:
                session.encore_state = "unavailable"
            session.state = "main_complete"
        return self._public(session)

    async def _encore(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        session = await self._session(package, payload)
        decision = payload.get("decision")
        if self.now >= package.event.settle_until or session.state != "main_complete":
            raise MFError("encore unavailable in current state")
        if decision == "decline" and session.encore_state == "offered":
            session.encore_state = "declined"
        elif decision == "accept" and session.encore_state == "offered":
            session.encore_state = "playing"
        elif decision in ("clear", "fail") and session.encore_state == "playing":
            chart = session.snapshot["encore_song"]
            if "difficulty" in payload:
                difficulty = integer(payload["difficulty"], "encore difficulty", 1, 6)
                offered = session.snapshot.get("native_encore_charts", [chart])
                chart = next((song for song in offered if song["difficulty"] == difficulty), None)
                if chart is None:
                    raise MFError("encore difficulty was not offered")
            value = result_for(chart, payload.get("result", {}), failed=decision == "fail")
            session.encore_result = value
            session.encore_state = "cleared" if decision == "clear" else "failed"
        else:
            raise MFError("invalid encore transition")
        return self._public(session)

    def _mission(
        self, package: config.Package, progress: tables.Progress, session: tables.Session, failed: bool
    ) -> dict:
        index = min(progress.mission_index, len(package.rules.missions) - 1)
        mission = package.rules.missions[index]
        timed_out = mission.time_limit > 0 and self.now >= progress.mission_started + mission.time_limit
        values = list(session.main_results)
        if mission.include_encore and session.encore_state == "cleared" and session.encore_result:
            values.append(session.encore_result)
        if mission.metric == "clear":
            measured = len(values)
        else:
            field = {
                "score": "score",
                "combo": "max_combo",
                "perfect": "perfect",
                "score_rank": "score",
                "combo_rank": "max_combo",
            }[mission.metric]
            measured = sum(r[field] for r in values)
            if mission.metric in ("score_rank", "combo_rank"):
                limits = "score_limits" if mission.metric == "score_rank" else "combo_limits"
                measured = achieved_rank(session.snapshot["songs"], measured, limits)
        success = not failed and not timed_out and measured >= mission.target
        progress.mission_attempts += 1
        attempts = progress.mission_attempts
        exhausted = timed_out or attempts >= mission.attempts
        outcome = "success" if success else "failed" if exhausted else "continue"
        generation = progress.mission_generation
        if success or exhausted:
            progress.mission_index = min(index + 1, len(package.rules.missions) - 1) if success else max(index - 1, 0)
            progress.mission_attempts = 0
            progress.mission_started = self.now
            progress.mission_generation += 1
        return {
            "mission_id": mission.mission_id,
            "generation": generation,
            "level": index + 1,
            "play_count": attempts,
            "finished_at": self.now,
            "outcome": outcome,
            "measured": measured,
            "pt": mission.pt if success else 0,
            "timed_out": timed_out,
            "next_index": progress.mission_index,
            "attempts_used": progress.mission_attempts,
        }

    async def _deliver(
        self, event_id: int, session_id: str, key: str, reward: dict, message: str, *, live_drop: bool = False
    ) -> dict:
        existing = await self.db.get(tables.Ledger, (event_id, self.user_id, key))
        if existing:
            return existing.delivery
        delivery = await self.gateway.grant(self.user_id, reward, message, live_drop=live_drop)
        self.db.add(
            tables.Ledger(
                event_id=event_id, user_id=self.user_id, reward_key=key, session_id=session_id, delivery=delivery
            )
        )
        await self.db.flush()
        return delivery

    async def _finish(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        session = await self._session(package, payload)
        if session.response is not None:
            return session.response
        if session.state not in ("main_complete", "failed", "playing"):
            raise MFError("session cannot be settled")
        expired = self.now >= package.event.settle_until
        if not expired and (session.state == "playing" or session.encore_state in ("offered", "playing")):
            raise MFError("finish main songs and decide encore first")
        if state.frozen and not expired:
            raise MFError("ranking already frozen")
        failed = expired or session.state == "failed"
        package = config.Package.restore(session.snapshot["package"])
        if package.rules.mission_table:
            mission = await missions.settle(self, package, session, failed, achieved_rank)
        else:
            mission = self._mission(package, progress, session, failed)
        before = progress.pt
        breakdown = {"main_pt": 0, "main_score": 0, "total_combo": 0, "provenance": "custom_candidate"}
        gifts = []
        earned = {}
        if mission.get("gift"):
            gifts.append(mission["gift"])
        if not failed:
            cleared_encore = session.encore_result if session.encore_state == "cleared" else None
            breakdown = calculate_pt(session.snapshot, session.main_results, cleared_encore)
            progress.pt += breakdown["main_pt"] + mission["pt"]
            progress.best_score = max(progress.best_score, breakdown["main_score"])
            args = []
            for name in ("exp", "coin", "bond"):
                amount = sum(getattr(package.rules, name)[str(s["difficulty"])] for s in session.snapshot["songs"])
                boost = sum(a["value"] for a in session.snapshot["arrangements"] if a["effect"] == name)
                bonus = session.snapshot.get("mission_bonus")
                if name == "exp" and bonus and bonus["code"] == 2:
                    boost += bonus["value"] - 100
                # Explicit candidate rule: LP scales EXP/G/bond; drops do not scale.
                guest_bonus = sum(
                    slot["value"]
                    for slot in session.snapshot.get("song_guests", [])
                    if slot and name == "coin" and slot["effect"] == "coin"
                )
                args.append(amount * session.snapshot["lp_factor"] * (100 + boost) * (100 + guest_bonus) // 10000)
            clears = list(zip(session.snapshot["songs"], session.main_results, strict=True))
            earned = await self.gateway.live_rewards(self.user_id, *args, session.snapshot["deck"], clears=clears)
            earned.update(
                await self.gateway.live_effort(
                    self.user_id, breakdown["main_score"] * session.snapshot["lp_factor"], package.event.member_category
                )
            )
            for reward in sorted(package.event.rewards, key=lambda r: (r.threshold, r.key)):
                if before < reward.threshold <= progress.pt:
                    gifts.append(
                        await self._deliver(
                            session.event_id,
                            session.id,
                            "pt:" + reward.key,
                            reward.model_dump(),
                            f"{package.event.name} 累计 {reward.threshold} PT 奖励",
                            live_drop=True,
                        )
                    )
            drops = [dict(drop) for drop in earned_boxes(session, package.rules, self.rng)]
            for index, drop in enumerate(drops):
                delivery = await self._deliver(
                    session.event_id,
                    session.id,
                    f"drop:{session.id}:{index}",
                    drop["reward"],
                    f"{package.event.name} 演出奖励",
                    live_drop=True,
                )
                gifts.append(delivery)
                if "unit_rewards" in delivery:
                    drop["unit_rewards"] = delivery["unit_rewards"]
            session.snapshot = {**session.snapshot, "drops": drops}
        if not failed:
            progress.plays += 1
        session.state = "expired" if expired else "failed_settled" if failed else "settled"
        session.response = {
            "session_id": session.id,
            "event_id": session.event_id,
            "state": session.state,
            "before_pt": before,
            "after_pt": progress.pt,
            "added_pt": progress.pt - before,
            "pt_breakdown": breakdown,
            "mission": mission,
            "live_rewards": earned,
            "gifts": gifts,
            "encore": {
                "state": session.encore_state,
                "result": session.encore_result,
                "pt": 0,
                "exp": 0,
                "coin": 0,
                "bond": 0,
                "drops": [],
                "rank_score": 0,
                "effort_box_score": 0,
            },
            "rank_rewards_supported": bool(package.event.rank_rewards),
        }
        if actor.active_session == session.id:
            actor.active_session = None
        return session.response

    async def _abort(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        session = await self._session(package, payload)
        if session.state == "selected":
            session.state = "cancelled"
            if actor.active_session == session.id:
                actor.active_session = None
            session.response = {"session_id": session.id, "state": "cancelled", "added_pt": 0}
            return session.response
        if session.response:
            return session.response
        if session.state == "main_complete":
            if session.encore_state == "offered":
                session.encore_state = "declined"
            elif session.encore_state == "playing":
                session.encore_state = "failed"
        else:
            session.state = "failed"
        return await self._finish(state, actor, package, progress, payload)

    async def _claim(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        if not package.event.rank_rewards or package.phase(self.now) != "results":
            raise MFError("ranking rewards unavailable or outside claim period")
        await self._freeze(state, actor, package, progress, {})
        row = await self.db.get(tables.Ranking, (package.event.instance_id, self.user_id))
        gifts = []
        if row:
            for tier in package.event.rank_rewards:
                rank = row.pt_rank if tier.metric == "pt" else row.score_rank
                if tier.first <= rank <= tier.last:
                    key = f"rank:{tier.metric}:{tier.reward.key}"
                    label = "活动 PT 排名奖励" if tier.metric == "pt" else "歌曲分数排名奖励"
                    gifts.append(
                        await self._deliver(
                            row.event_id,
                            "ranking",
                            key,
                            tier.reward.model_dump(),
                            f"{package.event.name} {label}（第{rank}名）",
                        )
                    )
        return {"event_id": package.event.instance_id, "gifts": gifts}

    async def _freeze(
        self,
        state: tables.EventState,
        actor: tables.Actor,
        package: config.Package,
        progress: tables.Progress,
        payload: dict,
    ) -> dict:
        if self.now < package.event.settle_until:
            raise MFError("ranking may freeze only after settlement grace")
        await freeze_ranking(self.db, state, package)
        return {
            "event_id": package.event.instance_id,
            "frozen": True,
            "rank_rewards_supported": bool(package.event.rank_rewards),
        }

    def _public(self, session: tables.Session) -> dict:
        snap = session.snapshot
        # Do not disclose private probability roll or predetermined reward drops.
        return {
            "session_id": session.id,
            "event_id": session.event_id,
            "state": session.state,
            "package_sha256": snap["package_sha256"],
            "template_version": snap["package"]["rules"]["version"],
            "songs": snap["songs"],
            "chart_notes": snap.get("chart_notes", {}),
            "mission_bonus": snap.get("mission_bonus"),
            "lp_factor": snap["lp_factor"],
            "rerolls": session.rerolls,
            "main_results": session.main_results,
            "encore_state": session.encore_state,
            "encore_live_list": [snap["encore_song"]] if snap.get("encore_song") else [],
            "encore_result": session.encore_result,
            "charge": snap.get("charge"),
            "yell_percent": snap.get("yell_percent"),
            "deck": snap.get("deck"),
            "guest": snap.get("guest"),
            **({"song_guests": snap["song_guests"]} if "song_guests" in snap else {}),
            "arrangements": snap.get("arrangements", []),
            "pause_assist": snap.get("pause_assist", False),
            "hp_policy": "reset_each_song",
            "total_combo": sum(r["max_combo"] for r in session.main_results),
            "settlement": session.response,
        }

    async def resume(self, event_id: int, session_id: str) -> dict:
        row = await self.db.get(tables.Session, session_id)
        if not row or row.user_id != self.user_id or row.event_id != event_id:
            raise MFError("unknown or foreign session")
        return self._public(row)

    async def top(self, event_id: int) -> dict:
        saved = await self.db.get(tables.EventState, event_id)
        current = self.catalog.get(event_id)
        package = config.Package.restore(saved.snapshot) if saved else current
        # The home page may be read before the first write updates the stored event snapshot.
        if saved and current and current.sha256 != saved.package_sha256 and current.can_replace_guest_template(package):
            package = current
        if not package:
            raise MFError("unknown activity")
        progress = await self.db.get(tables.Progress, (event_id, self.user_id))
        yell, _ = await self._yell_snapshot(package, progress.yell if progress else [], saved=True)
        return {
            "event_id": event_id,
            "name": package.event.name,
            "phase": package.phase(self.now),
            "event_point": progress.pt if progress else 0,
            "event_yell_unit_list": [{**y.model_dump(), "cheer_type": 1} for y in package.event.yell],
            "event_yell_unit_deck_detail": self._yell_slots(yell),
            "mission_index": progress.mission_index if progress else 0,
            "rank_rewards_supported": bool(package.event.rank_rewards),
            "assets": package.event.assets.model_dump(),
        }


async def freeze_registered(database: sqlalchemy.ext.asyncio.AsyncSession, package: config.Package) -> None:
    event_id = package.event.instance_id
    locked = await database.execute(
        sqlalchemy.update(tables.EventState)
        .where(tables.EventState.event_id == event_id, tables.EventState.frozen.is_(False))
        .values(revision=tables.EventState.revision + 1)
    )
    if locked.rowcount:
        state = await database.get(tables.EventState, event_id, populate_existing=True)
        if state is not None and state.package_sha256 == package.sha256:
            await freeze_ranking(database, state, package)


async def freeze_ranking(
    database: sqlalchemy.ext.asyncio.AsyncSession, state: tables.EventState, package: config.Package
) -> None:
    if not state.frozen:
        rows = list(
            (
                await database.scalars(
                    sqlalchemy.select(tables.Progress).where(
                        tables.Progress.event_id == package.event.instance_id, tables.Progress.plays > 0
                    )
                )
            ).all()
        )

        def ranks(values: list[int]) -> dict[int, int]:
            result = {}
            for i, value in enumerate(sorted(values, reverse=True), 1):
                result.setdefault(value, i)
            return result

        pt_ranks = ranks([r.pt for r in rows])
        score_ranks = ranks([r.best_score for r in rows])
        for row in rows:
            database.add(
                tables.Ranking(
                    event_id=row.event_id,
                    user_id=row.user_id,
                    pt=row.pt,
                    score=row.best_score,
                    pt_rank=pt_ranks[row.pt],
                    score_rank=score_ranks[row.best_score],
                )
            )
        state.frozen = True
        await database.flush()
