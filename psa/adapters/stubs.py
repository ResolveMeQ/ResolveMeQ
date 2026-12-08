"""Shared stub helpers for unimplemented PSA providers."""

from __future__ import annotations

from psa.adapters.base import (
    PSAAdapter,
    PSACompany,
    PSAContact,
    PSANoteRef,
    PSANotImplementedError,
    PSATicketRef,
    PSAWebhookEvent,
)


class UnimplementedPSAAdapter(PSAAdapter):
    """Base for adapters that are intentionally not implemented yet."""

    implemented = False

    def __init__(self, connection=None):
        self.connection = connection

    def _raise(self):
        raise PSANotImplementedError(
            f"{self.name} PSA adapter is not implemented yet. "
            "Do not claim this integration works until it is built and tested."
        )

    def create_ticket(self, **kwargs) -> PSATicketRef:
        self._raise()

    def update_status(self, external_ticket_id: str, status_external_id: str) -> None:
        self._raise()

    def add_note(self, external_ticket_id: str, text: str, *, internal: bool = False) -> PSANoteRef:
        self._raise()

    def map_company(self, query: str = "") -> list[PSACompany]:
        self._raise()

    def map_contact(self, company_external_id: str, query: str = "") -> list[PSAContact]:
        self._raise()

    def verify_webhook(self, request) -> bool:
        self._raise()

    def parse_webhook(self, request) -> PSAWebhookEvent:
        self._raise()
