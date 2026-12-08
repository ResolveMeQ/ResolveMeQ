"""Phase 0 JWT lifetime settings."""

from datetime import timedelta

from django.conf import settings
from django.test import TestCase
from rest_framework_simplejwt.tokens import RefreshToken

from base.models import User


class JwtLifetimeSettingsTests(TestCase):
    def test_access_and_refresh_lifetimes(self):
        self.assertEqual(settings.SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"], timedelta(minutes=30))
        self.assertEqual(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"], timedelta(days=14))

    def test_issued_tokens_respect_lifetimes(self):
        user = User.objects.create_user(
            username="jwtlife", email="jwtlife@example.com", password="pw"
        )
        refresh = RefreshToken.for_user(user)
        access = refresh.access_token
        # Lifetime is encoded as exp - iat (seconds).
        access_life = int(access["exp"]) - int(access["iat"])
        refresh_life = int(refresh["exp"]) - int(refresh["iat"])
        self.assertAlmostEqual(access_life, 30 * 60, delta=5)
        self.assertAlmostEqual(refresh_life, 14 * 24 * 60 * 60, delta=5)
