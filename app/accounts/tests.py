from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .forms import UserProfileForm
from .models import UserProfile
from .rules.account_access import is_active_account


User = get_user_model()


class PasswordManagementTests(TestCase):
    """Exercise password change and reset with Django's token handling."""

    def setUp(self):
        self.user = User.objects.create_user(username="password-user", email="user@example.com", password="Old-secure-pass123!")

    def test_change_requires_login_and_old_password(self):
        url = reverse("accounts:password_change")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.user)
        response = self.client.post(url, {"old_password": "wrong", "new_password1": "New-secure-pass456!", "new_password2": "New-secure-pass456!"})
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Old-secure-pass123!"))
        response = self.client.post(url, {"old_password": "Old-secure-pass123!", "new_password1": "New-secure-pass456!", "new_password2": "New-secure-pass456!"})
        self.assertRedirects(response, reverse("accounts:password_change_done"))
        self.assertIn("_auth_user_id", self.client.session)

    def test_reset_generic_response_and_email(self):
        url = reverse("accounts:password_reset")
        self.assertRedirects(self.client.post(url, {"email": "missing@example.com"}), reverse("accounts:password_reset_done"))
        self.assertEqual(len(mail.outbox), 0)
        self.assertRedirects(self.client.post(url, {"email": "user@example.com"}), reverse("accounts:password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/accounts/reset/", mail.outbox[0].body)

    def test_reset_valid_token_once_and_invalid_token(self):
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        url = reverse("accounts:password_reset_confirm", kwargs={"uidb64": uid, "token": default_token_generator.make_token(self.user)})
        response = self.client.get(url)
        response = self.client.post(response.url, {"new_password1": "New-secure-pass456!", "new_password2": "New-secure-pass456!"})
        self.assertRedirects(response, reverse("accounts:password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("New-secure-pass456!"))
        self.assertContains(self.client.get(url), "Link inválido ou expirado")


class AccountAccessTests(TestCase):
    """Exercise authentication, profile isolation and session protections."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="operator", password="secure-test-password")

    def test_login_and_safe_redirect(self):
        response = self.client.post(reverse("accounts:login"), {
            "username": "operator", "password": "secure-test-password",
            "next": "https://example.com/steal",
        })
        self.assertRedirects(response, reverse("companies:list"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_login_rejects_wrong_password_and_inactive_profile(self):
        response = self.client.post(reverse("accounts:login"), {"username": "operator", "password": "wrong"})
        self.assertContains(response, "Usuário ou senha inválidos.")
        self.user.profile.active = False
        self.user.profile.save()
        response = self.client.post(reverse("accounts:login"), {"username": "operator", "password": "secure-test-password"})
        self.assertContains(response, "Usuário ou senha inválidos.")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_rejects_inactive_user(self):
        self.user.is_active = False
        self.user.save()
        response = self.client.post(reverse("accounts:login"), {"username": "operator", "password": "secure-test-password"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_account_rule_requires_an_active_user_and_profile(self):
        self.assertTrue(is_active_account(self.user))

        self.user.profile.active = False
        self.user.profile.save()
        self.assertFalse(is_active_account(self.user))

        self.user.profile.active = True
        self.user.profile.save()
        self.user.is_active = False
        self.user.save()
        self.assertFalse(is_active_account(self.user))

    def test_missing_profile_cannot_login(self):
        UserProfile.objects.filter(user=self.user).delete()

        response = self.client.post(reverse("accounts:login"), {
            "username": "operator",
            "password": "secure-test-password",
        })

        self.assertContains(response, "Usuário ou senha inválidos.")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_inactive_user_ends_an_existing_session(self):
        self.client.force_login(self.user)
        self.user.is_active = False
        self.user.save()

        response = self.client.get(reverse("accounts:profile"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url.split("?", 1)[0], reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_profile_requires_login_and_edits_only_permitted_fields(self):
        self.assertEqual(self.client.get(reverse("accounts:profile")).status_code, 302)
        self.client.force_login(self.user)
        response = self.client.post(reverse("accounts:profile"), {"full_name": "Maria", "phone": "123", "active": "false"})
        self.assertRedirects(response, reverse("accounts:profile"))
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.full_name, "Maria")
        self.assertTrue(self.user.profile.active)

    def test_profile_form_does_not_expose_status_or_role_fields(self):
        form = UserProfileForm(instance=self.user.profile)

        self.assertEqual(set(form.fields), {"full_name", "phone"})

    def test_public_signup_is_not_available(self):
        self.assertEqual(self.client.get("/accounts/signup/").status_code, 404)

    def test_inactive_profile_ends_existing_session(self):
        self.client.force_login(self.user)
        self.user.profile.active = False
        self.user.profile.save()
        self.assertRedirects(self.client.get(reverse("accounts:profile")), reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_logout_requires_post_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.get(reverse("accounts:logout")).status_code, 405)
        self.assertEqual(client.post(reverse("accounts:logout")).status_code, 403)
        client.get(reverse("accounts:profile"))
        response = client.post(reverse("accounts:logout"), {"csrfmiddlewaretoken": client.cookies["csrftoken"].value})
        self.assertRedirects(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", client.session)


class UserProfileModelTests(TestCase):
    """Verify the profile lifecycle and its one-to-one relationship."""

    def test_profile_is_created_for_a_new_user(self):
        user = User.objects.create_user(
            username="alice",
            password="a-secure-development-password",
        )

        profile = UserProfile.objects.get(user=user)

        self.assertEqual(profile.user, user)
        self.assertTrue(profile.active)
        self.assertEqual(profile.full_name, "")
        self.assertEqual(profile.phone, "")
        self.assertIsNotNone(profile.created_at)
        self.assertIsNotNone(profile.updated_at)

    def test_profile_is_created_again_if_an_existing_user_lacks_one(self):
        user = User.objects.create_user(
            username="without-profile",
            password="a-secure-development-password",
        )
        UserProfile.objects.filter(user=user).delete()

        user.save()

        self.assertTrue(UserProfile.objects.filter(user=user).exists())

    def test_each_user_can_have_only_one_profile(self):
        user = User.objects.create_user(
            username="single-profile",
            password="a-secure-development-password",
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                UserProfile.objects.create(user=user)

        self.assertEqual(UserProfile.objects.filter(user=user).count(), 1)

    def test_profile_fields_can_be_updated_without_changing_the_user(self):
        user = User.objects.create_user(
            username="profile-fields",
            password="a-secure-development-password",
        )
        profile = user.profile
        profile.full_name = "Alice Producer"
        profile.phone = "+55 11 99999-0000"
        profile.active = False
        profile.save()

        profile.refresh_from_db()
        user.refresh_from_db()

        self.assertEqual(profile.full_name, "Alice Producer")
        self.assertEqual(profile.phone, "+55 11 99999-0000")
        self.assertFalse(profile.active)
        self.assertEqual(user.username, "profile-fields")

    def test_deleting_the_user_deletes_the_profile(self):
        user = User.objects.create_user(
            username="cascade-profile",
            password="a-secure-development-password",
        )
        profile_id = user.profile.pk

        user.delete()

        self.assertFalse(UserProfile.objects.filter(pk=profile_id).exists())
