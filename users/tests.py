from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from auth.services import UsersRegisterService

User = get_user_model()
PASSWORD = "ClaveSegura123!"


class AccountStateTestCase(APITestCase):
    def setUp(self):
        # Only the network boundary is replaced: no real email leaves the tests.
        patcher = patch("core.services.email_service.EmailService.send_template_email")
        self.send_email = patcher.start()
        self.addCleanup(patcher.stop)

    def create_user(self, name="persona", *, joined_days_ago=0, **extra):
        user = User.objects.create_user(
            username=name, email=f"{name}@example.com", password=PASSWORD, **extra
        )
        User.objects.filter(pk=user.pk).update(
            date_joined=timezone.now() - timedelta(days=joined_days_ago)
        )
        user.refresh_from_db()
        return user

    def login(self, user):
        return self.client.post(
            "/api/v1/auth/login/",
            {"username": user.username, "password": PASSWORD},
            format="json",
        )

    def deactivate(self, user):
        """Same write as the 'Desactivar usuarios' admin action."""
        User.objects.filter(pk=user.pk).update(is_active=False)

    def create_banned_user(self, **extra):
        """A person who used the app and was later deactivated by an admin."""
        user = self.create_user(**extra)
        self.assertEqual(self.login(user).status_code, 200)
        self.deactivate(user)
        return user

    def create_legacy_banned_user(self, **extra):
        """Same, but logged in before last_login was being recorded."""
        user = self.create_user(**extra)
        RefreshToken.for_user(user)
        User.objects.filter(pk=user.pk).update(last_login=None)
        self.deactivate(user)
        return user

    def create_banned_user_without_tokens(self, **extra):
        """Same, after old tokens were purged (e.g. by flushexpiredtokens)."""
        user = self.create_banned_user(**extra)
        user.outstandingtoken_set.all().delete()
        return user


class LastLoginTests(AccountStateTestCase):
    def test_password_login_records_last_login(self):
        user = self.create_user()
        self.assertIsNone(user.last_login)
        self.assertEqual(self.login(user).status_code, 200)
        user.refresh_from_db()
        self.assertIsNotNone(user.last_login)

    def test_failed_login_does_not_record_last_login(self):
        user = self.create_user()
        response = self.client.post(
            "/api/v1/auth/login/",
            {"username": user.username, "password": "incorrecta"},
            format="json",
        )
        self.assertEqual(response.status_code, 401)
        user.refresh_from_db()
        self.assertIsNone(user.last_login)


class CleanupUnverifiedUsersTests(AccountStateTestCase):
    def cleanup(self):
        call_command("cleanup_unverified_users", stdout=StringIO())

    def test_keeps_deactivated_user_who_had_logged_in(self):
        user = self.create_banned_user(joined_days_ago=90)
        self.cleanup()
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_keeps_deactivated_user_whose_login_predates_last_login(self):
        user = self.create_legacy_banned_user(joined_days_ago=90)
        self.cleanup()
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_keeps_deactivated_user_whose_tokens_were_purged(self):
        user = self.create_banned_user_without_tokens(joined_days_ago=90)
        self.cleanup()
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_deletes_old_account_that_was_never_confirmed(self):
        user = self.create_user(joined_days_ago=30, is_active=False)
        self.cleanup()
        self.assertFalse(User.objects.filter(pk=user.pk).exists())

    def test_keeps_recent_unconfirmed_account(self):
        user = self.create_user(joined_days_ago=1, is_active=False)
        self.cleanup()
        self.assertTrue(User.objects.filter(pk=user.pk).exists())


class BannedUserReactivationTests(AccountStateTestCase):
    def resend(self, user):
        return self.client.post(
            "/api/v1/auth/resend-token/", {"email": user.email}, format="json"
        )

    def verify(self, user):
        token = UsersRegisterService.generate_email_token(user)
        return self.client.get("/api/v1/auth/email/verify/", {"token": token})

    def assert_cannot_come_back(self, user):
        with self.subTest("resend"):
            self.resend(user)
            self.send_email.assert_not_called()
        with self.subTest("login"):
            self.assertEqual(self.login(user).status_code, 401)
            self.send_email.assert_not_called()
        with self.subTest("verify"):
            self.assertEqual(self.verify(user).status_code, 400)
            user.refresh_from_db()
            self.assertFalse(user.is_active)

    def test_banned_user_cannot_reactivate_account(self):
        self.assert_cannot_come_back(self.create_banned_user())

    def test_legacy_banned_user_cannot_reactivate_account(self):
        self.assert_cannot_come_back(self.create_legacy_banned_user())

    def test_banned_user_without_tokens_cannot_reactivate_account(self):
        self.assert_cannot_come_back(self.create_banned_user_without_tokens())

    def test_resend_does_not_reveal_that_account_is_banned(self):
        banned = self.resend(self.create_banned_user())
        unknown = self.client.post(
            "/api/v1/auth/resend-token/", {"email": "nadie@example.com"}, format="json"
        )
        self.assertEqual(banned.status_code, unknown.status_code)
        self.assertEqual(banned.data, unknown.data)

    def test_new_user_can_still_confirm_account(self):
        user = self.create_user(is_active=False)
        self.assertEqual(self.resend(user).status_code, 200)
        self.send_email.assert_called_once()
        self.assertEqual(self.verify(user).status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(self.login(user).status_code, 200)


class GoogleLoginAccountStateTests(AccountStateTestCase):
    def google_login(self, user):
        claims = {"sub": "google-123", "email": user.email, "email_verified": True}
        with patch("auth.adapters.GoogleIDTokenAdapter.validate_token", return_value=claims):
            return self.client.post(
                "/api/v1/auth/oauth/google/", {"id_token": "token"}, format="json"
            )

    def test_unconfirmed_user_can_still_confirm_after_trying_google(self):
        user = self.create_user(is_active=False)
        self.assertEqual(self.google_login(user).status_code, 401)
        user.refresh_from_db()
        self.assertIsNone(user.last_login)

        token = UsersRegisterService.generate_email_token(user)
        response = self.client.get("/api/v1/auth/email/verify/", {"token": token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.google_login(user).status_code, 200)

    def test_banned_user_cannot_enter_with_google(self):
        self.assertEqual(self.google_login(self.create_banned_user()).status_code, 401)

    def test_active_user_gets_a_working_token(self):
        response = self.google_login(self.create_user())
        self.assertEqual(response.status_code, 200)
        goals = self.client.get(
            "/api/v1/goals/", HTTP_AUTHORIZATION=f"Bearer {response.data['access']}"
        )
        self.assertEqual(goals.status_code, 200)
