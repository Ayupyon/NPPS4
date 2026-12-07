"""Record bounded client diagnostics from the event schedule."""

import collections
import hashlib
import json

from .. import util

_reported: collections.OrderedDict[bytes, None] = collections.OrderedDict()


def record_setup_reports(rows: list) -> None:
    """Log the two bounded diagnostics attached to an authenticated 51376 schedule refresh."""
    scenes = {
        "mf": ("m_live/start.lua", "m_festival/arrange.lua"),
        "coop": ("m_live/start.lua", "m_team/room_start.lua"),
    }
    for row in rows:
        if not isinstance(row, dict) or (row.get("module"), row.get("action")) != ("live", "schedule"):
            continue
        reports = row.get("mf_setup_diag_v1")
        if not isinstance(reports, dict):
            continue
        for activity, paths in scenes.items():
            record = reports.get(activity)
            if (
                not isinstance(record, dict)
                or record.get("scene") not in paths
                or record.get("state") not in ("lua", "entered")
            ):
                continue
            detail = record.get("detail", "")
            if not isinstance(detail, str) or len(detail) > 4800:
                continue
            try:
                message = bytes.fromhex(detail).decode("utf8", "replace")
            except ValueError:
                continue
            text = json.dumps(dict(activity=activity, scene=record["scene"], state=record["state"], detail=message))
            fingerprint = hashlib.sha256(text.encode()).digest()
            if fingerprint not in _reported:
                util.log("MF51376_LIVE_DIAG", text, severity=util.logging.WARNING)
                _reported[fingerprint] = None
                if len(_reported) > 256:
                    _reported.popitem(last=False)
