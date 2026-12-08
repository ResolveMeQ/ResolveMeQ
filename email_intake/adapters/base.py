"""Provider-independent inbound email types."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class InboundAttachment:
    filename: str
    content_type: str
    content_length: int
    content_base64: str = ""
    content_id: str = ""


@dataclass
class ParsedInboundEmail:
    provider: str
    provider_message_id: str
    from_email: str
    from_name: str = ""
    to_emails: list[str] = field(default_factory=list)
    original_recipient: str = ""
    mailbox_hash: str = ""
    subject: str = ""
    text_body: str = ""
    html_body: str = ""
    stripped_text_reply: str = ""
    message_id_header: str = ""
    in_reply_to: str = ""
    references: str = ""
    spam_score: float | None = None
    spam_status: str = ""
    spf_result: str = ""  # pass|fail|softfail|neutral|none|unknown
    dkim_result: str = ""  # pass|fail|none|unknown
    auto_submitted: str = ""
    precedence: str = ""
    attachments: list[InboundAttachment] = field(default_factory=list)
    raw_headers: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


class InboundEmailAdapter(ABC):
    """Parse and authenticate a provider webhook into ParsedInboundEmail."""

    name: str = "base"

    @abstractmethod
    def authenticate(self, request) -> bool:
        """Return True if the webhook request is authentic."""

    @abstractmethod
    def parse(self, request) -> ParsedInboundEmail:
        """Parse the authenticated request body into a normalized email."""
