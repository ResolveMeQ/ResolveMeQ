"""Authenticated API for per-team inbound email inbox settings."""

from __future__ import annotations

from django.conf import settings
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from email_intake.models import InboundEmailMessage, TeamEmailInbox
from integrations.connector_scoping import team_from_request


def _inbox_to_dict(inbox: TeamEmailInbox, *, include_webhook_secret: bool = False) -> dict:
    global_token = (getattr(settings, "POSTMARK_INBOUND_WEBHOOK_TOKEN", "") or "").strip()
    token = global_token or (inbox.webhook_token or "").strip()
    data = {
        "id": str(inbox.id),
        "inbound_local": inbox.inbound_local,
        "inbound_domain": inbox.resolved_inbound_domain,
        "inbound_address": inbox.inbound_address,
        "enabled": inbox.enabled,
        "sender_address": inbox.sender_address,
        "sender_display_name": inbox.sender_display_name,
        "allowlist_emails": inbox.allowlist_emails or [],
        "allowlist_domains": inbox.allowlist_domains or [],
        "require_spf_pass": inbox.require_spf_pass,
        "require_dkim_pass": inbox.require_dkim_pass,
        "max_spam_score": inbox.max_spam_score,
        "max_attachment_bytes": inbox.max_attachment_bytes,
        "webhook_path": "/api/email/inbound/postmark/",
        "updated_at": inbox.updated_at,
    }
    if include_webhook_secret and token:
        data["webhook_url"] = f"https://api.resolvemeq.net/api/email/inbound/postmark/?token={token}"
    return data


def _effective_webhook_token() -> str:
    return (getattr(settings, "POSTMARK_INBOUND_WEBHOOK_TOKEN", "") or "").strip()


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def email_inbox_status(request):
    team, err = team_from_request(request)
    if err:
        return err
    inbox = TeamEmailInbox.objects.filter(team=team).first()
    recent = []
    if inbox:
        recent = list(
            InboundEmailMessage.objects.filter(team=team)
            .order_by("-created_at")
            .values("disposition", "subject", "from_address", "created_at", "ticket_id")[:10]
        )
    from base.team_permissions import user_can_manage_integrations, user_is_team_owner

    show_secret = user_is_team_owner(request.user, team) or user_can_manage_integrations(
        request.user, team
    ) or getattr(request.user, "is_staff", False)
    return Response(
        {
            "configured": bool(inbox),
            "inbox": _inbox_to_dict(inbox, include_webhook_secret=show_secret) if inbox else None,
            "inbound_domain": (
                getattr(settings, "EMAIL_INBOUND_DOMAIN", "") or "inbound.resolvemeq.net"
            ),
            "recent_messages": recent,
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def email_inbox_configure(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can configure email intake.",
    )
    if err:
        return err

    inbound_local = (request.data.get("inbound_local") or "").strip().lower()
    if not inbound_local or not inbound_local.replace("-", "").isalnum():
        return Response(
            {"error": "inbound_local is required (letters, numbers, hyphen)."},
            status=400,
        )
    if TeamEmailInbox.objects.filter(inbound_local__iexact=inbound_local).exclude(team=team).exists():
        return Response({"error": "That inbound address is already taken."}, status=400)

    token = _effective_webhook_token()
    defaults = {
        "inbound_local": inbound_local[:64],
        "inbound_domain": (request.data.get("inbound_domain") or "").strip()[:253],
        "enabled": bool(request.data.get("enabled", True)),
        "sender_address": (request.data.get("sender_address") or "").strip()[:254],
        "sender_display_name": (request.data.get("sender_display_name") or "").strip()[:128],
        "allowlist_emails": request.data.get("allowlist_emails") or [],
        "allowlist_domains": request.data.get("allowlist_domains") or [],
        "require_spf_pass": bool(request.data.get("require_spf_pass", False)),
        "require_dkim_pass": bool(request.data.get("require_dkim_pass", False)),
        "max_spam_score": float(request.data.get("max_spam_score", 5.0) or 5.0),
    }
    if token:
        defaults["webhook_token"] = token

    inbox, _ = TeamEmailInbox.objects.update_or_create(team=team, defaults=defaults)
    return Response({"inbox": _inbox_to_dict(inbox, include_webhook_secret=True)}, status=201)


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def email_inbox_update(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can update email intake.",
    )
    if err:
        return err
    inbox = TeamEmailInbox.objects.filter(team=team).first()
    if not inbox:
        return Response({"error": "Email inbox is not configured."}, status=404)

    if "inbound_local" in request.data:
        local = (request.data.get("inbound_local") or "").strip().lower()
        if not local or not local.replace("-", "").isalnum():
            return Response({"error": "Invalid inbound_local."}, status=400)
        if (
            TeamEmailInbox.objects.filter(inbound_local__iexact=local)
            .exclude(pk=inbox.pk)
            .exists()
        ):
            return Response({"error": "That inbound address is already taken."}, status=400)
        inbox.inbound_local = local[:64]
    for key in ("inbound_domain", "sender_address", "sender_display_name"):
        if key in request.data:
            setattr(inbox, key, str(request.data.get(key) or "").strip())
    for key in ("enabled", "require_spf_pass", "require_dkim_pass"):
        if key in request.data:
            setattr(inbox, key, bool(request.data.get(key)))
    for key in ("allowlist_emails", "allowlist_domains"):
        if key in request.data:
            setattr(inbox, key, request.data.get(key) or [])
    if "max_spam_score" in request.data:
        inbox.max_spam_score = float(request.data.get("max_spam_score") or 5.0)
    token = _effective_webhook_token()
    if token:
        inbox.webhook_token = token
    inbox.save()
    return Response({"inbox": _inbox_to_dict(inbox, include_webhook_secret=True)})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def email_inbox_disable(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can disable email intake.",
    )
    if err:
        return err
    updated = TeamEmailInbox.objects.filter(team=team, enabled=True).update(enabled=False)
    return Response({"disabled": bool(updated)})
