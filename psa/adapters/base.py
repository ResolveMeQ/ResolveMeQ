"""Provider-independent PSA adapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


class PSANotImplementedError(NotImplementedError):
    """Raised by stub adapters that are not yet implemented."""


@dataclass(frozen=True)
class PSACompany:
    external_id: str
    name: str
    identifier: str = ""


@dataclass(frozen=True)
class PSAContact:
    external_id: str
    name: str
    email: str = ""


@dataclass(frozen=True)
class PSATicketRef:
    external_id: str
    external_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PSANoteRef:
    external_id: str
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class PSAWebhookEvent:
    """Normalized inbound PSA webhook event."""

    provider: str
    event_type: str  # ticket.created|ticket.updated|ticket.note|alert.triggered|alert.reset|unknown
    external_ticket_id: str = ""
    status_external_id: str = ""
    status_name: str = ""
    note_text: str = ""
    note_external_id: str = ""
    summary: str = ""
    idempotency_key: str = ""
    # RMM CONDITION alerts (NinjaOne activity webhooks)
    series_uid: str = ""
    organization_external_id: str = ""
    device_external_id: str = ""
    device_name: str = ""
    severity: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class PSAAdapter(ABC):
    """
    Provider-independent PSA operations.

    Implementations must keep ConnectWise-/Autotask-specific payloads inside
    the adapter; callers only pass/receive these dataclasses.
    """

    name: str = "base"
    implemented: bool = False

    @abstractmethod
    def create_ticket(
        self,
        *,
        company_external_id: str,
        summary: str,
        description: str = "",
        status_external_id: Optional[str] = None,
        contact_external_id: Optional[str] = None,
        board_external_id: Optional[str] = None,
    ) -> PSATicketRef:
        ...

    @abstractmethod
    def update_status(self, external_ticket_id: str, status_external_id: str) -> None:
        ...

    @abstractmethod
    def add_note(
        self,
        external_ticket_id: str,
        text: str,
        *,
        internal: bool = False,
    ) -> PSANoteRef:
        ...

    @abstractmethod
    def map_company(self, query: str = "") -> list[PSACompany]:
        ...

    @abstractmethod
    def map_contact(self, company_external_id: str, query: str = "") -> list[PSAContact]:
        ...

    @abstractmethod
    def verify_webhook(self, request) -> bool:
        ...

    @abstractmethod
    def parse_webhook(self, request) -> PSAWebhookEvent:
        ...
