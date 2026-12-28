from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from companies.models import Company, CompanyMembership, MembershipRole

from .forms import SignupForm, UserProfileForm
from .models import UserProfile
from .rules.account_access import is_active_account
from .services.signup import register_independent_account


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

    def test_public_signup_is_available_from_login_page(self):
        login_response = self.client.get(reverse("accounts:login"))
        signup_url = reverse("accounts:signup")
        self.assertContains(login_response, signup_url)
        self.assertContains(login_response, "Criar conta")

        signup_response = self.client.get(signup_url)
        self.assertEqual(signup_response.status_code, 200)
        form_fields = set(signup_response.context["form"].fields)
        self.assertNotIn("cnpj", form_fields)
        self.assertNotIn("legal_name", form_fields)
        self.assertNotIn("trade_name", form_fields)
        self.assertNotIn("phone", form_fields)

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


class SelfServiceSignupTests(TestCase):
    """Verify atomic self-service signup, validation/rollback, and Personal Account usage."""

    def _valid_signup_payload(self, **overrides):
        payload = {
            "full_name": "Carlos Agrônomo",
            "email": "Carlos.Agro@Example.COM",
            "username": "carlos_agro",
            "password1": "Str0ng-Agro-Pass!9",
            "password2": "Str0ng-Agro-Pass!9",
        }
        payload.update(overrides)
        return payload

    def test_signup_creates_user_profile_personal_workspace_and_logs_in(self):
        response = self.client.post(
            reverse("accounts:signup"),
            self._valid_signup_payload(),
        )

        user = User.objects.get(username="carlos_agro")
        self.assertEqual(user.email, "carlos.agro@example.com")
        self.assertEqual(user.profile.full_name, "Carlos Agrônomo")
        self.assertEqual(user.profile.phone, "")
        self.assertTrue(user.profile.active)

        personal_company = Company.objects.get(personal_owner=user)
        self.assertEqual(personal_company.workspace_type, Company.WorkspaceType.PERSONAL)
        self.assertIsNone(personal_company.cnpj)
        self.assertEqual(personal_company.legal_name, "Conta Pessoal")
        self.assertEqual(personal_company.units.count(), 0)

        membership = CompanyMembership.objects.get(company=personal_company, user=user)
        self.assertEqual(membership.visibility_scope, CompanyMembership.VisibilityScope.ALL_UNITS)
        self.assertTrue(
            MembershipRole.objects.filter(
                membership=membership,
                role=MembershipRole.Role.ADMINISTRATOR,
                active=True,
                granted_by=None,
            ).exists()
        )

        dashboard_url = reverse("dashboard:home", kwargs={"company_id": personal_company.pk})
        self.assertRedirects(response, dashboard_url)
        self.assertEqual(self.client.get(dashboard_url).status_code, 200)

    def test_personal_workspace_with_zero_units_allows_core_modules(self):
        from django.contrib.gis.geos import MultiPolygon, Polygon

        from barter.models import (
            BarterOrder,
            CPR,
            Currency,
            TradingCompany,
            TradingContract,
            TradingWarehouse,
        )
        from geomonitoring.models import FarmProperty, FieldPlot
        from participants.models import Participant

        self.client.post(reverse("accounts:signup"), self._valid_signup_payload())
        user = User.objects.get(username="carlos_agro")
        personal_company = Company.objects.get(personal_owner=user)
        self.assertEqual(personal_company.units.count(), 0)

        # Core module create pages are all accessible inside Conta Pessoal without any Unit
        for url_name in (
            "participants:create",
            "geomonitoring:erp_farm_create",
            "barter:order_create",
            "barter:cpr_create",
            "barter:contract_create",
        ):
            url = reverse(url_name, kwargs={"company_id": personal_company.pk})
            self.assertEqual(
                self.client.get(url).status_code,
                200,
                f"Expected 200 on {url_name} inside Personal Account",
            )

        # Core domain records persist cleanly under Personal Account with zero units
        producer = Participant.objects.create(
            company=personal_company,
            created_by=user,
            name="Produtor Independente",
            document="52998224725",
            person_type=Participant.PersonType.INDIVIDUAL,
        )
        farm = FarmProperty.objects.create(
            company=personal_company,
            participant=producer,
            created_by=user,
            name="Fazenda Boa Vista",
            municipality="Vilhena",
            state_uf="RO",
        )
        plot = FieldPlot.objects.create(
            farm_property=farm,
            created_by=user,
            name="Talhão 01",
            geom=MultiPolygon(
                Polygon(
                    (
                        (-55.50, -11.80),
                        (-55.49, -11.80),
                        (-55.49, -11.81),
                        (-55.50, -11.81),
                        (-55.50, -11.80),
                    )
                )
            ),
        )
        order = BarterOrder.objects.create(
            company=personal_company,
            created_by=user,
            participant=producer,
            order_number="PED-PERS-001",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=6000,
            package_value=Decimal("12000.00"),
            due_date=timezone.localdate() + timedelta(days=90),
        )
        cpr = CPR.objects.create(
            company=personal_company,
            created_by=user,
            participant=producer,
            issuer_name=producer.name,
            issuer_document="52998224725",
            cpr_number="CPR-PERS-001",
            modality=CPR.Modality.PHYSICAL,
            commodity="Soja",
            crop_year="2026/2027",
            initial_kg=6000,
            currency=Currency.BRL,
            issue_date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=90),
        )
        trading = TradingCompany.objects.create(
            company=personal_company,
            created_by=user,
            name="Trading Parceira",
            cnpj="11222333000181",
        )
        warehouse = TradingWarehouse.objects.create(
            company=personal_company,
            created_by=user,
            trading_company=trading,
            name="Armazém Parceiro",
            city="Vilhena",
            state="RO",
            branch_cnpj="11222333000181",
            state_registration="123456789",
            address="BR-364",
        )
        contract = TradingContract.objects.create(
            company=personal_company,
            created_by=user,
            participant=producer,
            trading_company=trading,
            warehouse=warehouse,
            trading_name=trading.name,
            trading_cnpj=trading.cnpj,
            contract_number="CTR-PERS-001",
            delivery_location=warehouse.display_location,
            crop_year="2026/2027",
            total_contract_kg=6000,
            assigned_to_revenda_kg=6000,
            freight_mode=TradingContract.FreightMode.CIF,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("130.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
        )

        self.assertEqual(farm.participant_id, producer.pk)
        self.assertEqual(plot.farm_property_id, farm.pk)
        self.assertEqual(order.company_id, personal_company.pk)
        self.assertEqual(cpr.company_id, personal_company.pk)
        self.assertEqual(contract.company_id, personal_company.pk)
        self.assertEqual(personal_company.units.count(), 0)

    def test_signup_rejects_duplicate_case_insensitive_email_and_username(self):
        User.objects.create_user(
            username="existing_user",
            email="Existing@Example.com",
            password="Str0ng-Existing-Pass!1",
        )
        initial_users = User.objects.count()
        initial_companies = Company.objects.count()

        resp_email = self.client.post(
            reverse("accounts:signup"),
            self._valid_signup_payload(
                username="brand_new_user",
                email="  existing@example.com ",
            ),
        )
        self.assertEqual(resp_email.status_code, 200)
        self.assertIn("email", resp_email.context["form"].errors)

        resp_username = self.client.post(
            reverse("accounts:signup"),
            self._valid_signup_payload(
                username="EXISTING_USER",
                email="brandnew@example.com",
            ),
        )
        self.assertEqual(resp_username.status_code, 200)
        self.assertIn("username", resp_username.context["form"].errors)

        self.assertEqual(User.objects.count(), initial_users)
        self.assertEqual(Company.objects.count(), initial_companies)

    def test_signup_rejects_weak_and_mismatched_password_without_orphans(self):
        initial_users = User.objects.count()
        initial_companies = Company.objects.count()

        resp_weak = self.client.post(
            reverse("accounts:signup"),
            self._valid_signup_payload(password1="123456", password2="123456"),
        )
        self.assertEqual(resp_weak.status_code, 200)
        self.assertIn("password1", resp_weak.context["form"].errors)

        resp_mismatch = self.client.post(
            reverse("accounts:signup"),
            self._valid_signup_payload(
                password1="Str0ng-Agro-Pass!9",
                password2="Different-Pass!9",
            ),
        )
        self.assertEqual(resp_mismatch.status_code, 200)
        self.assertIn("password2", resp_mismatch.context["form"].errors)

        self.assertEqual(User.objects.count(), initial_users)
        self.assertEqual(Company.objects.count(), initial_companies)

    def test_register_independent_account_rolls_back_on_workspace_failure(self):
        initial_users = User.objects.count()
        initial_profiles = UserProfile.objects.count()
        initial_companies = Company.objects.count()

        with patch(
            "accounts.services.signup.create_personal_workspace",
            side_effect=RuntimeError("simulated workspace failure"),
        ):
            with self.assertRaises(RuntimeError):
                register_independent_account(
                    full_name="Rollback Test",
                    email="rollback@example.com",
                    username="rollback_user",
                    password="Str0ng-Rollback-Pass!9",
                )

        self.assertEqual(User.objects.count(), initial_users)
        self.assertEqual(UserProfile.objects.count(), initial_profiles)
        self.assertEqual(Company.objects.count(), initial_companies)

    def test_authenticated_user_visiting_signup_redirects_cleanly(self):
        existing_user = User.objects.create_user(
            username="already_logged",
            email="already@example.com",
            password="Str0ng-Logged-Pass!9",
        )
        self.client.force_login(existing_user)

        get_resp = self.client.get(reverse("accounts:signup"))
        self.assertRedirects(get_resp, reverse("companies:list"), fetch_redirect_response=False)

        post_resp = self.client.post(
            reverse("accounts:signup"),
            self._valid_signup_payload(username="ignored_new", email="ignored@example.com"),
        )
        self.assertRedirects(post_resp, reverse("companies:list"), fetch_redirect_response=False)
        self.assertFalse(User.objects.filter(username="ignored_new").exists())

