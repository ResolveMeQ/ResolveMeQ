"""Phase 0: Slack/Teams ticket-action authorization."""

from __future__ import annotations

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from base.models import Profile, Team, User, UserPreferences
from integrations.channel_authorization import (
    authorize_channel_ticket_action,
    authorize_or_deny,
    find_linked_slack_user,
    find_linked_teams_user,
    record_channel_authz_denial,
)
from integrations.models import SlackToken, TeamsInstallation
from monitoring.models import ComplianceAuditEvent
from tickets.models import Ticket


class ChannelAuthzUnitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            username="owner", email="owner@example.com", password="pw"
        )
        self.reporter = User.objects.create_user(
            username="U_REPORTER", email="reporter@example.com", password="pw"
        )
        self.member = User.objects.create_user(
            username="member", email="member@example.com", password="pw"
        )
        self.outsider = User.objects.create_user(
            username="outsider", email="outsider@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Authz Team", owner=self.owner)
        self.team.members.add(self.owner, self.reporter, self.member)
        self.other_team = Team.objects.create(name="Other Team", owner=self.outsider)
        self.other_team.members.add(self.outsider)

        for u, team in (
            (self.owner, self.team),
            (self.reporter, self.team),
            (self.member, self.team),
            (self.outsider, self.other_team),
        ):
            prefs, _ = UserPreferences.objects.get_or_create(user=u)
            prefs.active_team = team
            prefs.save(update_fields=["active_team"])

        pref_r, _ = Profile.objects.get_or_create(user=self.reporter)
        pref_r.slack_user_id = "U_REPORTER"
        pref_r.teams_aad_object_id = "aad-reporter"
        pref_r.save(update_fields=["slack_user_id", "teams_aad_object_id"])

        pref_m, _ = Profile.objects.get_or_create(user=self.member)
        pref_m.slack_user_id = "U_MEMBER"
        pref_m.teams_aad_object_id = "aad-member"
        pref_m.save(update_fields=["slack_user_id", "teams_aad_object_id"])

        self.ticket = Ticket.objects.create(
            user=self.reporter,
            team=self.team,
            issue_type="VPN down",
            status="open",
            category="vpn",
        )
        self.foreign_ticket = Ticket.objects.create(
            user=self.outsider,
            team=self.other_team,
            issue_type="Other",
            status="open",
            category="other",
        )
        self.null_team_ticket = Ticket.objects.create(
            user=self.reporter,
            team=None,
            issue_type="Legacy",
            status="open",
            category="other",
        )

    def test_find_linked_users(self):
        self.assertEqual(find_linked_slack_user("U_REPORTER").pk, self.reporter.pk)
        self.assertIsNone(find_linked_slack_user("U_UNKNOWN"))
        self.assertEqual(find_linked_teams_user("aad-reporter").pk, self.reporter.pk)
        self.assertIsNone(find_linked_teams_user("aad-unknown"))

    def test_reporter_can_resolve(self):
        r = authorize_channel_ticket_action(
            channel="slack",
            action="resolve",
            ticket_id=self.ticket.ticket_id,
            actor=self.reporter,
            installation_team=self.team,
        )
        self.assertTrue(r.allowed)

    def test_member_can_resolve_and_escalate_not_confirm(self):
        ok = authorize_channel_ticket_action(
            channel="slack",
            action="resolve",
            ticket_id=self.ticket.ticket_id,
            actor=self.member,
            installation_team=self.team,
        )
        self.assertTrue(ok.allowed)
        esc = authorize_channel_ticket_action(
            channel="teams",
            action="escalate",
            ticket_id=self.ticket.ticket_id,
            actor=self.member,
            installation_team=self.team,
        )
        self.assertTrue(esc.allowed)
        confirm = authorize_channel_ticket_action(
            channel="slack",
            action="confirm_resolution",
            ticket_id=self.ticket.ticket_id,
            actor=self.member,
            installation_team=self.team,
        )
        self.assertFalse(confirm.allowed)
        self.assertEqual(confirm.reason, "reporter_only")

    def test_foreign_ticket_denied(self):
        r = authorize_channel_ticket_action(
            channel="slack",
            action="resolve",
            ticket_id=self.foreign_ticket.ticket_id,
            actor=self.reporter,
            installation_team=self.team,
        )
        self.assertFalse(r.allowed)
        self.assertEqual(r.reason, "team_mismatch")

    def test_null_team_ticket_denied(self):
        r = authorize_channel_ticket_action(
            channel="slack",
            action="resolve",
            ticket_id=self.null_team_ticket.ticket_id,
            actor=self.reporter,
            installation_team=self.team,
        )
        self.assertFalse(r.allowed)
        self.assertEqual(r.reason, "ticket_team_null")

    def test_unlinked_user_denied(self):
        r = authorize_channel_ticket_action(
            channel="slack",
            action="resolve",
            ticket_id=self.ticket.ticket_id,
            actor=None,
            installation_team=self.team,
        )
        self.assertFalse(r.allowed)
        self.assertEqual(r.reason, "unlinked_user")

    def test_missing_installation_team_denied(self):
        r = authorize_channel_ticket_action(
            channel="teams",
            action="resolve",
            ticket_id=self.ticket.ticket_id,
            actor=self.reporter,
            installation_team=None,
        )
        self.assertFalse(r.allowed)
        self.assertEqual(r.reason, "installation_team_missing")

    def test_outsider_same_channel_denied(self):
        r = authorize_channel_ticket_action(
            channel="slack",
            action="ask_again",
            ticket_id=self.ticket.ticket_id,
            actor=self.outsider,
            installation_team=self.team,
        )
        self.assertFalse(r.allowed)
        self.assertEqual(r.reason, "access_denied")

    def test_reporter_feedback_allowed(self):
        r = authorize_channel_ticket_action(
            channel="slack",
            action="feedback",
            ticket_id=self.ticket.ticket_id,
            actor=self.reporter,
            installation_team=self.team,
        )
        self.assertTrue(r.allowed)

    def test_denial_writes_rate_limited_audit(self):
        authorize_or_deny(
            channel="slack",
            action="resolve",
            ticket_id=self.foreign_ticket.ticket_id,
            actor=self.reporter,
            installation_team=self.team,
        )
        authorize_or_deny(
            channel="slack",
            action="resolve",
            ticket_id=self.foreign_ticket.ticket_id,
            actor=self.reporter,
            installation_team=self.team,
        )
        events = ComplianceAuditEvent.objects.filter(
            event_type="security.channel_action_denied"
        )
        self.assertEqual(events.count(), 1)
        ev = events.get()
        self.assertEqual(ev.metadata.get("reason"), "team_mismatch")
        self.assertNotIn("body", ev.metadata)

    def test_matrix_for_every_ticket_id_action(self):
        """Foreign / unauthorized / reporter / null-team / unlinked for each action."""
        from integrations.channel_authorization import ALL_CHANNEL_TICKET_ACTIONS

        access_ok = {"resolve", "escalate", "ask_again"}
        reporter_only = {"confirm_resolution", "reopen", "feedback", "clarify"}
        self.assertEqual(ALL_CHANNEL_TICKET_ACTIONS, access_ok | reporter_only)

        for action in sorted(ALL_CHANNEL_TICKET_ACTIONS):
            foreign = authorize_channel_ticket_action(
                channel="slack",
                action=action,
                ticket_id=self.foreign_ticket.ticket_id,
                actor=self.reporter,
                installation_team=self.team,
            )
            self.assertFalse(foreign.allowed, action)
            self.assertEqual(foreign.reason, "team_mismatch", action)

            outsider = authorize_channel_ticket_action(
                channel="teams",
                action=action,
                ticket_id=self.ticket.ticket_id,
                actor=self.outsider,
                installation_team=self.team,
            )
            self.assertFalse(outsider.allowed, action)
            # Same-team unauthorized: portal access denied, or reporter-only gate.
            self.assertIn(
                outsider.reason,
                {"access_denied", "reporter_only"},
                action,
            )

            null_team = authorize_channel_ticket_action(
                channel="slack",
                action=action,
                ticket_id=self.null_team_ticket.ticket_id,
                actor=self.reporter,
                installation_team=self.team,
            )
            self.assertFalse(null_team.allowed, action)
            self.assertEqual(null_team.reason, "ticket_team_null", action)

            unlinked = authorize_channel_ticket_action(
                channel="slack",
                action=action,
                ticket_id=self.ticket.ticket_id,
                actor=None,
                installation_team=self.team,
            )
            self.assertFalse(unlinked.allowed, action)
            self.assertEqual(unlinked.reason, "unlinked_user", action)

            reporter = authorize_channel_ticket_action(
                channel="slack",
                action=action,
                ticket_id=self.ticket.ticket_id,
                actor=self.reporter,
                installation_team=self.team,
            )
            self.assertTrue(reporter.allowed, action)

            member = authorize_channel_ticket_action(
                channel="slack",
                action=action,
                ticket_id=self.ticket.ticket_id,
                actor=self.member,
                installation_team=self.team,
            )
            if action in access_ok:
                self.assertTrue(member.allowed, action)
            else:
                self.assertFalse(member.allowed, action)
                self.assertEqual(member.reason, "reporter_only", action)


@override_settings(
    TEAMS_APP_ID="test-app-id",
    TEAMS_APP_PASSWORD="test-app-password",
)
class TeamsChannelAuthzIntegrationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.messages_url = reverse("teams_messages")
        self.owner = User.objects.create_user(
            username="towner", email="towner@example.com", password="pw"
        )
        self.reporter = User.objects.create_user(
            username="treporter", email="treporter@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Teams Authz", owner=self.owner)
        self.team.members.add(self.owner, self.reporter)
        prefs, _ = UserPreferences.objects.get_or_create(user=self.reporter)
        prefs.active_team = self.team
        prefs.save(update_fields=["active_team"])
        profile, _ = Profile.objects.get_or_create(user=self.reporter)
        profile.teams_aad_object_id = "aad-reporter"
        profile.teams_tenant_id = "tenant-1"
        profile.save(update_fields=["teams_aad_object_id", "teams_tenant_id"])
        self.installation = TeamsInstallation.objects.create(
            tenant_id="tenant-1",
            teams_team_id="19:team1@thread.tacv2",
            conversation_id="19:conv1@thread.tacv2",
            service_url="https://smba.trafficmanager.net/amer/",
            resolvemeq_team=self.team,
            installed_by=self.owner,
            is_active=True,
        )
        self.ticket = Ticket.objects.create(
            user=self.reporter,
            team=self.team,
            issue_type="Teams issue",
            status="open",
            category="other",
        )
        other_owner = User.objects.create_user(
            username="othero", email="othero@example.com", password="pw"
        )
        self.other_team = Team.objects.create(name="Other Teams", owner=other_owner)
        self.foreign = Ticket.objects.create(
            user=other_owner,
            team=self.other_team,
            issue_type="Foreign",
            status="open",
            category="other",
        )

    def _activity(self, **value):
        return {
            "type": "message",
            "serviceUrl": "https://smba.trafficmanager.net/amer/",
            "from": {"id": "29:abc", "aadObjectId": "aad-reporter", "name": "Reporter"},
            "conversation": {"id": "19:conv1@thread.tacv2"},
            "channelData": {
                "tenant": {"id": "tenant-1"},
                "team": {"id": "19:team1@thread.tacv2"},
            },
            "value": value,
        }

    def _post(self, body):
        return self.client.post(
            self.messages_url,
            data=json.dumps(body),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer faketoken",
        )

    @patch("integrations.teams_views.verify_teams_request", return_value=True)
    @patch("integrations.teams_views._send_raw")
    def test_resolve_foreign_ticket_denied(self, mock_send, _verify):
        resp = self._post(
            self._activity(action="resolve_ticket", ticket_id=self.foreign.ticket_id)
        )
        self.assertEqual(resp.status_code, 200)
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.status, "open")
        self.assertTrue(
            ComplianceAuditEvent.objects.filter(
                event_type="security.channel_action_denied"
            ).exists()
        )

    @patch("integrations.teams_views.verify_teams_request", return_value=True)
    @patch("integrations.teams_views._send_raw")
    def test_resolve_reporter_success(self, mock_send, _verify):
        resp = self._post(
            self._activity(action="resolve_ticket", ticket_id=self.ticket.ticket_id)
        )
        self.assertEqual(resp.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")

    @patch("integrations.teams_views.verify_teams_request", return_value=True)
    @patch("integrations.teams_views._send_raw")
    def test_personal_chat_without_team_id_denied(self, mock_send, _verify):
        body = self._activity(action="resolve_ticket", ticket_id=self.ticket.ticket_id)
        body["channelData"] = {"tenant": {"id": "tenant-1"}}  # no team
        resp = self._post(body)
        self.assertEqual(resp.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")

    @patch("integrations.teams_views.verify_teams_request", return_value=True)
    @patch("integrations.teams_views._send_raw")
    def test_unlinked_aad_denied(self, mock_send, _verify):
        body = self._activity(action="resolve_ticket", ticket_id=self.ticket.ticket_id)
        body["from"] = {"id": "29:x", "aadObjectId": "aad-unknown", "name": "X"}
        resp = self._post(body)
        self.assertEqual(resp.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")


class SlackChannelAuthzIntegrationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.actions_url = reverse("slack_interactive_action")
        self.owner = User.objects.create_user(
            username="sowner", email="sowner@example.com", password="pw"
        )
        self.reporter = User.objects.create_user(
            username="U_SLACK_REP", email="srep@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Slack Authz", owner=self.owner)
        self.team.members.add(self.owner, self.reporter)
        prefs, _ = UserPreferences.objects.get_or_create(user=self.reporter)
        prefs.active_team = self.team
        prefs.save(update_fields=["active_team"])
        profile, _ = Profile.objects.get_or_create(user=self.reporter)
        profile.slack_user_id = "U_SLACK_REP"
        profile.save(update_fields=["slack_user_id"])
        self.install = SlackToken.objects.create(
            access_token="xoxb-test",
            team_id="T_AUTHZ",
            resolvemeq_team=self.team,
            installed_by=self.owner,
            is_active=True,
        )
        self.ticket = Ticket.objects.create(
            user=self.reporter,
            team=self.team,
            issue_type="Slack issue",
            status="open",
            category="other",
        )
        other = User.objects.create_user(
            username="sother", email="sother@example.com", password="pw"
        )
        self.other_team = Team.objects.create(name="Slack Other", owner=other)
        self.foreign = Ticket.objects.create(
            user=other,
            team=self.other_team,
            issue_type="Foreign Slack",
            status="open",
            category="other",
        )

    def _payload(self, *, action_id, value, user_id="U_SLACK_REP"):
        return {
            "type": "block_actions",
            "team": {"id": "T_AUTHZ"},
            "user": {"id": user_id},
            "response_url": "https://hooks.slack.com/actions/test",
            "message": {"ts": "1.2"},
            "actions": [{"action_id": action_id, "value": value}],
        }

    @patch("integrations.views.verify_slack_request", return_value=True)
    @patch("integrations.views.requests.post")
    @patch("integrations.slack_installation.slack_api_post")
    def test_resolve_foreign_denied(self, _api, mock_post, _verify):
        payload = self._payload(
            action_id="resolve_ticket",
            value=f"resolve_{self.foreign.ticket_id}",
        )
        resp = self.client.post(
            self.actions_url, data={"payload": json.dumps(payload)}
        )
        self.assertEqual(resp.status_code, 200)
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.status, "open")

    @patch("integrations.views.verify_slack_request", return_value=True)
    @patch("integrations.views.requests.post")
    @patch("integrations.slack_installation.slack_api_post")
    def test_resolve_reporter_success(self, _api, mock_post, _verify):
        payload = self._payload(
            action_id="resolve_ticket",
            value=f"resolve_{self.ticket.ticket_id}",
        )
        resp = self.client.post(
            self.actions_url, data={"payload": json.dumps(payload)}
        )
        self.assertEqual(resp.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")

    @patch("integrations.views.verify_slack_request", return_value=True)
    @patch("integrations.views.requests.post")
    def test_unlinked_slack_user_denied(self, mock_post, _verify):
        payload = self._payload(
            action_id="resolve_ticket",
            value=f"resolve_{self.ticket.ticket_id}",
            user_id="U_UNKNOWN",
        )
        resp = self.client.post(
            self.actions_url, data={"payload": json.dumps(payload)}
        )
        self.assertEqual(resp.status_code, 200)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")

    @patch("integrations.views.verify_slack_request", return_value=True)
    @patch("integrations.views.requests.post")
    def test_null_team_ticket_denied_on_confirm(self, mock_post, _verify):
        null_ticket = Ticket.objects.create(
            user=self.reporter,
            team=None,
            issue_type="Null team",
            status="open",
            category="other",
        )
        payload = self._payload(
            action_id="confirm_resolution",
            value=f"confirm_resolved_{null_ticket.ticket_id}",
        )
        resp = self.client.post(
            self.actions_url, data={"payload": json.dumps(payload)}
        )
        self.assertEqual(resp.status_code, 200)
        null_ticket.refresh_from_db()
        self.assertEqual(null_ticket.status, "open")
        self.assertTrue(
            ComplianceAuditEvent.objects.filter(
                event_type="security.channel_action_denied",
                metadata__reason="ticket_team_null",
            ).exists()
            or ComplianceAuditEvent.objects.filter(
                event_type="security.channel_action_denied"
            )
            .filter(summary__icontains="ticket_team_null")
            .exists()
            or any(
                e.metadata.get("reason") == "ticket_team_null"
                for e in ComplianceAuditEvent.objects.filter(
                    event_type="security.channel_action_denied"
                )
            )
        )
