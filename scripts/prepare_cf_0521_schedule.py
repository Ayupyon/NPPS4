"""Stage CF #1 and its native entry calendar without changing the active schedule."""

import argparse
import contextlib
import datetime
import hashlib
import io
import json
import pathlib
import sqlite3
import zipfile

import honkypy

DB_NAME = "localization/mf_11/db/event/event_common.db_"
BASE_SHA256 = "73fedc791ecca89a8c47254f6a0df798b27240d31a4f79bf5bbfb293442a0414"
JST = datetime.timezone(datetime.timedelta(hours=9))


def decrypt(name: str, payload: bytes) -> bytes:
    codec = honkypy.decrypt_setup(honkypy.NAME_PREFIX_JP, name, payload[:16], honkypy.KEY_TABLES_JP)
    return bytes(codec.decrypt_block(payload[16:]))


def encrypt(name: str, payload: bytes) -> bytes:
    codec = honkypy.encrypt_setup_by_gametype("JP", name, 4)
    return codec.emit_header() + bytes(codec.decrypt_block(payload))


def calendar(source: pathlib.Path, event: dict) -> bytes:
    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as archive:
            encrypted = archive.read(DB_NAME)
    else:
        encrypted = source.read_bytes()
    original = decrypt(DB_NAME, encrypted)
    if hashlib.sha256(original).hexdigest() != BASE_SHA256:
        raise ValueError("Unsupported event_common.db_ baseline")
    dates = tuple(
        datetime.datetime.fromtimestamp(event[key], JST).strftime("%Y-%m-%d %H:%M:%S")
        for key in ("start_at", "start_at", "end_at", "close_at")
    )
    with contextlib.closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(original)
        update = db.execute(
            "UPDATE event_m SET open_date=?, start_date=?, end_date=?, close_date=? "
            "WHERE event_id=69 AND event_category_id=4",
            dates,
        )
        if update.rowcount != 1 or db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Invalid CF calendar")
        db.commit()
        return db.serialize()


def package(raw: bytes, event: dict) -> tuple[dict, bytes]:
    revision = hashlib.sha256(raw).hexdigest()[:32]
    package_id = 960000000 + int(revision[:8], 16) % 19000000
    header = dict(name="Challenge Festival", package_type=5, package_id=package_id, revision=revision)
    members = {
        DB_NAME: raw,
        f"config/pkg_005_{package_id}_info.json": json.dumps(header, separators=(",", ":")).encode(),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(zipfile.ZipInfo(name), encrypt(name, content), compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(buffer) as archive:
        if any(decrypt(name, archive.read(name)) != content for name, content in members.items()):
            raise ValueError("CF package did not round trip")
    payload = buffer.getvalue()
    return (
        dict(
            package_id=package_id,
            revision=event["revision"],
            zip_path=f"challenge/entry-{revision[:12]}.zip",
            zip_sha256=hashlib.sha256(payload).hexdigest(),
            zip_size=len(payload),
            start_at=event["start_at"],
            end_at=event["end_at"],
            close_at=event["close_at"],
        ),
        payload,
    )


def prepare(schedule_path: pathlib.Path, source: pathlib.Path, start: datetime.datetime, cf_only: bool) -> pathlib.Path:
    if start.utcoffset() is None:
        raise ValueError("Include the UTC offset")
    root = schedule_path.parent
    event = json.loads((root / "challenge_first_0521.json").read_bytes())
    schedule = json.loads(schedule_path.read_bytes())
    if event["event_id"] != 69 or schedule["schema_version"] != 1:
        raise ValueError("Expected CF #1 and a v1 event schedule")
    if any(row.get("event_type") == "challenge_festival" for row in schedule["events"]):
        raise ValueError("Review the existing CF entry before adding another")
    if cf_only:
        for row in schedule["events"]:
            row["enabled"] = False
    timestamp = int(start.timestamp())
    end = timestamp + 10 * 86400
    event.update(enabled=True, start_at=timestamp, end_at=end, settle_until=end + 3600, close_at=end + 5 * 86400)
    instance = root / f"cf-69-{timestamp}.json"
    target = root / f"schedule-with-cf-{timestamp}.json"
    if instance.exists() or target.exists():
        raise FileExistsError("CF output already exists")
    manifest, payload = package(calendar(source, event), event)
    archive = root.parent.parent / "static" / manifest["zip_path"]
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        if archive.read_bytes() != payload:
            raise FileExistsError(f"Conflicting archive: {archive}")
    else:
        with archive.open("xb") as handle:
            handle.write(payload)
    schedule["events"].append(
        dict(
            event_type="challenge_festival",
            path=instance.name,
            server_info_instance="github-51376",
            entry_download=manifest,
        )
    )
    for path, obj in ((instance, event), (target, schedule)):
        with path.open("x", encoding="utf-8") as handle:
            json.dump(obj, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=pathlib.Path, default=pathlib.Path("resources/events/schedule.51376.json"))
    parser.add_argument("--start", type=datetime.datetime.fromisoformat, required=True, help="ISO 8601 with UTC offset")
    parser.add_argument(
        "--assets", type=pathlib.Path, required=True, help="common-assets.zip or encrypted event_common.db_"
    )
    parser.add_argument("--cf-only", action="store_true", help="Disable all other events in the new schedule")
    args = parser.parse_args()
    print(prepare(args.schedule.resolve(), args.assets, args.start, args.cf_only))


if __name__ == "__main__":
    main()
