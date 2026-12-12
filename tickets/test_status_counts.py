"""Status counts cover every visible ticket, with the same scope as the ticket list."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from base.models import Team, UserPreferences
from tickets.models import Ticket

User = get_user_model()


def _prefs(user, team):
    prefs, _ = UserPreferences.objects.get_or_create(user=user)
    prefs.active_team = team
    prefs.save()


def _ticket(user, team, status):
    return Ticket.objects.create(
        user=user, team=team, issue_type="reset", status=status,
        description="Reset", category="access",
    )


class TicketStatusCountsTests(TestCase):
    def setUp(self):
        self.owner_a = User.objects.create_user(username="owner-a", email="a@example.com", password="pw")
        self.owner_b = User.objects.create_user(username="owner-b", email="b@example.com", password="pw")
        self.team_a = Team.objects.create(name="Client A", owner=self.owner_a)
        self.team_b = Team.objects.create(name="Client B", owner=self.owner_b)
        self.team_a.members.add(self.owner_a)
        self.team_b.members.add(self.owner_b)
        _prefs(self.owner_a, self.team_a)
        _prefs(self.owner_b, self.team_b)
        self.client = APIClient()

    def test_counts_every_ticket_not_just_the_first_page(self):
        for _ in range(105):
            _ticket(self.owner_a, self.team_a, "pending_verification")
        _ticket(self.owner_a, self.team_a, "escalated")
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(f"/api/tickets/counts/?team_id={self.team_a.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["by_status"]["pending_verification"], 105)
        self.assertEqual(resp.data["by_status"]["escalated"], 1)
        self.assertEqual(resp.data["total"], 106)

    def test_every_status_is_present_and_legacy_spelling_folds_in(self):
        _ticket(self.owner_a, self.team_a, "in-progress")
        _ticket(self.owner_a, self.team_a, "in_progress")
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get("/api/tickets/counts/")
        self.assertEqual(resp.status_code, 200)
        by_status = resp.data["by_status"]
        self.assertEqual(by_status["in_progress"], 2)
        self.assertNotIn("in-progress", by_status)
        for value, _ in Ticket.STATUS_CHOICES:
            self.assertIn(value, by_status)
        self.assertEqual(by_status["resolved"], 0)

    def test_other_workspace_is_not_counted(self):
        _ticket(self.owner_a, self.team_a, "escalated")
        _ticket(self.owner_b, self.team_b, "escalated")
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(f"/api/tickets/counts/?team_id={self.team_a.id}")
        self.assertEqual(resp.data["by_status"]["escalated"], 1)

    def test_naming_a_workspace_you_do_not_belong_to_is_forbidden(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(f"/api/tickets/counts/?team_id={self.team_b.id}")
        self.assertEqual(resp.status_code, 403)

    def test_counts_match_the_list(self):
        for status in ("new", "escalated", "resolved", "pending_verification"):
            _ticket(self.owner_a, self.team_a, status)
        self.client.force_authenticate(self.owner_a)
        listed = self.client.get(f"/api/tickets/list/?team_id={self.team_a.id}").data
        counts = self.client.get(f"/api/tickets/counts/?team_id={self.team_a.id}").data
        self.assertEqual(counts["total"], len(listed))

    def test_requires_login(self):
        resp = self.client.get("/api/tickets/counts/")
        self.assertIn(resp.status_code, (401, 403))
