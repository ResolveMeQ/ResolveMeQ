"""Phase 1: Ticket.source, ResolutionEvent ledger, proof metrics, dry-run replay."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from base.models import Team
from tickets.models import ReplayRun, ResolutionEvent, Ticket
from tickets.proof_metrics import compute_proof_metrics
from tickets.resolution_ledger import record_resolution_event
from tickets.services import create_ticket_with_reporter
from tickets.tasks import handle_assign_to_team, handle_auto_resolve, handle_escalate

User = get_user_model()


class TicketSourceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="src1", email="src1@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Src Co", owner=self.user)
        self.team.members.add(self.user)

    def test_create_ticket_with_reporter_sets_source(self):
        t = create_ticket_with_reporter(
            user=self.user,
            issue_type="VPN down",
            description="cannot connect",
            category="vpn",
            team=self.team,
            source="slack",
        )
        self.assertEqual(t.source, "slack")

    def test_default_source_is_other(self):
        t = Ticket.objects.create(
            user=self.user, team=self.team, issue_type="x", category="other", status="new"
        )
        self.assertEqual(t.source, "other")

    def test_web_create_path_sets_web(self):
        client = APIClient()
        client.force_authenticate(self.user)
        # Prefer preferences active team when present.
        from base.models import UserPreferences

        prefs, _ = UserPreferences.objects.get_or_create(user=self.user)
        prefs.active_team = self.team
        prefs.save(update_fields=["active_team"])
        resp = client.post(
            "/api/tickets/",
            {
                "issue_type": "Printer jam",
                "description": "office printer",
                "category": "printer",
                "status": "new",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        ticket_id = resp.data.get("ticket_id") or resp.data.get("id")
        t = Ticket.objects.get(pk=ticket_id)
        self.assertEqual(t.source, "web")


class ResolutionLedgerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="led1", email="led1@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Led Co", owner=self.user)
        self.team.members.add(self.user)
        self.ticket = Ticket.objects.create(
            user=self.user,
            team=self.team,
            issue_type="WiFi",
            category="wifi",
            status="open",
            source="web",
            agent_response={"confidence": 0.95, "reasoning": "known fix"},
        )

    def test_record_ai_closed_on_auto_resolve(self):
        with patch("tickets.tasks.schedule_verification_silence") as silence:
            silence.apply_async = MagicMock()
            with patch("integrations.notify.notify_user_auto_resolution"):
                handle_auto_resolve(self.ticket, {"resolution_steps": "reboot"})
        events = list(
            ResolutionEvent.objects.filter(ticket=self.ticket).values_list(
                "event_type", "actor_type"
            )
        )
        self.assertEqual(events, [("ai_closed", "ai")])
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "pending_verification")
        self.assertIsNotNone(self.ticket.verification_due_at)

    def test_record_escalated_on_handle_escalate(self):
        with patch("integrations.notify.notify_escalation"):
            with patch("tickets.notifications.notify_support_escalation"):
                with patch("tickets.views._notify_ticket_status_change"):
                    with patch("tickets.user_email_notify.dispatch_ticket_status_emails"):
                        with patch("automation.hooks.on_ticket_escalated"):
                            handle_escalate(self.ticket, {"reason": "needs human"})
        ev = ResolutionEvent.objects.get(ticket=self.ticket)
        self.assertEqual(ev.event_type, "escalated")
        self.assertEqual(ev.actor_type, "ai")

    def test_human_status_resolve_writes_ledger(self):
        client = APIClient()
        client.force_authenticate(self.user)
        resp = client.post(
            f"/api/tickets/{self.ticket.ticket_id}/status/",
            {"status": "resolved"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        ev = ResolutionEvent.objects.get(ticket=self.ticket, event_type="human_closed")
        self.assertEqual(ev.actor_type, "human")

    def test_immutability(self):
        ev = record_resolution_event(
            ticket=self.ticket,
            event_type="human_closed",
            actor_type="human",
        )
        with self.assertRaises(ValueError):
            ev.event_type = "reopened"
            ev.save()
        with self.assertRaises(ValueError):
            ev.delete()


class ProofMetricsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="prf1", email="prf1@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Prf Co", owner=self.user)
        self.team.members.add(self.user)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _ticket(self, **kwargs):
        defaults = dict(
            user=self.user,
            team=self.team,
            issue_type="x",
            category="other",
            status="open",
            source="web",
        )
        defaults.update(kwargs)
        return Ticket.objects.create(**defaults)

    def test_strict_rate_and_reopen(self):
        a = self._ticket(status="resolved")
        b = self._ticket(status="open")
        c = self._ticket(status="open")  # no ledger
        record_resolution_event(ticket=a, event_type="ai_closed", actor_type="ai")
        record_resolution_event(ticket=b, event_type="ai_closed", actor_type="ai")
        record_resolution_event(ticket=b, event_type="reopened", actor_type="user")

        metrics = compute_proof_metrics(
            Ticket.objects.filter(team=self.team)
        )
        self.assertEqual(metrics["received"], 3)
        self.assertEqual(metrics["ai_closed"], 2)
        self.assertEqual(metrics["ai_closed_stayed_closed"], 1)
        self.assertEqual(metrics["ai_closed_then_reopened"], 1)
        self.assertEqual(metrics["no_ledger_data"], 1)
        self.assertAlmostEqual(metrics["strict_ai_closed_and_stayed_closed_rate_percent"], 100.0 / 3)

    def test_proof_report_api_scoped(self):
        mine = self._ticket()
        other_user = User.objects.create_user(
            username="prf2", email="prf2@example.com", password="pw"
        )
        other_team = Team.objects.create(name="Other", owner=other_user)
        foreign = Ticket.objects.create(
            user=other_user,
            team=other_team,
            issue_type="secret",
            category="other",
            status="resolved",
            source="api",
        )
        record_resolution_event(ticket=mine, event_type="ai_closed", actor_type="ai")
        record_resolution_event(ticket=foreign, event_type="ai_closed", actor_type="ai")

        resp = self.client.get("/api/tickets/proof-report/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["ai_closed"], 1)
        self.assertEqual(resp.data["received"], 1)

    def test_confirmation_zero_until_phase2(self):
        t = self._ticket(status="resolved")
        record_resolution_event(ticket=t, event_type="ai_closed", actor_type="ai")
        metrics = compute_proof_metrics(Ticket.objects.filter(pk=t.pk))
        self.assertEqual(metrics["ai_closed_and_confirmed"], 0)


class ReplayDryRunTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="rpl1", email="rpl1@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Rpl Co", owner=self.user)
        self.team.members.add(self.user)
        self.ticket = Ticket.objects.create(
            user=self.user,
            team=self.team,
            issue_type="VPN",
            description="cannot connect",
            category="vpn",
            status="open",
            source="web",
        )

    @patch("tickets.replay.try_call_agent_analyze")
    @patch("base.agent_usage.try_consume_agent_operation")
    def test_replay_does_not_mutate_or_charge(self, mock_quota, mock_analyze):
        mock_analyze.return_value = (
            {
                "confidence": 0.99,
                "recommended_action": "auto_resolve",
                "solution": {"success_probability": 0.99, "steps": ["reset"]},
                "analysis": {"severity": "low", "category": "vpn"},
            },
            None,
        )
        before_status = self.ticket.status
        before_events = ResolutionEvent.objects.count()

        call_command(
            "replay_report",
            team=str(self.team.id),
            date_from=(timezone.now() - timedelta(days=1)).date().isoformat(),
            date_to=timezone.now().date().isoformat(),
        )

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, before_status)
        self.assertEqual(ResolutionEvent.objects.count(), before_events)
        mock_quota.assert_not_called()
        self.assertTrue(ReplayRun.objects.filter(team=self.team, simulation=True).exists())
        run = ReplayRun.objects.get(team=self.team)
        self.assertEqual(run.summary.get("would_auto_resolve"), 1)


class AssignToTeamRoutingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="asn1", email="asn1@example.com", password="pw"
        )
        self.agent = User.objects.create_user(
            username="asn2", email="asn2@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Asn Co", owner=self.user)
        self.team.members.add(self.user, self.agent)
        self.ticket = Ticket.objects.create(
            user=self.user,
            team=self.team,
            issue_type="Laptop",
            category="laptop",
            status="new",
            source="web",
            agent_response={"confidence": 0.9},
        )

    @patch("tickets.predictive_routing.maybe_apply_predictive_routing")
    def test_assign_to_team_invokes_predictive_routing(self, mock_route):
        def _apply(ticket, auto_assign=True):
            ticket.assigned_to = self.agent
            ticket.status = "assigned"
            ticket.save(update_fields=["assigned_to", "status", "updated_at"])
            return {"auto_assigned": True}

        mock_route.side_effect = _apply
        handle_assign_to_team(self.ticket, {"assigned_team": "IT Support"})
        mock_route.assert_called_once()
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.assigned_to_id, self.agent.id)
