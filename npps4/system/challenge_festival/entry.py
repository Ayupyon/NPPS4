"""Persist explicit client revision per login for markerless selector refreshes."""

import hashlib
import json

import sqlalchemy.dialects.sqlite

from . import catalog
from . import config
from . import tables
from ... import idol
from ... import util


async def visible(context: idol.SchoolIdolAuthParams) -> list[config.Event]:
    events = catalog.events()
    if not events:
        return []
    raw = getattr(context, "raw_request_data", None)
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    rows = raw if isinstance(raw, list) else [raw]
    rows = [row for row in rows if isinstance(row, dict)]
    explicit = [row.get("cf_assets") for row in rows if "cf_assets" in row]
    revision = explicit[0] if explicit and all(value == explicit[0] for value in explicit) else None
    db = context.db.main
    if context.token_text and context.token and context.token.user_id:
        if explicit:
            await db.execute(
                sqlalchemy.update(tables.Actor).where(tables.Actor.user_id == -1).values(revision=tables.Actor.revision)
            )
        login = hashlib.sha256(context.token_text.encode()).hexdigest()
        key = (context.token.user_id, 0, "client_assets", login)
        saved = await db.get(tables.Receipt, key, populate_existing=True)
        if not explicit:
            revision = saved.response.get("revision") if saved else None
        elif not isinstance(revision, str) or revision not in {event.revision for event in events.values()}:
            revision = None
            if saved:
                await db.delete(saved)
        else:
            data = dict(digest=hashlib.sha256(revision.encode()).hexdigest(), response=dict(revision=revision))
            statement = sqlalchemy.dialects.sqlite.insert(tables.Receipt).values(
                user_id=context.token.user_id, event_id=0, action="client_assets", operation_id=login, **data
            )
            await db.execute(statement.on_conflict_do_update(set_=data))
    return [event for event in events.values() if event.revision == revision and event.phase(util.time()) != "hidden"]
