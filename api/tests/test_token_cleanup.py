from datetime import timedelta

from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import MyUser, Roles
from api.tasks import purge_expired_jwt_tokens


class TokenCleanupTests(TestCase):
    def test_daily_beat_schedule_uses_official_cleanup_task(self):
        schedule = settings.CELERY_BEAT_SCHEDULE['purge-expired-jwt-tokens-daily']
        self.assertEqual(schedule['task'], 'api.tasks.purge_expired_jwt_tokens')

    def test_expired_tokens_are_removed_but_live_revocations_remain(self):
        role = Roles.objects.create(role='Mobile')
        user = MyUser.objects.create_user('cleanup_user', role, 'test-password')
        expired = RefreshToken.for_user(user)
        live = RefreshToken.for_user(user)
        expired.blacklist()
        live.blacklist()
        OutstandingToken.objects.filter(jti=expired['jti']).update(
            expires_at=timezone.now() - timedelta(seconds=1),
        )

        purge_expired_jwt_tokens.run()

        self.assertFalse(OutstandingToken.objects.filter(jti=expired['jti']).exists())
        self.assertFalse(BlacklistedToken.objects.filter(token__jti=expired['jti']).exists())
        self.assertTrue(OutstandingToken.objects.filter(jti=live['jti']).exists())
        self.assertTrue(BlacklistedToken.objects.filter(token__jti=live['jti']).exists())
