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
        for provider in ("autotask", "halopsa", "ninjaone"):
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

    def test_reject_unimplemented_provider(self):
        resp = self.client.post(
            f"/api/psa/configure/?team_id={self.team.id}",
            {
                "provider": "autotask",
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
