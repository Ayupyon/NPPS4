"""Dispatch event downloads, login acknowledgements, and presentations."""

import functools
import hashlib
import pathlib

from . import schedule
from ... import idol
from ... import idoltype
from ... import util
from ...config import config
from ...download import event_presentation
from .. import event_home
from .. import marathon
from .. import score_match_delivery
from .. import team_duty
from .. import team_duty_content
from ..challenge_festival import entry as challenge_entry
from ..medley import config as medley_config


def visible() -> list[schedule.Event]:
    now = util.time()
    return [event for event in schedule.current().events if event.phase(now) != schedule.EventPhase.HIDDEN]


async def downloads(
    context: idol.SchoolIdolAuthParams, platform: idoltype.PlatformType | str, excluded: list[int]
) -> list[tuple[str, int]]:
    links = {}
    for event in visible():
        package = event.options.get("download")
        if (
            package
            and event.event_type not in (schedule.EventType.MARATHON, schedule.EventType.SCORE_MATCH)
            and package["package_id"] not in excluded
        ):
            links[event_presentation.asset_url(context.request, platform, package["zip_path"])] = package["zip_size"]
        packages = []
        match event.event_type:
            case schedule.EventType.MARATHON:
                package = event_home.offer_package(context, event.instance_key, excluded)
                if package:
                    url = event_presentation.asset_url(context.request, platform, package.zip_path)
                    links[url] = package.zip_size
            case schedule.EventType.SCORE_MATCH:
                package = await score_match_delivery.offer(context, event, excluded)
                if package:
                    packages.append(package)
            case schedule.EventType.TEAM_DUTY:
                with team_duty.using(event):
                    package = await team_duty_content.offer(context, excluded)
                if package:
                    packages.append((package["zip_path"], package["zip_size"]))
            case schedule.EventType.MEDLEY_FESTIVAL:
                packages.extend(medley_downloads(event, excluded))
            case schedule.EventType.CHALLENGE_FESTIVAL:
                package = challenge_download(event, excluded)
                if package and event.rules in await challenge_entry.visible(context):
                    packages.append(package)
        for path, size in packages:
            if path.startswith("score-match/"):
                links[event_presentation.asset_url(context.request, platform, path)] = size
            else:
                links[str(context.request.url_for("static_file", path=path))] = size
    return list(links.items())


@functools.lru_cache(maxsize=16)
def _file_digest(path: pathlib.Path, size: int, mtime_ns: int, ctime_ns: int) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def challenge_download(event: schedule.Event, excluded: list[int]) -> tuple[str, int] | None:
    package = event.options.get("entry_download")
    if not package or package["package_id"] in excluded:
        return None
    if any(package[k] != getattr(event.rules, k) for k in ("revision", "start_at", "end_at", "close_at")):
        return None
    name = package["zip_path"]
    if not name.startswith("challenge/"):
        raise ValueError("Invalid CF package path")
    path = event_presentation.inside(pathlib.Path(config.ROOT_DIR) / "static", name)
    stat = path.stat()
    if (
        stat.st_size != package["zip_size"]
        or _file_digest(path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != package["zip_sha256"]
    ):
        raise ValueError("CF entry package does not match its release manifest")
    return name, stat.st_size


def medley_downloads(event: schedule.Event, excluded: list[int]) -> list[tuple[str, int]]:
    package = event.rules
    guest_policy = package.rules.song_guest_policy
    entries = (
        (900489612, bool(guest_policy), "medley/song-support-478e048c.zip", 134953),
        (993099284, guest_policy == "festival_2017_v1", "medley/guest-pt-478e048c.zip", 124659),
        (
            983369263,
            package.rules.version in medley_config.DISCOUNTED_VERSIONS,
            "medley/arrangement-prices-9405352f.zip",
            29138,
        ),
        (951338764, package.event.native_test_revision == "mf-jp01-r1", "event-art/events-eb84a50cdd95.zip", 11449617),
    )
    return [(path, size) for package_id, matches, path, size in entries if matches and package_id not in excluded]


async def acknowledge(context: idol.SchoolIdolUserParams) -> None:
    for event in visible():
        match event.event_type:
            case schedule.EventType.MARATHON:
                offer = event_home.pending_offer(context, event.instance_key)
                if offer is not None:
                    context.after_commit(
                        functools.partial(event_home.acknowledge_offer, context, event.instance_key, offer)
                    )
            case schedule.EventType.TEAM_DUTY:
                with team_duty.using(event):
                    await team_duty_content.confirm_login(context)
            case schedule.EventType.SCORE_MATCH:
                await score_match_delivery.confirm(context, event)


async def presentation(context: idol.SchoolIdolAuthParams, event_id: int) -> dict | None:
    for event in visible():
        if event_id not in (0, event.event_id):
            continue
        if event.event_type == schedule.EventType.SCORE_MATCH:
            if score_match_delivery.marker(context) is False:
                continue
            resources = score_match_delivery.resources(event)
            if resources is None:
                if score_match_delivery.marker(context):
                    return dict(available=False, resource_error=True, event=None, presentation=None)
                continue
            manifest, binding = resources
            saved = await score_match_delivery.receipt(context, event, binding)
            if score_match_delivery.marker(context) or (saved and saved["ready"]):
                descriptor = score_match_delivery.descriptor(event.rules, manifest)
                descriptor.update(event.options.get("descriptor", {}))
                return dict(available=True, resource_error=False, event=descriptor, presentation=manifest)
        if event.event_type == schedule.EventType.MARATHON and event_presentation.protocol_version() is not None:
            _, rule = await marathon.period(context, event.event_id)
            if rule is None:
                continue
            descriptor = marathon.event_descriptor(rule) | event.options.get("descriptor", {})
            store = event_presentation.get_store(pathlib.Path(config.ROOT_DIR))
            try:
                release = store.for_period(event.instance_key)
            except (OSError, ValueError, TypeError, KeyError):
                return dict(available=True, event=descriptor, resource_error=True, presentation=None)
            return dict(available=True, event=descriptor, resource_error=False, presentation=release)
    return None
