"""Preview or perform the offline SQLite cutover. Never called during startup."""

import argparse
import contextlib
import pathlib
import sqlite3

TABLES = """
sif005_song_goal_ledger sif005_ranking_snapshot sif005_reward_ledger sif005_receipt
sif005_live sif005_cheer sif005_progress sif005_period
sif006_rank_award sif006_ranking_snapshot sif006_metric_time sif006_request sif006_award
sif006_cheer sif006_progress sif006_active sif006_seat sif006_room sif006_event
team_duty_payload team_duty_progress team_duty_request team_duty_active team_duty_seat
team_duty_room team_duty_event mf_receipt mf_reward_ledger mf_ranking_snapshot mf_mission_ww17
mf_session mf_progress mf_event_state mf_actor cf_receipt cf_reward_ledger cf_ranking
cf_session cf_progress cf_instance cf_actor
""".split()
MARKER = "static_event_reset_v1"


def reset(path: pathlib.Path, backup: pathlib.Path | None = None):
    path = path.resolve(strict=True)
    uri = path.as_uri()
    with contextlib.closing(sqlite3.connect(uri + ("?mode=rw" if backup else "?mode=ro"), uri=True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if backup else "BEGIN")
        names = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        marker = path.resolve().with_name(path.name + "." + MARKER)
        if marker.exists():
            raise ValueError("Event cutover already completed")
        counts = {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in TABLES if name in names}
        filters = {}
        if "sif005_receipt" in names:
            filters["sif005_receipt"] = (
                "json_valid(response) AND (json_extract(response,'$.marathon_event_id') IS NOT NULL OR json_type(response,'$.event_info')='object')"
            )
        if "live_clear" in names and "sif005_period" in names:
            condition = "live_difficulty_id<0 AND CAST((-live_difficulty_id)/100000 AS INTEGER) IN (SELECT id FROM sif005_period)"
            filters["live_clear"] = condition
        for table, condition in filters.items():
            counts[table] = db.execute(f'SELECT count(*) FROM "{table}" WHERE ' + condition).fetchone()[0]
        if not counts:
            raise ValueError("No recognized event tables")
        if not backup:
            return counts
        if counts.get("sif005_live"):
            raise ValueError("Finish or abandon all active lives before reset")
        for table in names:
            quoted = table.replace('"', '""')
            if table not in counts and any(
                row[2] in counts for row in db.execute(f'PRAGMA foreign_key_list("{quoted}")')
            ):
                raise ValueError(f"External foreign key from {table}")
        if any(row[0] in counts for row in db.execute("SELECT tbl_name FROM sqlite_master WHERE type='trigger'")):
            raise ValueError("Review event table triggers before cutover")
        backup.touch(mode=0o600, exist_ok=False)
        with contextlib.closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source, contextlib.closing(
            sqlite3.connect(backup)
        ) as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Backup integrity check failed")
        db.execute("PRAGMA defer_foreign_keys=ON")
        for table, condition in filters.items():
            db.execute(f'DELETE FROM "{table}" WHERE ' + condition)
            if db.execute(f'SELECT 1 FROM "{table}" WHERE ' + condition).fetchone():
                raise ValueError(f"Reset verification failed for {table}")
        for name in counts:
            if name in filters:
                continue
            db.execute(f'DELETE FROM "{name}"')
        if db.execute("PRAGMA foreign_key_check").fetchone() or any(
            db.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() for name in counts if name not in filters
        ):
            raise ValueError("Reset verification failed")
        with marker.open("x") as output:
            output.write(str(backup.resolve()))
        db.commit()
        return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=pathlib.Path)
    parser.add_argument("--apply-with-backup", type=pathlib.Path)
    args = parser.parse_args()
    print(reset(args.database, args.apply_with_backup))
