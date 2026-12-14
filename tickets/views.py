from django.shortcuts import render, get_object_or_404
from django.db.models import Count, Avg, F, ExpressionWrapper, DurationField, Q, Case, When, IntegerField
from django.db.models.functions import TruncWeek
from django.utils import timezone
from django.utils.text import get_valid_filename
from rest_framework.decorators import api_view, permission_classes, parser_classes, throttle_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework.throttling import UserRateThrottle, ScopedRateThrottle
from celery.result import AsyncResult
from celery.exceptions import OperationalError
from .models import Ticket, TicketInteraction, ActionHistory, TicketResolution
from .scoping import (
    active_team_id_for_user,
    escalation_queue_queryset_for_user,
    explicit_team_id_from_request,
    tickets_queryset_for_request,
    tickets_queryset_for_user,
    user_belongs_to_team,
    user_can_access_ticket,
    _platform_agent_has_ticket_access,
    user_can_assign_agent,
)
from .tasks import process_ticket_with_agent
from .services import compose_issue_type, create_ticket_with_reporter
from .user_email_notify import (
    dispatch_ticket_assigned_email,
    dispatch_ticket_status_emails,
    dispatch_ticket_comment_email,
    dispatch_ticket_claimed_email,
    escalation_sla_eta_text,
)
from .serializers import TicketSerializer, TicketInteractionSerializer
from .outcome_helpers import apply_escalated_timestamp
from .escalation_copy import (
    derive_escalation_priority,
    compute_sla_due_at,
    build_escalation_message,
    REQUEST_REASON_LABEL,
)
from .feedback_prompts import build_feedback_prompts
from .cache_decorators import cache_api_response, no_cache
import logging
import os
from django.conf import settings
from base.agent_http import get_agent_service_headers
from base.agent_usage import (
    get_billing_user_for_ticket,
    refund_agent_operation,
    try_consume_agent_operation,
)
from base.models import User, InAppNotification
from base.permissions import IsAuthenticatedOrAgent
from rest_framework import status
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from django.core.files.storage import default_storage
from django.http import QueryDict
from pathlib import Path
import uuid

logger = logging.getLogger(__name__)

_SCREENSHOT_MAX_BYTES = 5 * 1024 * 1024
_ALLOWED_IMAGE_CT = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_ALLOWED_IMAGE_EXT = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _magic_bytes_valid(head: bytes) -> bool:
    """True if bytes look like JPEG/PNG/GIF/WebP (content sniffing, not only Content-Type)."""
    if len(head) < 12:
        return False
    if head[:3] == b"\xff\xd8\xff":
        return True
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return False


def _screenshot_upload_error(uploaded) -> str | None:
    if uploaded.size > _SCREENSHOT_MAX_BYTES:
        return "Screenshot too large (max 5 MB)."
    ct = (getattr(uploaded, "content_type", None) or "").split(";")[0].strip().lower()
    if ct and ct not in _ALLOWED_IMAGE_CT:
        return "Use a JPEG, PNG, GIF, or WebP image."
    head = uploaded.read(32)
    uploaded.seek(0)
    if not _magic_bytes_valid(head):
        return "File content is not a supported image (JPEG, PNG, GIF, or WebP)."
    return None


def _store_screenshot_upload(request, uploaded_file) -> tuple[str, str]:
    """
    Save an image before the Ticket row exists. Returns (relative_storage_path, absolute_url).
    Uses ticket_pending/ so the agent task (queued on create) always sees a stable screenshot URL.
    """
    from resolvemeq.media_dirs import ensure_media_subdirectories

    ensure_media_subdirectories()
    ext = Path(uploaded_file.name).suffix.lower()
    if ext not in _ALLOWED_IMAGE_EXT:
        ext = ".jpg"
    rel = default_storage.save(
        f"ticket_pending/{uuid.uuid4().hex}{ext}",
        uploaded_file,
    )
    from resolvemeq.media_dirs import absolute_media_url

    abs_url = absolute_media_url(rel, request)
    return rel, abs_url


def _solution_preview_from_agent_response(agent_response, max_len=400):
    """Short text from agent_response for search hints (no raw JSON dump)."""
    if not agent_response or not isinstance(agent_response, dict):
        return None
    parts = []
    sol = agent_response.get("solution")
    if isinstance(sol, dict):
        for key in ("steps", "immediate_actions"):
            steps = sol.get(key)
            if isinstance(steps, list):
                parts.extend(str(s) for s in steps[:6] if s)
    elif isinstance(sol, list):
        parts.extend(str(s) for s in sol[:6] if s)
    text = " ".join(parts) if parts else ""
    if not text:
        reasoning = agent_response.get("reasoning")
        if isinstance(reasoning, str) and reasoning.strip():
            text = reasoning.strip()
    if not text:
        return None
    if len(text) > max_len:
        text = text[: max_len - 1].rsplit(" ", 1)[0] + "…"
    return text


def _ticket_community_search_hint(ticket, description_max=240):
    """Privacy-safe search hit: no requester identity, not openable as a full ticket."""
    desc = ticket.description or ""
    preview = desc[:description_max]
    if len(desc) > description_max:
        preview = preview.rsplit(" ", 1)[0] + "…"
    return {
        "ticket_id": ticket.ticket_id,
        "issue_type": ticket.issue_type,
        "category": ticket.category,
        "status": ticket.status,
        "description_preview": preview or None,
        "solution_preview": _solution_preview_from_agent_response(ticket.agent_response),
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
        "search_source": "community_resolved",
    }


def _tickets_for_user(request):
    """Tickets visible in list/search/analytics.

    An explicit team_id is honored only after membership is checked. Without one,
    visibility stays on the stored active team.
    """
    explicit = explicit_team_id_from_request(request)
    if explicit:
        if not user_belongs_to_team(request.user, explicit):
            raise PermissionDenied("You are not a member of this workspace.")
        return tickets_queryset_for_user(request.user, team_id=explicit)
    return tickets_queryset_for_request(request)


def _can_access_ticket(request, ticket):
    """Creator or assignee."""
    return user_can_access_ticket(request.user, ticket)


def _dedupe_users(users):
    seen = set()
    out = []
    for u in users:
        if not u or not getattr(u, "id", None):
            continue
        if u.id in seen:
            continue
        seen.add(u.id)
        out.append(u)
    return out


def _conversation_recipients_for_comment(ticket, actor):
    """
    Who gets an in-app/email notification for an internal note. Internal notes
    (add_comment / the ticket's "Internal notes" section) are never sent to the
    ticket reporter, regardless of who wrote them -- that's what send_agent_reply
    ("Reply to customer") is for. Both directions here just route to other staff:
    assigned operator first, else the team owner.
    """
    if not ticket or not actor:
        return []
    recipients = []
    if ticket.assigned_to_id and ticket.assigned_to_id != actor.id:
        recipients.append(ticket.assigned_to)
    elif ticket.team_id and getattr(ticket.team, "owner_id", None) and ticket.team.owner_id != actor.id:
        recipients.append(ticket.team.owner)
    # The reporter can coincidentally be the team owner (e.g. a small team's owner
    # filing their own ticket) -- exclude them explicitly so this never degrades
    # into notifying the requester via the team-owner fallback.
    recipients = [r for r in recipients if r.id != ticket.user_id]
    return _dedupe_users(recipients)


def _conversation_state_for_actor(ticket, actor):
    """Return who should respond next after this comment."""
    if not ticket or not actor:
        return ""
    return "support" if actor.id == ticket.user_id else "user"


class AgentActionThrottle(UserRateThrottle):
    """Custom throttle for agent actions"""
    scope = 'agent_actions'


class RollbackThrottle(UserRateThrottle):
    """Custom throttle for rollback actions"""
    scope = 'rollback'


class TicketSearchThrottle(UserRateThrottle):
    """Limit ticket search (includes community resolved scan)."""
    rate = "60/minute"

# Create your views here.

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ticket_analytics(request):
    """
    Get ticket analytics data: tickets per week, average resolution time, open/closed ticket count.
    Scoped to tickets the user created or is assigned to.
    """
    base_qs = _tickets_for_user(request)
    now = timezone.now()
    weeks_ago = now - timezone.timedelta(weeks=8)
    tickets_per_week = (
        base_qs.filter(created_at__gte=weeks_ago)
        .annotate(week=TruncWeek("created_at"))
        .values("week")
        .annotate(count=Count("ticket_id"))
        .order_by("week")
    )

    # Avg resolution time (tickets with status 'resolved')
    resolved_tickets = base_qs.filter(status="resolved", updated_at__gt=F("created_at"))
    avg_resolution = resolved_tickets.annotate(
        resolution_time=ExpressionWrapper(F("updated_at") - F("created_at"), output_field=DurationField())
    ).aggregate(avg_time=Avg("resolution_time"))["avg_time"]

    # Open vs closed tickets
    open_count = base_qs.exclude(status="resolved").count()
    closed_count = base_qs.filter(status="resolved").count()

    return Response({
        "tickets_per_week": list(tickets_per_week),
        "avg_resolution_time_seconds": avg_resolution.total_seconds() if avg_resolution else None,
        "open_tickets": open_count,
        "closed_tickets": closed_count,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def outcome_metrics(request):
    """
    Outcome metrics for visible tickets: time to first AI, deflection-style rates, per-team breakdown.
    """
    from .outcome_metrics import compute_outcome_metrics, get_stuck_items
    from workflows.playbook_metrics import compute_onboarding_playbook_metrics
    from workflows.scoping import workflows_queryset_for_user

    base_qs = _tickets_for_user(request)
    payload = compute_outcome_metrics(base_qs)
    payload["escalated_count"] = base_qs.filter(escalated_at__isnull=False).count()
    wf_qs = workflows_queryset_for_user(request.user)
    payload["workflows_completed_count"] = wf_qs.filter(status="completed").count()
    payload["workflows_in_progress_count"] = wf_qs.filter(status="in_progress").count()
    payload["onboarding_playbook"] = compute_onboarding_playbook_metrics(wf_qs)
    payload["stuck_items"] = get_stuck_items(base_qs, wf_qs)
    return Response(payload)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def advanced_analytics(request):
    """
    P4-5 advanced analytics: deflection by category, confidence calibration, workflow bottlenecks.
    Scoped to tickets/workflows visible to the current user.
    """
    from tickets.advanced_analytics import compute_advanced_analytics
    from workflows.scoping import workflows_queryset_for_user

    ticket_qs = _tickets_for_user(request)
    wf_qs = workflows_queryset_for_user(request.user)
    return Response(compute_advanced_analytics(ticket_qs=ticket_qs, workflow_qs=wf_qs))


def _proof_report_queryset(request):
    from .proof_metrics import filter_ticket_cohort, parse_report_range

    from_dt, to_dt = parse_report_range(
        request.GET.get("from") or request.GET.get("date_from"),
        request.GET.get("to") or request.GET.get("date_to"),
    )
    source = (request.GET.get("source") or "").strip() or None
    category = (request.GET.get("category") or "").strip() or None
    if source and source not in {c[0] for c in Ticket.SOURCE_CHOICES}:
        return None, Response({"error": f"Invalid source: {source}"}, status=400)
    if category and category not in {c[0] for c in Ticket.CATEGORY_CHOICES}:
        return None, Response({"error": f"Invalid category: {category}"}, status=400)
    qs = filter_ticket_cohort(
        _tickets_for_user(request),
        from_dt=from_dt,
        to_dt=to_dt,
        source=source,
        category=category,
    )
    return qs, None


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def proof_report(request):
    """
    Team-scoped proof report from the ResolutionEvent ledger.
    Silence is not confirmation. Confirmation metrics are zero until Phase 2.
    """
    from .proof_metrics import compute_proof_metrics

    qs, err = _proof_report_queryset(request)
    if err is not None:
        return err
    payload = compute_proof_metrics(qs)
    payload["filters"] = {
        "from": request.GET.get("from") or request.GET.get("date_from"),
        "to": request.GET.get("to") or request.GET.get("date_to"),
        "source": request.GET.get("source") or None,
        "category": request.GET.get("category") or None,
    }
    return Response(payload)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def proof_report_export(request):
    """CSV export of the same cohort as proof_report."""
    from django.http import HttpResponse

    from .proof_metrics import render_proof_report_csv

    qs, err = _proof_report_queryset(request)
    if err is not None:
        return err
    body = render_proof_report_csv(qs)
    response = HttpResponse(body, content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="resolvemeq-proof-report.csv"'
    return response


@api_view(['POST'])
@permission_classes([IsAuthenticatedOrAgent])
@throttle_classes([AgentActionThrottle])
def process_with_agent(request, ticket_id):
    """
    Manually trigger AI agent processing for a ticket.
    Uses Celery task for background processing, with synchronous fallback.
    """
    ticket = get_object_or_404(
        Ticket.objects.select_related('team', 'team__owner', 'user'),
        ticket_id=ticket_id,
    )
    if request.user and request.user.is_authenticated:
        if not user_can_access_ticket(request.user, ticket):
            return Response(
                {"error": "You do not have permission to process this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )

    force = request.data.get('force', False) or request.data.get('reset', False)

    if request.data.get('reset', False):
        ticket.agent_processed = False
        ticket.agent_response = None
        ticket.save()

    if ticket.agent_processed and not force:
        return Response({
            'task_id': None,
            'ticket_id': ticket.ticket_id,
            'status': 'skipped',
            'message': 'Already processed by the agent. Use force to re-run.',
            'agent_processed': True,
        }, status=status.HTTP_200_OK)

    billing_user = get_billing_user_for_ticket(ticket)
    quota = try_consume_agent_operation(billing_user)
    if not quota.allowed:
        return Response(
            {
                'error': 'agent_quota_exceeded',
                'detail': 'Your plan monthly AI agent limit has been reached. Upgrade to continue.',
                'agent_operations_used': quota.used,
                'agent_operations_limit': quota.limit,
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    force_sync = os.getenv('FORCE_SYNC_AGENT_PROCESSING', 'false').lower() == 'true'
    task_id = None
    status_msg = 'queued'

    try:
        if force_sync:
            raise OperationalError("Forced synchronous processing enabled")

        task = process_ticket_with_agent.delay(
            ticket.ticket_id,
            force=force,
            billing_precharged=True,
        )
        logger.info(f"Queued Celery task: {task.id} for ticket {ticket.ticket_id} (force={force})")
        task_id = task.id
        status_msg = 'queued'

    except OperationalError as e:
        logger.warning(f"Celery unavailable, processing synchronously: {e}")

        from .tasks import process_ticket_with_agent_sync

        try:
            ok = process_ticket_with_agent_sync(
                ticket, billing_user, force=force, billing_precharged=True,
            )
            if not ok:
                return Response({
                    'task_id': None,
                    'ticket_id': ticket.ticket_id,
                    'status': 'error',
                    'error': 'Synchronous agent processing failed or quota exceeded.',
                    'agent_processed': ticket.agent_processed,
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            logger.info(f"Ticket {ticket.ticket_id} processed synchronously")
            task_id = None
            status_msg = 'completed'

        except Exception as sync_error:
            logger.error(f"Synchronous processing failed: {sync_error}")
            refund_agent_operation(billing_user)
            return Response({
                'task_id': None,
                'ticket_id': ticket.ticket_id,
                'status': 'error',
                'error': str(sync_error),
                'agent_processed': ticket.agent_processed
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    except Exception as e:
        logger.exception("Failed to queue agent processing: %s", e)
        refund_agent_operation(billing_user)
        return Response(
            {
                'error': 'queue_failed',
                'detail': str(e),
                'ticket_id': ticket.ticket_id,
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    return Response({
        'task_id': task_id,
        'ticket_id': ticket.ticket_id,
        'status': status_msg,
        'agent_processed': ticket.agent_processed
    })

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def task_status(request, task_id):
    """
    Check the status of a Celery task.
    """
    task_result = AsyncResult(task_id)
    response = {
        'task_id': task_id,
        'status': task_result.status,
        'successful': task_result.successful(),
        'failed': task_result.failed(),
    }
    
    if task_result.ready():
        if task_result.successful():
            response['result'] = task_result.result
        else:
            response['error'] = str(task_result.result)
    
    return Response(response)

@api_view(['GET'])
@permission_classes([IsAuthenticatedOrAgent])
def ticket_agent_status(request, ticket_id):
    """
    Get the agent processing status and history for a ticket.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if request.user and request.user.is_authenticated:
        if not user_can_access_ticket(request.user, ticket):
            return Response(
                {"error": "You do not have permission to access this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )

    # Get the latest task for this ticket from Celery
    ticket_tasks = []
    
    try:
        from celery import current_app
        i = current_app.control.inspect()
        active_tasks = i.active() or {}
        scheduled_tasks = i.scheduled() or {}
        
        # Find tasks related to this ticket
        for worker_tasks in active_tasks.values():
            for task in worker_tasks:
                # Safely check if task has required keys
                task_name = task.get('name')
                task_args = task.get('args', [])
                if task_name == 'tickets.tasks.process_ticket_with_agent' and str(ticket_id) in str(task_args):
                    ticket_tasks.append({
                        'task_id': task.get('id'),
                        'status': 'active',
                        'started_at': task.get('time_start'),
                    })
        
        for worker_tasks in scheduled_tasks.values():
            for task in worker_tasks:
                # Safely check if task has required keys
                task_name = task.get('name')
                task_args = task.get('args', [])
                if task_name == 'tickets.tasks.process_ticket_with_agent' and str(ticket_id) in str(task_args):
                    ticket_tasks.append({
                        'task_id': task.get('id'),
                        'status': 'scheduled',
                        'eta': task.get('eta'),
                    })
    except Exception as e:
        # If Celery is not available or inspect fails, just return empty task list
        logger.warning(f"Could not inspect Celery tasks: {str(e)}")
    
    return Response({
        'ticket_id': ticket.ticket_id,
        'agent_processed': ticket.agent_processed,
        'agent_response': ticket.agent_response,
        'active_tasks': ticket_tasks,
        'last_updated': ticket.updated_at,
    })

@api_view(["POST"])
@permission_classes([IsAuthenticatedOrAgent])
@parser_classes([JSONParser, MultiPartParser, FormParser])
def create_ticket(request):
    """
    Create a new ticket. JWT users are always the reporter; agent integrations may supply user (UUID).
    Team is set from the reporter's active_team when they are a member/owner of that team.

    JSON body (default) or multipart/form-data with the same field names. For images from the
    device, send multipart and include a file field named ``screenshot`` (or ``image``).
    """
    screenshot_file = request.FILES.get("screenshot") or request.FILES.get("image")
    if screenshot_file:
        upload_err = _screenshot_upload_error(screenshot_file)
        if upload_err:
            return Response({"error": upload_err}, status=status.HTTP_400_BAD_REQUEST)

    if isinstance(request.data, QueryDict):
        data = request.data.copy()
        if screenshot_file:
            data.pop("screenshot", None)
            data.pop("image", None)
    else:
        data = dict(request.data)
        if screenshot_file:
            data.pop("screenshot", None)
            data.pop("image", None)

    if getattr(request, "user", None) and request.user.is_authenticated:
        data["user"] = str(request.user.pk)
    serializer = TicketSerializer(data=data)
    if serializer.is_valid():
        user_id = data.get("user")
        if not user_id:
            return Response({"user": ["This field is required."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return Response({"user": ["User not found."]}, status=status.HTTP_400_BAD_REQUEST)
        team_obj = None
        if request.user and request.user.is_authenticated:
            tid = active_team_id_for_user(request.user)
            if tid:
                from base.models import Team

                team_obj = Team.objects.filter(pk=tid).first()
        v = serializer.validated_data
        uploaded_screenshot_url = None
        pending_rel = None
        if screenshot_file:
            try:
                pending_rel, uploaded_screenshot_url = _store_screenshot_upload(request, screenshot_file)
            except PermissionError:
                logger.exception("Cannot write screenshot to MEDIA_ROOT (check volume permissions)")
                return Response(
                    {
                        "error": (
                            "Screenshot upload is temporarily unavailable. "
                            "Please try again without an image or contact support."
                        ),
                        "screenshot": ["Upload storage is not writable on the server."],
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        urgency = (request.data.get("urgency") or "").strip().lower() or None
        issue_type = compose_issue_type(v["issue_type"], urgency)
        try:
            ticket = create_ticket_with_reporter(
                user,
                team_obj,
                issue_type=issue_type,
                description=v.get("description"),
                category=v.get("category", "other"),
                source="web",
                screenshot=uploaded_screenshot_url or v.get("screenshot"),
                reported_platform=v.get("reported_platform"),
                tags=v.get("tags") or [],
                assigned_to=v.get("assigned_to"),
                status=data.get("status", "new"),
            )
        except Exception:
            if pending_rel:
                try:
                    default_storage.delete(pending_rel)
                except Exception as del_err:
                    logger.warning("Orphan screenshot cleanup failed (%s): %s", pending_rel, del_err)
            raise
        # Agent processing is queued once by tickets.signals.ticket_created (post_save).
        return Response(TicketSerializer(ticket).data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def clarify_ticket(request, ticket_id):
    """
    Add clarification to a ticket (web portal).
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not user_can_access_ticket(request.user, ticket):
        return Response(
            {"error": "You do not have permission to modify this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    description = request.data.get("description")
    issue_type = request.data.get("issue_type")
    if not description or not issue_type:
        return Response({"error": "Description and issue_type are required."}, status=400)
    ticket.description = description
    ticket.issue_type = issue_type
    ticket.save()
    TicketInteraction.objects.create(
        ticket=ticket,
        user=request.user,
        interaction_type="clarification",
        content=f"User clarified: Description='{description}', Issue Type='{issue_type}'"
    )
    from .tasks import process_ticket_with_agent
    process_ticket_with_agent.delay(ticket.ticket_id)
    return Response(TicketSerializer(ticket).data)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def feedback_ticket(request, ticket_id):
    """
    Add feedback to a ticket (web portal).
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not user_can_access_ticket(request.user, ticket):
        return Response(
            {"error": "You do not have permission to modify this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    feedback = request.data.get("feedback")
    if not feedback:
        return Response({"error": "Feedback is required."}, status=400)
    TicketInteraction.objects.create(
        ticket=ticket,
        user=request.user,
        interaction_type="feedback",
        content=f"User feedback: {feedback}"
    )
    return Response({"message": "Feedback received."})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ticket_history(request, ticket_id):
    """
    Get ticket history (recent interactions).
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not user_can_access_ticket(request.user, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    interactions = TicketInteraction.objects.filter(ticket=ticket).order_by("-created_at")[:10]
    serializer = TicketInteractionSerializer(interactions, many=True)
    return Response(serializer.data)

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ticket_categories(request):
    """
    Allowed ticket category values — from Ticket.CATEGORY_CHOICES (not a separate DB table).
    """
    return Response(
        {
            "categories": [
                {"value": value, "label": label} for value, label in Ticket.CATEGORY_CHOICES
            ]
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_tickets(request):
    """
    List tickets visible to the current user (active team queue and/or personal legacy).
    Query params: status, limit, offset.
    """
    status_param = request.GET.get("status")
    limit = request.GET.get("limit")
    offset = request.GET.get("offset", "0")
    try:
        limit = int(limit) if limit else None
    except ValueError:
        limit = None
    try:
        offset = int(offset)
    except ValueError:
        offset = 0
    queryset = (
        _tickets_for_user(request)
        .prefetch_related("external_references")
        .order_by("-created_at")
    )
    if status_param:
        queryset = queryset.filter(status=status_param)
    if offset:
        queryset = queryset[offset:]
    if limit is not None:
        queryset = queryset[:limit]
    serializer = TicketSerializer(queryset, many=True)
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ticket_status_counts(request):
    """
    Count of visible tickets per status, over the same rows list_tickets returns.

    Query params: team_id (membership-checked, as for list). Every known status is
    present, zero when empty; the legacy "in-progress" spelling counts as in_progress.
    """
    by_status = {value: 0 for value, _ in Ticket.STATUS_CHOICES}
    rows = _tickets_for_user(request).order_by().values("status").annotate(n=Count("pk"))
    for row in rows:
        status = (row["status"] or "").strip().lower()
        if status == "in-progress":
            status = "in_progress"
        by_status[status] = by_status.get(status, 0) + row["n"]
    return Response({"by_status": by_status, "total": sum(by_status.values())})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_ticket(request, ticket_id):
    """
    Retrieve details for a single ticket by ticket_id.
    Includes comments (user_message interactions) for the ticket panel.
    """
    ticket = get_object_or_404(
        Ticket.objects.select_related("user", "assigned_to", "team").prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    explicit = explicit_team_id_from_request(request)
    if explicit:
        if not user_belongs_to_team(request.user, explicit):
            return Response(
                {"error": "You are not a member of this workspace."},
                status=status.HTTP_403_FORBIDDEN,
            )
        in_workspace = tickets_queryset_for_user(request.user, team_id=explicit).filter(pk=ticket.pk).exists()
        if not in_workspace and not _platform_agent_has_ticket_access(request.user, ticket):
            return Response(
                {"error": "You do not have permission to access this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )
    elif not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    serializer = TicketSerializer(ticket, context={"request": request})
    data = dict(serializer.data)
    # Include comments so the ticket panel can display them
    interactions = TicketInteraction.objects.filter(
        ticket=ticket,
        interaction_type="user_message"
    ).order_by("created_at").select_related("user")
    comments = []
    for i in interactions:
        text = i.content
        if not text.startswith("Comment: "):
            continue
        text = text[9:].strip()
        try:
            from integrations.slack_installation import display_name_for_user
            author = (display_name_for_user(i.user) or "").strip() or "User"
        except Exception:
            author = (getattr(i.user, "get_full_name", lambda: "")() or getattr(i.user, "username", "") or "User").strip() or "User"
        comments.append({
            "id": i.id,
            "content": text,
            "author": author,
            "author_role": "requester" if i.user_id == ticket.user_id else "support",
            "created_at": i.created_at,
        })
    data["comments"] = comments
    data["awaiting_response_from"] = ticket.awaiting_response_from or ""
    data["conversation_state_label"] = (
        "Awaiting support reply"
        if ticket.awaiting_response_from == "support"
        else "Awaiting user reply"
        if ticket.awaiting_response_from == "user"
        else "Conversation open"
    )
    # Include whether resolution feedback was already submitted (prevent double-submit)
    try:
        resolution = TicketResolution.objects.get(ticket=ticket)
        data["resolution_feedback_submitted"] = resolution.response_received_at is not None
    except TicketResolution.DoesNotExist:
        data["resolution_feedback_submitted"] = False
    data["feedback_prompts"] = build_feedback_prompts(ticket, request.user)
    try:
        from tickets.predictive_routing import routing_suggestion_for_api

        data["routing_suggestion"] = routing_suggestion_for_api(ticket)
    except Exception:
        data["routing_suggestion"] = None
    return Response(data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ticket_feedback_prompts(request, ticket_id):
    """Situational follow-up prompts (resolution survey, escalation hint, etc.)."""
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return Response({"prompts": build_feedback_prompts(ticket, request.user)})

@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_ticket(request, ticket_id):
    """
    Update ticket status or details. Accepts partial updates.
    Example body: {"status": "resolved"}
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to modify this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    # Reassignment and ownership transfer must go through assign_ticket's dedicated
    # same-team check, not this general-purpose PATCH -- otherwise any user who can
    # touch a ticket can hand it to an arbitrary user id.
    if isinstance(request.data, QueryDict):
        update_data = request.data.copy()
    else:
        update_data = dict(request.data)
    update_data.pop("assigned_to", None)
    update_data.pop("user", None)
    serializer = TicketSerializer(ticket, data=update_data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def delete_ticket(request, ticket_id):
    """
    Delete a ticket.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to delete this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    ticket.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([TicketSearchThrottle])
def search_tickets(request):
    """
    Search tickets: yours (full records) plus anonymized resolved matches from others.

    - my_tickets: tickets you created or are assigned to (same filters as before).
    - community_resolved: other users' resolved tickets matching q (min 2 chars),
      safe previews only — you cannot open these ticket IDs in the API.

    Query params: q, status, category, created_after, created_before
    """
    mine_qs = _tickets_for_user(request)
    q_raw = request.GET.get("q") or ""
    q_strip = q_raw.strip()
    if q_strip:
        mine_qs = mine_qs.filter(
            Q(description__icontains=q_strip) | Q(issue_type__icontains=q_strip)
        )
    status_param = request.GET.get("status")
    if status_param:
        mine_qs = mine_qs.filter(status=status_param)
    category = request.GET.get("category")
    if category:
        mine_qs = mine_qs.filter(category=category)
    created_after = request.GET.get("created_after")
    if created_after:
        mine_qs = mine_qs.filter(created_at__gte=created_after)
    created_before = request.GET.get("created_before")
    if created_before:
        mine_qs = mine_qs.filter(created_at__lte=created_before)

    mine_data = TicketSerializer(mine_qs.order_by("-created_at"), many=True).data

    community_hints = []
    if len(q_strip) >= 2 and (not status_param or status_param == "resolved"):
        visible_ids = list(_tickets_for_user(request).values_list("ticket_id", flat=True))
        team_tid = explicit_team_id_from_request(request) or active_team_id_for_user(request.user)
        cq = Ticket.objects.filter(status="resolved").exclude(ticket_id__in=visible_ids).filter(
            Q(description__icontains=q_strip) | Q(issue_type__icontains=q_strip)
        )
        if team_tid:
            cq = cq.filter(team_id=team_tid)
        if category:
            cq = cq.filter(category=category)
        if created_after:
            cq = cq.filter(created_at__gte=created_after)
        if created_before:
            cq = cq.filter(created_at__lte=created_before)
        cq = cq.order_by("-updated_at")[:20]
        community_hints = [_ticket_community_search_hint(t) for t in cq]

    return Response(
        {
            "my_tickets": mine_data,
            "community_resolved": community_hints,
        }
    )

def _save_ticket_upload_file(request, ticket, uploaded_file):
    """
    Valid images (size/type/magic bytes) are stored and assigned to ticket.screenshot
    so the agent can use vision on the next chat turn. Other files are stored generically.
    Returns dict: relative_path, file_url (absolute), is_ticket_screenshot.
    """
    from resolvemeq.media_dirs import ensure_media_subdirectories, absolute_media_url

    ensure_media_subdirectories()
    err = _screenshot_upload_error(uploaded_file)
    tid = ticket.ticket_id
    if err is None:
        ext = Path(uploaded_file.name).suffix.lower()
        if ext not in _ALLOWED_IMAGE_EXT:
            ext = ".jpg"
        rel = default_storage.save(
            f"ticket_{tid}/chat_{uuid.uuid4().hex}{ext}",
            uploaded_file,
        )
        abs_url = absolute_media_url(rel, request)
        ticket.screenshot = abs_url
        ticket.save(update_fields=["screenshot"])
        return {"relative_path": rel, "file_url": abs_url, "is_ticket_screenshot": True}

    safe = get_valid_filename(uploaded_file.name or "attachment")
    rel = default_storage.save(f"ticket_{tid}/{safe}", uploaded_file)
    abs_url = absolute_media_url(rel, request)
    return {"relative_path": rel, "file_url": abs_url, "is_ticket_screenshot": False}


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def upload_attachment(request, ticket_id):
    """
    Upload an attachment (file) to a ticket. Use multipart/form-data.
    Allowed images update ticket.screenshot for AI vision; other files are stored only.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to modify this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    file = request.FILES.get("file")
    if not file:
        return Response({"error": "No file uploaded."}, status=400)
    try:
        info = _save_ticket_upload_file(request, ticket, file)
    except PermissionError:
        logger.exception("Cannot write attachment to MEDIA_ROOT for ticket %s", ticket_id)
        return Response(
            {
                "error": "File upload is temporarily unavailable. Please try again later.",
                "file": ["Upload storage is not writable on the server."],
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    TicketInteraction.objects.create(
        ticket=ticket,
        user=ticket.user,
        interaction_type="user_message",
        content=f"Attachment uploaded: {info['relative_path']}",
    )
    return Response(
        {
            "message": "File uploaded.",
            "file_url": info["file_url"],
            "is_ticket_screenshot": info["is_ticket_screenshot"],
        }
    )

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def add_comment(request, ticket_id):
    """
    Add a comment to a ticket (threaded discussion).
    Body: {"comment": "..."}
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You don't have permission to comment on this ticket."},
            status=status.HTTP_403_FORBIDDEN
        )
    comment = request.data.get("comment")
    if not comment:
        return Response({"error": "Comment is required."}, status=400)
    TicketInteraction.objects.create(
        ticket=ticket,
        user=request.user,
        interaction_type="user_message",
        content=f"Comment: {comment}"
    )
    ticket.awaiting_response_from = _conversation_state_for_actor(ticket, request.user)
    ticket.last_message_at = timezone.now()
    ticket.last_message_by = request.user
    ticket.save(update_fields=["awaiting_response_from", "last_message_at", "last_message_by", "updated_at"])

    recipients = _conversation_recipients_for_comment(ticket, request.user)
    recipients = [u for u in recipients if user_can_access_ticket(u, ticket)]
    try:
        from integrations.slack_installation import display_name_for_user
        actor_name = (display_name_for_user(request.user) or "").strip()
    except Exception:
        actor_name = ""
    if not actor_name:
        actor_name = (
            request.user.get_full_name() or request.user.email or request.user.username or "A teammate"
        )
    for recipient in recipients:
        try:
            InAppNotification.objects.create(
                user=recipient,
                type=InAppNotification.Type.INFO,
                title=f"New reply on Ticket #{ticket.ticket_id}",
                message=actor_name + f" replied: {(comment or '').strip()[:180]}",
                link=f"/tickets?highlight={ticket.ticket_id}",
            )
        except Exception as exc:
            logger.warning("Failed to create comment notification: %s", exc)
    if recipients:
        dispatch_ticket_comment_email(ticket, recipients, commenter=request.user, comment_text=comment)
    # Internal notes never reach the ticket reporter (see _conversation_recipients_for_comment) --
    # use send_agent_reply ("Reply to customer") to actually message them.
    return Response({"message": "Comment added."})

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def escalate_ticket(request, ticket_id):
    """
    Escalate a ticket for priority handling.
    Body (optional): {"conversation_summary": "..."} - brief context for human agents.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You don't have permission to escalate this ticket."},
            status=status.HTTP_403_FORBIDDEN
        )
    from .handoff import build_handoff_packet

    if (ticket.status or "").lower() == "resolved":
        return Response({"error": "This ticket is already resolved."}, status=status.HTTP_400_BAD_REQUEST)
    if (ticket.status or "").lower() == "escalated":
        # Idempotent: don't spam interactions/notifications if user clicks twice.
        return Response(
            {
                "message": "Ticket is already in review.",
                "ticket": TicketSerializer(ticket).data,
            }
        )

    previous_status = ticket.status
    ticket.status = "escalated"
    ticket.awaiting_response_from = "support"
    ticket.last_message_at = timezone.now()
    ticket.last_message_by = request.user
    apply_escalated_timestamp(ticket)

    reason = (request.data.get("reason") or "").strip()[:120]
    note = (request.data.get("note") or "").strip()
    phone = (request.data.get("phone") or "").strip()[:40]

    priority = derive_escalation_priority({"request_reason_key": reason})
    ticket.escalation_priority = priority
    ticket.sla_due_at = compute_sla_due_at(ticket.escalated_at, priority)
    if not ticket.team_id:
        tid = active_team_id_for_user(ticket.user)
        if tid:
            ticket.team_id = tid
    ticket.save()

    reason_text = REQUEST_REASON_LABEL.get(reason, "Requested human help")
    content = "Requested human help."
    if reason:
        content += f"\nReason: {reason_text}"
    if phone:
        content += f"\nPhone: {phone}"
    if note:
        content += f"\n\nUser note:\n{note[:2000]}"
    conversation_summary = (request.data.get("conversation_summary") or "").strip()
    if conversation_summary:
        content += f"\n\nConversation context for support:\n{conversation_summary[:2000]}"

    TicketInteraction.objects.create(
        ticket=ticket,
        user=request.user,
        interaction_type="user_message",
        content=content
    )
    from tickets.resolution_ledger import record_resolution_event

    record_resolution_event(
        ticket=ticket,
        event_type="escalated",
        actor_type="human",
        action_type="USER_ESCALATE",
        metadata={"handler": "escalate_ticket", "reason": reason_text},
    )
    msg = build_escalation_message(ticket, priority, reason_text)
    from .notifications import run_full_escalation_notifications

    params = {
        "reason": "Requested human help",
        "escalation_reason": msg["reason"],
        "priority": msg["priority"],
        "suggested_team": msg["suggested_team"],
        "eta_text": msg["eta_text"],
    }
    if reason:
        params["request_reason"] = reason_text
    if phone:
        params["request_phone"] = phone
    if note:
        params["user_note"] = note[:500]
    if conversation_summary:
        params["conversation_summary"] = conversation_summary[:500]
    packet = build_handoff_packet(ticket, request.user, conversation_summary)
    params["handoff_text"] = packet["handoff_text"]
    params["handoff_summary"] = packet["handoff_summary"]
    run_full_escalation_notifications(
        ticket,
        previous_status=previous_status,
        escalation_msg=msg,
        params=params,
        acting_user=request.user,
    )
    try:
        from automation.hooks import on_ticket_escalated

        on_ticket_escalated(ticket)
    except Exception:
        pass
    return Response({
        "message": "Ticket escalated.",
        "ticket": TicketSerializer(ticket).data,
        "eta": {
            "priority": msg["priority"],
            "eta_text": msg["eta_text"],
            "sla_due_at": ticket.sla_due_at,
        },
        "handoff": packet,
    })

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def assign_ticket(request, ticket_id):
    """
    Assign or reassign a ticket. Assignee must belong to the ticket's team when set.
    Body: {"agent_id": "<user UUID>"}
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to assign this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    agent_id = request.data.get("agent_id")
    if not agent_id:
        return Response({"error": "agent_id is required."}, status=400)
    agent = get_object_or_404(User, pk=agent_id)
    if not user_can_assign_agent(ticket, agent):
        return Response(
            {"error": "Assignee must be a member or owner of this ticket's team."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    previous_assignee_id = ticket.assigned_to_id

    # "Claiming" an escalated ticket = self/teammate assignment while it's still
    # unclaimed. Race-safe: whoever's conditional UPDATE actually matches wins (mirrors
    # outcome_helpers.touch_first_ai_at's pattern), the loser just sees the real state
    # reflected back instead of erroring or double-notifying the customer.
    is_claim_attempt = ticket.status == "escalated" and not ticket.claimed_at and agent.id != ticket.user_id
    claimed_now = False
    new_awaiting = "support" if (ticket.status == "escalated" and ticket.awaiting_response_from != "user") else ticket.awaiting_response_from

    if is_claim_attempt:
        now = timezone.now()
        updated = Ticket.objects.filter(pk=ticket.pk, claimed_at__isnull=True).update(
            claimed_at=now, assigned_to=agent, awaiting_response_from=new_awaiting,
        )
        ticket.refresh_from_db()
        claimed_now = updated == 1
    else:
        ticket.assigned_to = agent
        ticket.awaiting_response_from = new_awaiting
        ticket.save()

    TicketInteraction.objects.create(
        ticket=ticket,
        user=request.user,
        interaction_type="user_message",
        content=f"Ticket assigned to {agent.get_full_name() or agent.email}.",
    )
    dispatch_ticket_assigned_email(ticket, agent, request.user)

    try:
        from tickets.predictive_routing import record_routing_reassignment

        record_routing_reassignment(ticket, previous_assignee_id, agent.id)
    except Exception:
        pass

    if claimed_now:
        ActionHistory.objects.create(
            ticket=ticket,
            action_type="CLAIM",
            action_params={"agent_id": str(agent.id)},
            executed_by=getattr(request.user, "username", "") or "user",
            rollback_possible=True,
            rollback_steps={"handler": "rollback_claim"},
            before_state={"assigned_to_id": None, "claimed_at": None},
            after_state={"assigned_to_id": str(agent.id), "claimed_at": ticket.claimed_at.isoformat()},
        )
        agent_name = agent.get_full_name() or agent.email or agent.username
        eta_text = escalation_sla_eta_text(ticket) if ticket.sla_due_at else ""
        InAppNotification.objects.create(
            user=ticket.user,
            type=InAppNotification.Type.INFO,
            title="Someone's on it",
            message=f"{agent_name} is now looking into ticket #{ticket.ticket_id}.",
            link=f"/tickets?highlight={ticket.ticket_id}",
        )
        dispatch_ticket_claimed_email(ticket, agent)
        try:
            from integrations.notify import notify_ticket_claimed

            notify_ticket_claimed(str(ticket.user.id), ticket.ticket_id, agent_name, eta_text)
        except Exception:
            pass

    assignee_name = agent.get_full_name() or agent.email or agent.username
    message = f"Ticket assigned to {assignee_name}."
    if is_claim_attempt and not claimed_now:
        message = f"Already claimed by {ticket.assigned_to.get_full_name() or ticket.assigned_to.email or ticket.assigned_to.username}."
    return Response({"message": message, "ticket": TicketSerializer(ticket).data})

def _notify_ticket_status_change(ticket, new_status, escalation_msg=None):
    """
    Create in-app notification for ticket owner and trigger Slack if applicable.
    `escalation_msg` is the dict from escalation_copy.build_escalation_message -- pass it
    so the in-app text matches the Slack/email text instead of a separately hand-written
    generic line. Callers that don't have one yet (e.g. update_ticket_status's generic
    status flow) fall back to the old bare text.
    """
    try:
        if new_status == "resolved":
            InAppNotification.objects.create(
                user=ticket.user,
                type=InAppNotification.Type.SUCCESS,
                title="Ticket resolved",
                message=f"Ticket #{ticket.ticket_id} has been marked as resolved.",
                link=f"/tickets?highlight={ticket.ticket_id}",
            )
            try:
                from integrations.notify import notify_user_ticket_resolved

                notify_user_ticket_resolved(ticket)
            except Exception:
                pass
        elif new_status == "escalated":
            message = (
                escalation_msg["body"]
                if escalation_msg
                else f"Ticket #{ticket.ticket_id} has been escalated to support."
            )
            InAppNotification.objects.create(
                user=ticket.user,
                type=InAppNotification.Type.WARNING,
                title="Ticket escalated",
                message=message,
                link=f"/tickets?highlight={ticket.ticket_id}",
            )
    except Exception as e:
        logger.warning("Failed to create status-change notification: %s", e)


# Allowed ticket statuses; normalize aliases to canonical form for storage
ALLOWED_TICKET_STATUSES = frozenset([
    "new", "open", "in_progress", "in-progress", "pending_clarification",
    "pending_verification", "escalated", "resolved",
])
CANONICAL_STATUS = {
    "in-progress": "in_progress",  # normalize hyphen to underscore
}


def _normalize_ticket_status(status_val):
    """Validate and normalize status; returns (canonical_status, error_msg)."""
    if not status_val or not isinstance(status_val, str):
        return None, "status is required."
    raw = status_val.strip().lower()
    if raw not in ALLOWED_TICKET_STATUSES:
        return None, (
            "status must be one of: new, open, in_progress, pending_clarification, "
            "pending_verification, escalated, resolved"
        )
    return CANONICAL_STATUS.get(raw, raw), None


@api_view(["POST"])
@permission_classes([IsAuthenticatedOrAgent])
def update_ticket_status(request, ticket_id):
    """
    Update ticket status (close, cancel, reopen, etc.).
    Body: {"status": "resolved"}
    Allows both authenticated users and AI Agent with API key.
    Returns updated ticket for immediate UI updates.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    status_val = request.data.get("status")
    canonical, err = _normalize_ticket_status(status_val)
    if err:
        return Response({"error": err}, status=400)
    previous_status = getattr(ticket, "status", None)
    ticket.status = canonical
    if canonical in {"resolved"}:
        ticket.awaiting_response_from = ""
    elif canonical in {"escalated"} and ticket.awaiting_response_from == "":
        ticket.awaiting_response_from = "support"
    if canonical == "escalated":
        apply_escalated_timestamp(ticket)
    ticket.save()

    # Determine who made the change
    user = request.user if request.user and request.user.is_authenticated else ticket.user

    TicketInteraction.objects.create(
        ticket=ticket,
        user=user,
        interaction_type="agent_response" if request.auth and not request.user else "user_message",
        content=f"Status updated to {canonical}.",
    )
    if canonical == "resolved" and previous_status != "resolved":
        # Give manually-resolved tickets the same audit trail / rollback capability that
        # autonomous auto-resolve gets in tickets.tasks.handle_auto_resolve, so "undo this
        # resolution" works the same way regardless of who/what resolved the ticket.
        TicketResolution.objects.get_or_create(
            ticket=ticket,
            defaults={"autonomous_action": "manual_resolve"},
        )
        ActionHistory.objects.create(
            ticket=ticket,
            action_type="MANUAL_RESOLVE",
            action_params={},
            executed_by=getattr(user, "username", "") or "user",
            rollback_possible=True,
            rollback_steps={"handler": "rollback_auto_resolve"},
            before_state={"status": previous_status},
            after_state={"status": canonical},
        )
        from tickets.resolution_ledger import record_resolution_event

        is_agent = bool(request.auth and not (request.user and request.user.is_authenticated))
        record_resolution_event(
            ticket=ticket,
            event_type="ai_closed" if is_agent else "human_closed",
            actor_type="ai" if is_agent else "human",
            action_type="MANUAL_RESOLVE",
            metadata={"handler": "update_ticket_status", "previous_status": previous_status},
        )
    elif canonical == "escalated" and previous_status != "escalated":
        from tickets.resolution_ledger import record_resolution_event

        record_resolution_event(
            ticket=ticket,
            event_type="escalated",
            actor_type="human",
            action_type="STATUS_ESCALATE",
            metadata={"handler": "update_ticket_status", "previous_status": previous_status},
        )
    if previous_status != canonical:
        _notify_ticket_status_change(ticket, canonical)
        dispatch_ticket_status_emails(ticket, previous_status, canonical)
        if canonical == "resolved":
            try:
                from automation.hooks import on_ticket_resolved

                on_ticket_resolved(ticket)
            except Exception:
                pass
    return Response({
        "message": f"Ticket status updated to {canonical}.",
        "ticket": TicketSerializer(ticket).data,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def routing_metrics(request):
    """Predictive routing telemetry (team owners / staff)."""
    from tickets.predictive_routing import get_routing_metrics

    return Response(get_routing_metrics())

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def escalation_queue(request):
    """
    List escalated tickets visible to the current user.
    Restricted to platform support staff and team owners (leads).
    Query params: limit (default 50), offset (default 0).
    """
    from base.escalation_access import user_can_access_escalation_queue

    if not user_can_access_escalation_queue(request.user):
        return Response(
            {"error": "You do not have access to the escalation queue."},
            status=status.HTTP_403_FORBIDDEN,
        )
    limit = min(int(request.GET.get("limit", 50)), 100)
    offset = int(request.GET.get("offset", 0))
    priority_rank = Case(
        When(escalation_priority="critical", then=0),
        When(escalation_priority="high", then=1),
        When(escalation_priority="medium", then=2),
        When(escalation_priority="low", then=3),
        default=4,
        output_field=IntegerField(),
    )
    queryset = (
        escalation_queue_queryset_for_user(request.user)
        .select_related("user", "assigned_to", "team")
        .annotate(_priority_rank=priority_rank)
        .order_by("_priority_rank", "escalated_at")
    )
    total = queryset.count()
    queryset = queryset[offset : offset + limit]
    from tickets.predictive_routing import routing_suggestion_for_api

    tickets_data = []
    for ticket in queryset:
        row = dict(TicketSerializer(ticket, context={"request": request}).data)
        row["routing_suggestion"] = routing_suggestion_for_api(ticket)
        tickets_data.append(row)
    return Response({
        "tickets": tickets_data,
        "total": total,
        "limit": limit,
        "offset": offset,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def agent_dashboard(request):
    """
    Dashboard summary for the current user: open/closed tickets and response times (scoped).
    """
    scope = _tickets_for_user(request)
    open_tickets = scope.filter(
        status__in=["new", "open", "in_progress", "in-progress", "escalated"]
    ).count()
    closed_tickets = scope.filter(status="resolved").count()
    # Time from ticket creation to first AI output, not Avg(created_at) (averaging absolute
    # timestamps is meaningless and was the previous bug here).
    avg_response = scope.filter(first_ai_at__isnull=False).aggregate(
        avg=Avg(ExpressionWrapper(F("first_ai_at") - F("created_at"), output_field=DurationField()))
    )
    avg_seconds = avg_response["avg"].total_seconds() if avg_response["avg"] else None
    return Response({
        "open_tickets": open_tickets,
        "closed_tickets": closed_tickets,
        "avg_agent_response_time_seconds": avg_seconds,
    })

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def bulk_update_tickets(request):
    """
    Bulk update tickets (close, assign, etc.).
    Body: {"ticket_ids": [1,2,3], "status": "resolved"}
    """
    ids = request.data.get("ticket_ids", [])
    status_val = request.data.get("status")
    if not ids or not status_val:
        return Response({"error": "ticket_ids and status are required."}, status=400)
    if status_val not in dict(Ticket.STATUS_CHOICES):
        return Response({"error": f"Invalid status: {status_val}."}, status=400)
    allowed = set(_tickets_for_user(request).values_list("ticket_id", flat=True))
    try:
        filtered = [int(i) for i in ids if int(i) in allowed]
    except (TypeError, ValueError):
        return Response({"error": "ticket_ids must be integers."}, status=400)
    if not filtered:
        return Response({"message": "No tickets updated.", "updated": 0})
    from tickets.resolution_ledger import record_resolution_event

    qs = Ticket.objects.filter(ticket_id__in=filtered)
    if status_val == "resolved":
        for ticket in qs.exclude(status="resolved"):
            previous = ticket.status
            ticket.status = status_val
            ticket.save(update_fields=["status", "updated_at"])
            record_resolution_event(
                ticket=ticket,
                event_type="human_closed",
                actor_type="human",
                action_type="BULK_RESOLVE",
                metadata={"handler": "bulk_update_tickets", "previous_status": previous},
            )
    elif status_val == "escalated":
        for ticket in qs.exclude(status="escalated"):
            previous = ticket.status
            ticket.status = status_val
            apply_escalated_timestamp(ticket)
            ticket.save()
            record_resolution_event(
                ticket=ticket,
                event_type="escalated",
                actor_type="human",
                action_type="BULK_ESCALATE",
                metadata={"handler": "bulk_update_tickets", "previous_status": previous},
            )
    else:
        qs.update(status=status_val)
    return Response({"message": f"Updated {len(filtered)} tickets to {status_val}.", "updated": len(filtered)})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def suggest_kb_articles(request, ticket_id):
    """
    Suggest relevant knowledge base articles for a ticket.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    from knowledge_base.models import KnowledgeBaseArticle
    query = (ticket.issue_type or "").strip()
    tokens = [t for t in [ticket.category, *list(ticket.tags or [])] if t]
    articles = KnowledgeBaseArticle.objects.filter(is_published=True)
    if query:
        articles = articles.filter(Q(title__icontains=query) | Q(content__icontains=query))
    if tokens:
        lowered = [str(t).lower() for t in tokens]
        articles = [
            article for article in articles
            if any(tok in [str(tag).lower() for tag in (article.tags or [])] for tok in lowered)
            or any(tok in (article.title or "").lower() for tok in lowered)
            or any(tok in (article.content or "").lower() for tok in lowered)
        ]
    suggestions = articles[:5] if isinstance(articles, list) else list(articles[:5])
    return Response({"suggestions": [a.title for a in suggestions]})

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def add_internal_note(request, ticket_id):
    """
    Add a private/internal note to a ticket (visible only to agents).
    Body: {"note": "..."}
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    note = request.data.get("note")
    if not note:
        return Response({"error": "Note is required."}, status=400)
    # Store as a special TicketInteraction type
    TicketInteraction.objects.create(
        ticket=ticket,
        user=ticket.assigned_to or ticket.user,
        interaction_type="agent_response",
        content=f"[INTERNAL NOTE] {note}"
    )
    return Response({"message": "Internal note added."})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def audit_log(request, ticket_id):
    """
    Get audit log (all interactions) for a ticket.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    interactions = TicketInteraction.objects.filter(ticket=ticket).order_by("created_at")
    serializer = TicketInteractionSerializer(interactions, many=True)
    return Response(serializer.data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_ticket_reply_needed_count(request):
    """
    Count of tickets that currently await a reply from the requester.
    Used for a lightweight global banner so users don't miss support replies.
    """
    # Supabase/PgBouncer and Docker DNS can flap between polls; soft-fail instead of 500.
    import logging

    from django.db import close_old_connections
    from django.db.utils import InterfaceError, OperationalError as DjangoOperationalError

    logger = logging.getLogger(__name__)

    def _count() -> int:
        qs = Ticket.objects.filter(user=request.user)
        qs = qs.filter(awaiting_response_from="user").exclude(status="resolved")
        return int(qs.count())

    try:
        return Response({"count": _count()})
    except (DjangoOperationalError, InterfaceError) as exc:
        logger.warning("reply-needed-count DB error (first attempt): %s", exc)
        close_old_connections()
        try:
            return Response({"count": _count()})
        except (DjangoOperationalError, InterfaceError) as retry_exc:
            logger.warning("reply-needed-count DB error (retry failed): %s", retry_exc)
            # Soft degrade: banner stays hidden rather than emailing admins on every poll.
            return Response({"count": 0, "degraded": True})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ai_suggestions(request, ticket_id):
    """
    Get AI-suggested solutions or similar tickets for a ticket.
    """
    ticket = get_object_or_404(
        Ticket.objects.prefetch_related("external_references"),
        ticket_id=ticket_id,
    )
    if not _can_access_ticket(request, ticket):
        return Response(
            {"error": "You do not have permission to access this ticket."},
            status=status.HTTP_403_FORBIDDEN,
        )
    similar = (
        _tickets_for_user(request)
        .filter(category=ticket.category, status="resolved")
        .exclude(ticket_id=ticket_id)[:3]
    )
    return Response({"similar_tickets": TicketSerializer(similar, many=True).data})

@api_view(["GET"])
@permission_classes([IsAuthenticated])
@cache_api_response(max_age=300)  # Cache for 5 minutes
def agent_analytics(request):
    """
    Get comprehensive AI agent analytics and performance metrics.
    Scoped to tickets the user created or is assigned to.
    """
    try:
        scope = _tickets_for_user(request)
        # Get total tickets processed by agent
        total_processed = scope.filter(agent_processed=True).count()
        total_tickets = scope.count()
        processing_rate = (total_processed / total_tickets * 100) if total_tickets > 0 else 0
        
        # Get resolution success rate (tickets with agent_response that were resolved)
        agent_resolved = scope.filter(agent_processed=True, status='resolved').count()
        resolution_success_rate = (agent_resolved / total_processed * 100) if total_processed > 0 else 0
        
        # Get average confidence scores from agent responses
        tickets_with_confidence = scope.filter(
            agent_processed=True, 
            agent_response__isnull=False
        ).exclude(agent_response={})
        
        total_confidence = 0
        confidence_count = 0
        high_confidence_count = 0
        medium_confidence_count = 0
        low_confidence_count = 0
        
        for ticket in tickets_with_confidence:
            if isinstance(ticket.agent_response, dict):
                confidence = ticket.agent_response.get('confidence', 0)
                if confidence > 0:
                    total_confidence += confidence
                    confidence_count += 1
                    if confidence >= 0.8:
                        high_confidence_count += 1
                    elif confidence >= 0.6:
                        medium_confidence_count += 1
                    else:
                        low_confidence_count += 1
        
        avg_confidence = (total_confidence / confidence_count) if confidence_count > 0 else 0
        
        # Get learning statistics (from auto-learning)
        from knowledge_base.models import KnowledgeBaseArticle
        kb_articles_count = KnowledgeBaseArticle.objects.count()
        recent_kb_articles = KnowledgeBaseArticle.objects.filter(
            created_at__gte=timezone.now() - timezone.timedelta(days=30)
        ).count()
        
        # Get autonomous actions stats
        from solutions.models import Solution
        auto_solutions_count = Solution.objects.filter(confidence_score__gte=0.8).count()
        
        return Response({
            'total_tickets': total_tickets,
            'processed_by_agent': total_processed,
            'agent_processing_rate': round(processing_rate, 2),
            'resolution_success_rate': round(resolution_success_rate, 2),
            'average_confidence_score': round(avg_confidence, 3),
            'confidence_distribution': {
                'high': high_confidence_count,
                'medium': medium_confidence_count,
                'low': low_confidence_count
            },
            'platform': {
                'knowledge_base': {
                    'total_articles': kb_articles_count,
                    'recent_articles_30d': recent_kb_articles,
                },
                'high_confidence_autonomous_solutions': auto_solutions_count,
            },
            'agent_status': 'active',
            'last_updated': timezone.now().isoformat()
        })
    except Exception as e:
        logger.error(f"Error in agent analytics: {str(e)}")
        return Response(
            {'error': 'Failed to retrieve agent analytics', 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def enhanced_kb_search(request):
    """
    Enhanced knowledge base search using FastAPI agent's multi-source search.
    Searches both Django KB and vector store, returns best results.
    """
    kb_charged = False
    try:
        import requests

        query = request.data.get('query', '')
        limit = request.data.get('limit', 5)
        category = request.data.get('category')
        min_helpfulness = request.data.get('min_helpfulness')

        if not query:
            return Response({'error': 'Query is required'}, status=status.HTTP_400_BAD_REQUEST)

        kb_quota = try_consume_agent_operation(request.user)
        if not kb_quota.allowed:
            return Response(
                {
                    'error': 'agent_quota_exceeded',
                    'detail': 'Your plan monthly AI agent limit has been reached. Upgrade to continue.',
                    'agent_operations_used': kb_quota.used,
                    'agent_operations_limit': kb_quota.limit,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        kb_charged = True

        # Prepare request for FastAPI agent
        agent_url = getattr(settings, 'AI_AGENT_URL', 'http://localhost:8000')
        kb_search_url = f"{agent_url.rstrip('/')}/api/kb/search"

        payload = {
            'query': query,
            'limit': limit,
        }
        if category:
            payload['category'] = category
        if min_helpfulness:
            payload['min_helpfulness'] = min_helpfulness

        response = requests.post(
            kb_search_url,
            json=payload,
            headers=get_agent_service_headers(),
            timeout=10
        )
        response.raise_for_status()

        return Response(response.json())

    except requests.RequestException as e:
        logger.error(f"Error calling FastAPI agent KB search: {str(e)}")
        if kb_charged:
            refund_agent_operation(request.user)
        # Fallback to local Django KB search, scoped to the caller's team like every
        # other human-facing KB read path (see knowledge_base.views._article_queryset_for_request).
        from knowledge_base.views import KnowledgeBaseArticleViewSet
        from knowledge_base.serializers import KnowledgeBaseArticleSerializer

        query = request.data.get('query', '').lower()
        team_id = active_team_id_for_user(request.user)
        team_scope = Q(team__isnull=True) | Q(team_id=team_id) if team_id else Q(team__isnull=True)
        articles = KnowledgeBaseArticle.objects.filter(
            team_scope, Q(title__icontains=query) | Q(content__icontains=query)
        )[:limit]
        
        serializer = KnowledgeBaseArticleSerializer(articles, many=True)
        return Response({
            'recommendations': serializer.data,
            'total_matches': articles.count(),
            'sources_used': ['django_kb'],
            'fallback_used': True
        })
    except Exception as e:
        logger.error(f"Error in enhanced KB search: {str(e)}")
        if kb_charged:
            refund_agent_operation(request.user)
        return Response(
            {'error': 'Failed to search knowledge base', 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def agent_recommendations(request):
    """
    Get proactive AI recommendations for current ticket backlog and patterns.
    Scoped to the current user's visible tickets.
    """
    try:
        recommendations = []
        scope = _tickets_for_user(request)
        
        # Identify tickets that need attention
        pending_tickets = scope.filter(
            status__in=['new', 'open', 'pending']
        ).order_by('-created_at')[:10]
        
        for ticket in pending_tickets:
            recommendation = {
                'ticket_id': ticket.ticket_id,
                'issue_type': ticket.issue_type,
                'description': ticket.description or '',
                'category': ticket.category,
                'status': ticket.status,
                'created_at': ticket.created_at.isoformat(),
                'recommendations': []
            }
            
            # Add recommendations based on agent analysis
            if ticket.agent_response and isinstance(ticket.agent_response, dict):
                confidence = ticket.agent_response.get('confidence', 0)
                recommended_action = ticket.agent_response.get('recommended_action', '')
                
                if confidence >= 0.8:
                    recommendation['recommendations'].append({
                        'type': 'high_confidence_solution',
                        'message': 'High-confidence solution available - can auto-resolve',
                        'action': 'auto_resolve',
                        'confidence': confidence
                    })
                elif confidence >= 0.6:
                    recommendation['recommendations'].append({
                        'type': 'suggested_solution',
                        'message': 'Solution suggestion available for review',
                        'action': 'review_solution',
                        'confidence': confidence
                    })
            
            # Check for similar resolved tickets (same visibility scope)
            similar = scope.filter(
                category=ticket.category,
                status='resolved'
            ).exclude(ticket_id=ticket.ticket_id)[:1]
            
            if similar.exists():
                recommendation['recommendations'].append({
                    'type': 'similar_tickets',
                    'message': f'Found {similar.count()} similar resolved ticket(s)',
                    'action': 'view_similar',
                    'similar_count': similar.count()
                })
            
            if recommendation['recommendations']:
                recommendations.append(recommendation)
        
        return Response({
            'recommendations': recommendations,
            'total_recommendations': len(recommendations),
            'generated_at': timezone.now().isoformat()
        })
        
    except Exception as e:
        logger.error(f"Error in agent recommendations: {str(e)}")
        return Response(
            {'error': 'Failed to get agent recommendations', 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([RollbackThrottle])
def rollback_action(request, action_history_id):
    """
    Rollback an autonomous action (staff/superuser only).

    Request body:
    {
        "reason": "Reason for rollback"
    }
    """
    from django.db import transaction
    from .rollback import RollbackManager

    if not (request.user.is_staff or request.user.is_superuser):
        return Response(
            {"error": "You do not have permission to rollback this action."},
            status=status.HTTP_403_FORBIDDEN,
        )

    try:
        # Hold the row lock for the check AND the execution: execute_rollback sets
        # rolled_back=True itself as part of doing the actual state restore, so a
        # concurrent second request must block until the first one's transaction
        # commits, then see rolled_back=True and bail -- not race past the check.
        with transaction.atomic():
            action_history = ActionHistory.objects.select_related("ticket").select_for_update().get(
                id=action_history_id
            )

            if action_history.rolled_back:
                return Response(
                    {'error': 'This action was already rolled back'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if not RollbackManager.can_rollback(action_history.action_type):
                return Response(
                    {'error': f'Action type {action_history.action_type} does not support rollback'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            reason = request.data.get('reason', 'Manual rollback by admin')

            # Execute rollback while still holding the lock.
            success = RollbackManager.execute_rollback(action_history, request.user, reason)

        if success:
            return Response({
                'message': 'Action rolled back successfully',
                'ticket_id': action_history.ticket.ticket_id,
                'action_type': action_history.action_type,
                'rollback_reason': reason,
            })
        else:
            return Response(
                {'error': 'Rollback failed'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        
    except ActionHistory.DoesNotExist:
        return Response(
            {'error': 'Action history not found'},
            status=status.HTTP_404_NOT_FOUND
        )
    except Exception as e:
        logger.error(f"Error in rollback: {str(e)}")
        return Response(
            {'error': 'Rollback failed', 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def action_history(request, ticket_id):
    """
    Get action history for a ticket.
    Shows all autonomous actions taken and their rollback status.
    """
    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
        explicit = explicit_team_id_from_request(request)
        if explicit:
            if not user_belongs_to_team(request.user, explicit):
                return Response(
                    {"error": "You are not a member of this workspace."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            in_workspace = tickets_queryset_for_user(request.user, team_id=explicit).filter(pk=ticket.pk).exists()
            allowed = in_workspace or _platform_agent_has_ticket_access(request.user, ticket)
        else:
            allowed = user_can_access_ticket(request.user, ticket)
        if not allowed:
            return Response(
                {"error": "You do not have permission to access this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )
        actions = ActionHistory.objects.filter(ticket=ticket).order_by('-executed_at')

        history = []
        for action in actions:
            history.append({
                'id': str(action.id),
                'action_type': action.action_type,
                'executed_at': action.executed_at.isoformat(),
                'executed_by': action.executed_by,
                'confidence_score': action.confidence_score,
                'rollback_possible': action.rollback_possible,
                'rolled_back': action.rolled_back,
                'rolled_back_at': action.rolled_back_at.isoformat() if action.rolled_back_at else None,
                'rollback_reason': action.rollback_reason,
            })
        
        return Response({
            'ticket_id': ticket_id,
            'action_history': history,
            'total_actions': len(history),
        })
        
    except Ticket.DoesNotExist:
        return Response(
            {'error': 'Ticket not found'},
            status=status.HTTP_404_NOT_FOUND
        )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def policy_executions(request, ticket_id):
    """Directory actions recorded for this ticket.

    Returns the mode, status, and stored reason. The raw detail payload is omitted.
    """
    from policies.models import PolicyExecution

    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
        explicit = explicit_team_id_from_request(request)
        if explicit:
            if not user_belongs_to_team(request.user, explicit):
                return Response(
                    {"error": "You are not a member of this workspace."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            in_workspace = tickets_queryset_for_user(request.user, team_id=explicit).filter(pk=ticket.pk).exists()
            allowed = in_workspace or _platform_agent_has_ticket_access(request.user, ticket)
        else:
            allowed = user_can_access_ticket(request.user, ticket)
        if not allowed:
            return Response(
                {"error": "You do not have permission to access this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )
        rows = []
        for execution in PolicyExecution.objects.filter(ticket=ticket).order_by("-created_at")[:50]:
            rows.append({
                "id": str(execution.id),
                "action_type": execution.action_type,
                "mode_at_execution": execution.mode_at_execution,
                "status": execution.status,
                "message": execution.message or "",
                "created_at": execution.created_at.isoformat(),
            })
        return Response({"ticket_id": ticket_id, "executions": rows})
    except Ticket.DoesNotExist:
        return Response(
            {"error": "Ticket not found"},
            status=status.HTTP_404_NOT_FOUND,
        )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def submit_resolution_feedback(request, ticket_id):
    """
    Submit user feedback on resolution outcome.
    Part of feedback loop validation system.
    
    Request body:
    {
        "resolution_confirmed": true/false,
        "satisfaction_score": 1-5,
        "feedback_text": "optional feedback"
    }
    """
    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
        if not user_can_access_ticket(request.user, ticket):
            return Response(
                {"error": "You do not have permission to access this ticket."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Get or create resolution tracking
        resolution, created = TicketResolution.objects.get_or_create(
            ticket=ticket,
            defaults={'autonomous_action': 'MANUAL'}
        )
        
        from tickets.verification import confirm_resolution, reject_resolution

        confirmed = request.data.get("resolution_confirmed")
        satisfaction = request.data.get("satisfaction_score")
        feedback_text = request.data.get("feedback_text", "") or ""

        if confirmed is False:
            ok, reason = reject_resolution(
                ticket,
                actor_type="user",
                channel="web",
                reason=feedback_text or "User reported issue not resolved",
                escalate=True,
            )
            ticket.refresh_from_db()
            resolution.refresh_from_db()
            return Response({
                "message": "Feedback received successfully",
                "ticket_id": ticket_id,
                "resolution_confirmed": False,
                "ticket_reopened": True,
                "verification": reason,
                "ok": ok,
            })

        if confirmed is True:
            ok, reason = confirm_resolution(
                ticket,
                actor_type="user",
                channel="web",
                feedback_text=feedback_text,
                satisfaction_score=satisfaction,
            )
            ticket.refresh_from_db()
            resolution.refresh_from_db()
            return Response({
                "message": "Feedback received successfully",
                "ticket_id": ticket_id,
                "resolution_confirmed": True,
                "ticket_reopened": False,
                "verification": reason,
                "ok": ok,
            })

        # Satisfaction-only / text without yes/no — keep legacy write path
        resolution.satisfaction_score = satisfaction
        resolution.user_feedback_text = feedback_text
        resolution.response_received_at = timezone.now()
        resolution.save()
        
        return Response({
            'message': 'Feedback received successfully',
            'ticket_id': ticket_id,
            'resolution_confirmed': resolution.resolution_confirmed,
            'ticket_reopened': resolution.reopened,
        })
        
    except Ticket.DoesNotExist:
        return Response(
            {'error': 'Ticket not found'},
            status=status.HTTP_404_NOT_FOUND
        )
    except Exception as e:
        logger.error(f"Error submitting feedback: {str(e)}")
        return Response(
            {'error': 'Failed to submit feedback', 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def resolution_analytics(request):
    """
    Get analytics on resolution feedback and success rates.
    Scoped to tickets the user created or is assigned to.
    """
    try:
        visible_ids = _tickets_for_user(request).values_list("ticket_id", flat=True)
        resolution_qs = TicketResolution.objects.filter(ticket_id__in=visible_ids)
        total_resolutions = resolution_qs.count()
        confirmed_resolutions = resolution_qs.filter(resolution_confirmed=True).count()
        failed_resolutions = resolution_qs.filter(resolution_confirmed=False).count()
        reopened_tickets = resolution_qs.filter(reopened=True).count()
        
        # Average satisfaction score
        avg_satisfaction = resolution_qs.filter(
            satisfaction_score__isnull=False
        ).aggregate(avg=Avg('satisfaction_score'))['avg']
        
        # Success rate by action type
        from django.db import models as django_models
        action_types = resolution_qs.values('autonomous_action').annotate(
            total=Count('id'),
            confirmed=Count('id', filter=django_models.Q(resolution_confirmed=True)),
            failed=Count('id', filter=django_models.Q(resolution_confirmed=False))
        )
        
        return Response({
            'total_resolutions': total_resolutions,
            'confirmed_successful': confirmed_resolutions,
            'confirmed_failed': failed_resolutions,
            'reopened_tickets': reopened_tickets,
            'average_satisfaction_score': round(avg_satisfaction, 2) if avg_satisfaction else None,
            'success_rate': round((confirmed_resolutions / total_resolutions * 100), 2) if total_resolutions > 0 else 0,
            'action_type_breakdown': list(action_types),
        })
        
    except Exception as e:
        logger.error(f"Error in resolution analytics: {str(e)}")
        return Response(
            {'error': 'Failed to retrieve analytics', 'details': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


# --- Documentation for all endpoints ---
"""
API Endpoints for Ticket Management (Web Portal)
===============================================

1. POST   /api/tickets/                       - Create a new ticket
2. GET    /api/tickets/                       - List all tickets (optionally filter by user/status)
3. GET    /api/tickets/<ticket_id>/           - Get details for a single ticket
4. PATCH  /api/tickets/<ticket_id>/           - Update ticket status/details
5. POST   /api/tickets/<ticket_id>/clarify/   - Add clarification to a ticket
6. POST   /api/tickets/<ticket_id>/feedback/  - Add feedback to a ticket
7. GET    /api/tickets/<ticket_id>/history/   - Get recent ticket interactions (history)
8. GET    /api/tickets/analytics/             - Ticket analytics
9. POST   /api/tickets/<ticket_id>/process/   - Manually trigger agent processing
10. GET   /api/tickets/tasks/<task_id>/status/ - Get Celery task status
11. GET   /api/tickets/<ticket_id>/agent-status/ - Get agent processing status and history
12. GET   /api/tickets/search/                 - Search (my_tickets + community_resolved hints)
13. POST  /api/tickets/<ticket_id>/upload/    - Upload an attachment to a ticket
14. POST  /api/tickets/<ticket_id>/comment/   - Add a comment to a ticket
15. POST  /api/tickets/<ticket_id>/escalate/  - Escalate a ticket
16. POST  /api/tickets/<ticket_id>/assign/    - Assign a ticket to an agent
17. POST  /api/tickets/<ticket_id>/status/    - Update ticket status
18. GET   /api/tickets/agent-dashboard/        - Agent/admin dashboard
19. POST  /api/tickets/bulk-update/           - Bulk update tickets
20. GET   /api/tickets/<ticket_id>/kb-suggestions/ - Suggest knowledge base articles
21. POST  /api/tickets/<ticket_id>/internal-note/ - Add an internal note to a ticket
22. GET   /api/tickets/<ticket_id>/audit-log/ - Get audit log for a ticket
23. GET   /api/tickets/<ticket_id>/ai-suggestions/ - Get AI suggestions for a ticket

All endpoints return JSON responses. Authentication/permissions can be added as needed.
"""
