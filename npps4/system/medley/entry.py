"""Append visible festivals to the existing event selectors."""

import hashlib
import json

import sqlalchemy.dialects.sqlite

from ... import idol
from ... import util
from .. import event_client
from . import catalog
from . import tables


async def client_revision(context: idol.SchoolIdolUserParams, rows: list[dict]) -> str | None:
    rows = [row for row in rows if isinstance(row, dict)] or [{}]
    revision = rows[0].get("mf_assets")
    if not isinstance(revision, str) or not all(row.get("mf_assets") == revision for row in rows):
        revision = None
    if not context.token_text or not context.token or not context.token.user_id:
        return revision

    # On return from a live the native client can omit mf_assets on all three
    # selectors. Keep the explicit version with this login across server restarts.
    login = hashlib.sha256(context.token_text.encode()).hexdigest()
    key = (context.token.user_id, 0, "client_assets", login)
    db = context.db.main
    saved = await db.get(tables.Receipt, key, populate_existing=True)
    if not any("mf_assets" in row for row in rows):
        return saved.response["mf_assets"] if saved else None

    if not revision or not any(p.event.native_test_revision == revision for p in catalog.packages().values()):
        if saved:
            await db.delete(saved)
            await db.flush()
        return None
    if saved is None or saved.response["mf_assets"] != revision:
        data = dict(request_sha256=hashlib.sha256(revision.encode()).hexdigest(), response={"mf_assets": revision})
        statement = sqlalchemy.dialects.sqlite.insert(tables.Receipt).values(
            user_id=context.token.user_id, event_id=0, action="client_assets", request_id=login, **data
        )
        await db.execute(statement.on_conflict_do_update(set_=data))
    return revision


async def visible_packages(context: idol.SchoolIdolUserParams):
    if not catalog.packages():
        return []
    raw = getattr(context, "raw_request_data", None)
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    rows = raw if isinstance(raw, list) else [raw]
    current = await client_revision(context, rows)
    if current == "mf-jp01-r1" and getattr(context, "token", None) and 39 in catalog.packages():
        event_client.record_setup_reports(rows)
    return [
        p
        for p in catalog.packages().values()
        if p.phase(util.time()) != "hidden"
        and (p.event.native_test_revision is None or p.event.native_test_revision == current)
    ]
