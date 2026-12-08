"""W1: explicit team_id is membership-checked, and the user directory is not global."""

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


class ExplicitTeamScopeTests(TestCase):
    def setUp(self):
        self.owner_a = User.objects.create_user(username="owner-a", email="a@example.com", password="pw")
        self.owner_b = User.objects.create_user(username="owner-b", email="b@example.com", password="pw")
        self.stranger = User.objects.create_user(username="stranger", email="s@example.com", password="pw")
        self.team_a = Team.objects.create(name="Client A", owner=self.owner_a)
        self.team_b = Team.objects.create(name="Client B", owner=self.owner_b)
        self.team_a.members.add(self.owner_a)
        self.team_b.members.add(self.owner_b)
        _prefs(self.owner_a, self.team_a)
        _prefs(self.owner_b, self.team_b)
        self.ticket_a = Ticket.objects.create(
            user=self.owner_a, team=self.team_a, issue_type="reset", status="new",
            description="Reset for A", category="access",
        )
        self.ticket_b = Ticket.objects.create(
            user=self.owner_b, team=self.team_b, issue_type="reset", status="new",
            description="Reset for B", category="access",
        )
        self.client = APIClient()

    def test_list_with_other_team_id_is_forbidden(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(f"/api/tickets/list/?team_id={self.team_b.id}")
        self.assertEqual(resp.status_code, 403)

    def test_list_with_own_team_id_excludes_the_other_client(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(f"/api/tickets/list/?team_id={self.team_a.id}")
        self.assertEqual(resp.status_code, 200)
        ids = [row["ticket_id"] for row in resp.data]
        self.assertIn(self.ticket_a.ticket_id, ids)
        self.assertNotIn(self.ticket_b.ticket_id, ids)

    def test_hub_owner_cannot_read_other_client_ticket_while_naming_this_workspace(self):
        """Owning both clients is not enough when the request names one workspace."""
        self.team_b.owner = self.owner_a
        self.team_b.save(update_fields=["owner"])
        self.team_b.members.add(self.owner_a)
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(
            f"/api/tickets/{self.ticket_b.ticket_id}/?team_id={self.team_a.id}"
        )
        self.assertEqual(resp.status_code, 403)

    def test_stranger_cannot_list_users_from_another_workspace(self):
        self.client.force_authenticate(self.stranger)
        resp = self.client.get("/api/users/")
        self.assertEqual(resp.status_code, 200)
        emails = [row["email"] for row in resp.data]
        self.assertNotIn("a@example.com", emails)
        self.assertNotIn("b@example.com", emails)

    def test_member_cannot_grant_themselves_staff(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.patch(
            f"/api/users/{self.owner_a.id}/",
            {"is_staff": True},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.owner_a.refresh_from_db()
        self.assertFalse(self.owner_a.is_staff)

    def test_member_cannot_delete_another_account(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.delete(f"/api/users/{self.owner_b.id}/delete/")
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.owner_b.pk).exists())

    def test_policies_reject_another_teams_id(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(f"/api/policies/?team_id={self.team_b.id}")
        self.assertEqual(resp.status_code, 403)
