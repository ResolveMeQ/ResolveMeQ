"""Phase 2: pending_verification, confirm/reject, silence auto-confirm."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from base.models import Team
from tickets.models import ResolutionEvent, Ticket
from tickets.proof_metrics import compute_proof_metrics
from tickets.tasks import handle_auto_resolve, process_due_verifications, schedule_verification_silence
from tickets.verification import (
    auto_confirm_by_silence,
    confirm_resolution,
    reject_resolution,
)

User = get_user_model()


class VerificationFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="vfy1", email="vfy1@example.com", password="pw"
        )
        self.team = Team.objects.create(
            name="Vfy Co", owner=self.user, verification_window_hours=1
        )
        self.team.members.add(self.user)
        self.ticket = Ticket.objects.create(
            user=self.user,
            team=self.team,
            issue_type="VPN",
            category="vpn",
            status="open",
            source="web",
            agent_response={"confidence": 0.95, "reasoning": "reset"},
        )

    def _enter_pending(self):
        with patch("tickets.tasks.schedule_verification_silence") as silence:
            silence.apply_async = MagicMock()
            with patch("integrations.notify.notify_user_auto_resolution"):
                handle_auto_resolve(self.ticket, {"resolution_steps": ["reboot"]})
        self.ticket.refresh_from_db()

    def test_auto_resolve_enters_pending_verification(self):
        self._enter_pending()
        self.assertEqual(self.ticket.status, "pending_verification")
        self.assertIsNotNone(self.ticket.verification_due_at)
        self.assertTrue(
            ResolutionEvent.objects.filter(
                ticket=self.ticket, event_type="ai_closed"
            ).exists()
        )

    def test_user_confirm_writes_user_confirmed(self):
        self._enter_pending()
        ok, reason = confirm_resolution(self.ticket, actor_type="user", channel="web")
        self.assertTrue(ok)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")
        self.assertIsNone(self.ticket.verification_due_at)
        types = list(
            ResolutionEvent.objects.filter(ticket=self.ticket)
            .order_by("created_at")
            .values_list("event_type", flat=True)
        )
        self.assertEqual(types, ["ai_closed", "user_confirmed"])
        metrics = compute_proof_metrics(Ticket.objects.filter(pk=self.ticket.pk))
        self.assertEqual(metrics["ai_closed_and_confirmed"], 1)
        self.assertEqual(metrics["ai_closed_auto_confirmed_by_silence"], 0)

    def test_reject_reopens_and_escalates(self):
        self._enter_pending()
        with patch("integrations.notify.notify_escalation"):
            with patch("tickets.notifications.notify_support_escalation"):
                with patch("tickets.views._notify_ticket_status_change"):
                    with patch("tickets.user_email_notify.dispatch_ticket_status_emails"):
                        with patch("automation.hooks.on_ticket_escalated"):
                            ok, _ = reject_resolution(
                                self.ticket,
                                actor_type="user",
                                channel="web",
                                reason="still broken",
                                escalate=True,
                            )
        self.assertTrue(ok)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "escalated")
        types = list(
            ResolutionEvent.objects.filter(ticket=self.ticket)
            .order_by("created_at")
            .values_list("event_type", flat=True)
        )
        self.assertIn("ai_closed", types)
        self.assertIn("reopened", types)

    def test_silence_confirm_idempotent(self):
        self._enter_pending()
        self.ticket.verification_due_at = timezone.now() - timedelta(minutes=1)
        self.ticket.save(update_fields=["verification_due_at"])

        ok1, reason1 = auto_confirm_by_silence(self.ticket)
        self.assertTrue(ok1)
        self.assertEqual(reason1, "silence_confirmed")
        ok2, reason2 = auto_confirm_by_silence(self.ticket)
        self.assertFalse(ok2)
        self.assertTrue(reason2.startswith("not_pending"))

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")
        types = list(
            ResolutionEvent.objects.filter(ticket=self.ticket)
            .order_by("created_at")
            .values_list("event_type", flat=True)
        )
        self.assertEqual(types, ["ai_closed", "auto_confirmed_by_silence"])
        metrics = compute_proof_metrics(Ticket.objects.filter(pk=self.ticket.pk))
        self.assertEqual(metrics["ai_closed_and_confirmed"], 0)
        self.assertEqual(metrics["ai_closed_auto_confirmed_by_silence"], 1)

    def test_beat_sweep_closes_due(self):
        self._enter_pending()
        self.ticket.verification_due_at = timezone.now() - timedelta(seconds=5)
        self.ticket.save(update_fields=["verification_due_at"])
        closed = process_due_verifications()
        self.assertEqual(closed, 1)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")

    def test_countdown_task_respects_due(self):
        self._enter_pending()
        # Not due yet
        result = schedule_verification_silence(self.ticket.ticket_id)
        self.assertFalse(result)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "pending_verification")

    def test_web_feedback_confirm_api(self):
        self._enter_pending()
        client = APIClient()
        client.force_authenticate(self.user)
        resp = client.post(
            f"/api/tickets/{self.ticket.ticket_id}/resolution-feedback/",
            {"resolution_confirmed": True, "satisfaction_score": 5},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")
        self.assertTrue(
            ResolutionEvent.objects.filter(
                ticket=self.ticket, event_type="user_confirmed"
            ).exists()
        )
