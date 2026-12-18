"""The invitation mail caps (design 17tnw2buww3, 3.6): how many invitation mails one organization may send to one
address (`INVITATION_MAILS_PER_ADDRESS_PER_DAY`, default 5) and in all (`INVITATION_MAILS_PER_ORGANIZATION_PER_DAY`,
default 0, none) in a rolling 24 hours.

Each delivery (an invite, a resend, a release) is counted in the rate-limit store, as a GCRA with a burst of the
cap. The address counter is keyed by the organization and the address together, so one organization's mails never
use up another's allowance, under an HMAC with a key derived from APP_KEY for this purpose alone: no address
reaches the store. A count is never refunded: the store does not roll back with the action. Over a cap the delivery
is refused with `InvitationMailLimit`, a `DeliveryRefused` with the reason `limit`.
"""

import hashlib
import hmac
import logging
from collections.abc import Collection
from typing import Final

from bast import _json
from bast.errors import ConfigurationError, RateLimitUnavailable
from bast.hooks import get_hooks
from bast.keys import derived_key
from bast.organizations.delivery import DeliveryRefused
from bast.settings import Settings, get_settings

logger = logging.getLogger("bast.organizations")

KEY_LABEL: Final = b"bast.invitations.mail_cap"
LIMIT_MESSAGE: Final = "Too many invitation mails to this address today; try again later"
ORGANIZATION_MESSAGE: Final = "This organization has sent too many invitation mails today; try again later"


class InvitationMailLimit(DeliveryRefused):
    """An invitation mail over a cap (`invitation_mail_limit`, 422 on `email`). On invite and resend the action is
    refused and nothing is saved; in a release the invitation stays held with `delivery_failure` `limit`."""

    code = "invitation_mail_limit"

    def __init__(self, message: str = LIMIT_MESSAGE) -> None:
        super().__init__("limit", message)


def check_caps(features: Collection[str], settings: Settings) -> None:
    """At start-up: the organization cap needs `rate_limits` (`ConfigurationError`); the address cap, on by default,
    is skipped without it, with a warning."""
    if "rate_limits" in features:
        return
    if settings.invitation_mails_per_organization_per_day:
        raise ConfigurationError(
            "INVITATION_MAILS_PER_ORGANIZATION_PER_DAY needs the 'rate_limits' feature, which counts the mails: add "
            "it to features in config/app.py, or set INVITATION_MAILS_PER_ORGANIZATION_PER_DAY=0"
        )
    if settings.invitation_mails_per_address_per_day:
        logger.warning(
            "INVITATION_MAILS_PER_ADDRESS_PER_DAY is not enforced: it needs the 'rate_limits' feature, which this app "
            "does not have, so one organization can mail one address as often as it invites. Add 'rate_limits', or "
            "set INVITATION_MAILS_PER_ADDRESS_PER_DAY=0 to say you mean it"
        )


def _key(kind: str, *values: object) -> str:
    digest = hmac.new(derived_key(KEY_LABEL) or b"", _json.dumps(list(values)), hashlib.sha256).hexdigest()[:32]
    return f"invitations.mail_cap:{kind}:{digest}"


async def charge(organization_id: int, email: str) -> None:
    """Count one invitation mail to `email` from the organization; `InvitationMailLimit` over a cap, and nothing is
    counted. Without `rate_limits`, or with both caps 0, it counts nothing. An unreachable store fails as
    `RATE_LIMIT_FAIL` says: open lets the mail go, closed refuses with `RateLimitUnavailable`."""
    from bast.rate_limits.limiter import limit_timings
    from bast.rate_limits.limits import RateLimit
    from bast.rate_limits.store import Hit, StoreUnavailable

    limiter = get_hooks().rate_limiter
    if limiter is None:
        return
    settings = get_settings()
    caps: list[tuple[Hit, str]] = []
    if per_address := settings.invitation_mails_per_address_per_day:
        timing = limit_timings(RateLimit(f"{per_address}/day"))
        caps.append((Hit(_key("address", organization_id, email.strip().lower()), *timing), LIMIT_MESSAGE))
    if per_organization := settings.invitation_mails_per_organization_per_day:
        timing = limit_timings(RateLimit(f"{per_organization}/day"))
        caps.append((Hit(_key("organization", organization_id), *timing), ORGANIZATION_MESSAGE))
    if not caps:
        return
    try:
        decision = await limiter.store.hit([hit for hit, _ in caps])
    except StoreUnavailable as exc:
        logger.warning("Rate-limit store unavailable (%s) for the invitation mail caps", type(exc).__name__)
        if limiter.fail == "closed":
            raise RateLimitUnavailable() from exc
        return
    if decision.allowed:
        return
    refused = decision.refused if decision.refused is not None and 0 <= decision.refused < len(caps) else 0
    raise InvitationMailLimit(caps[refused][1])
