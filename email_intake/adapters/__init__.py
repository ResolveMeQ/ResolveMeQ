"""Provider adapters for inbound email webhooks."""

from email_intake.adapters.base import (
    InboundAttachment,
    InboundEmailAdapter,
    ParsedInboundEmail,
)
from email_intake.adapters.mailgun import MailgunInboundAdapter
from email_intake.adapters.postmark import PostmarkInboundAdapter

ADAPTERS: dict[str, type[InboundEmailAdapter]] = {
    "postmark": PostmarkInboundAdapter,
    "mailgun": MailgunInboundAdapter,
}


def get_adapter(provider: str) -> InboundEmailAdapter:
    key = (provider or "").strip().lower()
    cls = ADAPTERS.get(key)
    if cls is None:
        raise ValueError(f"Unknown inbound email provider: {provider}")
    return cls()


__all__ = [
    "ADAPTERS",
    "InboundAttachment",
    "InboundEmailAdapter",
    "MailgunInboundAdapter",
    "ParsedInboundEmail",
    "PostmarkInboundAdapter",
    "get_adapter",
]
