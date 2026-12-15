"""Build the three native event selectors from one ordered schedule."""

import dataclasses
import hashlib

from . import schedule
from ... import idol
from ... import util
from ...download import event_presentation
from .. import event_home
from .. import marathon
from .. import score_match
from .. import score_match_delivery
from .. import team_duty
from ..challenge_festival import entry as challenge_entry
from ..medley import entry as medley_entry

from typing import Protocol


@dataclasses.dataclass
class Listing:
    descriptor: dict
    home_asset: str | None
    banner_id: int

    def banner(self, *, home: bool) -> dict:
        event = self.descriptor
        common = dict(
            banner_type=0,
            target_id=event["event_id"],
            asset_path=self.home_asset if home else event["banner_asset_name"],
            start_date=event["open_date"],
            end_date=event["close_date"],
        )
        if home:
            return dict(common, banner_id=self.banner_id, fixed_flag=False, back_side=False)
        return dict(common, is_locked=False, is_new=True, description=event["name"])


class EventProvider(Protocol):
    async def listing(self, context: idol.SchoolIdolUserParams, event: schedule.Event) -> Listing | None: ...


def banner_id(key: str) -> int:
    return 1500000000 + int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % 500000000


class MarathonProvider:
    async def listing(self, context: idol.SchoolIdolUserParams, event: schedule.Event) -> Listing:
        package = event_home.ready_package(context, event.instance_key)
        return Listing(
            marathon.event_descriptor(event.rules) | event.options.get("descriptor", {}),
            package.asset_path if package else None,
            banner_id(event.instance_key),
        )


class ScoreMatchProvider:
    async def listing(self, context: idol.SchoolIdolUserParams, event: schedule.Event) -> Listing | None:
        marker = score_match_delivery.marker(context)
        if marker is False or (delivery := score_match_delivery.resources(event)) is None:
            return None
        manifest, binding = delivery
        saved = await score_match_delivery.receipt(context, event, binding)
        ready = bool(saved and saved["ready"])
        if marker or ready:
            descriptor = score_match_delivery.descriptor(event.rules, manifest)
            descriptor.update(event.options.get("descriptor", {}))
            return Listing(descriptor, binding["asset_path"] if ready else None, banner_id(event.instance_key))
        return None


class TeamDutyProvider:
    async def listing(self, context: idol.SchoolIdolUserParams, event: schedule.Event) -> Listing | None:
        with team_duty.using(event):
            await score_match.friend.lock(context)
            if await team_duty.session_capable(context, remember=True):
                descriptor = team_duty.descriptor()
                return Listing(
                    descriptor,
                    descriptor["banner_asset_name"],
                    event.options.get("banner_id", banner_id(event.instance_key)),
                )
        return None


class MedleyProvider:
    async def listing(self, context: idol.SchoolIdolUserParams, event: schedule.Event) -> Listing | None:
        visible = await medley_entry.visible_packages(context)
        if event.rules not in visible:
            return None
        package = event.rules.event
        descriptor = dict(
            event_id=event.event_id,
            event_category=3,
            event_category_id=3,
            name=package.name,
            description=event.options.get("description", package.name),
            member_category=package.member_category,
            open_date=util.timestamp_to_datetime(package.open_at),
            start_date=util.timestamp_to_datetime(package.start_at),
            end_date=util.timestamp_to_datetime(package.end_at),
            close_date=util.timestamp_to_datetime(package.close_at),
            banner_asset_name=package.assets.banner,
            result_banner_asset_name=package.assets.banner,
            banner_se_asset_name="",
        )
        if package.native_test_revision:
            descriptor.update(
                mf_assets=package.native_test_revision,
                mf_score_detail_available=True,
                mf_background=package.assets.background,
                mf_title=package.assets.title,
            )
        return Listing(descriptor, package.assets.banner, event.event_id)


class ChallengeProvider:
    async def listing(self, context: idol.SchoolIdolUserParams, event: schedule.Event) -> Listing | None:
        if event.rules not in await challenge_entry.visible(context):
            return None
        rules = event.rules
        descriptor = dict(
            event_id=event.event_id,
            event_category=4,
            event_category_id=4,
            name=rules.name,
            description=rules.name,
            member_category=1,
            open_date=util.timestamp_to_datetime(rules.start_at),
            start_date=util.timestamp_to_datetime(rules.start_at),
            end_date=util.timestamp_to_datetime(rules.end_at),
            close_date=util.timestamp_to_datetime(rules.close_at),
            banner_asset_name=rules.banner_asset,
            result_banner_asset_name=rules.banner_asset,
            banner_se_asset_name="",
            cf_assets=rules.revision,
        )
        return Listing(descriptor, rules.banner_asset, banner_id(event.instance_key))


PROVIDERS: dict[schedule.EventType, EventProvider] = {
    schedule.EventType.MARATHON: MarathonProvider(),
    schedule.EventType.SCORE_MATCH: ScoreMatchProvider(),
    schedule.EventType.TEAM_DUTY: TeamDutyProvider(),
    schedule.EventType.MEDLEY_FESTIVAL: MedleyProvider(),
    schedule.EventType.CHALLENGE_FESTIVAL: ChallengeProvider(),
}


async def listings(context: idol.SchoolIdolUserParams) -> list[Listing]:
    result = []
    now = util.time()
    for event in schedule.current().events:
        if event.phase(now) != schedule.EventPhase.HIDDEN:
            listing = await PROVIDERS[event.event_type].listing(context, event)
            if listing is not None:
                result.append(listing)
    return result


def banner_expiry(now: int, default: int) -> int:
    has_marathon_art = event_presentation.protocol_version() is not None
    events = [
        event
        for event in schedule.current().events
        if event.enabled
        and event.window.close_at > now
        and (event.event_type != schedule.EventType.MARATHON or has_marathon_art)
    ]
    if not events and not has_marathon_art:
        return default
    expiry = min(default, now + 60)
    return min([expiry] + [date for event in events for date in dataclasses.astuple(event.window) if date > now])
