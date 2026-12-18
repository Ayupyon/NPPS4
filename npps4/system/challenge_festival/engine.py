"""CF transitions, deferred rewards and durable request receipts.

The caller owns one database transaction. Exceptions must propagate to its
rollback boundary. SQLite writer serialization precedes balance/state reads.
"""

import copy
import random
import secrets
import uuid

import sqlalchemy
import sqlalchemy.dialects.sqlite
import sqlalchemy.ext.asyncio

from . import config
from . import tables
from ..events import schedule
from ..medley import engine as validation

from typing import Protocol


class CFError(ValueError):
    pass


class Gateway(Protocol):
    async def deck(self, user_id: int, deck_id: int) -> dict: ...
    async def verify_songs(self, songs: list[dict]) -> dict: ...
    async def debit(self, user_id: int, lp: int, coin: int, now: int) -> dict: ...
    async def continue_live(self, user_id: int, cost: int) -> dict: ...
    async def recover_lp(self, user_id: int, amount: int, now: int) -> dict: ...
    async def live_clear(self, user_id: int, current: dict, result: dict, bond: int) -> dict: ...
    async def settle(self, user_id: int, rounds: list[dict], failed: bool) -> dict: ...
    async def grant(self, user_id: int, data: dict, reason: str, *, live_drop: bool = False) -> dict: ...


def rank(song: dict, value: int, field: str) -> int:
    return sum(value >= threshold for threshold in song[field])


def percentage(base: int, *factors: int) -> int:
    numerator, denominator = base, 1
    for factor in factors:
        numerator *= factor
        denominator *= 100
    return (numerator * 2 + denominator) // (denominator * 2)


def public_round(current: dict) -> dict:
    result = copy.deepcopy(current)
    result.pop("seed", None)
    return result


def select_guests(event: config.Event, course: config.Course, index: int, rng: random.Random) -> list[dict]:
    # A single roll per slot; all rolls are persisted before any client response.
    selected = []
    for _ in range(3):
        if rng.randrange(10000) < course.guest_rate[index]:
            available = [g for g in event.guests if g.member not in {x["member"] for x in selected}]
            if available:
                selected.append(rng.choice(available).model_dump())
    return selected


def assigned_missions(event: config.Event, guests: list[dict]) -> list[dict]:
    if len(guests) != 3:
        return []
    return [m.model_dump() for m in event.missions if all(str(g[m.match]) == m.match_value for g in guests)]


def mission_results(missions: list[dict], song: dict, result: dict, max_hp: int) -> list[dict]:
    checks = {
        "score_s": result["score"] >= song["score_s"],
        "full_combo": result["max_combo"] == song["notes"],
        "full_hp": result["remain_hp"] == max_hp,
    }
    return [dict(m, achieved=checks[m["condition"]]) for m in missions]


class Engine:
    def __init__(
        self,
        db: sqlalchemy.ext.asyncio.AsyncSession,
        gateway: Gateway,
        events: dict[int, config.Event],
        user_id: int,
        now: int,
    ):
        self.db, self.gateway, self.events, self.user_id, self.now = db, gateway, events, user_id, now

    async def _lock(self, event_id: int) -> tuple[tables.Instance, tables.Actor, config.Event]:
        if self.db.bind.dialect.name != "sqlite":
            raise CFError("CF storage currently requires SQLite")
        event = self.events.get(event_id)
        if event is None:
            raise CFError("unknown CF instance")
        insert = sqlalchemy.dialects.sqlite.insert
        await self.db.execute(
            insert(tables.Instance)
            .values(
                event_id=event_id, digest=event.sha256, snapshot=event.model_dump(), revision=0, ranking_frozen=False
            )
            .on_conflict_do_nothing()
        )
        await self.db.execute(
            sqlalchemy.update(tables.Instance)
            .where(tables.Instance.event_id == event_id)
            .values(revision=tables.Instance.revision + 1)
        )
        state = await self.db.get(tables.Instance, event_id, populate_existing=True)
        if state.digest != event.sha256:
            if not schedule.compatible_update(
                event.instance_key,
                state.snapshot,
                event.model_dump(mode="json"),
                {"name", "banner_asset", "background_asset", "end_at", "settle_until", "close_at", "revision"},
            ):
                raise CFError("CF instance rules changed; use a new instance ID")
            state.digest = event.sha256
            state.snapshot = event.model_dump()
        await self.db.execute(
            insert(tables.Actor).values(user_id=self.user_id, revision=0, active_session=None).on_conflict_do_nothing()
        )
        await self.db.execute(
            sqlalchemy.update(tables.Actor)
            .where(tables.Actor.user_id == self.user_id)
            .values(revision=tables.Actor.revision + 1)
        )
        actor = await self.db.get(tables.Actor, self.user_id, populate_existing=True)
        return state, actor, event

    async def execute(self, event_id: int, action: str, operation_id: str, payload: dict) -> dict:
        handlers = {
            "init": self._init,
            "proceed": self._proceed,
            "checkpoint": self._checkpoint,
            "continue": self._continue,
            "gameover": self._gameover,
            "retire": self._retire,
            "finalize": self._finalize,
            "claim": self._claim,
        }
        if action not in handlers or not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 160:
            raise CFError("invalid action or missing stable operation ID")
        state, actor, event = await self._lock(event_id)
        key = (self.user_id, event_id, action, operation_id)
        digest = config.digest(payload)
        saved = await self.db.get(tables.Receipt, key)
        if saved:
            if saved.digest != digest:
                raise CFError("operation ID reused with different payload")
            return copy.deepcopy(saved.response)
        if event.phase(self.now) == "hidden":
            raise CFError("CF event unavailable")
        await self._expire_due(state, event)
        progress = await self.db.get(tables.Progress, (event_id, self.user_id))
        if progress is None:
            progress = tables.Progress(event_id=event_id, user_id=self.user_id)
            self.db.add(progress)
            await self.db.flush()
        try:
            result = await handlers[action](state, actor, event, progress, copy.deepcopy(payload))
        except validation.MFError as exc:
            # Shared chart/account validation must expose the CF error contract.
            raise CFError(str(exc)) from exc
        self.db.add(
            tables.Receipt(
                user_id=self.user_id,
                event_id=event_id,
                action=action,
                operation_id=operation_id,
                digest=digest,
                response=result,
            )
        )
        await self.db.flush()
        return copy.deepcopy(result)

    async def _session(self, actor: tables.Actor, event: config.Event, payload: dict) -> tables.Session:
        sid = payload.get("session_id")
        session = await self.db.get(tables.Session, sid, populate_existing=True) if isinstance(sid, str) else None
        if session is None or (session.user_id, session.event_id) != (self.user_id, event.event_id):
            raise CFError("unknown CF session")
        if actor.active_session != sid and session.state not in ("settled", "failed", "cancelled"):
            raise CFError("session is not active")
        if payload.get("round") != session.round:
            raise CFError("stale CF round")
        return session

    def _draw(self, event: config.Event, session: tables.Session) -> None:
        course = event.course(session.course_id)
        rng = random.Random(secrets.randbits(128))
        index = session.round - 1
        # Song, guests and tasks are stable across reloads and failed purchases.
        guests = select_guests(event, course, index, rng)
        session.snapshot = {
            **session.snapshot,
            "current": {
                "song": rng.choice(course.rounds[index]).model_dump(),
                "guests": guests,
                "missions": assigned_missions(event, guests),
                "seed": rng.getrandbits(128),
            },
        }

    def view(self, session: tables.Session) -> dict:
        current = public_round(session.snapshot["current"])
        return dict(
            session_id=session.id,
            event_id=session.event_id,
            course_id=session.course_id,
            round=session.round,
            state=session.state,
            current=current,
            rounds=[public_round(row) for row in session.rounds],
        )

    async def _init(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        if event.phase(self.now) != "active":
            raise CFError("competition has ended")
        course_id = validation.integer(payload.get("course_id"), "course", 1, 6)
        event.course(course_id)
        if actor.active_session:
            current = await self.db.get(tables.Session, actor.active_session)
            if current and current.event_id != event.event_id:
                previous = self.events.get(current.event_id)
                if previous and previous.enabled and self.now >= previous.settle_until:
                    previous_state, actor, previous = await self._lock(previous.event_id)
                    await self._expire_due(previous_state, previous)
                    current = await self.db.get(tables.Session, actor.active_session) if actor.active_session else None
            if current and current.event_id == event.event_id and current.course_id == course_id:
                return self.view(current)
            if actor.active_session:
                raise CFError("finish the previous CF session first")
        session = tables.Session(
            id=uuid.uuid4().hex,
            user_id=self.user_id,
            event_id=event.event_id,
            state="waiting",
            course_id=course_id,
            round=1,
            snapshot={"event": event.model_dump()},
            rounds=[],
        )
        self._draw(event, session)
        actor.active_session = session.id
        self.db.add(session)
        await self.db.flush()
        return self.view(session)

    async def _proceed(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        session = await self._session(actor, event, payload)
        factor = validation.integer(payload.get("lp_factor"), "LP multiplier", 1, 4)
        selected = payload.get("arrangement_ids")
        if (
            factor not in event.lp_factors
            or not isinstance(selected, list)
            or any(type(i) is not int for i in selected)
            or len(set(selected)) != len(selected)
        ):
            raise CFError("invalid multiplier or arrangement selection")
        available = {a.item_id: a.model_dump() for a in event.arrangements}
        if any(i not in available for i in selected):
            raise CFError("unknown arrangement")
        fingerprint = config.digest(
            {"deck_id": payload.get("deck_id"), "factor": factor, "arrangements": sorted(selected)}
        )
        snap = copy.deepcopy(session.snapshot)
        current = snap["current"]
        if session.state == "playing":
            if current["start_digest"] != fingerprint:
                raise CFError("cannot change a paid round")
            return self.view(session)
        if session.state != "waiting" or event.phase(self.now) != "active":
            raise CFError("CF round is not open for play")
        deck_id = validation.integer(payload.get("deck_id"), "deck", 1)
        deck = await self.gateway.deck(self.user_id, deck_id)
        if len(deck.get("cards", [])) != 9:
            raise CFError("incomplete deck")
        charts = await self.gateway.verify_songs([current["song"]])
        arrangements = [available[i] for i in sorted(selected)]
        charge = await self.gateway.debit(
            self.user_id, event.course(session.course_id).lp * factor, sum(a["cost"] for a in arrangements), self.now
        )
        current.update(
            deck=deck,
            chart_notes=charts,
            arrangements=arrangements,
            lp_factor=factor,
            charge=charge,
            start_digest=fingerprint,
            started_at=self.now,
            continues=0,
        )
        session.snapshot, session.state = snap, "playing"
        return self.view(session)

    async def _checkpoint(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        session = await self._session(actor, event, payload)
        if session.state != "playing" or self.now >= event.settle_until or state.ranking_frozen:
            raise CFError("CF round cannot be checkpointed")
        current = copy.deepcopy(session.snapshot["current"])
        song = current["song"]
        if payload.get("live_difficulty_id") != song["live_difficulty_id"]:
            raise CFError("score belongs to a different chart")
        result = validation.result_for(song, payload["result"])
        max_hp = current["deck"]["native_deck_info"]["total_hp"]
        if result["remain_hp"] is None or not 0 < result["remain_hp"] <= max_hp:
            raise CFError("invalid final HP")
        score_rank = rank(song, result["score"], "score_limits")
        combo_rank = rank(song, result["max_combo"], "combo_limits")
        missions = mission_results(current["missions"], song, result, max_hp)
        effects = {
            effect: [100 + a["value"] for a in current["arrangements"] if a["effect"] == effect]
            for effect in ("pt", "exp", "coin", "drop")
        }
        for effect in ("pt", "coin"):
            effects[effect].extend(100 + g["value"] for g in current["guests"] if g["effect"] == effect)
        for mission in missions:
            if mission["achieved"] and mission["effect"] in ("pt", "exp"):
                effects[mission["effect"]].append(100 + mission["value"])
        course, index, factor = event.course(session.course_id), session.round - 1, current["lp_factor"]
        earned = dict(
            pt=percentage(
                course.base_pt[index] * factor,
                event.score_percent[score_rank],
                event.combo_percent[combo_rank],
                *effects["pt"],
            ),
            exp=percentage(course.exp[index] * factor, *effects["exp"]),
            coin=percentage(course.coin[index] * factor, *effects["coin"]),
            bond=course.bond[index] * factor,
        )
        rng = random.Random(current["seed"])
        pool = (course.boosted_drops if effects["drop"] else course.drops)[index]
        drops = []
        sources = ["live_clear"] + (["live_score"] if score_rank else []) + (["live_combo"] if combo_rank else [])
        for source in sources:
            drops.append(dict(validation.draw_drop(pool, rng), source=source))
        for mission in missions:
            if mission["achieved"] and mission["effect"] == "gold":
                for _ in range(mission["value"]):
                    drops.append(
                        dict(
                            validation.draw_drop([d for d in pool if d.grade == "gold"], rng),
                            source="mission",
                            mission_id=mission["mission_id"],
                        )
                    )
        lp = sum(m["value"] for m in missions if m["achieved"] and m["effect"] == "lp")
        recovered = await self.gateway.recover_lp(self.user_id, lp, self.now) if lp else {}
        live_clear = await self.gateway.live_clear(self.user_id, current, result, earned["bond"])
        row = dict(
            current,
            result=result,
            earned=earned,
            drops=drops,
            live_clear=live_clear,
            mission_result=missions,
            recovered_lp=recovered,
            score_rank=score_rank,
            combo_rank=combo_rank,
        )
        session.rounds = [*session.rounds, row]
        if event.score_ranking:
            progress.best_score = max(progress.best_score, result["score"])
        if session.round == 5:
            session.state = "ready"
        else:
            session.round += 1
            session.state = "waiting"
            self._draw(event, session)
        return dict(self.view(session), checkpoint=public_round(row), can_proceed=session.state == "waiting")

    async def _continue(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        session = await self._session(actor, event, payload)
        if session.state != "playing" or self.now >= event.settle_until:
            raise CFError("cannot continue this round")
        current = copy.deepcopy(session.snapshot["current"])
        if payload.get("live_difficulty_id") != current["song"]["live_difficulty_id"]:
            raise CFError("continue chart mismatch")
        sequence = validation.integer(payload.get("continue_index"), "continue index", 0, 1000)
        if sequence != current["continues"]:
            raise CFError("stale continue request")
        result = validation.result_for(current["song"], payload["result"], failed=True)
        if result["remain_hp"] != 0:
            raise CFError("continue requires a failed live")
        charge = await self.gateway.continue_live(self.user_id, event.continue_cost)
        current["continues"] += 1
        session.snapshot = {**session.snapshot, "current": current}
        return dict(self.view(session), continue_charge=charge)

    async def _gameover(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        session = await self._session(actor, event, payload)
        if session.response is not None:
            return session.response
        if session.state != "playing":
            raise CFError("no running CF round")
        if payload.get("live_difficulty_id") != session.snapshot["current"]["song"]["live_difficulty_id"]:
            raise CFError("failed chart mismatch")
        result = validation.result_for(session.snapshot["current"]["song"], payload["result"], failed=True)
        if (
            result["remain_hp"] is None
            or result["remain_hp"] > session.snapshot["current"]["deck"]["native_deck_info"]["total_hp"]
        ):
            raise CFError("invalid failure HP")
        return await self._settle(state, actor, event, progress, session, failed=True)

    async def _retire(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        session = await self._session(actor, event, payload)
        if session.response is not None:
            return session.response
        if session.state not in ("waiting", "ready", "playing"):
            raise CFError("cannot retire this challenge")
        # Native Challenge.cancelResume also calls retire while a live is paid.
        # Cancelling recovery has the same losses as abandoning that live.
        return await self._settle(state, actor, event, progress, session, failed=session.state == "playing")

    async def _finalize(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        session = await self._session(actor, event, payload)
        if session.response is not None:
            return session.response
        if session.state not in ("waiting", "ready") or not session.rounds:
            raise CFError("collect only after a completed round")
        return await self._settle(state, actor, event, progress, session, failed=False)

    async def _grant(self, event: config.Event, key: str, prize: dict, *, live_drop: bool = False) -> dict:
        row = await self.db.get(tables.Ledger, (event.event_id, self.user_id, key))
        if row:
            return row.delivery
        delivered = await self.gateway.grant(self.user_id, prize, event.name, live_drop=live_drop)
        self.db.add(tables.Ledger(event_id=event.event_id, user_id=self.user_id, key=key, delivery=delivered))
        await self.db.flush()
        return delivered

    async def _settle(
        self,
        state: tables.Instance,
        actor: tables.Actor,
        event: config.Event,
        progress: tables.Progress,
        session: tables.Session,
        *,
        failed: bool,
        expired: bool = False,
    ) -> dict:
        if (self.now >= event.settle_until and not expired) or state.ranking_frozen:
            raise CFError("settlement window ended")
        before = progress.pt
        total = sum(r["earned"]["pt"] for r in session.rounds)
        # First-event observations round a half point upward on failure.
        awarded = (total + 1) // 2 if failed else total
        earned = await self.gateway.settle(self.user_id, session.rounds, failed)
        drops = []
        if not failed:
            for i, row in enumerate(session.rounds):
                for j, drop in enumerate(row["drops"]):
                    drops.append(
                        dict(
                            drop,
                            delivery=await self._grant(
                                event, f"drop:{session.id}:{i}:{j}", drop["reward"], live_drop=True
                            ),
                        )
                    )
        progress.pt += awarded
        progress.plays += len(session.rounds)
        prizes = []
        for prize in event.rewards:
            if before < prize.threshold <= progress.pt:
                prizes.append(
                    dict(
                        prize=prize.model_dump(),
                        delivery=await self._grant(event, "pt:" + prize.key, prize.model_dump()),
                    )
                )
        session.state = "failed" if failed else "settled" if session.rounds else "cancelled"
        actor.active_session = None
        session.response = dict(
            session_id=session.id,
            event_id=event.event_id,
            state=session.state,
            expired=expired,
            before_pt=before,
            added_pt=awarded,
            after_pt=progress.pt,
            earned=earned,
            drops=drops,
            rewards=prizes,
            rounds=[public_round(row) for row in session.rounds],
        )
        return session.response

    async def _expire_due(self, state: tables.Instance, event: config.Event) -> None:
        """Finish paid/pending sessions before freezing ranks, even after a restart.

        This is the server's explicit timeout policy, not a claimed historical
        rule. Completed intermissions collect; an abandoned live fails. No late
        score is accepted. All accounts/reward receipts share the writer lock.
        """
        if self.now < event.settle_until or state.ranking_frozen:
            return
        pending = list(
            (
                await self.db.scalars(
                    sqlalchemy.select(tables.Session)
                    .where(
                        tables.Session.event_id == event.event_id,
                        tables.Session.state.in_(("waiting", "playing", "ready")),
                    )
                    .order_by(tables.Session.user_id, tables.Session.id)
                )
            ).all()
        )
        for session in pending:
            actor = await self.db.get(tables.Actor, session.user_id, populate_existing=True)
            progress = await self.db.get(tables.Progress, (event.event_id, session.user_id))
            if actor is None or progress is None or actor.active_session != session.id:
                raise CFError("inconsistent CF active session")
            owner = Engine(self.db, self.gateway, self.events, session.user_id, self.now)
            await owner._settle(state, actor, event, progress, session, failed=session.state == "playing", expired=True)
        await self.db.flush()

    async def _claim(
        self, state: tables.Instance, actor: tables.Actor, event: config.Event, progress: tables.Progress, payload: dict
    ) -> dict:
        if self.now < event.settle_until:
            raise CFError("rankings are not final yet")
        if not state.ranking_frozen:
            rows = list(
                (
                    await self.db.scalars(
                        sqlalchemy.select(tables.Progress)
                        .where(tables.Progress.event_id == event.event_id, tables.Progress.pt > 0)
                        .order_by(tables.Progress.pt.desc(), tables.Progress.user_id)
                    )
                ).all()
            )
            score_order = sorted(rows, key=lambda r: (-r.best_score, r.user_id))
            score_ranks = {r.user_id: i + 1 for i, r in enumerate(score_order)}
            for i, row in enumerate(rows):
                self.db.add(
                    tables.Ranking(
                        event_id=event.event_id,
                        user_id=row.user_id,
                        pt=row.pt,
                        score=row.best_score,
                        pt_rank=i + 1,
                        score_rank=score_ranks[row.user_id] if event.score_ranking else 0,
                    )
                )
            state.ranking_frozen = True
            await self.db.flush()
        rank_row = await self.db.get(tables.Ranking, (event.event_id, self.user_id))
        prizes = []
        if rank_row:
            for i, tier in enumerate(event.rank_rewards):
                position = rank_row.pt_rank if tier.metric == "pt" else rank_row.score_rank
                if tier.first <= position <= tier.last:
                    prizes.append(await self._grant(event, f"rank:{i}", tier.reward.model_dump()))
        return dict(rank=rank_row.pt_rank if rank_row else 0, rewards=prizes)

    async def status(self, event_id: int) -> dict:
        event = self.events.get(event_id)
        if event is None or event.phase(self.now) == "hidden":
            raise CFError("CF event unavailable")
        actor = await self.db.get(tables.Actor, self.user_id)
        session = await self.db.get(tables.Session, actor.active_session) if actor and actor.active_session else None
        progress = await self.db.get(tables.Progress, (event_id, self.user_id))
        return dict(
            event_id=event_id,
            pt=progress.pt if progress else 0,
            session=self.view(session) if session and session.event_id == event_id else None,
        )
