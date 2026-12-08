"""ConnectWise Manage REST API adapter (Phase 5 first PSA implementation)."""

from __future__ import annotations

import base64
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


class ConnectWiseAdapter(PSAAdapter):
    name = "connectwise"
    implemented = True

    def __init__(self, connection):
        self.connection = connection

    # ------------------------------------------------------------------ auth / HTTP
    def _base_url(self) -> str:
        host = (self.connection.api_host or "").strip().rstrip("/")
        if host.startswith("http"):
            base = host
        else:
            base = f"https://{host}"
        codebase = (self.connection.codebase or "v4_6_release").strip().strip("/")
        return f"{base}/{codebase}/apis/3.0"

    def _headers(self) -> dict[str, str]:
        company = (self.connection.company_id or "").strip()
        public = (self.connection.public_key or "").strip()
        private = (self.connection.private_key or "").strip()
        client_id = (self.connection.client_id or "").strip()
        token = base64.b64encode(f"{company}+{public}:{private}".encode("utf-8")).decode("ascii")
        return {
            "Authorization": f"Basic {token}",
            "clientId": client_id,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        params: str = "",
    ) -> Any:
        if circuit_is_open(self.connection):
            raise ConnectorError("ConnectWise connector circuit open — try again later.")
        url = f"{self._base_url()}{path}"
        if params:
            url = f"{url}?{params}"
        headers = self._headers()
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            if method == "GET":
                response = http_get_json(url, headers=headers)
            elif method == "PATCH":
                response = http_patch_json(url, body=raw or b"[]", headers=headers)
            else:
                response = http_post_json(url, body=raw or b"{}", headers=headers)
        except ConnectorError:
            record_delivery_failure(self.connection)
            raise

        if response.status_code >= 400:
            record_delivery_failure(self.connection)
            detail = (response.text or "")[:500]
            raise ConnectorError(
                f"ConnectWise API error (HTTP {response.status_code}): {detail}"
            )
        record_delivery_success(self.connection)
        if response.status_code == 204 or not (response.text or "").strip():
            return {}
        return response.json()

    def ticket_url(self, external_id: str) -> str:
        host = (self.connection.api_host or "").strip().rstrip("/")
        if not host.startswith("http"):
            host = f"https://{host}"
        # Deep link shape varies by tenant; store API-relative reference.
        return f"{host}/#/service/tickets/{external_id}"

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
        board_id = board_external_id or self.connection.default_board_id
        if not board_id:
            raise ConnectorError("ConnectWise default_board_id is required to create tickets.")
        payload: dict[str, Any] = {
            "summary": (summary or "Support request")[:100],
            "company": {"id": int(company_external_id)},
            "board": {"id": int(board_id)},
        }
        if description:
            payload["initialDescription"] = description[:4000]
        if status_external_id:
            payload["status"] = {"id": int(status_external_id)}
        if contact_external_id:
            payload["contact"] = {"id": int(contact_external_id)}

        data = self._request("POST", "/service/tickets", body=payload)
        ext_id = str(data.get("id") or "")
        if not ext_id:
            raise ConnectorError("ConnectWise create ticket returned no id.")
        return PSATicketRef(
            external_id=ext_id,
            external_url=self.ticket_url(ext_id),
            raw=data if isinstance(data, dict) else {},
        )

    def update_status(self, external_ticket_id: str, status_external_id: str) -> None:
        patch = [
            {
                "op": "replace",
                "path": "status",
                "value": {"id": int(status_external_id)},
            }
        ]
        self._request(
            "PATCH",
            f"/service/tickets/{int(external_ticket_id)}",
            body=patch,
        )

    def add_note(
        self,
        external_ticket_id: str,
        text: str,
        *,
        internal: bool = False,
    ) -> PSANoteRef:
        payload = {
            "text": (text or "")[:4000],
            "detailDescriptionFlag": not internal,
            "internalAnalysisFlag": bool(internal),
            "resolutionFlag": False,
        }
        data = self._request(
            "POST",
            f"/service/tickets/{int(external_ticket_id)}/notes",
            body=payload,
        )
        return PSANoteRef(
            external_id=str(data.get("id") or ""),
            raw=data if isinstance(data, dict) else {},
        )

    def map_company(self, query: str = "") -> list[PSACompany]:
        q = (query or "").strip().replace('"', "")
        if q:
            cond = f'(name contains "{q}" or identifier contains "{q}")'
            params = f"conditions={quote(cond)}&pageSize=50"
        else:
            params = "pageSize=50"
        data = self._request("GET", "/company/companies", params=params)
        rows = data if isinstance(data, list) else []
        return [
            PSACompany(
                external_id=str(row.get("id") or ""),
                name=str(row.get("name") or ""),
                identifier=str(row.get("identifier") or ""),
            )
            for row in rows
            if row.get("id") is not None
        ]

    def map_contact(self, company_external_id: str, query: str = "") -> list[PSAContact]:
        parts = [f'company/id={int(company_external_id)}']
        q = (query or "").strip().replace('"', "")
        if q:
            parts.append(f'(firstName contains "{q}" or lastName contains "{q}" or communicationItems/value contains "{q}")')
        cond = " and ".join(parts)
        params = f"conditions={quote(cond)}&pageSize=50"
        data = self._request("GET", "/company/contacts", params=params)
        rows = data if isinstance(data, list) else []
        out: list[PSAContact] = []
        for row in rows:
            if row.get("id") is None:
                continue
            email = ""
            for item in row.get("communicationItems") or []:
                if str(item.get("communicationType") or "").lower() == "email":
                    email = str(item.get("value") or "")
                    break
            name = f"{row.get('firstName') or ''} {row.get('lastName') or ''}".strip()
            out.append(
                PSAContact(
                    external_id=str(row["id"]),
                    name=name,
                    email=email,
                )
            )
        return out

    def verify_webhook(self, request) -> bool:
        """
        ConnectWise callbacks can be secured with a shared callback token we store
        on the connection. Prefer header/query token; HMAC optional when secret set.
        """
        expected = (self.connection.webhook_secret or "").strip()
        if not expected:
            # Fail closed when no secret configured.
            return False
        provided = (
            request.headers.get("X-ResolveMeQ-PSA-Token")
            or request.GET.get("token")
            or request.headers.get("X-CW-Callback-Token")
            or ""
        ).strip()
        if provided and constant_time_compare(provided, expected):
            return True
        # Optional HMAC of raw body (custom gateway in front of CW callbacks)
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
            raise ValueError(f"Invalid ConnectWise webhook JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("ConnectWise webhook payload must be an object")

        # CW callback shapes vary; support common Action + ID fields and nested Entity.
        entity = payload.get("Entity") if isinstance(payload.get("Entity"), dict) else payload
        action = str(
            payload.get("Action")
            or payload.get("action")
            or payload.get("Type")
            or ""
        ).lower()
        ticket_id = str(
            entity.get("id")
            or entity.get("ID")
            or entity.get("ticketId")
            or payload.get("ID")
            or payload.get("id")
            or ""
        )
        status = entity.get("status") if isinstance(entity.get("status"), dict) else {}
        note_text = str(entity.get("text") or entity.get("note") or payload.get("text") or "")
        note_id = str(entity.get("noteId") or entity.get("id") or "") if note_text else ""

        if "note" in action:
            event_type = "ticket.note"
        elif action in {"added", "created", "create"}:
            event_type = "ticket.created"
        elif action in {"updated", "update", "edited"}:
            event_type = "ticket.updated"
        else:
            event_type = "unknown"

        idem = (
            str(payload.get("CallbackEntryId") or payload.get("MessageId") or "")
            or f"{self.name}:{event_type}:{ticket_id}:{note_id}:{status.get('id') or ''}"
        )

        return PSAWebhookEvent(
            provider=self.name,
            event_type=event_type,
            external_ticket_id=ticket_id,
            status_external_id=str(status.get("id") or ""),
            status_name=str(status.get("name") or ""),
            note_text=note_text,
            note_external_id=note_id if note_text else "",
            summary=str(entity.get("summary") or ""),
            idempotency_key=idem[:255],
            raw=payload,
        )
