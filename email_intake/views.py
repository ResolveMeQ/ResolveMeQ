"""Provider inbound email webhooks."""

from __future__ import annotations

import logging

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from email_intake.adapters import get_adapter
from email_intake.processing import process_inbound_email
from integrations.channel_rate_limit import allow_channel_request, rate_limited_response

logger = logging.getLogger(__name__)


def _webhook_token_from_request(request) -> str:
    return (
        request.GET.get("token")
        or request.headers.get("X-ResolveMeQ-Token")
        or ""
    ).strip()


@csrf_exempt
@require_POST
def postmark_inbound_webhook(request):
    """POST /api/email/inbound/postmark/ — Postmark inbound parse webhook."""
    return _handle_inbound(request, provider="postmark")


@csrf_exempt
@require_POST
def mailgun_inbound_webhook(request):
    """POST /api/email/inbound/mailgun/ — Mailgun route webhook."""
    return _handle_inbound(request, provider="mailgun")


def _handle_inbound(request, *, provider: str):
    try:
        adapter = get_adapter(provider)
    except ValueError:
        return JsonResponse({"ok": False, "error": "unknown_provider"}, status=404)

    if not adapter.authenticate(request):
        return HttpResponse(status=401)

    bucket = _webhook_token_from_request(request)[:32] or request.META.get(
        "REMOTE_ADDR", "unknown"
    )
    if not allow_channel_request(channel=f"email_{provider}", bucket=bucket):
        return rate_limited_response()

    try:
        parsed = adapter.parse(request)
    except ValueError as exc:
        logger.warning("email_inbound_parse_error provider=%s err=%s", provider, exc)
        return JsonResponse({"ok": False, "error": "bad_payload"}, status=400)

    result = process_inbound_email(
        parsed,
        webhook_token=_webhook_token_from_request(request),
    )
    # Always 200 for business rejects so Postmark/Mailgun stop retrying;
    # auth failures already returned 401 above.
    return JsonResponse(
        {
            "ok": result.disposition == "accepted",
            "disposition": result.disposition,
            "reason": result.reason,
            "ticket_id": result.ticket_id,
        },
        status=200,
    )
