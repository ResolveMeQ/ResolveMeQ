from celery import shared_task
from celery.exceptions import MaxRetriesExceededError, Retry
from django.conf import settings
from django.db import transaction
import requests
from .models import Ticket, ActionHistory, TicketResolution
import logging
from resolvemeq.celery import app
from integrations.notify import notify_user_agent_response  # fans out to every connected provider
from solutions.models import Solution
from .autonomous_agent import AutonomousAgent, AgentAction
from .confidence_settings import agent_confidence_high
from .handoff import build_handoff_packet
from .outcome_helpers import (
    apply_escalated_timestamp,
    log_agent_confidence_snapshot,
    steps_from_agent_response,
    touch_first_ai_at,
)
from monitoring.metrics import AgentMetrics
from django.utils import timezone

from base.agent_http import get_agent_service_headers
from base.agent_client import (
    AgentCallError,
    build_ticket_analyze_fallback,
    call_agent_analyze,
    try_call_agent_analyze,
)
from base.agent_usage import (
    get_billing_user_for_ticket,
    refund_agent_operation,
    try_consume_agent_operation,
)
from .agent_payload import build_ticket_agent_payload

logger = logging.getLogger(__name__)

@app.task(bind=True, max_retries=3)
def process_ticket_with_agent(self, ticket_id, thread_ts=None, force=False, billing_precharged=False):
    """
    Celery task to process a ticket with the AI agent.
    Now includes autonomous decision-making and actions.

    Args:
        ticket_id: ID of the ticket to process
        thread_ts: Slack thread timestamp (optional)
        force: If True, re-process even if already processed
        billing_precharged: If True, monthly quota was already charged (e.g. manual API trigger)
    """
    logger.info(
        f"Celery task started for ticket_id={ticket_id} (force={force}, billing_precharged={billing_precharged})"
    )
    billing_user = None
    agent_saved = False
    try:
        ticket = Ticket.objects.select_related("team", "team__owner", "user").get(ticket_id=ticket_id)
        billing_user = get_billing_user_for_ticket(ticket)

        if ticket.agent_processed and not force:
            logger.info(f"Ticket {ticket_id} already processed by agent (use force=True to re-process)")
            if billing_precharged:
                refund_agent_operation(billing_user)
            return False

        if not billing_precharged:
            quota = try_consume_agent_operation(billing_user)
            if not quota.allowed:
                logger.warning(
                    "Agent quota exceeded for user %s (ticket %s)", getattr(billing_user, "pk", billing_user), ticket_id
                )
                return False

        # Prepare the payload as expected by FastAPI
        payload = build_ticket_agent_payload(ticket)
        agent_url = getattr(settings, 'AI_AGENT_URL', 'https://agent.resolvemeq.net/tickets/analyze/')
        logger.info(f"Sending POST to FastAPI: {agent_url} with payload: {payload}")
        agent_response, agent_error = try_call_agent_analyze(
            payload, ticket=ticket, timeout=30, url=agent_url
        )
        if agent_error:
            logger.warning("AI agent unavailable for ticket %s: %s", ticket_id, agent_error)
            if billing_user:
                refund_agent_operation(billing_user)
        logger.info("Received agent response for ticket %s", ticket_id)

        # Update ticket with agent response
        with transaction.atomic():
            ticket.agent_response = agent_response
            ticket.agent_processed = True
            ticket.save()
            agent_saved = True

            touch_first_ai_at(ticket)
            if isinstance(ticket.agent_response, dict):
                log_agent_confidence_snapshot(
                    ticket,
                    "analyze",
                    confidence=ticket.agent_response.get("confidence"),
                    recommended_action=str(ticket.agent_response.get("recommended_action") or ""),
                )

        # Slack DM: skip generic summary when autonomous action sends its own tailored message.
        autonomous_agent = AutonomousAgent(ticket)
        action, params = autonomous_agent.decide_autonomous_action()

        skip_agent_slack_summary = action in (
            AgentAction.AUTO_RESOLVE,
            AgentAction.ESCALATE,
            AgentAction.REQUEST_CLARIFICATION,
        )
        if not skip_agent_slack_summary:
            try:
                notify_user_agent_response(
                    str(ticket.user_id),
                    ticket.ticket_id,
                    ticket.agent_response,
                    thread_ts=thread_ts,
                )
            except Exception as slack_exc:
                logger.warning("notify_user_agent_response failed for ticket %s: %s", ticket_id, slack_exc)

        logger.info(f"Autonomous agent decided: {action.value} for ticket {ticket_id}")

        # Execute the autonomous action
        execute_autonomous_action.delay(ticket_id, action.value, params)

        try:
            from workflows.services import maybe_start_workflow_backstop

            maybe_start_workflow_backstop(ticket)
        except Exception as exc:
            logger.warning("maybe_start_workflow_backstop failed for ticket %s: %s", ticket_id, exc)

        # --- Create Solution if agent provided steps or resolution ---
        agent_data = ticket.agent_response
        steps = None
        confidence = 0.0
        if isinstance(agent_data, dict):
            step_list = steps_from_agent_response(agent_data)
            steps = "\n".join(step_list) if step_list else None
            confidence = agent_data.get("confidence", 0.0)
        # Mark as solution if confidence is high
        with transaction.atomic():
            if steps and confidence >= agent_confidence_high():
                Solution.objects.get_or_create(
                    ticket=ticket,
                    defaults={
                        "steps": steps,
                        "worked": True,
                        "created_by": ticket.user,
                        "confidence_score": confidence,
                    }
                )
            elif steps:
                Solution.objects.get_or_create(
                    ticket=ticket,
                    defaults={
                        "steps": steps,
                        "worked": False,
                        "created_by": ticket.user,
                        "confidence_score": confidence,
                    }
                )

        # --- Sync to knowledge base if ticket is resolved ---
        if ticket.status == "resolved":
            ticket.sync_to_knowledge_base()

        logger.info(f"Successfully processed ticket {ticket_id} with autonomous agent")

        return True

    except Retry:
        raise

    except requests.RequestException as exc:
        logger.error(f"Error processing ticket {ticket_id} with agent: {str(exc)}")
        try:
            self.retry(exc=exc, countdown=60 * (2 ** self.request.retries))
        except MaxRetriesExceededError:
            logger.error(f"Max retries exceeded for ticket {ticket_id}")
            if billing_user:
                refund_agent_operation(billing_user)
            return False

    except Ticket.DoesNotExist:
        logger.error(f"Ticket {ticket_id} not found")
        return False

    except Exception as e:
        logger.error(f"Unexpected error processing ticket {ticket_id}: {str(e)}")
        if billing_user and not agent_saved:
            refund_agent_operation(billing_user)
        return False


def process_ticket_with_agent_sync(ticket, billing_user, force=False, billing_precharged=False):
    """
    No-Celery-required path: calls the agent directly (degrading to a placeholder response
    if it's unreachable) and runs the same autonomous-decision / Solution / KB-sync steps as
    the `process_ticket_with_agent` task above, executed in-process instead of via the broker.

    Used when Celery itself is unavailable, so a new ticket gets the same resilience the
    manual "process with agent" trigger already had -- previously, if Celery was down at
    ticket-creation time, the ticket silently never got analyzed at all.
    """
    if ticket.agent_processed and not force:
        if billing_precharged:
            refund_agent_operation(billing_user)
        return False

    if not billing_precharged:
        quota = try_consume_agent_operation(billing_user)
        if not quota.allowed:
            return False

    agent_saved = False
    try:
        payload = build_ticket_agent_payload(ticket)

        agent_url = getattr(settings, 'AI_AGENT_URL', 'https://agent.resolvemeq.net/tickets/analyze/')
        agent_response, agent_error = try_call_agent_analyze(
            payload, ticket=ticket, timeout=10, url=agent_url
        )
        if agent_error and agent_response and agent_response.get("agent_fallback"):
            logger.warning(
                "AI Agent unavailable for ticket %s, using fallback: %s",
                ticket.ticket_id,
                agent_error,
            )
            refund_agent_operation(billing_user)

        ticket.agent_response = agent_response
        ticket.agent_processed = True
        ticket.save()
        agent_saved = True

        touch_first_ai_at(ticket)
        log_agent_confidence_snapshot(
            ticket,
            "analyze",
            confidence=agent_response.get("confidence"),
            recommended_action=str(agent_response.get("recommended_action") or ""),
        )

        autonomous_agent = AutonomousAgent(ticket)
        action, params = autonomous_agent.decide_autonomous_action()
        logger.info(f"Autonomous agent decided: {action.value} for ticket {ticket.ticket_id} (sync path)")

        # Match Celery path: skip generic Slack summary when the action sends its own message.
        skip_agent_slack_summary = action in (
            AgentAction.AUTO_RESOLVE,
            AgentAction.ESCALATE,
            AgentAction.REQUEST_CLARIFICATION,
        )
        if not skip_agent_slack_summary:
            try:
                notify_user_agent_response(str(ticket.user_id), ticket.ticket_id, agent_response)
            except Exception as slack_exc:
                logger.warning("notify_user_agent_response failed for ticket %s: %s", ticket.ticket_id, slack_exc)

        # Run in-process: Celery's broker may be exactly what's unavailable right now.
        execute_autonomous_action(ticket.ticket_id, action.value, params)

        try:
            from workflows.services import maybe_start_workflow_backstop

            maybe_start_workflow_backstop(ticket)
        except Exception as exc:
            logger.warning("maybe_start_workflow_backstop failed for ticket %s: %s", ticket.ticket_id, exc)

        step_list = steps_from_agent_response(agent_response)
        steps = "\n".join(step_list) if step_list else None
        confidence = agent_response.get("confidence", 0.0)
        if steps:
            Solution.objects.get_or_create(
                ticket=ticket,
                defaults={
                    "steps": steps,
                    "worked": confidence >= agent_confidence_high(),
                    "created_by": ticket.user,
                    "confidence_score": confidence,
                },
            )

        if ticket.status == "resolved":
            ticket.sync_to_knowledge_base()

        return True

    except Exception as e:
        logger.error(f"Synchronous agent processing failed for ticket {ticket.ticket_id}: {str(e)}")
        if not agent_saved:
            refund_agent_operation(billing_user)
        return False


@app.task
def execute_autonomous_action(ticket_id, action, params):
    """
    Execute the autonomous action decided by the agent.
    Now includes action history tracking and metrics.
    """
    success = False
    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
        confidence = ticket.agent_response.get('confidence', 0.0) if isinstance(ticket.agent_response, dict) else 0.0
        
        logger.info(f"Executing autonomous action {action} for ticket {ticket_id}")
        
        if action == AgentAction.AUTO_RESOLVE.value:
            success = handle_auto_resolve(ticket, params)
        elif action == AgentAction.ESCALATE.value:
            success = handle_escalate(ticket, params)
        elif action == AgentAction.REQUEST_CLARIFICATION.value:
            success = handle_request_clarification(ticket, params)
        elif action == AgentAction.ASSIGN_TO_TEAM.value:
            success = handle_assign_to_team(ticket, params)
        elif action == AgentAction.SCHEDULE_FOLLOWUP.value:
            success = handle_schedule_followup(ticket, params)
        elif action == AgentAction.CREATE_KB_ARTICLE.value:
            success = handle_create_kb_article(ticket, params)
        else:
            logger.warning(f"Unknown autonomous action: {action}")
            success = False
        
        # Track the action with monitoring
        AgentMetrics.track_autonomous_action(action, ticket_id, confidence, success)
        
        return success
            
    except Exception as e:
        # Track error with monitoring
        AgentMetrics.track_agent_error(e, ticket_id, {'action': action, 'params': params})
        logger.error(f"Error executing autonomous action {action} for ticket {ticket_id}: {str(e)}")
        return False

def handle_auto_resolve(ticket, params):
    """
    Apply an AI resolution and enter pending_verification (Phase 2).
    Does not mark the ticket resolved until user_confirmed or silence.
    """
    from integrations.notify import notify_user_auto_resolution
    from tickets.models import TicketInteraction
    from tickets.verification import enter_pending_verification, verification_window_hours_for_team
    
    # Capture state before action
    before_state = {
        'status': ticket.status,
        'assigned_to_id': str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
    }
    
    resolution_steps = params.get("resolution_steps", "No steps provided")
    confidence = ticket.agent_response.get('confidence', 0.0) if isinstance(ticket.agent_response, dict) else 0.0
    reasoning = ticket.agent_response.get('reasoning', '') if isinstance(ticket.agent_response, dict) else ''
    window_hours = verification_window_hours_for_team(ticket.team)

    with transaction.atomic():
        ver = enter_pending_verification(
            ticket,
            params=params,
            confidence=confidence if isinstance(confidence, (int, float)) else None,
            reasoning=reasoning,
        )

        after_state = {
            'status': ticket.status,
            'assigned_to_id': str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
            'verification_due_at': ver["verification_due_at"].isoformat(),
        }

        ActionHistory.objects.create(
            ticket=ticket,
            action_type='AUTO_RESOLVE',
            action_params=params,
            confidence_score=confidence,
            agent_reasoning=reasoning,
            rollback_possible=True,
            rollback_steps={'handler': 'rollback_auto_resolve'},
            before_state=before_state,
            after_state=after_state,
        )

        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="agent_response",
            content=(
                f"🤖 AI proposed a resolution — awaiting your confirmation "
                f"(pending verification for ~{window_hours}h).\n\nResolution:\n{resolution_steps}"
            ),
        )

        ticket_id = ticket.ticket_id
        due_at = ver["verification_due_at"]
        countdown = max(60, int((due_at - timezone.now()).total_seconds()))

        # Notify + schedule silence timer only after commit.
        transaction.on_commit(
            lambda: notify_user_auto_resolution(str(ticket.user.id), ticket_id, params)
        )
        transaction.on_commit(
            lambda: schedule_verification_silence.apply_async(
                args=[ticket_id],
                countdown=countdown,
            )
        )

    logger.info(
        "AI resolution pending verification for ticket %s (due %s)",
        ticket.ticket_id,
        due_at,
    )
    return True

def handle_escalate(ticket, params):
    """Escalate the ticket to human support with action history."""
    from integrations.notify import notify_escalation
    from tickets.models import TicketInteraction
    from .escalation_copy import derive_escalation_priority, compute_sla_due_at, build_escalation_message
    from .user_email_notify import dispatch_ticket_status_emails

    params = dict(params or {})

    # Capture state before
    before_state = {'status': ticket.status}

    with transaction.atomic():
        ticket.status = "escalated"
        apply_escalated_timestamp(ticket)

        priority = derive_escalation_priority(params)
        ticket.escalation_priority = priority
        ticket.sla_due_at = compute_sla_due_at(ticket.escalated_at, priority)
        ticket.save()

        # Capture state after
        after_state = {'status': ticket.status}

        confidence = ticket.agent_response.get('confidence', 0.0) if isinstance(ticket.agent_response, dict) else 0.0
        reasoning = params.get('escalation_reason', 'Requires human attention')

        msg = build_escalation_message(ticket, priority, reasoning, params.get('suggested_team'))
        params.setdefault('escalation_reason', msg['reason'])
        params['priority'] = msg['priority']
        params['suggested_team'] = msg['suggested_team']
        params['eta_text'] = msg['eta_text']

        # Record action in history
        ActionHistory.objects.create(
            ticket=ticket,
            action_type='ESCALATE',
            action_params=params,
            confidence_score=confidence,
            agent_reasoning=reasoning,
            rollback_possible=True,
            rollback_steps={'handler': 'rollback_escalate'},
            before_state=before_state,
            after_state=after_state,
        )

        # Create interaction record
        TicketInteraction.objects.create(
            ticket=ticket,
            user=ticket.user,
            interaction_type="agent_response",
            content=f"⚠️ Escalated: {reasoning}"
        )

        from tickets.resolution_ledger import record_resolution_event

        actor = (params.get("ledger_actor_type") or "ai").strip().lower()
        if actor not in ("ai", "human", "user", "system"):
            actor = "ai"
        event = (params.get("ledger_event_type") or "escalated").strip().lower()
        if event not in ("escalated", "reopened"):
            event = "escalated"
        record_resolution_event(
            ticket=ticket,
            event_type=event,
            actor_type=actor,
            confidence=confidence if isinstance(confidence, (int, float)) else None,
            action_type="ESCALATE",
            metadata={
                "handler": "handle_escalate",
                "reason": (reasoning or "")[:500],
            },
        )

    packet = build_handoff_packet(
        ticket, ticket.user, params.get("conversation_summary", "")
    )
    params["handoff_text"] = packet["handoff_text"]
    params["handoff_summary"] = packet["handoff_summary"]

    # Notify user (Slack + in-app + email)
    notify_escalation(str(ticket.user.id), ticket.ticket_id, params)
    from .views import _notify_ticket_status_change
    _notify_ticket_status_change(ticket, "escalated", escalation_msg=msg)
    dispatch_ticket_status_emails(ticket, before_state['status'], "escalated", escalation_msg=msg)
    # Notify support staff (in-app + optional Slack channel)
    from .notifications import notify_support_escalation
    notify_support_escalation(ticket, params)

    from automation.hooks import on_ticket_escalated
    on_ticket_escalated(ticket)

    if not ticket.assigned_to_id:
        try:
            from tickets.predictive_routing import maybe_apply_predictive_routing

            maybe_apply_predictive_routing(ticket)
        except Exception as exc:
            logger.warning("Predictive routing on escalate failed for ticket %s: %s", ticket.ticket_id, exc)

    logger.info(f"Escalated ticket {ticket.ticket_id}")
    return True

def handle_request_clarification(ticket, params):
    """Request clarification from user."""
    from integrations.notify import request_clarification_from_user
    
    ticket.status = "pending_clarification"
    ticket.save()
    
    # Create interaction record
    from tickets.models import TicketInteraction
    TicketInteraction.objects.create(
        ticket=ticket,
        user=ticket.user,
        interaction_type="agent_clarification_request",
        content=f"Requested clarification: {params.get('reason', 'Need more information')}"
    )
    
    # Send clarification request to user
    request_clarification_from_user(str(ticket.user.id), ticket.ticket_id, params)
    
    logger.info(f"Requested clarification for ticket {ticket.ticket_id}")
    return True

def handle_assign_to_team(ticket, params):
    """Assign ticket to specific team with action history."""
    from tickets.models import TicketInteraction
    
    # Capture state before
    before_state = {
        'assigned_to_id': str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
        'status': ticket.status
    }
    
    assigned_team = params.get("assigned_team", "IT Support")
    ticket.status = "assigned"
    ticket.save()

    # Set a real assignee via predictive routing when confidence meets threshold.
    if not ticket.assigned_to_id:
        try:
            from tickets.predictive_routing import maybe_apply_predictive_routing

            maybe_apply_predictive_routing(ticket, auto_assign=True)
            ticket.refresh_from_db(fields=["assigned_to", "status"])
        except Exception as exc:
            logger.warning(
                "Predictive routing on assign_to_team failed for ticket %s: %s",
                ticket.ticket_id,
                exc,
            )
    
    # Capture state after
    after_state = {
        'assigned_to_id': str(ticket.assigned_to_id) if ticket.assigned_to_id else None,
        'status': ticket.status
    }
    
    confidence = ticket.agent_response.get('confidence', 0.0) if isinstance(ticket.agent_response, dict) else 0.0
    
    # Record action in history
    ActionHistory.objects.create(
        ticket=ticket,
        action_type='ASSIGN_TO_TEAM',
        action_params=params,
        confidence_score=confidence,
        agent_reasoning=f"Assigned to {assigned_team}",
        rollback_possible=True,
        rollback_steps={'handler': 'rollback_assign_to_team'},
        before_state=before_state,
        after_state=after_state,
    )
    
    # Create interaction
    TicketInteraction.objects.create(
        ticket=ticket,
        user=ticket.user,
        interaction_type="agent_response",
        content=f"👥 Assigned to {assigned_team}"
    )
    
    logger.info(f"Assigned ticket {ticket.ticket_id} to {assigned_team}")
    return True

def handle_schedule_followup(ticket, params):
    """
    Schedule a follow-up check, and record it in ActionHistory (task_id captured)
    so a human who takes the ticket over differently can cancel the pending
    follow-up-triggered auto-escalation (see RollbackManager.rollback_schedule_followup).
    """
    followup_time = params.get("followup_time")
    task_id = None
    if followup_time:
        result = check_ticket_followup.apply_async(
            args=[ticket.ticket_id, params],
            eta=followup_time
        )
        task_id = result.id

        confidence = ticket.agent_response.get('confidence', 0.0) if isinstance(ticket.agent_response, dict) else 0.0
        reasoning = ticket.agent_response.get('reasoning', '') if isinstance(ticket.agent_response, dict) else ''
        ActionHistory.objects.create(
            ticket=ticket,
            action_type='SCHEDULE_FOLLOWUP',
            action_params=params,
            confidence_score=confidence,
            agent_reasoning=reasoning,
            rollback_possible=True,
            rollback_steps={'handler': 'rollback_schedule_followup', 'task_id': task_id},
            before_state={'task_id': task_id},
            after_state={'task_id': task_id},
        )

    # Solution text is already sent via notify_user_agent_response from process_ticket_with_agent.
    # Keep only the scheduled follow-up check.
    logger.info(f"Scheduled follow-up for ticket {ticket.ticket_id}")
    return True

def handle_create_kb_article(ticket, params):
    """
    Create knowledge base article from resolved ticket, and record it in
    ActionHistory (article kb_id captured) so it can be unpublished later if the
    AI-authored content turns out wrong (RollbackManager.rollback_create_kb_article).
    """
    article = ticket.sync_to_knowledge_base()
    if article is not None:
        confidence = ticket.agent_response.get('confidence', 0.0) if isinstance(ticket.agent_response, dict) else 0.0
        reasoning = ticket.agent_response.get('reasoning', '') if isinstance(ticket.agent_response, dict) else ''
        ActionHistory.objects.create(
            ticket=ticket,
            action_type='CREATE_KB_ARTICLE',
            action_params=params,
            confidence_score=confidence,
            agent_reasoning=reasoning,
            rollback_possible=True,
            rollback_steps={'handler': 'rollback_create_kb_article'},
            before_state={},
            after_state={'kb_id': article.kb_id},
        )
    logger.info(f"Created KB article from ticket {ticket.ticket_id}")
    return True

@app.task
def check_ticket_followup(ticket_id, original_params):
    """Follow-up task to check if solution worked."""
    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
        
        # If still not resolved, escalate
        if ticket.status not in ["resolved", "closed"]:
            logger.info(f"Follow-up: ticket {ticket_id} not resolved, escalating")
            handle_escalate(ticket, {
                "escalation_reason": "Solution did not resolve issue within expected timeframe",
                "priority": "high"
            })
        else:
            logger.info(f"Follow-up: ticket {ticket_id} successfully resolved")
            
    except Exception as e:
        logger.error(f"Error in follow-up check for ticket {ticket_id}: {str(e)}")


@app.task
def schedule_resolution_followup(ticket_id):
    """
    Legacy 24h reminder. Phase 2 sends the verification prompt immediately on
    auto-resolve; prefer schedule_verification_silence + beat sweep.
    """
    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
        
        # Get or create resolution tracking
        resolution, created = TicketResolution.objects.get_or_create(
            ticket=ticket,
            defaults={
                'autonomous_action': ticket.agent_response.get('recommended_action', 'unknown') 
                if isinstance(ticket.agent_response, dict) else 'unknown'
            }
        )
        
        if resolution.followup_sent_at:
            logger.info(f"Follow-up already sent for ticket {ticket_id}")
            return
        
        # Mark follow-up as sent
        resolution.followup_sent_at = timezone.now()
        resolution.save()
        
        # Send Slack follow-up verification message
        try:
            from integrations.notify import notify_resolution_followup

            notify_resolution_followup(ticket.ticket_id)
            logger.info("Sent 24h resolution follow-up for ticket %s", ticket_id)
        except Exception as exc:
            logger.warning("Failed to send resolution follow-up for ticket %s: %s", ticket_id, exc)
        
    except Ticket.DoesNotExist:
        logger.error(f"Ticket {ticket_id} not found for follow-up")
    except Exception as e:
        logger.error(f"Error sending follow-up for ticket {ticket_id}: {str(e)}")


@app.task(bind=True, max_retries=3, default_retry_delay=60)
def schedule_verification_silence(self, ticket_id):
    """
    Countdown timer: if still pending_verification when due, auto_confirmed_by_silence.
    Idempotent with the beat sweep (process_due_verifications).
    """
    from tickets.verification import auto_confirm_by_silence

    try:
        ticket = Ticket.objects.get(ticket_id=ticket_id)
    except Ticket.DoesNotExist:
        logger.error("Ticket %s not found for verification silence", ticket_id)
        return False

    ok, reason = auto_confirm_by_silence(ticket)
    logger.info("Verification silence ticket=%s ok=%s reason=%s", ticket_id, ok, reason)
    return ok


@app.task
def process_due_verifications():
    """Celery beat: sweep overdue pending_verification tickets."""
    from tickets.verification import process_due_verifications as _sweep

    closed = _sweep(limit=200)
    logger.info("process_due_verifications closed=%s", closed)
    return closed


@app.task
def escalate_overdue_tickets():
    """
    SLA breach ladder: an escalated ticket whose sla_due_at has passed and isn't
    already 'critical' gets bumped one priority tier and a fresh (shorter) SLA
    window from now, so it stays visible and doesn't just sit at its original
    priority forever. Self-limiting: the next check only re-fires once the new,
    shorter deadline also passes, and stops once priority reaches 'critical'.
    """
    from .escalation_copy import bump_priority_tier, build_escalation_message, compute_sla_due_at
    from .notifications import notify_support_escalation

    now = timezone.now()
    overdue = Ticket.objects.filter(
        status="escalated", sla_due_at__lt=now,
    ).exclude(escalation_priority="critical")

    bumped = 0
    for ticket in overdue:
        old_priority = ticket.escalation_priority or "medium"
        new_priority = bump_priority_tier(old_priority)
        if new_priority == old_priority:
            continue

        ticket.escalation_priority = new_priority
        ticket.sla_due_at = compute_sla_due_at(now, new_priority)
        ticket.save(update_fields=["escalation_priority", "sla_due_at", "updated_at"])

        msg = build_escalation_message(ticket, new_priority, "SLA breached — auto-escalated")
        try:
            notify_support_escalation(ticket, {
                "escalation_reason": f"SLA breached at {old_priority} priority — auto-escalated to {new_priority}.",
                "priority": new_priority,
                "suggested_team": msg["suggested_team"],
            })
        except Exception as exc:
            logger.warning("SLA-breach re-notify failed for ticket %s: %s", ticket.ticket_id, exc)

        logger.info(
            "Ticket %s SLA breached at %s -> auto-escalated to %s",
            ticket.ticket_id, old_priority, new_priority,
        )
        bumped += 1

    return bumped


@app.task(bind=True)
def batch_process_tickets(self, batch_id, ticket_ids, action, force=False):
    """
    Process multiple tickets in batch.
    
    Args:
        batch_id: Unique identifier for this batch
        ticket_ids: List of ticket IDs to process
        action: Action to perform (process, accept, reject)
        force: Force re-processing
    """
    from django.core.cache import cache
    
    logger.info(f"Batch {batch_id}: Processing {len(ticket_ids)} tickets with action '{action}'")
    
    # Initialize batch status
    batch_data = {
        'batch_id': batch_id,
        'total': len(ticket_ids),
        'completed': 0,
        'failed': 0,
        'in_progress': len(ticket_ids),
        'results': []
    }
    cache.set(f'batch_{batch_id}', batch_data, timeout=3600)  # 1 hour
    
    # Process each ticket
    for ticket_id in ticket_ids:
        try:
            logger.info(f"Batch {batch_id}: Processing ticket {ticket_id}")
            
            if action == 'process':
                # Process with agent
                process_ticket_with_agent.delay(ticket_id, force=force)
                result_status = 'completed'
                success = True
                
            elif action == 'accept':
                # Accept agent recommendation (auto-resolve)
                ticket = Ticket.objects.get(ticket_id=ticket_id)
                if ticket.agent_response:
                    recommended_action = ticket.agent_response.get('recommended_action')
                    if recommended_action:
                        # Execute the recommendation
                        agent = AutonomousAgent(ticket)
                        action_enum = AgentAction(recommended_action)
                        params = agent._prepare_action_params(action_enum)
                        execute_autonomous_action(ticket_id, action_enum.value, params)
                        result_status = 'completed'
                        success = True
                    else:
                        result_status = 'failed'
                        success = False
                        error_msg = 'No recommendation available'
                else:
                    result_status = 'failed'
                    success = False
                    error_msg = 'Ticket not processed by agent'
                    
            elif action == 'reject':
                # Reject agent recommendation
                ticket = Ticket.objects.get(ticket_id=ticket_id)
                ticket.agent_response = None
                ticket.agent_processed = False
                ticket.save()
                result_status = 'completed'
                success = True
            
            # Update batch status
            batch_data = cache.get(f'batch_{batch_id}')
            batch_data['completed'] += 1
            batch_data['in_progress'] -= 1
            batch_data['results'].append({
                'ticket_id': ticket_id,
                'status': result_status,
                'success': success
            })
            cache.set(f'batch_{batch_id}', batch_data, timeout=3600)
            
            logger.info(f"Batch {batch_id}: Ticket {ticket_id} {result_status}")
            
        except Exception as e:
            logger.error(f"Batch {batch_id}: Failed to process ticket {ticket_id}: {str(e)}")
            
            # Update batch status with failure
            batch_data = cache.get(f'batch_{batch_id}')
            batch_data['failed'] += 1
            batch_data['in_progress'] -= 1
            batch_data['results'].append({
                'ticket_id': ticket_id,
                'status': 'failed',
                'success': False,
                'error': str(e)
            })
            cache.set(f'batch_{batch_id}', batch_data, timeout=3600)
    
    logger.info(f"Batch {batch_id}: Completed. Success: {batch_data['completed']}, Failed: {batch_data['failed']}")
    return batch_data
