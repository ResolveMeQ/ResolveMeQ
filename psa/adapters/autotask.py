"""Autotask PSA REST API adapter (Datto Autotask).

Credential field mapping on PSAConnection (reuse existing columns):
- public_key  → API Username
- private_key → API Secret
- client_id   → ApiIntegrationCode
- api_host    → zone host (e.g. webservices16.autotask.net); auto-discovered if blank
- default_board_id → default queueID for new tickets
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any, Optional
from urllib.parse import quote

from django.utils.crypto import constant_time_compare

from integrations.connectors.base import (
    ConnectorError,
    circuit_is_open,
    http_get_json,
    http_patch_json,
    http_post_json,
    record_delivery_failure,
    record_delivery_success,
)
from psa.adapters.base import (
    PSAAdapter,
    PSACompany,
    PSAContact,
    PSANoteRef,
    PSATicketRef,
    PSAWebhookEvent,
)

logger = logging.getLogger(__name__)

ZONE_LOOKUP_URL = "https://webservices.autotask.net/ATServicesRest/V1.0/zoneInformation"


class AutotaskAdapter(PSAAdapter):
    name = "autotask"
    implemented = True

    def __init__(self, connection):
        self.connection = connection
        self._zone_base: Optional[str] = None

    # ------------------------------------------------------------------ auth / HTTP
    def _username(self) -> str:
        return (self.connection.public_key or "").strip()

    def _secret(self) -> str:
        return (self.connection.private_key or "").strip()

    def _integration_code(self) -> str:
        return (self.connection.client_id or "").strip()

    def _headers(self) -> dict[str, str]:
        username = self._username()
        secret = self._secret()
        code = self._integration_code()
        if not username or not secret or not code:
            raise ConnectorError(
                "Autotask requires Username (public_key), Secret (private_key), "
                "and ApiIntegrationCode (client_id)."
            )
        return {
            "UserName": username,
            "Secret": secret,
            "ApiIntegrationCode": code,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _discover_zone_base(self) -> str:
        username = self._username()
        if not username:
            raise ConnectorError("Autotask Username is required for zone discovery.")
        url = f"{ZONE_LOOKUP_URL}?user={quote(username)}"
        try:
            response = http_get_json(url, headers={"Accept": "application/json"})
        except ConnectorError:
            raise
        if response.status_code >= 400:
            raise ConnectorError(
                f"Autotask zone lookup failed (HTTP {response.status_code})."
            )
        data = response.json() if response.content else {}
        zone_url = str((data or {}).get("url") or "").rstrip("/")
        if not zone_url:
            raise ConnectorError("Autotask zone lookup returned no url.")
        if not zone_url.endswith("/ATServicesRest/V1.0"):
            zone_url = f"{zone_url}/ATServicesRest/V1.0"
        return zone_url

    def _base_url(self) -> str:
        if self._zone_base:
            return self._zone_base
        host = (self.connection.api_host or "").strip().rstrip("/")
        if host:
            if host.startswith("http"):
                base = host
            else:
                base = f"https://{host}"
            if "/ATServicesRest/" not in base:
                base = f"{base}/ATServicesRest/V1.0"
            self._zone_base = base.rstrip("/")
            return self._zone_base
        self._zone_base = self._discover_zone_base()
        # Persist discovered host so later calls skip lookup.
        try:
            discovered_host = self._zone_base.replace("https://", "").replace("http://", "")
            discovered_host = discovered_host.split("/ATServicesRest/")[0]
            if discovered_host and discovered_host != (self.connection.api_host or "").strip():
                self.connection.api_host = discovered_host[:255]
                self.connection.save(update_fields=["api_host", "updated_at"])
        except Exception:
            logger.debug("Could not persist Autotask zone host", exc_info=True)
        return self._zone_base

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | list | None = None,
    ) -> Any:
        if circuit_is_open(self.connection):
            raise ConnectorError("Autotask connector circuit open — try again later.")
        url = f"{self._base_url()}{path}"
        headers = self._headers()
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            if method == "GET":
                response = http_get_json(url, headers=headers)
            elif method == "PATCH":
                response = http_patch_json(url, body=raw or b"{}", headers=headers)
            else:
                response = http_post_json(url, body=raw or b"{}", headers=headers)
        except ConnectorError:
            record_delivery_failure(self.connection)
            raise

        if response.status_code >= 400:
            record_delivery_failure(self.connection)
            detail = (response.text or "")[:500]
            raise ConnectorError(
                f"Autotask API error (HTTP {response.status_code}): {detail}"
            )
        record_delivery_success(self.connection)
        if response.status_code == 204 or not (response.text or "").strip():
            return {}
        return response.json()

    def ticket_url(self, external_id: str) -> str:
        host = (self.connection.api_host or "").strip().rstrip("/")
        if not host:
            return f"autotask://ticket/{external_id}"
        if not host.startswith("http"):
            host = f"https://{host}"
        return f"{host}/Mvc/ServiceDesk/TicketDetail.mvc?ticketId={external_id}"

    # ------------------------------------------------------------------ interface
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
        queue_id = board_external_id or self.connection.default_board_id
        if not queue_id:
            raise ConnectorError(
                "Autotask default queue ID (default_board_id) is required to create tickets."
            )
        payload: dict[str, Any] = {
            "companyID": int(company_external_id),
            "title": (summary or "Support request")[:255],
            "description": (description or summary or "Support request")[:8000],
            "queueID": int(queue_id),
        }
        if status_external_id:
            payload["status"] = int(status_external_id)
        if contact_external_id:
            payload["contactID"] = int(contact_external_id)

        data = self._request("POST", "/Tickets", body=payload)
        ext_id = str((data or {}).get("itemId") or (data or {}).get("id") or "")
        if not ext_id:
            raise ConnectorError("Autotask create ticket returned no itemId.")
        return PSATicketRef(
            external_id=ext_id,
            external_url=self.ticket_url(ext_id),
            raw=data if isinstance(data, dict) else {},
        )

    def update_status(self, external_ticket_id: str, status_external_id: str) -> None:
        self._request(
            "PATCH",
            "/Tickets",
            body={"id": int(external_ticket_id), "status": int(status_external_id)},
        )

    def add_note(
        self,
        external_ticket_id: str,
        text: str,
        *,
        internal: bool = False,
    ) -> PSANoteRef:
        # noteType 1 = Ticket Note; publish 1 = all users, 2 = internal only
        payload = {
            "ticketID": int(external_ticket_id),
            "title": "ResolveMeQ note",
            "description": (text or "")[:8000],
            "noteType": 1,
            "publish": 2 if internal else 1,
        }
        data = self._request("POST", "/TicketNotes", body=payload)
        return PSANoteRef(
            external_id=str((data or {}).get("itemId") or (data or {}).get("id") or ""),
            raw=data if isinstance(data, dict) else {},
        )

    def map_company(self, query: str = "") -> list[PSACompany]:
        q = (query or "").strip()
        if q:
            filt: list[dict[str, Any]] = [
                {"op": "contains", "field": "companyName", "value": q},
            ]
        else:
            filt = [{"op": "gte", "field": "id", "value": 0}]
        data = self._request("POST", "/Companies/query", body={"filter": filt})
        rows = (data or {}).get("items") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            rows = []
        return [
            PSACompany(
                external_id=str(row.get("id") or ""),
                name=str(row.get("companyName") or ""),
                identifier=str(row.get("companyNumber") or ""),
            )
            for row in rows
            if row.get("id") is not None
        ][:50]

    def map_contact(self, company_external_id: str, query: str = "") -> list[PSAContact]:
        filt: list[dict[str, Any]] = [
            {"op": "eq", "field": "companyID", "value": int(company_external_id)},
        ]
        q = (query or "").strip()
        if q:
            filt.append(
                {
                    "op": "or",
                    "items": [
                        {"op": "contains", "field": "firstName", "value": q},
                        {"op": "contains", "field": "lastName", "value": q},
                        {"op": "contains", "field": "emailAddress", "value": q},
                    ],
                }
            )
        data = self._request("POST", "/Contacts/query", body={"filter": filt})
        rows = (data or {}).get("items") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            rows = []
        out: list[PSAContact] = []
        for row in rows[:50]:
            if row.get("id") is None:
                continue
            name = f"{row.get('firstName') or ''} {row.get('lastName') or ''}".strip()
            out.append(
                PSAContact(
                    external_id=str(row["id"]),
                    name=name,
                    email=str(row.get("emailAddress") or ""),
                )
            )
        return out

    def verify_webhook(self, request) -> bool:
        expected = (self.connection.webhook_secret or "").strip()
        if not expected:
            return False
        provided = (
            request.headers.get("X-ResolveMeQ-PSA-Token")
            or request.GET.get("token")
            or request.headers.get("X-Autotask-Webhook-Token")
            or ""
        ).strip()
        if provided and constant_time_compare(provided, expected):
            return True
        sig = (request.headers.get("X-ResolveMeQ-Signature") or "").strip()
        if sig:
            digest = hmac.new(
                expected.encode("utf-8"),
                request.body or b"",
                hashlib.sha256,
            ).hexdigest()
            return constant_time_compare(sig, digest)
        return False

    def parse_webhook(self, request) -> PSAWebhookEvent:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid Autotask webhook JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("Autotask webhook payload must be an object")

        entity = payload.get("Entity") if isinstance(payload.get("Entity"), dict) else payload
        action = str(
            payload.get("Action")
            or payload.get("action")
            or payload.get("eventType")
            or payload.get("EventType")
            or ""
        ).lower()
        ticket_id = str(
            entity.get("id")
            or entity.get("ticketID")
            or entity.get("TicketID")
            or payload.get("id")
            or payload.get("ticketID")
            or ""
        )
        status_id = str(
            entity.get("status")
            or entity.get("statusID")
            or payload.get("status")
            or ""
        )
        note_text = str(
            entity.get("description")
            or entity.get("note")
            or payload.get("description")
            or ""
        )
        note_id = ""
        if note_text and ("note" in action or entity.get("noteType") is not None):
            note_id = str(entity.get("id") or payload.get("noteId") or "")

        if "note" in action:
            event_type = "ticket.note"
        elif action in {"created", "create", "added", "insert"}:
            event_type = "ticket.created"
        elif action in {"updated", "update", "edited", "modify"}:
            event_type = "ticket.updated"
        else:
            event_type = "unknown"

        idem = (
            str(payload.get("MessageId") or payload.get("Guid") or "")
            or f"{self.name}:{event_type}:{ticket_id}:{note_id}:{status_id}"
        )

        return PSAWebhookEvent(
            provider=self.name,
            event_type=event_type,
            external_ticket_id=ticket_id,
            status_external_id=status_id,
            status_name="",
            note_text=note_text if event_type == "ticket.note" else "",
            note_external_id=note_id if event_type == "ticket.note" else "",
            summary=str(entity.get("title") or entity.get("summary") or ""),
            idempotency_key=idem[:255],
            raw=payload,
        )
