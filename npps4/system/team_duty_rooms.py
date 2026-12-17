"""Durable cooperative rooms, isolated from the live API until adapters are complete.

Every mutation takes a database mutex before reading. The caller's
BasicSchoolIdolContext owns the transaction, including the supplied LP debit.
No network routes, clocks, player accounts or production configuration are
installed by importing this module.
"""

import collections.abc
import hashlib
import json
import secrets

import sqlalchemy

from . import team_duty_rules as rules
from .events import schedule
from ..db import team_duty as db

from typing import Any


class DutyError(ValueError):
    pass


class RoomFullError(DutyError):
    pass


class PrivateRoomUnavailableError(DutyError):
    pass


class PrivateRoomStartedError(DutyError):
    pass


class Rooms:
    def __init__(
        self,
        context: Any,
        policy: rules.Rules,
        *,
        public_wait: int | None = None,
        bot_factory: (
            collections.abc.Callable[[dict, list[dict], list[int]], collections.abc.Awaitable[dict[int, dict]]] | None
        ) = None,
        cheer_factory: collections.abc.Callable[[int], collections.abc.Awaitable[dict]] | None = None,
    ) -> None:
        self.context = context
        self.session = context.db.main
        self.policy = policy
        self.bot_factory = bot_factory
        self.cheer_factory = cheer_factory
        # Operational timing is separate from the published scoring policy.
        self.public_wait = policy.public_wait if public_wait is None else public_wait
        if type(self.public_wait) is not int or not max(5, policy.countdown) <= self.public_wait <= 300:
            raise ValueError("invalid public matching wait")

    async def _one(self, table: sqlalchemy.Table, *conditions: Any) -> dict | None:
        row = (await self.session.execute(sqlalchemy.select(table).where(*conditions))).mappings().first()
        return dict(row) if row is not None else None

    async def _lock(self) -> None:
        result = await self.session.execute(
            db.mutex.update().where(db.mutex.c.id == 1).values(revision=db.mutex.c.revision)
        )
        if result.rowcount != 1:
            raise RuntimeError("cooperative-event schema is not initialized")
        event = await self._one(db.event, db.event.c.instance == self.policy.instance)
        digest = self.policy.digest()
        if event is None:
            await self.session.execute(
                db.event.insert().values(
                    instance=self.policy.instance, rule_hash=digest, rules=self.policy.model_dump_json()
                )
            )
        elif event["rule_hash"] != digest:
            if not schedule.compatible_update(
                self.policy.instance,
                json.loads(event["rules"]),
                self.policy.model_dump(mode="json"),
                {"end", "finish_grace"},
            ):
                raise DutyError("published instance rules are immutable; use a new instance")
            await self.session.execute(
                db.event.update()
                .where(db.event.c.instance == self.policy.instance)
                .values(rule_hash=digest, rules=self.policy.model_dump_json())
            )

    async def _room(self, room_id: int) -> dict:
        row = await self._one(db.room, db.room.c.id == room_id, db.room.c.instance == self.policy.instance)
        if row is None:
            raise DutyError("unknown room")
        return row

    async def _seats(self, room_id: int) -> list[dict]:
        rows = await self.session.execute(
            sqlalchemy.select(db.seat).where(db.seat.c.room_id == room_id).order_by(db.seat.c.position)
        )
        return [dict(row) for row in rows.mappings()]

    async def _member(self, room_id: int, user_id: int) -> dict:
        row = await self._one(db.seat, db.seat.c.room_id == room_id, db.seat.c.user_id == user_id)
        if row is None:
            raise DutyError("player does not belong to this room")
        return row

    async def _change_room(self, room_id: int, **values: Any) -> None:
        await self.session.execute(db.room.update().where(db.room.c.id == room_id).values(**values))

    async def _change_seat(self, room_id: int, position: int, **values: Any) -> None:
        await self.session.execute(
            db.seat.update().where(db.seat.c.room_id == room_id, db.seat.c.position == position).values(**values)
        )

    async def _view(self, room_id: int, user_id: int) -> dict:
        room = await self._room(room_id)
        member = await self._member(room_id, user_id)
        snapshot = json.loads(room["snapshot"])
        return {
            "room_id": room_id,
            "host_id": room["host_id"],
            "private": room["private"],
            "state": room["state"],
            "entry_token": room["token"] if room["state"] == "private_lobby" else None,
            "deadline": room["deadline"],
            "ready_at": room["ready_at"],
            "song": snapshot["song"],
            "mission": snapshot["mission"],
            "support": snapshot.get("support"),
            "players": [
                {
                    "position": s["position"],
                    "user_id": s["user_id"],
                    "ready": s["deck"] is not None,
                    "started": s["started_at"] is not None,
                    "finished": s["submission"] is not None,
                }
                for s in await self._seats(room_id)
            ],
            "result": json.loads(room["result"]) if room["result"] else None,
            "receipt": json.loads(member["receipt"]) if member["receipt"] else None,
        }

    def _entry(self, user_id: int, factor: int, now: int) -> None:
        if type(user_id) is not int or user_id <= 0 or type(factor) is not int or not 1 <= factor <= 4:
            raise DutyError("invalid player or LP factor")
        if not self.policy.start <= now < self.policy.end:
            raise DutyError("event is not accepting entries")

    async def _replay(self, user_id: int, key: str, payload: dict) -> tuple[int | None, str]:
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise DutyError("a bounded idempotency key is required")
        digest = hashlib.sha256(rules.dump(payload).encode()).hexdigest()
        old = await self._one(db.request, db.request.c.user_id == user_id, db.request.c.key == key)
        if old:
            if old["payload_hash"] != digest:
                raise DutyError("idempotency key was reused with different entry parameters")
            return old["room_id"], digest
        return None, digest

    async def _remember(self, user_id: int, key: str, digest: str, room_id: int) -> None:
        await self.session.execute(
            db.request.insert().values(user_id=user_id, key=key, payload_hash=digest, room_id=room_id)
        )

    async def _add(self, room_id: int, user_id: int, factor: int) -> None:
        seats = await self._seats(room_id)
        occupied = {s["position"] for s in seats}
        free = next((p for p in range(1, 5) if p not in occupied), None)
        if free is None:
            raise RoomFullError("room is full")
        await self.session.execute(
            db.seat.insert().values(room_id=room_id, position=free, user_id=user_id, factor=factor)
        )
        await self.session.execute(db.active.insert().values(user_id=user_id, room_id=room_id))

    async def _new_room(self, user_id: int, difficulty: int, private: bool, now: int) -> int:
        songs = [s for s in self.policy.songs if s.difficulty == difficulty]
        if not songs:
            raise DutyError("no charts for the selected difficulty")
        # Persist a per-host/per-difficulty bag. Joining another host does not consume it.
        old = (
            (
                await self.session.execute(
                    sqlalchemy.select(db.room)
                    .where(
                        db.room.c.instance == self.policy.instance,
                        db.room.c.host_id == user_id,
                        db.room.c.difficulty == difficulty,
                    )
                    .order_by(db.room.c.id.desc())
                    .limit(1)
                )
            )
            .mappings()
            .first()
        )
        previous = json.loads(old["snapshot"]) if old else {}
        pool_ids = {s.live_difficulty_id for s in songs}
        previous_ids = {
            s["live_difficulty_id"] for s in previous.get("rules", {}).get("songs", []) if s["difficulty"] == difficulty
        }
        remaining = previous.get("remaining", [])
        # A controlled pool update keeps the instance and history, but must not
        # draw removed charts or postpone additions until the old bag empties.
        if not remaining or previous_ids != pool_ids:
            remaining = [s.live_difficulty_id for s in songs]
        candidates = remaining
        last = previous.get("song", {}).get("live_difficulty_id")
        if len(candidates) > 1:
            candidates = [sid for sid in candidates if sid != last]
        selected = secrets.choice(candidates)
        song = next(s for s in songs if s.live_difficulty_id == selected)
        snapshot = {
            "rules": self.policy.model_dump(mode="json"),
            "song": song.model_dump(),
            "mission": secrets.choice(self.policy.mission_types),
            "remaining": [sid for sid in remaining if sid != selected],
        }
        token = None
        if private:
            for _ in range(100):
                token = str(secrets.randbelow(900000) + 100000)
                if await self._one(db.room, db.room.c.token == token) is None:
                    break
            else:
                raise DutyError("unable to allocate private room number")
        inserted = await self.session.execute(
            db.room.insert().values(
                instance=self.policy.instance,
                host_id=user_id,
                difficulty=difficulty,
                private=private,
                token=token,
                state="private_lobby" if private else "lobby",
                created_at=now,
                deadline=min(self.policy.end, now + (self.policy.private_wait if private else self.public_wait)),
                snapshot=rules.dump(snapshot),
            )
        )
        return inserted.inserted_primary_key[0]

    async def enter(
        self,
        user_id: int,
        difficulty: int,
        factor: int,
        key: str,
        now: int,
        *,
        private: bool = False,
        token: str | None = None,
    ) -> dict:
        """Create/join with durable idempotency. No LP is spent during entry."""
        await self._lock()
        if type(difficulty) is not int or difficulty not in (1, 2, 3, 4, 6):
            raise DutyError("unsupported difficulty")
        payload = dict(
            instance=self.policy.instance, difficulty=difficulty, factor=factor, private=private, token=token
        )
        old, digest = await self._replay(user_id, key, payload)
        if old is not None:
            # A member that deliberately left cannot rejoin with an old command.
            return await self._view(old, user_id)
        self._entry(user_id, factor, now)
        current = await self._one(db.active, db.active.c.user_id == user_id)
        if current:
            room = await self._room(current["room_id"])
            seat = await self._member(room["id"], user_id)
            if room["difficulty"] != difficulty or seat["factor"] != factor or bool(room["private"]) != bool(private):
                raise DutyError("another room is already active")
            if token is not None and token != room["token"]:
                raise DutyError("another private room is already active")
            await self._remember(user_id, key, digest, room["id"])
            return await self._view(room["id"], user_id)
        room_id = None
        if token is not None:
            if not private or not token.isascii() or not token.isdigit() or len(token) != 6:
                raise PrivateRoomUnavailableError("invalid private room number")
            room = await self._one(db.room, db.room.c.instance == self.policy.instance, db.room.c.token == token)
            if (
                not room
                or room["state"] not in ("private_lobby", "lobby")
                or room["deadline"] <= now
                or room["difficulty"] != difficulty
            ):
                raise PrivateRoomUnavailableError("private room is unavailable")
            if len(await self._seats(room["id"])) >= 4:
                raise RoomFullError("room is full")
            if room["state"] != "private_lobby":
                raise PrivateRoomStartedError("private room has started selection")
            room_id = room["id"]
        elif not private:
            candidates = await self.session.execute(
                sqlalchemy.select(db.room.c.id)
                .where(
                    db.room.c.instance == self.policy.instance,
                    db.room.c.difficulty == difficulty,
                    db.room.c.private.is_(False),
                    db.room.c.state == "lobby",
                    db.room.c.deadline > now + self.policy.countdown,
                )
                .order_by(db.room.c.id)
            )
            for candidate in candidates.scalars():
                if len(await self._seats(candidate)) < 4:
                    room_id = candidate
                    break
        if room_id is None:
            room_id = await self._new_room(user_id, difficulty, private, now)
        await self._add(room_id, user_id, factor)
        await self._remember(user_id, key, digest, room_id)
        if private and len(await self._seats(room_id)) == 4:
            await self._open_selection(await self._room(room_id), now)
        return await self._view(room_id, user_id)

    async def _open_selection(self, room: dict, now: int) -> None:
        # Native privateMakeMatch/privateJoinMatch precede m_team/deck.lua.
        # Retain the lookup until decks freeze so late joins can distinguish a
        # full room from a missing number. State still forbids new participants;
        # _view hides the token once selection starts.
        await self._change_room(room["id"], state="lobby", deadline=min(self.policy.end, now + self.policy.public_wait))

    async def _cancel(self, room_id: int) -> None:
        await self._change_room(room_id, state="cancelled", token=None)
        await self.session.execute(db.active.delete().where(db.active.c.room_id == room_id))

    async def _freeze(self, room: dict, now: int, *, ready_at: int | None = None) -> None:
        seats = await self._seats(room["id"])
        ready = [s for s in seats if s["deck"] is not None]
        # Once private selection has opened, a disconnected host must not
        # invalidate the prepared guests. Fill the missing host seat like any
        # other unprepared seat. An empty room still cannot generate NPCs.
        if not ready or (not room["private"] and not any(s["user_id"] == room["host_id"] for s in ready)):
            await self._cancel(room["id"])
            return
        for seat in seats:
            if seat["deck"] is None:
                await self.session.execute(db.active.delete().where(db.active.c.user_id == seat["user_id"]))
                await self.session.execute(
                    db.seat.delete().where(db.seat.c.room_id == room["id"], db.seat.c.position == seat["position"])
                )
        occupied = {s["position"] for s in ready}
        snapshot = json.loads(room["snapshot"])
        positions = [position for position in range(1, 5) if position not in occupied]
        bots = await self.bot_factory(snapshot, ready, positions) if self.bot_factory and positions else {}
        for position in range(1, 5):
            if position not in occupied:
                await self.session.execute(
                    db.seat.insert().values(
                        room_id=room["id"],
                        position=position,
                        user_id=None,
                        factor=1,
                        deck=rules.dump(bots.get(position, dict(microphones=self.policy.bot_microphones))),
                    )
                )
        seats = await self._seats(room["id"])
        microphones = sum(json.loads(s["deck"])["microphones"] for s in seats)
        snapshot["support"] = {"microphones": microphones, "score_percent": microphones, "perfect_support": microphones}
        ready_at = now + self.policy.countdown if ready_at is None else max(now, ready_at)
        deadline = min(
            ready_at + snapshot["song"]["duration"] + self.policy.result_grace,
            self.policy.end + self.policy.finish_grace,
        )
        if deadline <= ready_at:
            await self._cancel(room["id"])
            return
        await self._change_room(
            room["id"], state="ready", token=None, ready_at=ready_at, deadline=deadline, snapshot=rules.dump(snapshot)
        )

    async def prepare(self, room_id: int, user_id: int, deck: rules.PreparedDeck, now: int) -> dict:
        await self._lock()
        room = await self._room(room_id)
        seat = await self._member(room_id, user_id)
        packed = rules.dump(deck.model_dump())
        if room["state"] != "lobby":
            if seat["deck"] != packed:
                raise DutyError("room deck is already frozen")
            return await self._view(room_id, user_id)
        if now >= room["deadline"]:
            raise DutyError("preparation deadline has passed")
        await self._change_seat(room_id, seat["position"], deck=packed)
        seats = await self._seats(room_id)
        if (len(seats) == 4 or room["private"]) and all(s["deck"] for s in seats):
            await self._freeze(room, now, ready_at=min(room["deadline"], now + self.policy.countdown))
        return await self._view(room_id, user_id)

    async def launch_private(self, room_id: int, user_id: int, now: int) -> dict:
        await self._lock()
        room = await self._room(room_id)
        await self._member(room_id, user_id)
        if not room["private"] or room["host_id"] != user_id:
            raise DutyError("only the private-room host can start the match")
        if room["state"] == "private_lobby":
            seats = await self._seats(room_id)
            if now >= room["deadline"] or len(seats) < 2:
                raise DutyError("private room requires at least two players before expiry")
            await self._open_selection(room, now)
        return await self._view(room_id, user_id)

    async def leave(self, room_id: int, user_id: int) -> None:
        await self._lock()
        room = await self._room(room_id)
        seat = await self._one(db.seat, db.seat.c.room_id == room_id, db.seat.c.user_id == user_id)
        if seat is None:
            return
        if room["state"] == "cancelled":
            return
        if room["state"] != ("private_lobby" if room["private"] else "lobby"):
            raise DutyError("a frozen room must finish or time out")
        if room["host_id"] == user_id:
            await self._cancel(room_id)
        else:
            await self.session.execute(
                db.seat.delete().where(db.seat.c.room_id == room_id, db.seat.c.user_id == user_id)
            )
            await self.session.execute(db.active.delete().where(db.active.c.user_id == user_id))

    async def poll(self, room_id: int, user_id: int, now: int) -> dict:
        await self._lock()
        room = await self._room(room_id)
        await self._member(room_id, user_id)
        await self._advance(room, now)
        # A non-prepared player evicted at the deadline receives an explicit error;
        # adapters should use recover() for a fresh entry after eviction.
        if await self._one(db.seat, db.seat.c.room_id == room_id, db.seat.c.user_id == user_id) is None:
            return {"room_id": room_id, "state": "evicted"}
        return await self._view(room_id, user_id)

    async def recover(self, user_id: int, now: int) -> dict | None:
        await self._lock()
        active = await self._one(db.active, db.active.c.user_id == user_id)
        if active is None:
            return None
        room = await self._room(active["room_id"])
        await self._advance(room, now)
        if await self._one(db.active, db.active.c.user_id == user_id) is None:
            return None
        return await self._view(room["id"], user_id)

    async def start(
        self,
        room_id: int,
        user_id: int,
        now: int,
        charge: collections.abc.Callable[[Any, int, int], collections.abc.Awaitable[None]],
    ) -> dict:
        """charge must debit the authenticated account in this same DB transaction."""
        await self._lock()
        room = await self._room(room_id)
        seat = await self._member(room_id, user_id)
        if seat["started_at"] is not None:
            return await self._view(room_id, user_id)
        if room["state"] not in ("ready", "playing") or not room["ready_at"] <= now < room["deadline"]:
            raise DutyError("room is not ready to play")
        song = json.loads(room["snapshot"])["song"]
        if now + song["duration"] > room["deadline"]:
            raise DutyError("not enough time remains to start this chart")
        await charge(self.context, user_id, song["lp"] * seat["factor"])
        if self.cheer_factory is not None:
            cheer = await self.cheer_factory(user_id)
            if type(cheer.get("percent")) is not int or not 100 <= cheer["percent"] <= 600:
                raise DutyError("invalid frozen cheer percent")
            await self.session.execute(
                db.payload.insert().values(
                    room_id=room_id, user_id=user_id, kind="cheer_snapshot", data=rules.dump(cheer)
                )
            )
        await self._change_seat(room_id, seat["position"], started_at=now)
        await self._change_room(room_id, state="playing")
        return await self._view(room_id, user_id)

    async def submit(self, room_id: int, user_id: int, value: rules.Submission, now: int) -> dict:
        await self._lock()
        room = await self._room(room_id)
        seat = await self._member(room_id, user_id)
        packed = rules.dump(value.model_dump())
        if seat["submission"] is not None:
            if seat["submission"] != packed:
                raise DutyError("a different result was already submitted")
            await self._advance(room, now)
            return await self._view(room_id, user_id)
        if room["state"] != "playing" or seat["started_at"] is None or now >= room["deadline"]:
            raise DutyError("no active paid play within its deadline")
        song = rules.Song.model_validate_json(rules.dump(json.loads(room["snapshot"])["song"]))
        value.check_chart(song)
        if now < seat["started_at"] or (not value.failed and now < seat["started_at"] + song.duration):
            raise DutyError("result arrived before the chart could finish")
        await self._change_seat(room_id, seat["position"], submission=packed)
        seats = await self._seats(room_id)
        if all(s["user_id"] is None or s["submission"] is not None for s in seats):
            await self._settle(room, now)
        return await self._view(room_id, user_id)

    async def _advance(self, room: dict, now: int) -> None:
        if room["state"] == "lobby" and now >= room["deadline"] - self.policy.countdown:
            if now >= self.policy.end:
                await self._cancel(room["id"])
            else:
                # Fill seats before the native timer ends. Never append a new
                # countdown at expiry: the client would return to its waiting room.
                await self._freeze(room, now, ready_at=room["deadline"])
            return
        if now < room["deadline"]:
            return
        if room["state"] == "private_lobby":
            await self._cancel(room["id"])
        elif room["state"] in ("ready", "playing"):
            await self._settle(room, now)

    async def _settle(self, room: dict, now: int) -> None:
        if room["result"] is not None:
            return
        snapshot = json.loads(room["snapshot"])
        song = rules.Song.model_validate_json(rules.dump(snapshot["song"]))
        frozen_policy = rules.Rules.model_validate_json(rules.dump(snapshot["rules"]))
        seats = await self._seats(room["id"])
        results = []
        for seat in seats:
            if seat["submission"] is None:
                bot = seat["user_id"] is None
                frozen_bot = json.loads(seat["deck"] or "{}").get("bot_result") if bot else None
                perfect = song.notes * self.policy.bot_perfect_percent // 100 if bot else 0
                data = (
                    frozen_bot
                    or rules.Submission(
                        score=self.policy.bot_score if bot else 0,
                        perfect=perfect,
                        great=song.notes - perfect if bot else 0,
                        good=0,
                        bad=0,
                        miss=0,
                        max_combo=song.notes if bot else 0,
                        failed=not bot,
                    ).model_dump()
                )
                rules.Submission.model_validate(data).check_chart(song)
                await self._change_seat(room["id"], seat["position"], submission=rules.dump(data))
            else:
                data = json.loads(seat["submission"])
            results.append(data)
        values = [r[snapshot["mission"]] for r in results]
        ranks = rules.contribution_ranks(values)
        target = song.score_target if snapshot["mission"] == "score" else song.perfect_target
        grade, native_id, rate = rules.mission_rank(sum(values), target)
        final = {
            "mission": snapshot["mission"],
            "total": sum(values),
            "target": target,
            "grade": grade,
            "mission_rank": native_id,
            "settled_at": now,
            "players": [],
        }
        for seat, result, rank in zip(seats, results, ranks):
            points = 0
            frozen_cheer = None
            if seat["user_id"] is not None and seat["started_at"] is not None:
                frozen_cheer = await self._one(
                    db.payload,
                    db.payload.c.room_id == room["id"],
                    db.payload.c.user_id == seat["user_id"],
                    db.payload.c.kind == "cheer_snapshot",
                )
            percent = json.loads(frozen_cheer["data"])["percent"] if frozen_cheer else 100
            breakdown = rules.point_breakdown(
                frozen_policy, song, result, seat["factor"], rank, rate, cheer_percent=percent
            )
            if seat["user_id"] is not None and seat["started_at"] is not None:
                points = breakdown["points"]
                old = await self._one(
                    db.progress,
                    db.progress.c.instance == self.policy.instance,
                    db.progress.c.user_id == seat["user_id"],
                )
                best = result["score"] if not result["failed"] else 0
                if old:
                    await self.session.execute(
                        db.progress.update()
                        .where(db.progress.c.instance == self.policy.instance, db.progress.c.user_id == seat["user_id"])
                        .values(
                            points=old["points"] + points,
                            played=old["played"] + 1,
                            best_score=max(old["best_score"], best),
                        )
                    )
                else:
                    await self.session.execute(
                        db.progress.insert().values(
                            instance=self.policy.instance,
                            user_id=seat["user_id"],
                            points=points,
                            played=1,
                            best_score=best,
                        )
                    )
            receipt = {
                "user_id": seat["user_id"],
                "position": seat["position"],
                "rank": rank,
                "points": points,
                "result": result,
                "paid": seat["started_at"] is not None,
                "point_breakdown": breakdown,
                "mission_drop_table": frozen_policy.mission_drop_table,
            }
            await self._change_seat(room["id"], seat["position"], receipt=rules.dump(receipt))
            final["players"].append(receipt)
        await self._change_room(room["id"], state="settled", result=rules.dump(final))

    async def acknowledge(self, room_id: int, user_id: int) -> dict:
        await self._lock()
        room = await self._room(room_id)
        await self._member(room_id, user_id)
        if room["state"] not in ("settled", "cancelled"):
            raise DutyError("room has not finished")
        await self.session.execute(
            db.active.delete().where(db.active.c.room_id == room_id, db.active.c.user_id == user_id)
        )
        return await self._view(room_id, user_id)

    async def abandon(self, room_id: int, user_id: int, now: int) -> None:
        """Release a returning player's slot without cancelling other players' results."""
        await self._lock()
        room = await self._room(room_id)
        seat = await self._member(room_id, user_id)
        if room["state"] in ("private_lobby", "lobby"):
            if room["host_id"] == user_id and not (room["private"] and room["state"] == "lobby"):
                await self._cancel(room_id)
            else:
                await self.session.execute(
                    db.seat.delete().where(db.seat.c.room_id == room_id, db.seat.c.user_id == user_id)
                )
        elif room["state"] in ("ready", "playing"):
            if seat["submission"] is None:
                failed = rules.Submission(score=0, perfect=0, great=0, good=0, bad=0, miss=0, max_combo=0, failed=True)
                await self._change_seat(room_id, seat["position"], submission=rules.dump(failed.model_dump()))
            if all(s["user_id"] is None or s["submission"] is not None for s in await self._seats(room_id)):
                await self._settle(room, now)
        await self.session.execute(
            db.active.delete().where(db.active.c.room_id == room_id, db.active.c.user_id == user_id)
        )
