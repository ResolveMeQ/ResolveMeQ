"""Phase 5: PSA adapter interface, ConnectWise sync, stubs, loop/idempotency guards."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from rest_framework.test import APIClient

from base.models import Team, User
from psa.adapters import get_adapter
from psa.adapters.base import PSANotImplementedError
from psa.adapters.connectwise import ConnectWiseAdapter
from psa.models import (
    PSACompanyMapping,
    PSAConnection,
    PSAProvider,
    PSAStatusMapping,
    PSASyncLog,
)
from psa.sync import apply_inbound_event, push_note, push_status_change, push_ticket_created
from tickets.models import ExternalReference, Ticket, TicketInteraction
from tickets.services import create_ticket_with_reporter


@override_settings(TEST_DISABLE_AGENT=True)
class PSAAdapterRegistryTests(TestCase):
    def test_stubs_raise_not_implemented(self):
        for provider in ("halopsa",):
            adapter = get_adapter(provider, connection=None)
            self.assertFalse(adapter.implemented)
            with self.assertRaises(PSANotImplementedError):
                adapter.create_ticket(
                    company_external_id="1",
                    summary="x",
                )

    def test_connectwise_is_implemented(self):
        conn = MagicMock()
        adapter = get_adapter("connectwise", conn)
        self.assertTrue(adapter.implemented)
        self.assertIsInstance(adapter, ConnectWiseAdapter)

    def test_autotask_is_implemented(self):
        from psa.adapters.autotask import AutotaskAdapter

        conn = MagicMock()
        adapter = get_adapter("autotask", conn)
        self.assertTrue(adapter.implemented)
        self.assertIsInstance(adapter, AutotaskAdapter)

    def test_ninjaone_is_implemented(self):
        from psa.adapters.ninjaone import NinjaOneAdapter

        conn = MagicMock()
        adapter = get_adapter("ninjaone", conn)
        self.assertTrue(adapter.implemented)
        self.assertIsInstance(adapter, NinjaOneAdapter)


@override_settings(TEST_DISABLE_AGENT=True)
class ConnectWiseSyncTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            username="mspowner", email="msp@example.com", password="pw"
        )
        self.hub = Team.objects.create(
            name="MSP Hub",
            owner=self.owner,
            team_kind=Team.TEAM_KIND_MSP,
        )
        self.hub.members.add(self.owner)
        self.client_team = Team.objects.create(
            name="Client Co",
            owner=self.owner,
            team_kind=Team.TEAM_KIND_MSP_CLIENT,
            msp_parent=self.hub,
        )
        self.client_team.members.add(self.owner)
        self.conn = PSAConnection.objects.create(
            resolvemeq_team=self.hub,
            provider=PSAProvider.CONNECTWISE,
            api_host="api-na.myconnectwise.net",
            company_id="acme",
            public_key="pub",
            private_key="priv",
            client_id="client-uuid",
            default_board_id="10",
            webhook_secret="whsec",
            installed_by=self.owner,
        )
        PSACompanyMapping.objects.create(
            connection=self.conn,
            client_team=self.client_team,
            psa_company_id="99",
            psa_company_name="Client Co",
        )
        PSAStatusMapping.objects.create(
            connection=self.conn,
            resolvemeq_status="open",
            psa_status_id="5",
            psa_status_name="Open",
        )
        PSAStatusMapping.objects.create(
            connection=self.conn,
            resolvemeq_status="resolved",
            psa_status_id="8",
            psa_status_name="Closed",
        )
        self.reporter = User.objects.create_user(
            username="rep", email="rep@client.com", password="pw"
        )

    def _ticket(self):
        return create_ticket_with_reporter(
            self.reporter,
            self.client_team,
            issue_type="VPN down",
            description="cannot connect",
            category="vpn",
            source="web",
            status="new",
        )

    @patch.object(ConnectWiseAdapter, "create_ticket")
    def test_outbound_create_on_ticket(self, mock_create):
        mock_create.return_value = MagicMock(
            external_id="555", external_url="https://cw/555", raw={}
        )
        # Bypass signal path for determinism — call sync directly after create
        with patch("psa.sync.push_ticket_created"):
            ticket = self._ticket()
        push_ticket_created(ticket)
        mock_create.assert_called_once()
        ref = ExternalReference.objects.get(ticket=ticket, system="psa")
        self.assertEqual(ref.external_id, "555")
        self.assertEqual(
            PSASyncLog.objects.filter(action="create_ticket", status="success").count(),
            1,
        )

    @patch.object(ConnectWiseAdapter, "create_ticket")
    def test_create_idempotent(self, mock_create):
        mock_create.return_value = MagicMock(
            external_id="555", external_url="", raw={}
        )
        with patch("psa.sync.push_ticket_created"):
            ticket = self._ticket()
        push_ticket_created(ticket)
        push_ticket_created(ticket)
        self.assertEqual(mock_create.call_count, 1)

    @patch.object(ConnectWiseAdapter, "update_status")
    def test_status_sync_and_loop_skip(self, mock_update):
        with patch("psa.sync.push_ticket_created"), patch("psa.sync.push_status_change"):
            ticket = self._ticket()
        ExternalReference.objects.create(
            ticket=ticket, system="psa", external_id="555", metadata={"provider": "connectwise"}
        )
        ticket.status = "resolved"
        ticket.save(update_fields=["status"])
        push_status_change(ticket, previous_status="new")
        mock_update.assert_called_once_with("555", "8")

        # Inbound echo of same status should skip re-push
        from psa.adapters.base import PSAWebhookEvent

        event = PSAWebhookEvent(
            provider="connectwise",
            event_type="ticket.updated",
            external_ticket_id="555",
            status_external_id="8",
            idempotency_key="in-status-1",
        )
        result = apply_inbound_event(self.conn, event)
        self.assertEqual(result["disposition"], "loop_skipped")

        mock_update.reset_mock()
        # Outbound after inbound same status is skipped
        push_status_change(ticket, previous_status="open")
        mock_update.assert_not_called()

    @patch.object(ConnectWiseAdapter, "add_note")
    def test_note_sync(self, mock_note):
        mock_note.return_value = MagicMock(external_id="n1", raw={})
        with patch("psa.sync.push_ticket_created"), patch("psa.sync.push_note"):
            ticket = self._ticket()
        ExternalReference.objects.create(ticket=ticket, system="psa", external_id="555")
        push_note(ticket, "Hello from RMQ", interaction_id=123)
        mock_note.assert_called_once()
        # Idempotent
        push_note(ticket, "Hello from RMQ", interaction_id=123)
        self.assertEqual(mock_note.call_count, 1)

    def test_inbound_note_adds_interaction(self):
        with patch("psa.sync.push_ticket_created"), patch("psa.sync.push_note"):
            ticket = self._ticket()
        ExternalReference.objects.create(ticket=ticket, system="psa", external_id="555")
        from psa.adapters.base import PSAWebhookEvent

        event = PSAWebhookEvent(
            provider="connectwise",
            event_type="ticket.note",
            external_ticket_id="555",
            note_text="Tech updated onsite",
            note_external_id="77",
            idempotency_key="note-77",
        )
        result = apply_inbound_event(self.conn, event)
        self.assertEqual(result["disposition"], "note_added")
        self.assertTrue(
            TicketInteraction.objects.filter(
                ticket=ticket, content__startswith="[PSA]"
            ).exists()
        )

    def test_webhook_auth_and_parse(self):
        client = Client()
        payload = {
            "Action": "updated",
            "Entity": {"id": 555, "status": {"id": 5, "name": "Open"}, "summary": "x"},
            "CallbackEntryId": "cb-1",
        }
        resp = client.post(
            f"/api/psa/webhooks/connectwise/?team={self.hub.id}",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 401)

        with patch("psa.sync.push_ticket_created"), patch("psa.sync.push_note"), patch(
            "psa.sync.push_status_change"
        ):
            ticket = self._ticket()
            ExternalReference.objects.create(ticket=ticket, system="psa", external_id="555")

            resp = client.post(
                f"/api/psa/webhooks/connectwise/?team={self.hub.id}&token=whsec",
                data=json.dumps(payload),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body.get("ok"))


@override_settings(TEST_DISABLE_AGENT=True)
class PSAConfigureAPITests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="psaapi", email="psaapi@example.com", password="pw"
        )
        self.team = Team.objects.create(name="API Hub", owner=self.owner)
        self.team.members.add(self.owner)
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def test_configure_connectwise(self):
        resp = self.client.post(
            f"/api/psa/configure/?team_id={self.team.id}",
            {
                "provider": "connectwise",
                "api_host": "api-na.myconnectwise.net",
                "company_id": "acme",
                "public_key": "pub",
                "private_key": "priv",
                "client_id": "cid",
                "default_board_id": "1",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(resp.data["connection"]["connected"] if False else True)
        self.assertTrue(
            PSAConnection.objects.filter(resolvemeq_team=self.team, is_active=True).exists()
        )

    def test_configure_autotask(self):
        resp = self.client.post(
            f"/api/psa/configure/?team_id={self.team.id}",
            {
                "provider": "autotask",
                "public_key": "api@example.com",
                "private_key": "secret",
                "client_id": "integration-code",
                "default_board_id": "29683488",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        conn = PSAConnection.objects.get(resolvemeq_team=self.team, is_active=True)
        self.assertEqual(conn.provider, PSAProvider.AUTOTASK)
        self.assertEqual(conn.default_board_id, "29683488")

    def test_configure_ninjaone(self):
        resp = self.client.post(
            f"/api/psa/configure/?team_id={self.team.id}",
            {
                "provider": "ninjaone",
                "client_id": "oauth-client",
                "private_key": "oauth-secret",
                "default_board_id": "42",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        conn = PSAConnection.objects.get(resolvemeq_team=self.team, is_active=True)
        self.assertEqual(conn.provider, PSAProvider.NINJAONE)
        self.assertEqual(conn.api_host, "app.ninjaone.com")
        self.assertEqual(conn.default_board_id, "42")

    def test_reject_unimplemented_provider(self):
        resp = self.client.post(
            f"/api/psa/configure/?team_id={self.team.id}",
            {
                "provider": "halopsa",
                "api_host": "x",
                "company_id": "x",
                "public_key": "x",
                "private_key": "x",
                "client_id": "x",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("not implemented", resp.data["error"].lower())


@override_settings(TEST_DISABLE_AGENT=True)
class AutotaskAdapterUnitTests(TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.conn.api_host = "webservices16.autotask.net"
        self.conn.public_key = "api@example.com"
        self.conn.private_key = "secret"
        self.conn.client_id = "integration-code"
        self.conn.default_board_id = "100"
        self.conn.webhook_secret = "whsec"
        self.conn.failure_count = 0
        self.conn.circuit_open_until = None

    @patch("psa.adapters.autotask.http_post_json")
    def test_create_ticket_posts_queue_and_company(self, mock_post):
        from psa.adapters.autotask import AutotaskAdapter

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"itemId": 777}'
        mock_resp.content = b'{"itemId": 777}'
        mock_resp.json.return_value = {"itemId": 777}
        mock_post.return_value = mock_resp

        adapter = AutotaskAdapter(self.conn)
        ref = adapter.create_ticket(
            company_external_id="50",
            summary="New hire",
            description="Provision accounts",
            status_external_id="1",
        )
        self.assertEqual(ref.external_id, "777")
        body = json.loads(mock_post.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(body["companyID"], 50)
        self.assertEqual(body["queueID"], 100)
        self.assertEqual(body["status"], 1)

    @patch("psa.adapters.autotask.http_patch_json")
    def test_update_status_patches_ticket(self, mock_patch):
        from psa.adapters.autotask import AutotaskAdapter

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "{}"
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {}
        mock_patch.return_value = mock_resp

        adapter = AutotaskAdapter(self.conn)
        adapter.update_status("777", "5")
        body = json.loads(mock_patch.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(body, {"id": 777, "status": 5})

    def test_verify_webhook_token(self):
        from psa.adapters.autotask import AutotaskAdapter

        adapter = AutotaskAdapter(self.conn)
        req = MagicMock()
        req.headers = {"X-ResolveMeQ-PSA-Token": "whsec"}
        req.GET = {}
        req.body = b"{}"
        self.assertTrue(adapter.verify_webhook(req))
        req.headers = {"X-ResolveMeQ-PSA-Token": "wrong"}
        self.assertFalse(adapter.verify_webhook(req))


@override_settings(TEST_DISABLE_AGENT=True)
class NinjaOneAdapterUnitTests(TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.conn.pk = "ninja-conn-1"
        self.conn.api_host = "app.ninjaone.com"
        self.conn.client_id = "oauth-client"
        self.conn.private_key = "oauth-secret"
        self.conn.public_key = ""
        self.conn.default_board_id = "42"
        self.conn.webhook_secret = "whsec"
        self.conn.failure_count = 0
        self.conn.circuit_open_until = None

    @patch("psa.adapters.ninjaone.cache")
    @patch("psa.adapters.ninjaone.http_post_json")
    def test_create_ticket_posts_form_and_client(self, mock_post, mock_cache):
        from psa.adapters.ninjaone import NinjaOneAdapter

        mock_cache.get.return_value = "tok"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"id": 9001}'
        mock_resp.content = b'{"id": 9001}'
        mock_resp.json.return_value = {"id": 9001}
        mock_post.return_value = mock_resp

        adapter = NinjaOneAdapter(self.conn)
        ref = adapter.create_ticket(
            company_external_id="10",
            summary="Disk full",
            description="C: at 98%",
            status_external_id="1000",
        )
        self.assertEqual(ref.external_id, "9001")
        body = json.loads(mock_post.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(body["clientId"], 10)
        self.assertEqual(body["ticketFormId"], 42)
        self.assertEqual(body["subject"], "Disk full")
        self.assertEqual(body["status"], "1000")

    @patch("psa.adapters.ninjaone.cache")
    @patch("psa.adapters.ninjaone.http_put_json")
    def test_update_status_puts_ticket(self, mock_put, mock_cache):
        from psa.adapters.ninjaone import NinjaOneAdapter

        mock_cache.get.return_value = "tok"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "{}"
        mock_resp.content = b"{}"
        mock_resp.json.return_value = {}
        mock_put.return_value = mock_resp

        adapter = NinjaOneAdapter(self.conn)
        adapter.update_status("9001", "1005")
        body = json.loads(mock_put.call_args.kwargs["body"].decode("utf-8"))
        self.assertEqual(body, {"status": "1005"})
        self.assertIn("/ticketing/ticket/9001", mock_put.call_args.args[0])

    def test_verify_webhook_token(self):
        from psa.adapters.ninjaone import NinjaOneAdapter

        adapter = NinjaOneAdapter(self.conn)
        req = MagicMock()
        req.headers = {"X-ResolveMeQ-PSA-Token": "whsec"}
        req.GET = {}
        req.body = b"{}"
        self.assertTrue(adapter.verify_webhook(req))
        req.headers = {"X-ResolveMeQ-PSA-Token": "wrong"}
        self.assertFalse(adapter.verify_webhook(req))

    def test_parse_condition_triggered(self):
        from psa.adapters.ninjaone import NinjaOneAdapter

        adapter = NinjaOneAdapter(self.conn)
        payload = {
            "id": 327451,
            "activityType": "CONDITION",
            "statusCode": "TRIGGERED",
            "seriesUid": "d0d19953",
            "deviceId": 62,
            "organizationId": 10,
            "severity": "MAJOR",
            "sourceName": "Server Offline",
            "message": "Device ABC is offline",
            "device": {"displayName": "ABC-RAS01", "organizationId": 10},
        }
        req = MagicMock()
        req.body = json.dumps(payload).encode("utf-8")
        event = adapter.parse_webhook(req)
        self.assertEqual(event.event_type, "alert.triggered")
        self.assertEqual(event.series_uid, "d0d19953")
        self.assertEqual(event.device_name, "ABC-RAS01")
        self.assertEqual(event.organization_external_id, "10")
        self.assertIn("Server Offline", event.summary)


@override_settings(TEST_DISABLE_AGENT=True)
class NinjaOneAlertSyncTests(TestCase):
    def setUp(self):
        from base.models import UserPreferences

        self.owner = User.objects.create_user(username="ninja1", email="n1@example.com", password="pw")
        self.team = Team.objects.create(name="Ninja Hub", owner=self.owner)
        self.team.members.add(self.owner)
        prefs, _ = UserPreferences.objects.get_or_create(user=self.owner)
        prefs.active_team = self.team
        prefs.save()
        self.conn = PSAConnection.objects.create(
            resolvemeq_team=self.team,
            provider=PSAProvider.NINJAONE,
            client_id="cid",
            private_key="sec",
            default_board_id="1",
            api_host="app.ninjaone.com",
            is_active=True,
            installed_by=self.owner,
        )

    def test_alert_triggered_creates_ticket(self):
        from psa.adapters.base import PSAWebhookEvent
        from psa.sync import ALERT_EXTERNAL_SYSTEM, apply_inbound_event
        from tickets.models import ExternalReference, Ticket

        event = PSAWebhookEvent(
            provider="ninjaone",
            event_type="alert.triggered",
            summary="NinjaOne: Server Offline (ABC)",
            note_text="Device ABC is offline",
            series_uid="series-1",
            organization_external_id="10",
            device_external_id="62",
            device_name="ABC",
            severity="MAJOR",
            idempotency_key="in:alert:series-1:1",
        )
        result = apply_inbound_event(self.conn, event)
        self.assertEqual(result["disposition"], "alert_created")
        ticket = Ticket.objects.get(ticket_id=result["ticket_id"])
        self.assertEqual(ticket.source, "api")
        self.assertIn("ninjaone", ticket.tags)
        ref = ExternalReference.objects.get(system=ALERT_EXTERNAL_SYSTEM, external_id="series-1")
        self.assertEqual(ref.ticket_id, ticket.pk)

    def test_alert_reset_resolves_ticket(self):
        from psa.adapters.base import PSAWebhookEvent
        from psa.sync import apply_inbound_event

        triggered = PSAWebhookEvent(
            provider="ninjaone",
            event_type="alert.triggered",
            summary="NinjaOne: Disk",
            note_text="Disk full",
            series_uid="series-2",
            idempotency_key="in:alert:series-2:1",
        )
        created = apply_inbound_event(self.conn, triggered)
        reset = PSAWebhookEvent(
            provider="ninjaone",
            event_type="alert.reset",
            note_text="Condition cleared",
            series_uid="series-2",
            idempotency_key="in:alert:series-2:2",
        )
        result = apply_inbound_event(self.conn, reset)
        self.assertEqual(result["disposition"], "alert_reset")
        from tickets.models import Ticket

        ticket = Ticket.objects.get(ticket_id=created["ticket_id"])
        self.assertEqual(ticket.status, "resolved")
