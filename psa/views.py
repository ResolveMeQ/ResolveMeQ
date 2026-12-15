"""PSA connection management API + inbound webhook."""

from __future__ import annotations

import logging

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from integrations.channel_rate_limit import allow_channel_request, rate_limited_response
from integrations.connector_scoping import team_from_request
from psa.adapters import ADAPTERS, get_adapter
from psa.adapters.base import PSANotImplementedError
from psa.models import PSACompanyMapping, PSAConnection, PSAProvider, PSAStatusMapping, PSASyncLog
from psa.sync import apply_inbound_event

logger = logging.getLogger(__name__)


def _connection_to_dict(conn: PSAConnection) -> dict:
    return {
        "id": str(conn.id),
        "provider": conn.provider,
        "implemented": bool(
            getattr(ADAPTERS.get(conn.provider), "implemented", False)
        ),
        "api_host": conn.api_host,
        "codebase": conn.codebase,
        "company_id": conn.company_id,
        "default_board_id": conn.default_board_id,
        "has_public_key": bool(conn.public_key),
        "has_private_key": bool(conn.private_key),
        "has_client_id": bool(conn.client_id),
        "sync_tickets": conn.sync_tickets,
        "sync_notes": conn.sync_notes,
        "sync_status": conn.sync_status,
        "sync_on_create": conn.sync_on_create,
        "sync_on_escalate": conn.sync_on_escalate,
        "is_active": conn.is_active,
        "webhook_path": f"/api/psa/webhooks/{conn.provider}/",
        "updated_at": conn.updated_at,
    }


def _providers_metadata() -> list[dict]:
    out = []
    for key, cls in ADAPTERS.items():
        out.append(
            {
                "id": key,
                "label": dict(PSAProvider.choices).get(key, key),
                "implemented": bool(getattr(cls, "implemented", False)),
            }
        )
    return out


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def psa_status(request):
    team, err = team_from_request(request)
    if err:
        return err
    conn = (
        PSAConnection.objects.filter(resolvemeq_team=team, is_active=True)
        .order_by("-updated_at")
        .first()
    )
    mappings = []
    statuses = []
    if conn:
        mappings = [
            {
                "id": str(m.id),
                "client_team_id": str(m.client_team_id),
                "client_team_name": getattr(m.client_team, "name", ""),
                "psa_company_id": m.psa_company_id,
                "psa_company_name": m.psa_company_name,
            }
            for m in conn.company_mappings.select_related("client_team").all()
        ]
        statuses = [
            {
                "id": str(s.id),
                "resolvemeq_status": s.resolvemeq_status,
                "psa_status_id": s.psa_status_id,
                "psa_status_name": s.psa_status_name,
            }
            for s in conn.status_mappings.all()
        ]
    return Response(
        {
            "connected": bool(conn),
            "providers": _providers_metadata(),
            "connection": _connection_to_dict(conn) if conn else None,
            "company_mappings": mappings,
            "status_mappings": statuses,
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def psa_configure(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can configure PSA.",
    )
    if err:
        return err

    provider = (request.data.get("provider") or PSAProvider.CONNECTWISE).strip().lower()
    if provider not in ADAPTERS:
        return Response({"error": f"Unknown provider: {provider}"}, status=400)
    adapter_cls = ADAPTERS[provider]
    if not getattr(adapter_cls, "implemented", False):
        return Response(
            {
                "error": (
                    f"{provider} is registered but not implemented yet. "
                    "Supported: ConnectWise Manage, Autotask, NinjaOne."
                )
            },
            status=400,
        )

    api_host = (request.data.get("api_host") or "").strip()
    company_id = (request.data.get("company_id") or "").strip()
    public_key = (request.data.get("public_key") or "").strip()
    private_key = (request.data.get("private_key") or "").strip()
    client_id = (request.data.get("client_id") or "").strip()
    default_board_id = (request.data.get("default_board_id") or "").strip()

    if provider == PSAProvider.CONNECTWISE:
        if not api_host or not company_id or not public_key or not private_key or not client_id:
            return Response(
                {
                    "error": (
                        "api_host, company_id, public_key, private_key, and client_id "
                        "are required for ConnectWise."
                    )
                },
                status=400,
            )
    elif provider == PSAProvider.AUTOTASK:
        # api_host optional (zone auto-discover); company_id unused for auth
        if not public_key or not private_key or not client_id:
            return Response(
                {
                    "error": (
                        "Username (public_key), Secret (private_key), and "
                        "ApiIntegrationCode (client_id) are required for Autotask."
                    )
                },
                status=400,
            )
        if not default_board_id:
            return Response(
                {"error": "default_board_id (Autotask queue ID) is required."},
                status=400,
            )
    elif provider == PSAProvider.NINJAONE:
        if not client_id or not private_key:
            return Response(
                {
                    "error": (
                        "OAuth client_id and client_secret (private_key) are required "
                        "for NinjaOne."
                    )
                },
                status=400,
            )
        if not default_board_id:
            return Response(
                {"error": "default_board_id (NinjaOne ticketFormId) is required."},
                status=400,
            )
        if not api_host:
            api_host = "app.ninjaone.com"
    else:
        return Response({"error": f"Unsupported provider: {provider}"}, status=400)

    PSAConnection.objects.filter(resolvemeq_team=team, provider=provider, is_active=True).update(
        is_active=False
    )
    # Only one active PSA connection per team (unique constraint is per provider;
    # deactivate any other active providers so sync has a single destination).
    PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).exclude(
        provider=provider
    ).update(is_active=False)

    conn = PSAConnection.objects.create(
        resolvemeq_team=team,
        provider=provider,
        api_host=api_host[:255],
        codebase=(request.data.get("codebase") or "v4_6_release").strip()[:64],
        company_id=company_id[:64],
        public_key=public_key,
        private_key=private_key,
        client_id=client_id,
        default_board_id=default_board_id[:32],
        sync_tickets=bool(request.data.get("sync_tickets", True)),
        sync_notes=bool(request.data.get("sync_notes", True)),
        sync_status=bool(request.data.get("sync_status", True)),
        sync_on_create=bool(request.data.get("sync_on_create", True)),
        sync_on_escalate=bool(request.data.get("sync_on_escalate", True)),
        installed_by=request.user,
        is_active=True,
    )
    return Response({"connection": _connection_to_dict(conn)}, status=201)


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def psa_update(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can update PSA.",
    )
    if err:
        return err
    conn = PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).first()
    if not conn:
        return Response({"error": "PSA is not connected."}, status=404)

    fields = {}
    for key in (
        "api_host",
        "codebase",
        "company_id",
        "default_board_id",
    ):
        if key in request.data:
            fields[key] = str(request.data.get(key) or "").strip()
    for key in ("public_key", "private_key", "client_id"):
        if key in request.data and str(request.data.get(key) or "").strip():
            fields[key] = str(request.data.get(key)).strip()
    for key in (
        "sync_tickets",
        "sync_notes",
        "sync_status",
        "sync_on_create",
        "sync_on_escalate",
    ):
        if key in request.data:
            fields[key] = bool(request.data.get(key))
    for k, v in fields.items():
        setattr(conn, k, v)
    conn.save()
    return Response({"connection": _connection_to_dict(conn)})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def psa_disconnect(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can disconnect PSA.",
    )
    if err:
        return err
    updated = PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).update(
        is_active=False
    )
    return Response({"disconnected": bool(updated)})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def psa_map_company(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can map PSA companies.",
    )
    if err:
        return err
    conn = PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).first()
    if not conn:
        return Response({"error": "PSA is not connected."}, status=404)

    client_team_id = request.data.get("client_team_id")
    psa_company_id = str(request.data.get("psa_company_id") or "").strip()
    psa_company_name = str(request.data.get("psa_company_name") or "").strip()
    if not client_team_id or not psa_company_id:
        return Response({"error": "client_team_id and psa_company_id are required."}, status=400)

    from base.models import Team

    client = Team.objects.filter(id=client_team_id).first()
    if not client:
        return Response({"error": "client team not found"}, status=404)
    # Allow mapping hub itself or its msp_clients
    if client.id != team.id and getattr(client, "msp_parent_id", None) != team.id:
        return Response({"error": "client team is not linked to this workspace"}, status=400)

    mapping, _ = PSACompanyMapping.objects.update_or_create(
        connection=conn,
        client_team=client,
        defaults={
            "psa_company_id": psa_company_id[:64],
            "psa_company_name": psa_company_name[:255],
        },
    )
    return Response(
        {
            "mapping": {
                "id": str(mapping.id),
                "client_team_id": str(mapping.client_team_id),
                "psa_company_id": mapping.psa_company_id,
                "psa_company_name": mapping.psa_company_name,
            }
        },
        status=201,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def psa_map_status(request):
    team, err = team_from_request(
        request,
        require_owner=True,
        owner_detail="Only the workspace owner can map PSA statuses.",
    )
    if err:
        return err
    conn = PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).first()
    if not conn:
        return Response({"error": "PSA is not connected."}, status=404)

    resolvemeq_status = str(request.data.get("resolvemeq_status") or "").strip()
    psa_status_id = str(request.data.get("psa_status_id") or "").strip()
    psa_status_name = str(request.data.get("psa_status_name") or "").strip()
    if not resolvemeq_status or not psa_status_id:
        return Response(
            {"error": "resolvemeq_status and psa_status_id are required."}, status=400
        )

    mapping, _ = PSAStatusMapping.objects.update_or_create(
        connection=conn,
        resolvemeq_status=resolvemeq_status[:50],
        defaults={
            "psa_status_id": psa_status_id[:64],
            "psa_status_name": psa_status_name[:128],
        },
    )
    return Response(
        {
            "mapping": {
                "id": str(mapping.id),
                "resolvemeq_status": mapping.resolvemeq_status,
                "psa_status_id": mapping.psa_status_id,
                "psa_status_name": mapping.psa_status_name,
            }
        },
        status=201,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def psa_search_companies(request):
    team, err = team_from_request(request)
    if err:
        return err
    conn = PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).first()
    if not conn:
        return Response({"error": "PSA is not connected."}, status=404)
    try:
        adapter = get_adapter(conn.provider, conn)
        companies = adapter.map_company(request.GET.get("q") or "")
    except PSANotImplementedError as exc:
        return Response({"error": str(exc)}, status=501)
    except Exception as exc:
        return Response({"error": str(exc)}, status=502)
    return Response(
        {
            "companies": [
                {"id": c.external_id, "name": c.name, "identifier": c.identifier}
                for c in companies
            ]
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def psa_sync_logs(request):
    team, err = team_from_request(request)
    if err:
        return err
    conn = PSAConnection.objects.filter(resolvemeq_team=team, is_active=True).first()
    if not conn:
        return Response({"logs": []})
    logs = conn.sync_logs.order_by("-created_at")[:50]
    return Response(
        {
            "logs": [
                {
                    "id": str(log.id),
                    "direction": log.direction,
                    "action": log.action,
                    "status": log.status,
                    "detail": log.detail,
                    "ticket_id": log.ticket_id,
                    "created_at": log.created_at,
                }
                for log in logs
            ]
        }
    )


@csrf_exempt
@require_POST
def psa_inbound_webhook(request, provider: str):
    provider = (provider or "").strip().lower()
    if provider not in ADAPTERS:
        return JsonResponse({"ok": False, "error": "unknown_provider"}, status=404)

    # Resolve connection by optional team query or first active for provider
    team_id = (request.GET.get("team") or "").strip()
    qs = PSAConnection.objects.filter(provider=provider, is_active=True)
    if team_id:
        qs = qs.filter(resolvemeq_team_id=team_id)
    conn = qs.order_by("-updated_at").first()
    if not conn:
        return JsonResponse({"ok": False, "error": "no_connection"}, status=404)

    adapter = get_adapter(provider, conn)
    try:
        if not adapter.verify_webhook(request):
            return HttpResponse(status=401)
    except PSANotImplementedError:
        return JsonResponse({"ok": False, "error": "unimplemented"}, status=501)

    bucket = str(conn.id)[:32]
    if not allow_channel_request(channel=f"psa_{provider}", bucket=bucket):
        return rate_limited_response()

    try:
        event = adapter.parse_webhook(request)
    except ValueError as exc:
        logger.warning("psa_webhook_parse_error provider=%s err=%s", provider, exc)
        return JsonResponse({"ok": False, "error": "bad_payload"}, status=400)

    result = apply_inbound_event(conn, event)
    return JsonResponse(result, status=200)
