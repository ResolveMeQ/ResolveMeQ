"""Phase 0: Slack/Teams inbound rate limiting."""

from __future__ import annotations

import json
from unittest.mock import patch

from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from base.models import Team, User
from integrations.channel_rate_limit import allow_channel_request
from integrations.models import TeamsInstallation


class ChannelRateLimitUnitTests(TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(CHANNEL_INBOUND_RATE_LIMIT=3, CHANNEL_INBOUND_RATE_WINDOW_SECONDS=60)
    def test_allows_until_limit_then_blocks(self):
        self.assertTrue(allow_channel_request(channel="test", bucket="b1"))
        self.assertTrue(allow_channel_request(channel="test", bucket="b1"))
        self.assertTrue(allow_channel_request(channel="test", bucket="b1"))
        self.assertFalse(allow_channel_request(channel="test", bucket="b1"))
        # Different bucket is independent.
        self.assertTrue(allow_channel_request(channel="test", bucket="b2"))


@override_settings(
    CHANNEL_INBOUND_RATE_LIMIT=2,
    CHANNEL_INBOUND_RATE_WINDOW_SECONDS=60,
    TEAMS_APP_ID="test-app-id",
    TEAMS_APP_PASSWORD="test-app-password",
)
class TeamsInboundRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.url = reverse("teams_messages")
        owner = User.objects.create_user(
            username="rlowner", email="rlowner@example.com", password="pw"
        )
        self.team = Team.objects.create(name="RL Team", owner=owner)
        TeamsInstallation.objects.create(
            tenant_id="tenant-rl",
            teams_team_id="19:rl@thread.tacv2",
            conversation_id="19:rlconv@thread.tacv2",
            service_url="https://smba.trafficmanager.net/amer/",
            resolvemeq_team=self.team,
            installed_by=owner,
            is_active=True,
        )

    def _body(self):
        return {
            "type": "message",
            "text": "hello",
            "serviceUrl": "https://smba.trafficmanager.net/amer/",
            "from": {"id": "29:x", "aadObjectId": "aad-x", "name": "X"},
            "conversation": {"id": "19:rlconv@thread.tacv2"},
            "channelData": {
                "tenant": {"id": "tenant-rl"},
                "team": {"id": "19:rl@thread.tacv2"},
            },
        }

    @patch("integrations.teams_views.verify_teams_request", return_value=True)
    @patch(
        "integrations.teams_views._handle_text_message",
        return_value=HttpResponse(status=200),
    )
    def test_teams_returns_429_when_over_limit(self, _handler, _verify):
        for _ in range(2):
            resp = self.client.post(
                self.url,
                data=json.dumps(self._body()),
                content_type="application/json",
                HTTP_AUTHORIZATION="Bearer faketoken",
            )
            self.assertEqual(resp.status_code, 200)
        resp = self.client.post(
            self.url,
            data=json.dumps(self._body()),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer faketoken",
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Retry-After", resp.headers)


@override_settings(CHANNEL_INBOUND_RATE_LIMIT=2, CHANNEL_INBOUND_RATE_WINDOW_SECONDS=60)
class SlackInboundRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.url = reverse("slack_interactive_action")

    @patch("integrations.views.verify_slack_request", return_value=True)
    def test_slack_actions_returns_429_when_over_limit(self, _verify):
        payload = {
            "type": "block_actions",
            "team": {"id": "T_RL"},
            "user": {"id": "U_RL"},
            "actions": [{"action_id": "noop", "value": "x"}],
        }
        for _ in range(2):
            resp = self.client.post(
                self.url, data={"payload": json.dumps(payload)}
            )
            # May be 200 even for noop — rate limit runs before action dispatch.
            self.assertNotEqual(resp.status_code, 429)
        resp = self.client.post(self.url, data={"payload": json.dumps(payload)})
        self.assertEqual(resp.status_code, 429)
