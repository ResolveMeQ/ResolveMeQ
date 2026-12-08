"""Phase 4: inbound email adapter, threading, strip, loop/dupe guards."""

from __future__ import annotations

import base64
import json

from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from base.models import Team, User
from email_intake.adapters.postmark import PostmarkInboundAdapter
from email_intake.models import InboundEmailMessage, TeamEmailInbox
from email_intake.outbound import format_from_header, reply_to_for_ticket
from email_intake.processing import process_inbound_email
from email_intake.strip import extract_message_text, strip_quoted_reply
from email_intake.threading import make_reply_token, parse_mailbox_hash, verify_reply_token
from tickets.models import Ticket, TicketInteraction


def _postmark_payload(**overrides):
    base = {
        "From": "alice@customer.com",
        "FromName": "Alice Customer",
        "FromFull": {"Email": "alice@customer.com", "Name": "Alice Customer", "MailboxHash": ""},
        "To": "support@inbound.resolvemeq.net",
        "ToFull": [
            {
                "Email": "support@inbound.resolvemeq.net",
                "Name": "",
                "MailboxHash": "",
            }
        ],
        "OriginalRecipient": "support@inbound.resolvemeq.net",
        "Subject": "VPN will not connect",
        "MessageID": "msg-001-aaaa-bbbb",
        "MailboxHash": "",
        "TextBody": "I cannot connect to the corporate VPN since this morning.\n\nThanks,\nAlice",
        "HtmlBody": "",
        "StrippedTextReply": "",
        "Headers": [
            {"Name": "Message-ID", "Value": "<msg-001@customer.com>"},
            {"Name": "X-Spam-Score", "Value": "-0.1"},
            {"Name": "X-Spam-Status", "Value": "No"},
            {"Name": "X-Spam-Tests", "Value": "DKIM_SIGNED,DKIM_VALID,SPF_PASS"},
            {
                "Name": "Received-SPF",
                "Value": "Pass (sender SPF authorized) identity=mailfrom",
            },
        ],
        "Attachments": [],
    }
    base.update(overrides)
    return base


class StripQuotedReplyTests(TestCase):
    def test_strips_on_wrote(self):
        text = "Still broken for me.\n\nOn Mon, Alice wrote:\n> earlier text"
        self.assertEqual(strip_quoted_reply(text), "Still broken for me.")

    def test_prefers_stripped_reply(self):
        out = extract_message_text(
            stripped_text_reply="New reply only",
            text_body="New reply only\n\nOn Tue wrote:\n> old",
        )
        self.assertEqual(out, "New reply only")


class ThreadingTokenTests(TestCase):
    def test_roundtrip(self):
        token = make_reply_token(42)
        self.assertTrue(verify_reply_token(42, token))
        self.assertFalse(verify_reply_token(43, token))
        parsed = parse_mailbox_hash(f"t42.{token}")
        self.assertEqual(parsed, (42, token))


@override_settings(TEST_DISABLE_AGENT=True)
class EmailIntakePipelineTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            username="owner", email="owner@resolvemeq.test", password="pw"
        )
        self.team = Team.objects.create(name="Acme IT", owner=self.owner)
        self.team.members.add(self.owner)
        self.inbox = TeamEmailInbox.objects.create(
            team=self.team,
            inbound_local="support",
            inbound_domain="inbound.resolvemeq.net",
            webhook_token="team-secret-token",
            sender_address="help@acme.example",
            sender_display_name="Acme Support",
            max_spam_score=5.0,
        )

    def _parse(self, payload: dict):
        class Req:
            body = json.dumps(payload).encode("utf-8")

        return PostmarkInboundAdapter().parse(Req())

    def test_creates_ticket_source_email(self):
        parsed = self._parse(_postmark_payload())
        result = process_inbound_email(parsed, webhook_token="team-secret-token")
        self.assertEqual(result.disposition, "accepted")
        self.assertIsNotNone(result.ticket_id)
        ticket = Ticket.objects.get(ticket_id=result.ticket_id)
        self.assertEqual(ticket.source, "email")
        self.assertEqual(ticket.team_id, self.team.id)
        self.assertEqual(ticket.category, "email")
        self.assertIn("VPN", ticket.issue_type)
        self.assertEqual(ticket.user.email, "alice@customer.com")

    def test_duplicate_message_id(self):
        parsed = self._parse(_postmark_payload())
        r1 = process_inbound_email(parsed, webhook_token="team-secret-token")
        r2 = process_inbound_email(parsed, webhook_token="team-secret-token")
        self.assertEqual(r1.disposition, "accepted")
        self.assertEqual(r2.disposition, "duplicate")
        self.assertEqual(Ticket.objects.filter(source="email").count(), 1)

    def test_reply_threads_via_mailbox_hash(self):
        parsed = self._parse(_postmark_payload())
        created = process_inbound_email(parsed, webhook_token="team-secret-token")
        ticket = Ticket.objects.get(ticket_id=created.ticket_id)
        token = make_reply_token(ticket.ticket_id)
        reply_payload = _postmark_payload(
            MessageID="msg-002-reply",
            MailboxHash=f"t{ticket.ticket_id}.{token}",
            Subject="Re: VPN will not connect",
            TextBody="Still broken after reboot.",
            StrippedTextReply="Still broken after reboot.",
            ToFull=[
                {
                    "Email": f"support+t{ticket.ticket_id}.{token}@inbound.resolvemeq.net",
                    "Name": "",
                    "MailboxHash": f"t{ticket.ticket_id}.{token}",
                }
            ],
            OriginalRecipient=f"support+t{ticket.ticket_id}.{token}@inbound.resolvemeq.net",
            Headers=[
                {"Name": "Message-ID", "Value": "<msg-002@customer.com>"},
                {"Name": "X-Spam-Score", "Value": "0.0"},
                {"Name": "X-Spam-Tests", "Value": "SPF_PASS,DKIM_VALID"},
                {"Name": "Received-SPF", "Value": "Pass"},
            ],
        )
        result = process_inbound_email(
            self._parse(reply_payload), webhook_token="team-secret-token"
        )
        self.assertEqual(result.disposition, "accepted")
        self.assertEqual(result.ticket_id, ticket.ticket_id)
        self.assertEqual(Ticket.objects.filter(source="email").count(), 1)
        self.assertTrue(
            TicketInteraction.objects.filter(
                ticket=ticket, content__icontains="Still broken"
            ).exists()
        )

    def test_spam_rejected(self):
        payload = _postmark_payload(
            MessageID="msg-spam",
            Headers=[
                {"Name": "X-Spam-Score", "Value": "12.5"},
                {"Name": "Received-SPF", "Value": "Pass"},
                {"Name": "X-Spam-Tests", "Value": "SPF_PASS"},
            ],
        )
        result = process_inbound_email(
            self._parse(payload), webhook_token="team-secret-token"
        )
        self.assertEqual(result.disposition, "rejected")
        self.assertEqual(result.reason, "spam_score")
        self.assertEqual(Ticket.objects.count(), 0)

    def test_allowlist_blocks_unknown_sender(self):
        self.inbox.allowlist_domains = ["acme.com"]
        self.inbox.save(update_fields=["allowlist_domains"])
        result = process_inbound_email(
            self._parse(_postmark_payload(MessageID="msg-deny")),
            webhook_token="team-secret-token",
        )
        self.assertEqual(result.disposition, "rejected")
        self.assertEqual(result.reason, "sender_not_allowlisted")

    def test_loop_auto_submitted(self):
        payload = _postmark_payload(
            MessageID="msg-loop",
            Headers=[
                {"Name": "Auto-Submitted", "Value": "auto-replied"},
                {"Name": "X-Spam-Score", "Value": "0"},
                {"Name": "Received-SPF", "Value": "Pass"},
                {"Name": "X-Spam-Tests", "Value": "SPF_PASS"},
            ],
        )
        result = process_inbound_email(
            self._parse(payload), webhook_token="team-secret-token"
        )
        self.assertEqual(result.disposition, "loop")

    def test_attachment_type_filtered(self):
        payload = _postmark_payload(
            MessageID="msg-att",
            Attachments=[
                {
                    "Name": "evil.exe",
                    "Content": base64.b64encode(b"MZ").decode("ascii"),
                    "ContentType": "application/x-msdownload",
                    "ContentLength": 2,
                },
                {
                    "Name": "shot.png",
                    "Content": base64.b64encode(b"PNG").decode("ascii"),
                    "ContentType": "image/png",
                    "ContentLength": 3,
                },
            ],
        )
        result = process_inbound_email(
            self._parse(payload), webhook_token="team-secret-token"
        )
        self.assertEqual(result.disposition, "accepted")
        log = InboundEmailMessage.objects.get(id=result.message_log_id)
        self.assertEqual(len(log.metadata.get("attachments") or []), 1)
        self.assertTrue(any("evil.exe" in x for x in log.metadata.get("rejected_attachments") or []))

    def test_outbound_identity_and_reply_to(self):
        parsed = self._parse(_postmark_payload(MessageID="msg-out"))
        result = process_inbound_email(parsed, webhook_token="team-secret-token")
        ticket = Ticket.objects.get(ticket_id=result.ticket_id)
        self.assertIn("help@acme.example", format_from_header(self.team))
        self.assertIn("Acme Support", format_from_header(self.team))
        reply_to = reply_to_for_ticket(ticket)
        self.assertIsNotNone(reply_to)
        self.assertTrue(reply_to.startswith(f"support+t{ticket.ticket_id}."))
        self.assertTrue(reply_to.endswith("@inbound.resolvemeq.net"))


@override_settings(
    POSTMARK_INBOUND_BASIC_USER="pmuser",
    POSTMARK_INBOUND_BASIC_PASSWORD="pmpass",
    POSTMARK_INBOUND_WEBHOOK_TOKEN="",
    TEST_DISABLE_AGENT=True,
)
class PostmarkWebhookViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.owner = User.objects.create_user(
            username="wowner", email="wowner@resolvemeq.test", password="pw"
        )
        self.team = Team.objects.create(name="WebHook Co", owner=self.owner)
        TeamEmailInbox.objects.create(
            team=self.team,
            inbound_local="support",
            inbound_domain="inbound.resolvemeq.net",
            webhook_token="",
        )
        creds = base64.b64encode(b"pmuser:pmpass").decode("ascii")
        self.auth = f"Basic {creds}"

    def test_unauthorized_without_basic(self):
        resp = self.client.post(
            "/api/email/inbound/postmark/",
            data=json.dumps(_postmark_payload()),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 401)

    def test_accepted_with_basic(self):
        resp = self.client.post(
            "/api/email/inbound/postmark/",
            data=json.dumps(_postmark_payload(MessageID="webhook-1")),
            content_type="application/json",
            HTTP_AUTHORIZATION=self.auth,
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["disposition"], "accepted")
        self.assertEqual(Ticket.objects.filter(source="email").count(), 1)


@override_settings(TEST_DISABLE_AGENT=True)
class EmailInboxManagementAPITests(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient

        self.owner = User.objects.create_user(
            username="eowner", email="eowner@example.com", password="pw"
        )
        self.team = Team.objects.create(name="Email UI Co", owner=self.owner)
        self.team.members.add(self.owner)
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def test_configure_and_status(self):
        resp = self.client.post(
            f"/api/email/configure/?team_id={self.team.id}",
            {
                "inbound_local": "helpdesk",
                "sender_display_name": "Help",
                "enabled": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data["inbox"]["inbound_local"], "helpdesk")
        status = self.client.get(f"/api/email/status/?team_id={self.team.id}")
        self.assertTrue(status.data["configured"])
        self.assertIn("helpdesk@", status.data["inbox"]["inbound_address"])
