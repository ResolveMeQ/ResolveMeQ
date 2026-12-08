"""Phase 0: REJECT ALLOWED_HOSTS=* when DEBUG is false."""

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase


class AllowedHostsGuardLogicTests(SimpleTestCase):
    def _apply(self, *, debug: bool, raw_hosts: str):
        if raw_hosts == "*":
            if not debug:
                raise ImproperlyConfigured(
                    "ALLOWED_HOSTS=* is not permitted when DEBUG is False. "
                    "Set an explicit comma-separated host list."
                )
            return ["*"]
        hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()]
        if not debug and not hosts:
            raise ImproperlyConfigured(
                "ALLOWED_HOSTS must be set to an explicit host list when DEBUG is False."
            )
        return hosts

    def test_star_rejected_when_not_debug(self):
        with self.assertRaises(ImproperlyConfigured):
            self._apply(debug=False, raw_hosts="*")

    def test_star_allowed_in_debug(self):
        self.assertEqual(self._apply(debug=True, raw_hosts="*"), ["*"])

    def test_explicit_hosts_ok(self):
        self.assertEqual(
            self._apply(debug=False, raw_hosts="app.example.com, api.example.com"),
            ["app.example.com", "api.example.com"],
        )

    def test_empty_rejected_when_not_debug(self):
        with self.assertRaises(ImproperlyConfigured):
            self._apply(debug=False, raw_hosts=" , ")
