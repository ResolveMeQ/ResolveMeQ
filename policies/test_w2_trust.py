"""W2: autonomous mode is refused until earned, and ticket directory actions stay scoped."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from base.models import Profile, Team, UserPreferences
from policies.gate import ensure_default_policies, get_or_create_team_settings
from policies.models import ActionPolicy, ActionType, PolicyExecution, PolicyMode
from tickets.models import Ticket

User = get_user_model()


def _owner(username, email, team_name):
    user = User.objects.create_user(username=username, email=email, password="pw")
    team = Team.objects.create(name=team_name, owner=user)
    team.members.add(user)
    prefs, _ = UserPreferences.objects.get_or_create(user=user)
    prefs.active_team = team
    prefs.save()
    return user, team


class AutonomousEligibilityTests(TestCase):
    def setUp(self):
        self.owner, self.team = _owner("w2-owner", "w2@example.com", "W2 Co")
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        ensure_default_policies(self.team)
        self.policy = ActionPolicy.objects.get(team=self.team, action_type=ActionType.PASSWORD_RESET)

    def test_ineligible_autonomous_is_refused(self):
        resp = self.client.patch(
            f"/api/policies/{self.policy.id}/",
            {"mode": "autonomous", "team_id": str(self.team.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.mode, PolicyMode.SUPERVISED)

    def test_eligible_autonomous_is_accepted(self):
        settings_obj = get_or_create_team_settings(self.team)
        settings_obj.min_sample_size = 1
        settings_obj.eligibility_success_rate = 0
        settings_obj.save()
        PolicyExecution.objects.create(
            team=self.team,
            policy=self.policy,
            action_type=ActionType.PASSWORD_RESET,
            mode_at_execution=PolicyMode.SUPERVISED,
            target_account="a@example.com",
            status="success",
        )
        resp = self.client.patch(
            f"/api/policies/{self.policy.id}/",
            {"mode": "autonomous", "team_id": str(self.team.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.mode, PolicyMode.AUTONOMOUS)

    def test_already_autonomous_can_be_saved_without_a_new_sample(self):
        self.policy.mode = PolicyMode.AUTONOMOUS
        self.policy.save(update_fields=["mode"])
        resp = self.client.patch(
            f"/api/policies/{self.policy.id}/",
            {"mode": "autonomous", "team_id": str(self.team.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.mode, PolicyMode.AUTONOMOUS)


class PolicyExecutionReadTests(TestCase):
    def setUp(self):
        self.owner_a, self.team_a = _owner("w2-a", "w2a@example.com", "Client A")
        self.owner_b, self.team_b = _owner("w2-b", "w2b@example.com", "Client B")
        self.ticket = Ticket.objects.create(
            user=self.owner_a,
            team=self.team_a,
            issue_type="reset",
            status="new",
            description="Reset",
            category="access",
        )
        self.execution = PolicyExecution.objects.create(
            team=self.team_a,
            action_type=ActionType.PASSWORD_RESET,
            mode_at_execution=PolicyMode.SUPERVISED,
            target_account="person@example.com",
            status="blocked",
            message="supervised_confirm_required",
            detail={"secret": "do-not-return"},
            ticket=self.ticket,
        )
        self.client = APIClient()

    def test_member_sees_mode_status_and_reason_without_detail(self):
        self.client.force_authenticate(self.owner_a)
        resp = self.client.get(
            f"/api/tickets/{self.ticket.ticket_id}/policy-executions/?team_id={self.team_a.id}"
        )
        self.assertEqual(resp.status_code, 200)
        row = resp.data["executions"][0]
        self.assertEqual(row["mode_at_execution"], "supervised")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["message"], "supervised_confirm_required")
        self.assertNotIn("detail", row)
        self.assertNotIn("target_account", row)
        self.assertNotIn("do-not-return", str(resp.data))

    def test_other_workspace_cannot_read_the_ticket(self):
        self.client.force_authenticate(self.owner_b)
        resp = self.client.get(
            f"/api/tickets/{self.ticket.ticket_id}/policy-executions/?team_id={self.team_b.id}"
        )
        self.assertEqual(resp.status_code, 403)


class ProfileStaffFlagTests(TestCase):
    def test_profile_reports_own_staff_flag_and_ignores_a_write(self):
        user = User.objects.create_user(username="w2-staff", email="staff@example.com", password="pw")
        Profile.objects.get_or_create(user=user)
        client = APIClient()
        client.force_authenticate(user)
        reading = client.get("/api/auth/profile/")
        self.assertEqual(reading.status_code, 200)
        self.assertIs(reading.data["is_staff"], False)

        client.patch("/api/auth/profile/", {"is_staff": True}, format="json")
        user.refresh_from_db()
        self.assertFalse(user.is_staff)

        user.is_staff = True
        user.save(update_fields=["is_staff"])
        again = client.get("/api/auth/profile/")
        self.assertIs(again.data["is_staff"], True)
