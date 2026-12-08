"""Cache-backed rate limits for Slack/Teams inbound endpoints (not DRF).

Applied after signature / Bot Framework JWT validation so unverified noise
does not consume tenant buckets, and so legitimate Slack retries stay under
generous per-install limits.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse

logger = logging.getLogger(__name__)


def channel_rate_limit_defaults():
    limit = int(getattr(settings, "CHANNEL_INBOUND_RATE_LIMIT", 120) or 120)
    window = int(getattr(settings, "CHANNEL_INBOUND_RATE_WINDOW_SECONDS", 60) or 60)
    return max(1, limit), max(1, window)


def allow_channel_request(*, channel: str, bucket: str) -> bool:
    """
    Return True if the request is within the rate budget for ``channel:bucket``.
    ``bucket`` should be installation/team id when known, else a coarse client key.
    """
    limit, window = channel_rate_limit_defaults()
    key = f"channel_rl:{channel}:{bucket or 'unknown'}"
    try:
        # add() initializes; incr() counts. Race-safe enough for abuse control.
        if cache.add(key, 1, timeout=window):
            return True
        count = cache.incr(key)
        if count <= limit:
            return True
        logger.warning(
            "channel_rate_limited channel=%s bucket=%s count=%s limit=%s window=%s",
            channel,
            bucket,
            count,
            limit,
            window,
        )
        return False
    except Exception:
        # Fail open on cache errors so integrations keep working if Redis is down.
        logger.exception("channel_rate_limit cache failure; allowing request")
        return True


def rate_limited_response(*, retry_after: int | None = None) -> HttpResponse:
    _, window = channel_rate_limit_defaults()
    resp = HttpResponse(status=429, content=b"Rate limit exceeded")
    resp["Retry-After"] = str(retry_after if retry_after is not None else window)
    return resp
