from .. import idol
from .. import util
from ..system import common
from ..system.challenge_festival import entry as challenge_entry


class GDPRGetResponse(common.TimestampMixin):
    enable_gdpr: bool
    is_eea: bool


@idol.register("gdpr", "get")
async def gdpr_get(context: idol.SchoolIdolUserParams) -> GDPRGetResponse:
    # The native startup checks GDPR before requesting packages. Its download
    # request omits cf_assets, so retain the declared revision for this login.
    await challenge_entry.visible(context)
    util.stub("gdpr", "get", context.raw_request_data)
    return GDPRGetResponse(enable_gdpr=True, is_eea=False)
