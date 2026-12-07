"""Expose the embedded test event only to explicitly capable clients."""

import functools

from . import team_duty

from typing import Any


def endpoint(module: str, action: str):
    def decorate(fn):
        @functools.wraps(fn)
        async def wrapped(c: Any, *args: Any, **kwargs: Any):
            if not team_duty.enabled():
                return await fn(c, *args, **kwargs)
            # The native selector's first dutyInfo call can omit Lua markers.
            # Store the selector handshake in the same authenticated-session
            # receipt consumed by duty endpoints, including after a reload.
            await team_duty.sm.friend.lock(c)
            if not await team_duty.session_capable(c, remember=True):
                return await fn(c, *args, **kwargs)
            out = {} if module == "event" else (await fn(c, *args, **kwargs)).model_dump(exclude_none=True)
            event = team_duty.descriptor()
            if module == "live":
                out["event_list"] = [event]
            elif module == "event":
                item = dict(
                    banner_type=0,
                    asset_path=event["banner_asset_name"],
                    start_date=event["open_date"],
                    end_date=event["close_date"],
                    is_locked=False,
                    is_new=True,
                    description=event["name"],
                    target_id=event["event_id"],
                )
                out = dict(
                    target_list=[
                        dict(position=i, is_displayable=i == 1, event_list=[item] if i == 1 else [])
                        for i in range(1, 7)
                    ]
                )
            elif module == "banner":
                out["banner_list"] = [b for b in out["banner_list"] if b["banner_type"] != 0]
                out["banner_list"].insert(
                    0,
                    dict(
                        banner_type=0,
                        target_id=event["event_id"],
                        asset_path=event["banner_asset_name"],
                        fixed_flag=False,
                        back_side=False,
                        banner_id=1500050000,
                        start_date=event["open_date"],
                        end_date=event["close_date"],
                    ),
                )
            return team_duty.Wire(out)

        wrapped.__annotations__ = dict(fn.__annotations__) | {"return": team_duty.Wire}
        return wrapped

    return decorate
