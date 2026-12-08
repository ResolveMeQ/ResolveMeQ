"""Resolve or create a reporter user from an inbound email address."""

from __future__ import annotations

import hashlib
import logging
import re

from base.models import User

logger = logging.getLogger(__name__)

_LOCAL_SAFE = re.compile(r"[^\w.@+-]+")


def normalize_email(address: str) -> str:
    return (address or "").strip().lower()


def get_or_create_email_reporter(
    email: str,
    *,
    display_name: str = "",
) -> User:
    """
    Prefer an existing User by email; otherwise create an unverified shadow user
    (same pattern as Slack/Teams channel intake).
    """
    email_norm = normalize_email(email)
    if not email_norm or "@" not in email_norm:
        raise ValueError("Invalid sender email")

    existing = User.objects.filter(email__iexact=email_norm).first()
    if existing:
        return existing

    local = email_norm.split("@", 1)[0]
    local = _LOCAL_SAFE.sub("_", local)[:40] or "email"
    digest = hashlib.sha256(email_norm.encode("utf-8")).hexdigest()[:10]
    username = f"email_{local}_{digest}"[:150]

    # Collision-safe username
    base_username = username
    n = 0
    while User.objects.filter(username=username).exists():
        n += 1
        username = f"{base_username[:140]}_{n}"

    user = User(
        email=email_norm,
        username=username,
        is_active=True,
        is_verified=False,
    )
    if display_name:
        parts = display_name.strip().split(" ", 1)
        user.first_name = parts[0][:150]
        user.last_name = (parts[1] if len(parts) > 1 else "")[:150]
    user.set_unusable_password()
    user.save()
    logger.info("Created email shadow user id=%s email=%s", user.pk, email_norm)
    return user
