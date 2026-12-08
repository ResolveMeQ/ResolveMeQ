"""Secure plus-address reply tokens that map replies to tickets."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Optional

from django.conf import settings

# mailbox hash: t{ticket_id}.{token}
_HASH_RE = re.compile(r"^t(?P<tid>\d+)\.(?P<token>[A-Za-z0-9_-]{8,64})$")


def _secret() -> bytes:
    raw = (
        getattr(settings, "EMAIL_THREADING_SECRET", None)
        or getattr(settings, "SECRET_KEY", "")
        or ""
    )
    return str(raw).encode("utf-8")


def make_reply_token(ticket_id: int) -> str:
    """HMAC token bound to ticket_id (truncated, URL-safe)."""
    digest = hmac.new(
        _secret(),
        f"email-thread:{int(ticket_id)}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:20]


def verify_reply_token(ticket_id: int, token: str) -> bool:
    expected = make_reply_token(ticket_id)
    return hmac.compare_digest(expected, (token or "").strip())


def parse_mailbox_hash(mailbox_hash: str) -> Optional[tuple[int, str]]:
    """Return (ticket_id, token) if mailbox_hash is a valid reply hash shape."""
    m = _HASH_RE.match((mailbox_hash or "").strip())
    if not m:
        return None
    return int(m.group("tid")), m.group("token")


def resolve_ticket_from_hash(mailbox_hash: str):
    """
    Return Ticket if hash verifies, else None.
    Does not check team ownership — caller must confirm inbox.team matches.
    """
    parsed = parse_mailbox_hash(mailbox_hash)
    if not parsed:
        return None
    ticket_id, token = parsed
    if not verify_reply_token(ticket_id, token):
        return None
    from tickets.models import Ticket

    return Ticket.objects.filter(ticket_id=ticket_id).select_related("team", "user").first()


def parse_inbound_local(address: str) -> tuple[str, str]:
    """
    Split an inbound address into (local_without_plus, domain).
    support+t12.abc@inbound.example → ("support", "inbound.example")
    """
    addr = (address or "").strip().lower()
    if "<" in addr and ">" in addr:
        addr = addr.split("<", 1)[1].split(">", 1)[0].strip()
    if "@" not in addr:
        return "", ""
    local, domain = addr.rsplit("@", 1)
    base_local = local.split("+", 1)[0]
    return base_local, domain
