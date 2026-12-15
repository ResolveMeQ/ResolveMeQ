"""NinjaOne ticketing adapter (RMM + built-in PSA ticketing).

Uses OAuth2 client-credentials against the Public API, then the /v2/ticketing/*
endpoints for create/status/notes and /v2/organizations for company mapping.

Inbound CONDITION activity webhooks (TRIGGERED/RESET) create or resolve
ResolveMeQ tickets keyed by seriesUid (see psa.sync alert handlers).

Credential field mapping on PSAConnection:
- api_host    → regional API base (default app.ninjaone.com)
- client_id   → OAuth client_id
- private_key → OAuth client_secret
- public_key  → optional space-separated OAuth scopes (blank = app defaults)
- default_board_id → ticketFormId required to create tickets
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any, Optional
from urllib.parse import urlencode

from django.core.cache import cache
from django.utils.crypto import constant_time_compare

from integrations.connectors.base import (
    ConnectorError,
    circuit_is_open,
    http_get_json,
    http_post_json,
    http_put_json,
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

DEFAULT_API_HOST = "app.ninjaone.com"
TOKEN_CACHE_PREFIX = "ninjaone:oauth:"


class NinjaOneAdapter(PSAAdapter):
    name = "ninjaone"
    implemented = True

    def __init__(self, connection):
        self.connection = connection

    # ------------------------------------------------------------------ auth / HTTP
    def _api_origin(self) -> str:
        host = (self.connection.api_host or DEFAULT_API_HOST).strip().rstrip("/")
        if host.startswith("http"):
            return host
        return f"https://{host}"

    def _token_url(self) -> str:
        return f"{self._api_origin()}/ws/oauth/token"

    def _base_url(self) -> str:
        return f"{self._api_origin()}/api/v2"

    def _oauth_client_id(self) -> str:
        return (self.connection.client_id or "").strip()

    def _oauth_client_secret(self) -> str:
        return (self.connection.private_key or "").strip()

    def _oauth_scope(self) -> str:
        return (self.connection.public_key or "").strip()

    def _cache_key(self) -> str:
        return f"{TOKEN_CACHE_PREFIX}{self.connection.pk}"

    def _fetch_access_token(self) -> str:
        client_id = self._oauth_client_id()
        client_secret = self._oauth_client_secret()
        if not client_id or not client_secret:
            raise ConnectorError(
                "NinjaOne requires OAuth client_id and client_secret "
                "(stored as client_id + private_key)."
            )
        body = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
        scope = self._oauth_scope()
        if scope:
            body["scope"] = scope
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        raw = urlencode(body).encode("utf-8")
        try:
            response = http_post_json(self._token_url(), body=raw, headers=headers)
        except ConnectorError:
            record_delivery_failure(self.connection)
            raise
        if response.status_code >= 400:
            record_delivery_failure(self.connection)
            detail = (response.text or "")[:400]
            raise ConnectorError(
                f"NinjaOne OAuth failed (HTTP {response.status_code}): {detail}"
            )
        data = response.json() if response.content else {}
        token = str((data or {}).get("access_token") or "").strip()
        if not token:
            raise ConnectorError("NinjaOne OAuth response missing access_token.")
        expires_in = int((data or {}).get("expires_in") or 3600)
        # Refresh a minute early.
        cache.set(self._cache_key(), token, timeout=max(60, expires_in - 60))
        record_delivery_success(self.connection)
        return token

    def _access_token(self) -> str:
        cached = cache.get(self._cache_key())
        if cached:
            return str(cached)
        return self._fetch_access_token()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict | list | None = None,
        retried: bool = False,
    ) -> Any:
        if circuit_is_open(self.connection):
            raise ConnectorError("NinjaOne connector circuit open — try again later.")
        url = f"{self._base_url()}{path}"
        headers = self._headers()
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            if method == "GET":
                response = http_get_json(url, headers=headers)
            elif method == "PUT":
                response = http_put_json(url, body=raw or b"{}", headers=headers)
            else:
                response = http_post_json(url, body=raw or b"{}", headers=headers)
        except ConnectorError:
            record_delivery_failure(self.connection)
            raise

        if response.status_code == 401 and not retried:
            cache.delete(self._cache_key())
            return self._request(method, path, body=body, retried=True)

        if response.status_code >= 400:
            record_delivery_failure(self.connection)
            detail = (response.text or "")[:500]
            raise ConnectorError(
                f"NinjaOne API error (HTTP {response.status_code}): {detail}"
            )
        record_delivery_success(self.connection)
        if response.status_code == 204 or not (response.text or "").strip():
            return {}
        return response.json()

    def ticket_url(self, external_id: str) -> str:
        return f"{self._api_origin()}/#/ticketing/ticket/{external_id}"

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
        form_id = board_external_id or self.connection.default_board_id
        if not form_id:
            raise ConnectorError(
                "NinjaOne ticketFormId (default_board_id) is required to create tickets."
            )
        payload: dict[str, Any] = {
            "clientId": int(company_external_id),
            "ticketFormId": int(form_id),
            "subject": (summary or "Support request")[:200],
            "description": {
                "public": True,
                "body": (description or summary or "Support request")[:8000],
            },
            "status": str(status_external_id or "1000"),
            "type": "INCIDENT",
        }
        if contact_external_id:
            # NinjaOne ticket create uses requesterUid for end users; numeric contacts
            # are not always accepted — only pass uid-like strings.
            contact = str(contact_external_id).strip()
            if contact and not contact.isdigit():
                payload["requesterUid"] = contact

        data = self._request("POST", "/ticketing/ticket", body=payload)
        ext_id = str((data or {}).get("id") or "")
        if not ext_id:
            raise ConnectorError("NinjaOne create ticket returned no id.")
        return PSATicketRef(
            external_id=ext_id,
            external_url=self.ticket_url(ext_id),
            raw=data if isinstance(data, dict) else {},
        )

    def update_status(self, external_ticket_id: str, status_external_id: str) -> None:
        self._request(
            "PUT",
            f"/ticketing/ticket/{int(external_ticket_id)}",
            body={"status": str(status_external_id)},
        )

    def add_note(
        self,
        external_ticket_id: str,
        text: str,
        *,
        internal: bool = False,
    ) -> PSANoteRef:
        payload = {
            "public": not bool(internal),
            "body": (text or "")[:8000],
            "htmlBody": None,
            "timeTracked": 0,
            "duplicateInIncidents": False,
        }
        data = self._request(
            "POST",
            f"/ticketing/ticket/{int(external_ticket_id)}/comment",
            body=payload,
        )
        return PSANoteRef(
            external_id=str((data or {}).get("id") or f"note-{int(time.time())}"),
            raw=data if isinstance(data, dict) else {},
        )

    def map_company(self, query: str = "") -> list[PSACompany]:
        data = self._request("GET", "/organizations")
        rows = data if isinstance(data, list) else (data or {}).get("items") or []
        if not isinstance(rows, list):
            rows = []
        q = (query or "").strip().lower()
        out: list[PSACompany] = []
        for row in rows:
            if row.get("id") is None:
                continue
            name = str(row.get("name") or "")
            if q and q not in name.lower():
                continue
            out.append(
                PSACompany(
                    external_id=str(row["id"]),
                    name=name,
                    identifier=str(row.get("id") or ""),
                )
            )
            if len(out) >= 50:
                break
        return out

    def map_contact(self, company_external_id: str, query: str = "") -> list[PSAContact]:
        # Prefer organization end users / contacts when available.
        path = f"/organization/{int(company_external_id)}/end-users"
        try:
            data = self._request("GET", path)
        except ConnectorError:
            data = self._request("GET", "/ticketing/contact/contacts")
        rows = data if isinstance(data, list) else (data or {}).get("items") or []
        if not isinstance(rows, list):
            rows = []
        q = (query or "").strip().lower()
        out: list[PSAContact] = []
        for row in rows:
            uid = row.get("uid") or row.get("id")
            if uid is None:
                continue
            # If listing global contacts, filter by organization when present.
            org_id = row.get("organizationId") or row.get("clientId")
            if org_id is not None and str(org_id) != str(company_external_id):
                continue
            name = (
                f"{row.get('firstName') or ''} {row.get('lastName') or ''}".strip()
                or str(row.get("name") or "")
            )
            email = str(row.get("email") or row.get("emailAddress") or "")
            hay = f"{name} {email}".lower()
            if q and q not in hay:
                continue
            out.append(
                PSAContact(
                    external_id=str(uid),
                    name=name,
                    email=email,
                )
            )
            if len(out) >= 50:
                break
        return out

    def verify_webhook(self, request) -> bool:
        expected = (self.connection.webhook_secret or "").strip()
        if not expected:
            return False
        provided = (
            request.headers.get("X-ResolveMeQ-PSA-Token")
            or request.GET.get("token")
            or request.headers.get("X-NinjaOne-Webhook-Token")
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
            raise ValueError(f"Invalid NinjaOne webhook JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("NinjaOne webhook payload must be an object")

        # RMM activity webhook (CONDITION TRIGGERED/RESET) — distinct from ticketing.
        activity_type = str(payload.get("activityType") or "").upper()
        status_code = str(payload.get("statusCode") or "").upper()
        if activity_type == "CONDITION" and status_code in {"TRIGGERED", "RESET"}:
            return self._parse_condition_activity(payload, status_code)

        entity = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        action = str(
            payload.get("type")
            or payload.get("eventType")
            or payload.get("action")
            or ""
        ).lower()
        ticket_id = str(
            entity.get("id")
            or entity.get("ticketId")
            or payload.get("ticketId")
            or payload.get("id")
            or ""
        )
        status = entity.get("status")
        if isinstance(status, dict):
            status_id = str(status.get("statusId") or status.get("id") or "")
            status_name = str(status.get("displayName") or status.get("name") or "")
        else:
            status_id = str(status or "")
            status_name = ""

        note_text = ""
        note_id = ""
        if "comment" in action or "note" in action:
            note_text = str(
                entity.get("body")
                or entity.get("description")
                or entity.get("publicMessage")
                or ""
            )
            note_id = str(entity.get("id") or payload.get("commentId") or "")

        if "comment" in action or "note" in action:
            event_type = "ticket.note"
        elif any(x in action for x in ("created", "create", "ticket.create")):
            event_type = "ticket.created"
        elif any(x in action for x in ("updated", "update", "ticket.update", "status")):
            event_type = "ticket.updated"
        else:
            event_type = "unknown"

        idem = (
            str(payload.get("messageId") or payload.get("id") or "")
            or f"{self.name}:{event_type}:{ticket_id}:{note_id}:{status_id}"
        )

        return PSAWebhookEvent(
            provider=self.name,
            event_type=event_type,
            external_ticket_id=ticket_id,
            status_external_id=status_id,
            status_name=status_name,
            note_text=note_text if event_type == "ticket.note" else "",
            note_external_id=note_id if event_type == "ticket.note" else "",
            summary=str(entity.get("subject") or entity.get("title") or ""),
            idempotency_key=idem[:255],
            raw=payload,
        )

    def _parse_condition_activity(self, payload: dict, status_code: str) -> PSAWebhookEvent:
        series_uid = str(payload.get("seriesUid") or "").strip()
        device_id = str(payload.get("deviceId") or "").strip()
        device = payload.get("device") if isinstance(payload.get("device"), dict) else {}
        organization = (
            payload.get("organization")
            if isinstance(payload.get("organization"), dict)
            else {}
        )
        org_id = str(
            organization.get("id")
            or device.get("organizationId")
            or payload.get("organizationId")
            or ""
        ).strip()
        params: dict = {}
        data = payload.get("data")
        if isinstance(data, dict):
            msg = data.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("params"), dict):
                params = msg["params"]
        device_name = str(
            device.get("displayName")
            or device.get("systemName")
            or params.get("nodeDisplayName")
            or ""
        ).strip()
        source_name = str(payload.get("sourceName") or "").strip()
        message = str(payload.get("message") or "").strip()
        subject = str(payload.get("subject") or source_name or "NinjaOne condition").strip()
        summary = f"NinjaOne: {subject}"
        if device_name:
            summary = f"{summary} ({device_name})"
        event_type = "alert.triggered" if status_code == "TRIGGERED" else "alert.reset"
        activity_id = str(payload.get("id") or "")
        idem = (
            f"{self.name}:{event_type}:{series_uid or activity_id}:{activity_id}"
        )
        return PSAWebhookEvent(
            provider=self.name,
            event_type=event_type,
            external_ticket_id="",  # alerts are keyed by series_uid, not PSA tickets
            summary=summary[:200],
            note_text=message,
            idempotency_key=idem[:255],
            series_uid=series_uid,
            organization_external_id=org_id,
            device_external_id=device_id,
            device_name=device_name,
            severity=str(payload.get("severity") or "").strip(),
            raw=payload,
        )
