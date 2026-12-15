"""Phase 3: ActionPolicy gate, identity verification, agent cannot bypass."""

from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from base.models import Team, UserPreferences
from policies.earned_autonomy import compute_action_performance, maybe_demote_policy
from policies.gate import evaluate_execution
from policies.identity import consume_challenge, start_channel_challenge
from policies.models import ActionPolicy, ActionType, PolicyExecution, PolicyMode
from tickets.models import Ticket
from workflows.models import WorkflowTemplate
from workflows.services import start_workflow

User = get_user_model()


def _team_user():
    owner = User.objects.create_user(username="pol1", email="pol1@example.com", password="pw")
    team = Team.objects.create(name="Policy Co", owner=owner)
    team.members.add(owner)
    prefs, _ = UserPreferences.objects.get_or_create(user=owner)
    prefs.active_team = team
    prefs.save()
    return owner, team


class IdentityVerificationTests(TestCase):
    def test_challenge_replay_rejected(self):
        user, team = _team_user()
        evidence, challenge, code = start_channel_challenge(
            team=team,
            action_type=ActionType.PASSWORD_RESET,
            target_account="user@example.com",
            requester=user,
        )
        ok1, _, _ = consume_challenge(challenge.id, code)
        self.assertTrue(ok1)
        ok2, reason, _ = consume_challenge(challenge.id, code)
        self.assertFalse(ok2)
        self.assertEqual(reason, "challenge_replay")


class GateTests(TestCase):
    def setUp(self):
        self.user, self.team = _team_user()

    def test_defaults_to_supervised(self):
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="reset_password",
            target_account="a@example.com",
            confirm=False,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.mode, PolicyMode.SUPERVISED)

    @override_settings(AUTONOMY_GLOBAL_KILL_SWITCH=True)
    def test_global_kill_switch(self):
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="reset_password",
            target_account="a@example.com",
            confirm=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "global_kill_switch")

    def test_unsupported_okta_license_revoke(self):
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="revoke_license",
            target_account="a@example.com",
            confirm=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "unsupported_provider_action")

    def test_unsupported_okta_license_assign(self):
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="assign_license",
            target_account="a@example.com",
            confirm=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "unsupported_provider_action")

    def test_group_add_passes_capability_gate(self):
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="add_to_group",
            target_account="a@example.com",
            confirm=True,
        )
        self.assertNotEqual(decision.reason, "unsupported_provider_action")
        self.assertEqual(decision.reason, "identity_verification_required")

    def test_google_mfa_passes_capability_gate(self):
        decision = evaluate_execution(
            team=self.team,
            connector="google_workspace",
            connector_action="mfa_reset",
            target_account="a@example.com",
            confirm=True,
        )
        self.assertNotEqual(decision.reason, "unsupported_provider_action")
        self.assertEqual(decision.reason, "identity_verification_required")

    def test_user_onboard_passes_capability_gate(self):
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="create_user",
            target_account="new@example.com",
            confirm=True,
        )
        self.assertNotEqual(decision.reason, "unsupported_provider_action")
        self.assertEqual(decision.reason, "identity_verification_required")

    def test_agent_autonomous_intent_still_needs_verification(self):
        policy = ActionPolicy.objects.get_or_create(
            team=self.team,
            action_type=ActionType.PASSWORD_RESET,
            defaults={"mode": PolicyMode.AUTONOMOUS},
        )[0]
        policy.mode = PolicyMode.AUTONOMOUS
        policy.save()
        decision = evaluate_execution(
            team=self.team,
            connector="okta",
            connector_action="reset_password",
            target_account="a@example.com",
            confirm=False,
            autonomous_intent=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "identity_verification_required")


class AgentCannotBypassPolicyTests(TestCase):
    """Security: manipulated agent payload must not execute a disallowed action."""

    def setUp(self):
        self.user, self.team = _team_user()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        ActionPolicy.objects.update_or_create(
            team=self.team,
            action_type=ActionType.USER_OFFBOARD,
            defaults={"mode": PolicyMode.OFF},
        )
        from integrations.models import OktaInstallation

        OktaInstallation.objects.create(
            resolvemeq_team=self.team,
            okta_domain="dev-sec",
            issuer_url="https://dev-sec.okta.com/oauth2/default",
            access_token="t",
            refresh_token="r",
            is_active=True,
            installed_by=self.user,
        )
        template = WorkflowTemplate.objects.create(
            name="Sec offboard",
            trigger_category="offboarding",
            team=None,
            steps=[
                {
                    "title": "Deactivate",
                    "description": "",
                    "assignee_team": "IT",
                    "step_type": "auto_action",
                    "due_days": 1,
                    "auto_action": {
                        "connector": "okta",
                        "action": "deactivate_user",
                        "email_from": "ticket_reporter",
                    },
                }
            ],
        )
        ticket = Ticket.objects.create(
            user=self.user, team=self.team, issue_type="Off", category="offboarding", status="new"
        )
        self.workflow = start_workflow(template=template, ticket=ticket, team=self.team, started_by=self.user)
        self.step = self.workflow.steps.first()

    @patch("integrations.connectors.okta.run_okta_action")
    def test_policy_off_blocks_even_with_confirm_and_forged_autonomous_flag(self, mock_action):
        url = f"/api/workflows/{self.workflow.id}/steps/{self.step.id}/auto-action/"
        # Malicious client tries to force autonomy + confirm without verification.
        resp = self.client.post(
            url,
            {"confirm": True, "autonomous_intent": True, "recommended_action": "deactivate_user"},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["passed"])
        self.assertIn("policy", resp.data["message"].lower())
        mock_action.assert_not_called()


class DemotionTests(TestCase):
    def test_auto_demote_on_failures(self):
        user, team = _team_user()
        policy, _ = ActionPolicy.objects.update_or_create(
            team=team,
            action_type=ActionType.PASSWORD_RESET,
            defaults={"mode": PolicyMode.AUTONOMOUS},
        )
        settings = __import__("policies.gate", fromlist=["get_or_create_team_settings"]).get_or_create_team_settings(team)
        settings.failure_demote_window = 5
        settings.failure_demote_rate = 0.4
        settings.save()
        for i in range(5):
            PolicyExecution.objects.create(
                team=team,
                policy=policy,
                action_type=ActionType.PASSWORD_RESET,
                mode_at_execution=PolicyMode.AUTONOMOUS,
                connector="okta",
                target_account=f"u{i}@example.com",
                status="failed" if i < 3 else "success",
            )
        reason = maybe_demote_policy(policy)
        self.assertIsNotNone(reason)
        policy.refresh_from_db()
        self.assertEqual(policy.mode, PolicyMode.SUPERVISED)

    def test_insufficient_sample_not_eligible(self):
        user, team = _team_user()
        report = compute_action_performance(team, ActionType.PASSWORD_RESET)
        self.assertFalse(report["eligible_for_autonomous"])
        self.assertEqual(report["sample_size"], 0)


@override_settings(TEST_DISABLE_AGENT=True)
class PostcheckHonestyTests(TestCase):
    def test_microsoft_add_to_group_requires_membership(self):
        from policies.postcheck import run_postcheck

        with patch(
            "integrations.connectors.microsoft365.get_active_installation",
            return_value=object(),
        ), patch(
            "integrations.connectors.microsoft365.find_user_by_email",
            return_value={"id": "u1", "accountEnabled": True},
        ), patch(
            "integrations.connectors.microsoft365.user_in_group",
            return_value=(True, "User is in Microsoft 365 group g1."),
        ):
            ok, msg, meta = run_postcheck(
                connector="microsoft365",
                action="add_to_group",
                email="a@example.com",
                team_id=1,
                detail={"group_id": "g1"},
            )
        self.assertTrue(ok)
        self.assertIn("group", msg.lower())
        self.assertEqual(meta.get("group_id"), "g1")

    def test_microsoft_add_to_group_fails_without_membership(self):
        from policies.postcheck import run_postcheck

        with patch(
            "integrations.connectors.microsoft365.get_active_installation",
            return_value=object(),
        ), patch(
            "integrations.connectors.microsoft365.find_user_by_email",
            return_value={"id": "u1", "accountEnabled": True},
        ), patch(
            "integrations.connectors.microsoft365.user_in_group",
            return_value=(False, "User is not in Microsoft 365 group g1."),
        ):
            ok, msg, _meta = run_postcheck(
                connector="microsoft365",
                action="add_to_group",
                email="a@example.com",
                team_id=1,
                detail={"group_id": "g1"},
            )
        self.assertFalse(ok)

    def test_microsoft_mfa_ack_is_session_only(self):
        from policies.postcheck import run_postcheck

        with patch(
            "integrations.connectors.microsoft365.get_active_installation",
            return_value=object(),
        ), patch(
            "integrations.connectors.microsoft365.find_user_by_email",
            return_value={"id": "u1", "accountEnabled": True},
        ):
            ok, msg, meta = run_postcheck(
                connector="microsoft365",
                action="mfa_reset",
                email="a@example.com",
                team_id=1,
                detail={},
            )
        self.assertTrue(ok)
        self.assertEqual(msg, "session_revoke_ack_mfa_methods_unverified")
        self.assertIn("revokeSignInSessions", meta.get("note", ""))

    def test_google_mfa_checks_2sv_flags(self):
        from policies.postcheck import run_postcheck

        with patch(
            "integrations.connectors.google_workspace.get_active_installation",
            return_value=object(),
        ), patch(
            "integrations.connectors.google_workspace.find_user_by_email",
            return_value={"suspended": False, "isEnrolledIn2Sv": False, "isEnforcedIn2Sv": False},
        ):
            ok, _msg, meta = run_postcheck(
                connector="google_workspace",
                action="mfa_reset",
                email="a@example.com",
                team_id=1,
                detail={},
            )
        self.assertTrue(ok)
        self.assertFalse(meta.get("isEnrolledIn2Sv"))

    def test_capability_notes_include_m365_mfa(self):
        from policies.capabilities import capability_notes
        from policies.models import ActionType

        notes = capability_notes()
        self.assertIn("microsoft365", notes)
        self.assertIn(ActionType.MFA_RESET, notes["microsoft365"])
        self.assertIn("session", notes["microsoft365"][ActionType.MFA_RESET].lower())
