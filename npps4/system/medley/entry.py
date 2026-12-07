"""Append visible festivals to the existing event selectors."""

import functools
import hashlib
import json

import sqlalchemy.dialects.sqlite

from ... import idol
from ... import util
from .. import event_client
from .. import marathon
from . import catalog
from . import tables


async def client_revision(context: idol.SchoolIdolUserParams, rows: list[dict]) -> str | None:
    if not rows or not all(isinstance(row, dict) for row in rows):
        return None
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

    if not revision or not any(p.event.native_test_revision == revision for p in catalog.PACKAGES.values()):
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
    if not catalog.PACKAGES:
        return []
    raw = getattr(context, "raw_request_data", None)
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    rows = raw if isinstance(raw, list) else [raw]
    current = await client_revision(context, rows)
    if current == "mf-jp01-r1" and getattr(context, "token", None) and 39 in catalog.PACKAGES:
        event_client.record_setup_reports(rows)
    return [
        p
        for p in catalog.PACKAGES.values()
        if p.phase(util.time()) != "hidden"
        and (p.event.native_test_revision is None or p.event.native_test_revision == current)
    ]


def endpoint(module: str):
    def decorate(fn):
        if not catalog.PACKAGES:
            return fn

        @functools.wraps(fn)
        async def wrapped(c, *args, **kwargs):
            visible = [p.event for p in await visible_packages(c)]
            if not visible:
                return await fn(c, *args, **kwargs)
            try:
                result = (await fn(c, *args, **kwargs)).model_dump(exclude_none=True)
            except idol.error.IdolError as exc:
                if module != "event" or exc.error_code != idol.error.ERROR_CODE_EVENT_NO_EVENT_DATA:
                    raise
                result = dict(target_list=[dict(position=i, is_displayable=False, event_list=[]) for i in range(1, 7)])
            for event in visible:
                start, end = util.timestamp_to_datetime(event.open_at), util.timestamp_to_datetime(event.close_at)
                banner = dict(
                    banner_type=0,
                    asset_path=event.assets.banner,
                    start_date=start,
                    end_date=end,
                    target_id=event.instance_id,
                )
                if module == "live":
                    rows = result.setdefault("event_list", [])
                    field = "event_id"
                    row = dict(
                        event_id=event.instance_id,
                        event_category=3,
                        event_category_id=3,
                        member_category=event.member_category,
                        name=event.name,
                        description=event.name,
                        **(
                            {
                                "mf_assets": event.native_test_revision,
                                "mf_score_detail_available": True,
                                "mf_background": event.assets.background,
                                "mf_title": event.assets.title,
                            }
                            if event.native_test_revision
                            else {}
                        ),
                        open_date=start,
                        close_date=end,
                        start_date=util.timestamp_to_datetime(event.start_at),
                        end_date=util.timestamp_to_datetime(event.end_at),
                        banner_asset_name=event.assets.banner,
                        result_banner_asset_name=event.assets.banner,
                        banner_se_asset_name="",
                    )
                elif module == "event":
                    slot = next(s for s in result["target_list"] if s["position"] == 1)
                    slot["is_displayable"] = True
                    rows, field = slot["event_list"], "target_id"
                    row = dict(banner, is_locked=False, is_new=True, description=event.name)
                else:
                    rows, field = result["banner_list"], "target_id"
                    row = dict(banner, fixed_flag=False, back_side=False, banner_id=event.instance_id)
                if any(item.get(field) == event.instance_id for item in rows):
                    raise ValueError("MF event ID conflicts with an existing event")
                rows.append(row)
            return marathon.Wire(result)

        wrapped.__annotations__ = dict(fn.__annotations__) | {"return": marathon.Wire}
        return wrapped

    return decorate
