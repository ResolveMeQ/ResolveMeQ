"""Phase 0: refresh token rotation + blacklist."""

from django.urls import reverse
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from base.models import User


class JwtRefreshRotationTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="jwtrotor", email="jwtrotor@example.com", password="pw"
        )
        self.url = reverse("token_refresh")

    def test_refresh_rotates_and_blacklists_old(self):
        refresh = RefreshToken.for_user(self.user)
        old = str(refresh)
        resp = self.client.post(self.url, {"refresh": old}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("access", resp.data)
        self.assertIn("refresh", resp.data)
        new_refresh = resp.data["refresh"]
        self.assertNotEqual(new_refresh, old)
        self.assertTrue(BlacklistedToken.objects.exists())
        self.assertTrue(OutstandingToken.objects.exists())

        # Old refresh must be rejected after blacklist.
        reused = self.client.post(self.url, {"refresh": old}, format="json")
        self.assertEqual(reused.status_code, 401)

        # New refresh still works once.
        again = self.client.post(self.url, {"refresh": new_refresh}, format="json")
        self.assertEqual(again.status_code, 200)
        self.assertIn("refresh", again.data)

    def test_expired_or_invalid_refresh_returns_401(self):
        resp = self.client.post(self.url, {"refresh": "not.a.jwt"}, format="json")
        self.assertEqual(resp.status_code, 401)

    def test_rotation_flags_enabled(self):
        from django.conf import settings

        self.assertTrue(settings.SIMPLE_JWT["ROTATE_REFRESH_TOKENS"])
        self.assertTrue(settings.SIMPLE_JWT["BLACKLIST_AFTER_ROTATION"])
