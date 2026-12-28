import hashlib
import secrets
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.admin.sites import AdminSite
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpRequest
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from blockchain.models import BlockchainTransaction

from .admin import (
    AccessChangeAdmin,
    CompanyMembershipAdmin,
    MembershipRoleAdmin,
    UnitAccessAdmin,
)
from .forms import (
    CompanyForm,
    CompanyInvitationForm,
    CompanyMembershipForm,
    MembershipRoleForm,
    UnitAccessForm,
    UnitForm,
)
from .models import (
    AccessChange,
    Company,
    CompanyInvitation,
    CompanyInvitationRole,
    CompanyInvitationUnitAccess,
    CompanyMembership,
    MembershipRole,
    Unit,
    UnitAccess,
)
from .rules.company_access import get_membership_for_user, require_active_company
from .rules.role_access import (
    require_administrator_access,
    require_receiving_access,
    require_registration_access,
    require_role_grant_access,
)
from .rules.unit_access import get_unit_for_membership
from .services.invitations import create_and_send_company_invitation
from .services.membership import add_company_membership
from .services.unit_registration import (
    calculate_unit_registration_hash,
    save_unit_registration,
)
from .services.workspaces import (
    create_business_workspace,
    create_personal_workspace,
    migrate_to_business_workspace,
)


User = get_user_model()


class InvitationAcceptanceTests(TestCase):
    """Protect the public invitation flow and its access boundaries."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(username="grantor", password="safepassword#19")
        cls.admin = User.objects.create_user(
            username="inviter", email="inviter@example.com", password="safepassword#19"
        )
        cls.company = Company.objects.create(
            legal_name="Invitation Company", cnpj="11444777000323"
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Company", cnpj="11444777000676"
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company, user=cls.admin
        )
        cls.admin_role = MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )
        cls.unit = Unit.objects.create(
            company=cls.company, name="Main unit", code="MAIN", cnpj="11444777000404"
        )
        cls.other_unit = Unit.objects.create(
            company=cls.other_company, name="Other unit", code="OTHER", cnpj="11444777000757"
        )

    def setUp(self) -> None:
        self.token = secrets.token_urlsafe(32)
        self.invitation = CompanyInvitation.objects.create(
            company=self.company,
            email="member@example.com",
            invited_by=self.admin,
            token_digest=hashlib.sha256(self.token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=1),
        )
        CompanyInvitationRole.objects.create(
            invitation=self.invitation, role=MembershipRole.Role.RECEIVING
        )
        CompanyInvitationUnitAccess.objects.create(
            invitation=self.invitation, unit=self.unit, can_receive=True
        )
        self.url = reverse("companies:invitation_accept", kwargs={"token": self.token})
        self.registration = {
            "username": "newmember",
            "full_name": "New Member",
            "phone": "11999999999",
            "password1": "A_secure_passphrase_484!",
            "password2": "A_secure_passphrase_484!",
        }

    def test_new_account_accepts_with_only_invited_access(self) -> None:
        """A crafted POST cannot add roles, units, or alter the invited email."""

        response = self.client.get(self.url)
        self.assertContains(response, "member@example.com")
        self.assertNotContains(response, self.other_unit.name)

        response = self.client.post(
            self.url,
            {
                **self.registration,
                "email": "other@example.com",
                "role": "administrator",
                "can_issue": "on",
                "unit": self.other_unit.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username="newmember")
        self.assertEqual(user.email, "member@example.com")
        self.assertEqual(user.profile.full_name, "New Member")
        self.assertTrue(user.check_password(self.registration["password1"]))
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

        membership = CompanyMembership.objects.get(user=user, company=self.company)
        self.assertEqual(
            list(membership.roles.values_list("role", flat=True)),
            [MembershipRole.Role.RECEIVING],
        )
        access = membership.unit_accesses.get(unit=self.unit)
        self.assertTrue(access.can_receive)
        self.assertFalse(access.can_issue)
        self.assertFalse(membership.unit_accesses.filter(unit=self.other_unit).exists())
        self.assertSetEqual(
            set(AccessChange.objects.filter(membership=membership).values_list("action", flat=True)),
            {
                AccessChange.Action.MEMBERSHIP_GRANTED,
                AccessChange.Action.ROLE_GRANTED,
                AccessChange.Action.UNIT_ACCESS_UPDATED,
            },
        )
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, CompanyInvitation.Status.ACCEPTED)
        self.assertEqual(self.invitation.accepted_membership, membership)

        self.client.post(self.url, self.registration)
        self.assertEqual(CompanyMembership.objects.filter(user=user, company=self.company).count(), 1)

    def test_invitation_form_orders_username_name_and_password_pair(self) -> None:
        """Keep account fields in the requested scan order on the public form."""

        response = self.client.get(self.url)
        html = response.content.decode()
        field_positions = [
            html.index('for="id_username"'),
            html.index('for="id_full_name"'),
            html.index('for="id_password1"'),
            html.index('for="id_password2"'),
            html.index('for="id_phone"'),
        ]

        self.assertEqual(field_positions, sorted(field_positions))
        self.assertContains(response, "Usuário")
        for placeholder in (
            "Escolha seu usuário",
            "Seu nome completo",
            "Crie sua senha",
            "Digite a senha novamente",
            "DDD + número",
        ):
            with self.subTest(placeholder=placeholder):
                self.assertContains(response, f'placeholder="{placeholder}"')

    def test_existing_account_must_sign_in_before_accepting(self) -> None:
        user = User.objects.create_user(
            username="existing", email="MEMBER@example.com", password="validpassword#19"
        )
        response = self.client.post(self.url, self.registration)
        self.assertContains(response, "Entrar para aceitar")
        self.assertFalse(User.objects.filter(username="newmember").exists())
        self.assertFalse(CompanyMembership.objects.filter(user=user, company=self.company).exists())

        self.client.force_login(user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(CompanyMembership.objects.filter(user=user, company=self.company).exists())

    def test_different_signed_in_user_cannot_accept(self) -> None:
        user = User.objects.create_user(username="wrong", email="wrong@example.com")
        self.client.force_login(user)
        response = self.client.post(self.url, self.registration)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CompanyMembership.objects.filter(user=user, company=self.company).exists())
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, CompanyInvitation.Status.PENDING)

    def test_invalid_expired_and_revoked_invitation_cannot_create_account(self) -> None:
        invalid = reverse("companies:invitation_accept", kwargs={"token": "invalid-token"})
        self.assertContains(self.client.post(invalid, self.registration), "Convite indisponível")

        self.invitation.expires_at = timezone.now() - timedelta(seconds=1)
        self.invitation.save(update_fields=("expires_at", "updated_at"))
        self.assertContains(self.client.post(self.url, self.registration), "Convite expirado")
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, CompanyInvitation.Status.EXPIRED)
        self.assertFalse(User.objects.filter(username="newmember").exists())

        self.invitation.status = CompanyInvitation.Status.REVOKED
        self.invitation.expired_at = None
        self.invitation.revoked_at = timezone.now()
        self.invitation.save()
        self.assertContains(self.client.post(self.url, self.registration), "Convite cancelado")
        self.assertFalse(User.objects.filter(username="newmember").exists())

    def test_deactivated_unit_rolls_back_account_and_grants(self) -> None:
        self.unit.active = False
        self.unit.save()
        response = self.client.post(self.url, self.registration)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="newmember").exists())
        self.assertFalse(CompanyMembership.objects.filter(user__email="member@example.com").exists())
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.status, CompanyInvitation.Status.PENDING)

    def test_inviter_losing_administrator_access_blocks_acceptance(self) -> None:
        self.admin_role.active = False
        self.admin_role.save()
        response = self.client.post(self.url, self.registration)
        self.assertContains(response, "precisa ser renovado por um administrador")
        self.assertFalse(User.objects.filter(username="newmember").exists())

    def test_invalid_passwords_and_duplicate_username_are_rejected(self) -> None:
        cases = [
            {"password1": "123", "password2": "123"},
            {"password2": "different_password_444!"},
            {"username": self.admin.username},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                response = self.client.post(self.url, {**self.registration, **changes})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)
                self.assertFalse(User.objects.filter(username="newmember").exists())

    def test_administrator_can_send_invitation_with_unit_permissions(self) -> None:
        """The sending form exposes selected unit scope and actions to the email service."""

        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("companies:member_new", kwargs={"company_id": self.company.pk}),
            {
                "email": "second@example.com",
                "visibility_scope": CompanyMembership.VisibilityScope.SELECTED_UNITS,
                "units": [self.unit.pk],
                "can_receive_grains": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        invitation = CompanyInvitation.objects.get(email="second@example.com")
        self.assertTrue(invitation.can_receive_grains)
        self.assertTrue(invitation.unit_accesses.filter(unit=self.unit).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/companies/invitations/", mail.outbox[0].body)
        self.assertNotIn(invitation.token_digest, mail.outbox[0].body)

    def test_resend_replaces_token_and_preserves_invited_permissions(self) -> None:
        """A new email invalidates the old link without changing unit grants."""

        old_digest = self.invitation.token_digest
        old_expiry = self.invitation.expires_at
        self.client.force_login(self.admin)
        url = reverse("companies:invitation_resend", kwargs={
            "company_id": self.company.pk, "invitation_id": self.invitation.pk,
        })
        response = self.client.post(url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertRedirects(response, reverse("companies:member_new", kwargs={"company_id": self.company.pk}))
        self.assertContains(response, 'data-auto-dismiss="true"')
        self.invitation.refresh_from_db()
        self.assertNotEqual(self.invitation.token_digest, old_digest)
        self.assertEqual(self.invitation.expires_at, old_expiry)
        self.assertTrue(self.invitation.unit_accesses.get(unit=self.unit).can_receive)
        self.assertEqual(len(mail.outbox), 1)
        link = next(line.split(": ", 1)[1] for line in mail.outbox[0].body.splitlines() if "/companies/invitations/" in line)
        token = link.rstrip("/").rsplit("/", 1)[-1]
        self.assertEqual(hashlib.sha256(token.encode()).hexdigest(), self.invitation.token_digest)
        self.assertContains(self.client.get(self.url), "Convite indisponível")
        self.client.logout()
        self.assertContains(self.client.get(reverse("companies:invitation_accept", kwargs={"token": token})), "member@example.com")

    def test_pending_invitation_is_visible_on_administrator_invite_page(self) -> None:
        self.invitation.email_sent_at = timezone.now()
        self.invitation.save(update_fields=("email_sent_at", "updated_at"))
        self.client.force_login(self.admin)
        response = self.client.get(reverse("companies:member_new", kwargs={"company_id": self.company.pk}))
        self.assertContains(response, self.invitation.email)
        self.assertContains(response, 'data-invitation-resend')
        self.assertContains(response, str(int(self.invitation.email_sent_at.timestamp())))

    def test_resend_failure_keeps_previous_link(self) -> None:
        old_digest = self.invitation.token_digest
        self.client.force_login(self.admin)
        url = reverse("companies:invitation_resend", kwargs={
            "company_id": self.company.pk, "invitation_id": self.invitation.pk,
        })
        with patch("companies.services.invitations.send_company_invitation_email", side_effect=OSError("mail unavailable")):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.token_digest, old_digest)

    def test_resend_requires_admin_and_company_scope(self) -> None:
        outsider = User.objects.create_user(username="resend-nonadmin")
        CompanyMembership.objects.create(company=self.company, user=outsider)
        url = reverse("companies:invitation_resend", kwargs={
            "company_id": self.company.pk, "invitation_id": self.invitation.pk,
        })
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.admin)
        foreign = CompanyInvitation.objects.create(
            company=self.other_company, email="foreign@example.com", invited_by=self.admin,
            token_digest=hashlib.sha256(b"foreign").hexdigest(),
            expires_at=timezone.now() + timedelta(days=1),
        )
        foreign_url = reverse("companies:invitation_resend", kwargs={
            "company_id": self.company.pk, "invitation_id": foreign.pk,
        })
        self.assertEqual(self.client.post(foreign_url).status_code, 404)
        self.assertEqual(len(getattr(mail, "outbox", [])), 0)

    def test_expired_invitation_cannot_be_resent(self) -> None:
        self.invitation.expires_at = timezone.now() - timedelta(seconds=1)
        self.invitation.save(update_fields=("expires_at", "updated_at"))
        old_digest = self.invitation.token_digest
        self.client.force_login(self.admin)
        url = reverse("companies:invitation_resend", kwargs={
            "company_id": self.company.pk, "invitation_id": self.invitation.pk,
        })
        self.assertEqual(self.client.post(url).status_code, 302)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.token_digest, old_digest)
        self.assertEqual(len(getattr(mail, "outbox", [])), 0)


class CompanyFormTests(TestCase):
    """Verify the assisted company form's validation boundaries."""

    def test_form_normalizes_a_valid_cnpj(self) -> None:
        form = CompanyForm(
            {
                "legal_name": "Campo Verde Armazéns Ltda.",
                "trade_name": "Campo Verde",
                "cnpj": "11.222.333/0001-81",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        company = form.save()

        self.assertEqual(company.cnpj, "11222333000181")

    def test_form_rejects_invalid_cnpj_digits(self) -> None:
        form = CompanyForm(
            {
                "legal_name": "Invalid Company",
                "trade_name": "Invalid",
                "cnpj": "11.222.333/0001-80",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("cnpj", form.errors)

    def test_form_rejects_duplicate_normalized_cnpj(self) -> None:
        Company.objects.create(
            legal_name="Existing Company",
            trade_name="Existing",
            cnpj="11222333000181",
        )
        form = CompanyForm(
            {
                "legal_name": "Duplicate Company",
                "trade_name": "Duplicate",
                "cnpj": "11.222.333/0001-81",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("cnpj", form.errors)

    def test_editing_same_company_keeps_cnpj_unique(self) -> None:
        company = Company.objects.create(
            legal_name="Existing Company",
            trade_name="Existing",
            cnpj="11222333000181",
        )
        form = CompanyForm(
            {
                "legal_name": "Updated Company",
                "trade_name": "Updated",
                "cnpj": "11.222.333/0001-81",
            },
            instance=company,
        )

        self.assertTrue(form.is_valid(), form.errors)
        updated = form.save()
        self.assertEqual(updated.pk, company.pk)

    def test_active_is_not_a_form_field_and_is_preserved(self) -> None:
        company = Company.objects.create(
            legal_name="Inactive Company",
            trade_name="Inactive",
            cnpj="11222333000181",
            active=False,
        )
        form = CompanyForm(
            {
                "legal_name": "Updated Company",
                "trade_name": "Updated",
                "cnpj": "11.222.333/0001-81",
                "active": True,
            },
            instance=company,
        )

        self.assertNotIn("active", form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        updated = form.save()

        self.assertFalse(updated.active)


class UnitFormTests(TestCase):
    """Verify that the unit form exposes only editable registration data."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.company = Company.objects.create(
            legal_name="Unit Form Company",
            trade_name="Unit Form",
            cnpj="11444777000100",
        )

    def test_form_contains_only_user_editable_fields(self) -> None:
        form = UnitForm(instance=Unit(company=self.company))

        self.assertEqual(
            set(form.fields),
            {
                "name", "cnpj", "state_registration", "is_warehouse",
                "postal_code", "state", "municipality", "neighborhood",
                "street_address", "address_number", "latitude", "longitude",
                "contact_email", "contact_phone",
            },
        )
        self.assertNotIn("code", form.fields)
        self.assertNotIn("company", form.fields)
        self.assertNotIn("registration_hash", form.fields)
        self.assertNotIn("chain_unit_id", form.fields)
        self.assertNotIn("active", form.fields)

    def test_form_normalizes_cnpj_and_auto_fills_internal_code(self) -> None:
        form = UnitForm(
            {
                "name": "Armazém Primavera",
                "is_warehouse": True,
                "postal_code": "76801-000",
                "state": "RO",
                "municipality": "Porto Velho",
                "street_address": "Rua das Flores",
                "address_number": "10",
                "cnpj": "11.222.333/0001-81",
                "state_registration": "123456789",
            },
            instance=Unit(company=self.company),
        )

        self.assertTrue(form.is_valid(), form.errors)
        unit = form.save()

        self.assertEqual(unit.cnpj, "11222333000181")
        self.assertEqual(unit.code, "U-11222333000181")
        self.assertTrue(unit.is_warehouse)

    def test_form_rejects_invalid_cnpj(self) -> None:
        form = UnitForm(
            {
                "name": "Invalid Unit",
                "code": "INVALID",
                "state": "RO",
                "municipality": "Porto Velho",
                "street_address": "Rua das Flores",
                "address_number": "10",
                "cnpj": "11.222.333/0001-80",
                "state_registration": "123456789",
            },
            instance=Unit(company=self.company),
        )

        self.assertFalse(form.is_valid())
        self.assertIn("cnpj", form.errors)

    def test_form_rejects_duplicate_normalized_cnpj(self) -> None:
        Unit.objects.create(
            company=self.company,
            name="Existing Unit",
            code="EXISTING",
            state="RO",
            municipality="Porto Velho",
            cnpj="11222333000181",
        )
        form = UnitForm(
            {
                "name": "Duplicate Unit",
                "code": "DUPLICATE",
                "state": "RO",
                "municipality": "Porto Velho",
                "street_address": "Rua das Flores",
                "address_number": "10",
                "cnpj": "11.222.333/0001-81",
                "state_registration": "123456789",
            },
            instance=Unit(company=self.company),
        )

        self.assertFalse(form.is_valid())
        self.assertIn("cnpj", form.errors)

    def test_system_fields_are_preserved_when_editing(self) -> None:
        unit = Unit.objects.create(
            company=self.company,
            name="Existing Unit",
            code="EXISTING",
            state="RO",
            municipality="Porto Velho",
            street_address="Rua antiga",
            address_number="1",
            cnpj="11222333000181",
            state_registration="987654321",
            registration_hash="0x" + ("a" * 64),
            chain_unit_id=42,
            active=False,
        )
        form = UnitForm(
            {
                "name": "Updated Unit",
                "code": "UPDATED",
                "state": "RO",
                "municipality": "Porto Velho",
                "street_address": "Rua nova",
                "address_number": "2",
                "cnpj": "11.222.333/0001-81",
                "state_registration": "123456789",
                "registration_hash": "0x" + ("b" * 64),
                "chain_unit_id": 99,
                "active": True,
            },
            instance=unit,
        )

        self.assertTrue(form.is_valid(), form.errors)
        updated = form.save()

        self.assertEqual(updated.registration_hash, "0x" + ("a" * 64))
        self.assertEqual(updated.chain_unit_id, 42)
        self.assertFalse(updated.active)


class UnitRegistrationPersistenceTests(TestCase):
    """Verify local unit persistence without starting a blockchain operation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.company = Company.objects.create(
            legal_name="Registration Company",
            trade_name="Registration",
            cnpj="11444777000242",
        )

    def registration_data(self) -> dict[str, str]:
        """Return form-shaped data with values that need canonicalization."""

        return {
            "name": "  Armazém   Primavera  ",
            "code": " prim ",
            "postal_code": "76801-000",
            "state": "ro",
            "municipality": " Porto Velho ",
            "neighborhood": " Centro ",
            "street_address": " Rua das Flores ",
            "address_number": " 10 ",
            "cnpj": "11.222.333/0001-81",
            "state_registration": " sp-123 ",
        }

    def test_new_unit_is_saved_with_hash_and_no_chain_id(self) -> None:
        data = self.registration_data()
        unit = Unit(company=self.company, chain_unit_id=99)
        form = UnitForm(data, instance=unit)

        self.assertTrue(form.is_valid(), form.errors)
        saved = save_unit_registration(form.instance, form.cleaned_data)
        saved.refresh_from_db()

        self.assertEqual(saved.name, "Armazém Primavera")
        self.assertEqual(saved.code, "U-11222333000181")
        self.assertEqual(saved.street_address, "Rua das Flores")
        self.assertEqual(saved.address_number, "10")
        self.assertEqual(saved.postal_code, "76801000")
        self.assertEqual(saved.state_registration, "SP-123")
        self.assertEqual(saved.registration_hash, calculate_unit_registration_hash(form.cleaned_data))
        self.assertIsNone(saved.chain_unit_id)

    def test_edit_preserves_chain_id_and_recalculates_hash(self) -> None:
        old_data = self.registration_data()
        unit = Unit(
            company=self.company,
            name="Armazém Antigo",
            code="OLD",
            state="RO",
            municipality="Porto Velho",
            street_address="Rua antiga",
            address_number="1",
            cnpj="11444777000323",
            state_registration="RJ-456",
        )
        save_unit_registration(unit, old_data)
        unit.chain_unit_id = 42
        unit.save()
        old_hash = unit.registration_hash

        data = self.registration_data()
        data["name"] = " Armazém Atualizado "
        form = UnitForm(data, instance=unit)

        self.assertTrue(form.is_valid(), form.errors)
        saved = save_unit_registration(form.instance, form.cleaned_data)

        self.assertEqual(saved.chain_unit_id, 42)
        self.assertNotEqual(saved.registration_hash, old_hash)
        self.assertEqual(saved.registration_hash, calculate_unit_registration_hash(data))

    def test_same_registration_data_produces_the_same_hash(self) -> None:
        """The canonical payload must produce a deterministic hash."""

        data = self.registration_data()

        first_hash = calculate_unit_registration_hash(data)
        second_hash = calculate_unit_registration_hash(dict(data))

        self.assertEqual(first_hash, second_hash)

    def test_invalid_form_is_not_persisted(self) -> None:
        data = self.registration_data()
        data["cnpj"] = "11.222.333/0001-80"
        form = UnitForm(data, instance=Unit(company=self.company))

        self.assertFalse(form.is_valid())
        self.assertEqual(Unit.objects.filter(company=self.company).count(), 0)


class UnitCnpjTests(TestCase):
    def test_cnpj_is_unique_across_companies_even_with_different_formatting(self):
        first = Company.objects.create(legal_name="First", cnpj="11222333000181")
        second = Company.objects.create(legal_name="Second", cnpj="11444777000161")
        Unit.objects.create(company=first, name="Unit A", code="A", cnpj="11.222.333/0001-81")
        duplicate = Unit(company=second, name="Unit B", code="B", cnpj="11222333000181")
        with self.assertRaises(ValidationError):
            duplicate.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            duplicate.save()

    def test_bulk_insert_cannot_bypass_canonical_format(self):
        company = Company.objects.create(legal_name="First", cnpj="11222333000181")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Unit.objects.bulk_create([
                Unit(company=company, name="Unit", code="A", cnpj="11.222.333/0001-81")
            ])


class CompanyContextTests(TestCase):
    """Verify company selection and server-side company isolation."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="company-user",
            password="secure-company-password",
        )
        cls.other_user = User.objects.create_user(
            username="other-company-user",
            password="secure-company-password",
        )
        cls.first_company = Company.objects.create(
            legal_name="First Company",
            trade_name="First",
            cnpj="11222333000181",
        )
        cls.second_company = Company.objects.create(
            legal_name="Second Company",
            trade_name="Second",
            cnpj="11444777000161",
        )
        cls.inactive_company = Company.objects.create(
            legal_name="Inactive Company",
            trade_name="Inactive",
            cnpj="11444777000242",
            active=False,
        )
        cls.first_membership = CompanyMembership.objects.create(
            company=cls.first_company,
            user=cls.user,
        )
        cls.second_membership = CompanyMembership.objects.create(
            company=cls.second_company,
            user=cls.user,
        )
        cls.inactive_company_membership = CompanyMembership.objects.create(
            company=cls.inactive_company,
            user=cls.user,
        )
        CompanyMembership.objects.create(
            company=cls.second_company,
            user=cls.other_user,
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_user_can_choose_each_membership_explicitly(self):
        response = self.client.get(
            reverse("companies:detail", kwargs={"company_id": self.first_company.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["company"], self.first_company)
        self.assertEqual(self.client.session["active_company_id"], self.first_company.pk)

        response = self.client.get(
            reverse("companies:detail", kwargs={"company_id": self.second_company.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["company"], self.second_company)
        self.assertEqual(self.client.session["active_company_id"], self.second_company.pk)

    def test_company_list_requires_a_choice_when_user_has_multiple_memberships(self):
        response = self.client.get(reverse("companies:list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["memberships"]), 3)
        self.assertNotIn("active_company_id", self.client.session)
        self.assertContains(response, "Selecione uma empresa")

    def test_url_id_from_another_company_returns_not_found(self):
        self.client.force_login(self.other_user)

        response = self.client.get(
            reverse("companies:detail", kwargs={"company_id": self.first_company.pk})
        )

        self.assertEqual(response.status_code, 404)

    def test_inactive_membership_cannot_open_company_context(self):
        self.first_membership.active = False
        self.first_membership.save()

        response = self.client.get(
            reverse("companies:detail", kwargs={"company_id": self.first_company.pk})
        )

        self.assertEqual(response.status_code, 404)

    def test_inactive_company_is_readable_but_blocks_new_operations(self):
        response = self.client.get(
            reverse("companies:detail", kwargs={"company_id": self.inactive_company.pk})
        )
        self.assertEqual(response.status_code, 200)

        with self.assertRaises(PermissionDenied):
            require_active_company(self.inactive_company_membership)

    def test_membership_lookup_is_scoped_to_the_user(self):
        membership = get_membership_for_user(self.user, self.first_company.pk)

        self.assertEqual(membership, self.first_membership)

        with self.assertRaises(Http404):
            get_membership_for_user(self.other_user, self.first_company.pk)


class CompanyUpdateViewTests(TestCase):
    """Verify company editing uses membership and administrator authorization."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="company-update-grantor",
            password="company-update-password",
        )
        cls.admin_user = User.objects.create_user(
            username="company-update-admin",
            password="company-update-password",
        )
        cls.member_user = User.objects.create_user(
            username="company-update-member",
            password="company-update-password",
        )
        cls.company = Company.objects.create(
            legal_name="Update Company",
            trade_name="Update",
            cnpj="11444777000323",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Update Company",
            trade_name="Other Update",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
        )
        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.member_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )

    def edit_url(self, company_id: int | None = None) -> str:
        """Return the company edit URL used by the tests."""

        return reverse(
            "companies:edit",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def detail_url(self, company_id: int | None = None) -> str:
        """Return the company detail URL used by the tests."""

        return reverse(
            "companies:detail",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def valid_company_data(self) -> dict[str, str]:
        """Return a valid payload for the company form."""

        return {
            "legal_name": "Updated Legal Company",
            "trade_name": "Updated Trade",
            "cnpj": "11.222.333/0001-81",
        }

    def test_administrator_can_open_company_edit(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.edit_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["company"], self.company)
        self.assertContains(response, "Salvar alterações")

    def test_administrator_can_update_company(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(self.edit_url(), self.valid_company_data())

        self.assertRedirects(response, self.detail_url())
        self.company.refresh_from_db()
        self.assertEqual(self.company.legal_name, "Updated Legal Company")
        self.assertEqual(self.company.trade_name, "Updated Trade")
        self.assertEqual(self.company.cnpj, "11222333000181")
        self.assertTrue(self.company.active)

    def test_invalid_company_data_is_not_saved(self) -> None:
        self.client.force_login(self.admin_user)
        data = self.valid_company_data()
        data["cnpj"] = "11.222.333/0001-80"

        response = self.client.post(self.edit_url(), data)

        self.assertEqual(response.status_code, 200)
        self.company.refresh_from_db()
        self.assertEqual(self.company.legal_name, "Update Company")
        self.assertIn("cnpj", response.context["form"].errors)

    def test_member_without_administrator_role_cannot_edit(self) -> None:
        self.client.force_login(self.member_user)

        response = self.client.get(self.edit_url())

        self.assertEqual(response.status_code, 403)

    def test_company_without_membership_returns_not_found(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.edit_url(self.other_company.pk))

        self.assertEqual(response.status_code, 404)

    def test_inactive_company_cannot_be_edited(self) -> None:
        self.company.active = False
        self.company.save()
        self.client.force_login(self.admin_user)

        response = self.client.get(self.edit_url())

        self.assertEqual(response.status_code, 403)

    def test_detail_edit_link_is_only_shown_to_administrator(self) -> None:
        self.client.force_login(self.admin_user)
        admin_response = self.client.get(self.detail_url())
        self.assertContains(admin_response, self.edit_url())

        self.client.force_login(self.member_user)
        member_response = self.client.get(self.detail_url())
        self.assertNotContains(member_response, self.edit_url())

    def test_edit_requires_login(self) -> None:
        response = self.client.get(self.edit_url())

        self.assertRedirects(
            response,
            f"{reverse('accounts:login')}?next={self.edit_url()}",
        )


class UnitViewTests(TestCase):
    """Verify unit views enforce company scope and local persistence rules."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="unit-view-grantor",
            password="unit-view-password",
        )
        cls.admin_user = User.objects.create_user(
            username="unit-view-admin",
            password="unit-view-password",
        )
        cls.member_user = User.objects.create_user(
            username="unit-view-member",
            password="unit-view-password",
        )
        cls.company = Company.objects.create(
            legal_name="Unit View Company",
            trade_name="Unit Views",
            cnpj="11444777000323",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Unit Company",
            trade_name="Other Units",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
        )
        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.member_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )
        cls.unit = Unit.objects.create(
            company=cls.company,
            name="Main Unit",
            code="MAIN",
            street_address="Main Street",
            address_number="1",
            cnpj="11444777000404",
            state_registration="SP-100",
        )
        cls.other_unit = Unit.objects.create(
            company=cls.other_company,
            name="Outside Unit",
            code="OUTSIDE",
            street_address="Outside Street",
            address_number="2",
            cnpj="11444777000757",
            state_registration="SP-200",
        )

    def list_url(self, company_id: int | None = None) -> str:
        """Return the company-scoped unit list URL."""

        return reverse(
            "companies:unit_list",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def detail_url(self, unit_id: int, company_id: int | None = None) -> str:
        """Return the company-scoped unit detail URL."""

        return reverse(
            "companies:unit_detail",
            kwargs={
                "company_id": company_id or self.company.pk,
                "unit_id": unit_id,
            },
        )

    def new_url(self, company_id: int | None = None) -> str:
        """Return the company-scoped unit creation URL."""

        return reverse(
            "companies:unit_new",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def edit_url(self, unit_id: int, company_id: int | None = None) -> str:
        """Return the company-scoped unit edit URL."""

        return reverse(
            "companies:unit_edit",
            kwargs={
                "company_id": company_id or self.company.pk,
                "unit_id": unit_id,
            },
        )

    def valid_unit_data(self, **overrides: str) -> dict[str, str]:
        """Return valid unit form data with optional field overrides."""

        data = {
            "name": "New Unit",
            "state": "RO",
            "municipality": "Ariquemes",
            "street_address": "New Street",
            "address_number": "3",
            "cnpj": "11.222.333/0001-81",
            "state_registration": "SP-300",
        }
        data.update(overrides)
        return data

    def test_member_list_shows_only_company_members_and_active_roles(self) -> None:
        """Show active and inactive company memberships without leaking other companies."""

        outside = CompanyMembership.objects.create(company=self.other_company, user=self.grantor)
        member = CompanyMembership.objects.get(company=self.company, user=self.member_user)
        member.active = False
        member.save()
        self.client.force_login(self.admin_user)
        url = reverse("companies:member_list", kwargs={"company_id": self.company.pk})

        response = self.client.get(url)

        self.assertContains(response, self.admin_user.username)
        self.assertContains(response, self.member_user.username)
        self.assertContains(response, "Administrador")
        self.assertContains(response, "Inativo")
        self.assertNotContains(response, outside.user.username)
        self.assertContains(response, reverse("companies:member_detail", kwargs={"company_id": self.company.pk, "membership_id": member.pk}))

    def test_non_administrator_member_list_shows_only_their_own_membership(self) -> None:
        """Keep the team page available while hiding other members from staff."""

        member_membership = CompanyMembership.objects.get(
            company=self.company,
            user=self.member_user,
        )
        MembershipRole.objects.create(
            membership=member_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.admin_user,
        )
        self.client.force_login(self.member_user)
        url = reverse("companies:member_list", kwargs={"company_id": self.company.pk})

        response = self.client.get(url)

        self.assertContains(response, self.member_user.username)
        self.assertNotContains(response, self.admin_user.username)
        self.assertNotContains(response, "Convidar funcionário")

    def test_member_pages_require_active_membership_and_scope_details(self) -> None:
        """Reject anonymous users, nonmembers, and cross-company detail IDs."""

        outside = CompanyMembership.objects.create(company=self.other_company, user=self.grantor)
        list_url = reverse("companies:member_list", kwargs={"company_id": self.company.pk})
        detail_url = reverse("companies:member_detail", kwargs={"company_id": self.company.pk, "membership_id": outside.pk})
        self.assertEqual(self.client.get(list_url).status_code, 302)
        self.client.force_login(self.grantor)
        self.assertEqual(self.client.get(list_url).status_code, 404)
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.admin_membership.active = False
        self.admin_membership.save()
        self.assertEqual(self.client.get(list_url).status_code, 404)

    def test_member_can_open_own_detail_but_not_another_members_detail(self) -> None:
        """Enforce the self-only detail rule even when a membership ID is guessed."""

        self.client.force_login(self.member_user)
        member_membership = CompanyMembership.objects.get(
            company=self.company,
            user=self.member_user,
        )
        own_url = reverse(
            "companies:member_detail",
            kwargs={"company_id": self.company.pk, "membership_id": member_membership.pk},
        )
        other_url = reverse(
            "companies:member_detail",
            kwargs={"company_id": self.company.pk, "membership_id": self.admin_membership.pk},
        )

        own_response = self.client.get(own_url)

        self.assertEqual(own_response.status_code, 200)
        self.assertContains(own_response, self.member_user.username)
        self.assertContains(own_response, "Seus acessos nesta empresa")
        self.assertNotContains(own_response, self.admin_user.username)
        self.assertEqual(self.client.get(other_url).status_code, 404)

    def test_unit_list_is_scoped_to_the_company(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.list_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Main Unit")
        self.assertNotContains(response, "Outside Unit")

    def test_unit_detail_from_another_company_returns_not_found(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.detail_url(self.other_unit.pk))

        self.assertEqual(response.status_code, 404)

    def test_user_without_company_membership_cannot_access_units(self) -> None:
        self.client.force_login(self.grantor)

        response = self.client.get(self.list_url())

        self.assertEqual(response.status_code, 404)

    def test_unit_detail_shows_local_hash_and_hides_legacy_blockchain_ui(self) -> None:
        """Keep the local hash visible while hiding legacy blockchain/audit UI panels."""

        self.unit.registration_hash = "0x" + ("a" * 64)
        self.unit.save()
        self.client.force_login(self.admin_user)

        response = self.client.get(self.detail_url(self.unit.pk))

        self.assertContains(response, "Hash de identificação da unidade")
        self.assertContains(response, self.unit.registration_hash)
        self.assertNotContains(response, "Registro blockchain")
        self.assertNotContains(response, "Aguardando registro na blockchain")
        self.assertNotContains(response, "Auditoria")
        self.assertNotContains(response, "unit-blockchain-onboarding-slot")
        self.assertNotContains(response, "unit-wallet-permissions")

    def test_unit_detail_and_list_hide_chain_badges_even_when_chain_id_set(self) -> None:
        """Legacy chain badges remain hidden on unit list and detail templates."""

        self.unit.registration_hash = "0x" + ("b" * 64)
        self.unit.chain_unit_id = 17
        self.unit.is_warehouse = True
        self.unit.save()
        self.client.force_login(self.admin_user)

        detail_response = self.client.get(self.detail_url(self.unit.pk))
        list_response = self.client.get(self.list_url())

        self.assertNotContains(detail_response, "Registro confirmado na blockchain")
        self.assertNotContains(detail_response, "On-chain")
        self.assertContains(detail_response, "Armazém próprio")
        self.assertContains(list_response, "Armazém próprio")
        self.assertNotContains(list_response, "Registrada")
        self.assertNotContains(list_response, "Não registrada")

    def test_administrator_can_create_unit_locally(self) -> None:
        self.client.force_login(self.admin_user)
        transaction_count = BlockchainTransaction.objects.count()

        response = self.client.post(self.new_url(), self.valid_unit_data())

        created = Unit.objects.get(company=self.company, cnpj="11222333000181")
        self.assertRedirects(response, self.detail_url(created.pk))
        self.assertEqual(created.code, "U-11222333000181")
        self.assertEqual(created.registration_hash[:2], "0x")
        self.assertEqual(len(created.registration_hash), 66)
        self.assertIsNone(created.chain_unit_id)
        self.assertEqual(BlockchainTransaction.objects.count(), transaction_count)

    def test_administrator_can_update_only_unit_in_company(self) -> None:
        self.unit.chain_unit_id = 17
        self.unit.save()
        self.client.force_login(self.admin_user)
        transaction_count = BlockchainTransaction.objects.count()

        response = self.client.post(
            self.edit_url(self.unit.pk),
            self.valid_unit_data(
                name="Updated Unit",
                cnpj="11.222.333/0001-81",
            ),
        )

        self.assertRedirects(response, self.detail_url(self.unit.pk))
        self.unit.refresh_from_db()
        self.assertEqual(self.unit.name, "Updated Unit")
        self.assertEqual(self.unit.code, "MAIN")
        self.assertEqual(self.unit.chain_unit_id, 17)
        self.assertEqual(BlockchainTransaction.objects.count(), transaction_count)

    def test_member_without_administrator_role_cannot_create_or_edit(self) -> None:
        self.client.force_login(self.member_user)

        create_response = self.client.get(self.new_url())
        edit_response = self.client.get(self.edit_url(self.unit.pk))

        self.assertEqual(create_response.status_code, 403)
        self.assertEqual(edit_response.status_code, 403)

    def test_inactive_company_blocks_create_and_edit(self) -> None:
        self.company.active = False
        self.company.save()
        self.client.force_login(self.admin_user)

        create_response = self.client.get(self.new_url())
        edit_response = self.client.get(self.edit_url(self.unit.pk))

        self.assertEqual(create_response.status_code, 403)
        self.assertEqual(edit_response.status_code, 403)

    def test_invalid_unit_form_is_not_saved(self) -> None:
        self.client.force_login(self.admin_user)
        data = self.valid_unit_data(cnpj="11.222.333/0001-80")

        response = self.client.post(self.new_url(), data)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Unit.objects.filter(company=self.company, code="NEW").exists())
        self.assertIn("cnpj", response.context["form"].errors)

    def test_unit_list_and_detail_are_readable_by_regular_member(self) -> None:
        self.client.force_login(self.member_user)

        list_response = self.client.get(self.list_url())
        detail_response = self.client.get(self.detail_url(self.unit.pk))

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(detail_response.status_code, 200)
        self.assertNotContains(list_response, "Nova unidade")
        self.assertNotContains(detail_response, "Editar unidade")


class MemberCreateViewTests(TestCase):
    """Verify company-scoped invitations and membership validation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="membership-grantor",
            password="secure-membership-password",
        )
        cls.admin_user = User.objects.create_user(
            username="membership-admin",
            password="secure-membership-password",
        )
        cls.member_user = User.objects.create_user(
            username="membership-existing",
            password="secure-membership-password",
        )
        cls.target_user = User.objects.create_user(
            username="membership-target",
            email="target@example.com",
            password="secure-membership-password",
        )
        cls.inactive_user = User.objects.create_user(
            username="membership-inactive",
            password="secure-membership-password",
            is_active=False,
        )
        cls.company = Company.objects.create(
            legal_name="Membership Company",
            trade_name="Membership",
            cnpj="11444777000323",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Membership Company",
            trade_name="Other Membership",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
        )
        cls.member_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.member_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )

    def new_url(self, company_id: int | None = None) -> str:
        """Return the company-scoped add-member URL."""

        return reverse(
            "companies:member_new",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def list_url(self, company_id: int | None = None) -> str:
        """Return the company-scoped team URL."""

        return reverse(
            "companies:member_list",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def test_form_contains_only_user_and_excludes_existing_or_inactive_accounts(self) -> None:
        form = CompanyMembershipForm(company=self.company)

        self.assertEqual(set(form.fields), {"user"})
        self.assertIn(self.target_user, form.fields["user"].queryset)
        self.assertNotIn(self.admin_user, form.fields["user"].queryset)
        self.assertNotIn(self.member_user, form.fields["user"].queryset)
        self.assertNotIn(self.inactive_user, form.fields["user"].queryset)

    def test_administrator_can_invite_existing_user_to_company(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.new_url(),
            {
                "email": self.target_user.email,
                "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                "can_manage_producers": "on",
            },
            follow=True,
        )

        self.assertRedirects(response, self.new_url())
        self.assertContains(response, "Convite enviado com sucesso.")
        self.assertContains(response, 'data-auto-dismiss="true"')
        invitation = CompanyInvitation.objects.get(
            company=self.company,
            email=self.target_user.email,
        )
        self.assertEqual(invitation.invited_by, self.admin_user)
        self.assertFalse(CompanyMembership.objects.filter(company=self.company, user=self.target_user).exists())
        self.assertEqual(invitation.visibility_scope, CompanyMembership.VisibilityScope.ALL_UNITS)
        self.assertTrue(invitation.can_manage_producers)

    def test_duplicate_membership_is_rejected(self) -> None:
        CompanyMembership.objects.create(
            company=self.company,
            user=self.target_user,
        )
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.new_url(),
            {
                "email": self.target_user.email,
                "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                "can_manage_producers": "on",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            CompanyMembership.objects.filter(
                company=self.company,
                user=self.target_user,
            ).count(),
            1,
        )
        self.assertIn("email", response.context["form"].errors)
        self.assertFalse(CompanyInvitation.objects.filter(email=self.target_user.email).exists())

    def test_company_is_taken_from_url_not_from_posted_data(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.new_url(),
            {
                "email": self.target_user.email,
                "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                "can_manage_producers": "on",
                "company": self.other_company.pk,
            },
        )

        self.assertRedirects(response, self.new_url())
        self.assertTrue(
            CompanyInvitation.objects.filter(
                company=self.company,
                email=self.target_user.email,
            ).exists()
        )
        self.assertFalse(
            CompanyInvitation.objects.filter(
                company=self.other_company,
                email=self.target_user.email,
            ).exists()
        )

    def test_non_administrator_cannot_add_member(self) -> None:
        self.client.force_login(self.member_user)

        response = self.client.get(self.new_url())

        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            CompanyMembership.objects.filter(
                company=self.company,
                user=self.target_user,
            ).exists()
        )

    def test_company_from_another_membership_returns_not_found(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.new_url(self.other_company.pk))

        self.assertEqual(response.status_code, 404)

    def test_inactive_company_blocks_member_creation(self) -> None:
        self.company.active = False
        self.company.save()
        self.client.force_login(self.admin_user)

        response = self.client.get(self.new_url())

        self.assertEqual(response.status_code, 403)

    def test_inactive_user_cannot_be_added(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.new_url(),
            {"user": self.inactive_user.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            CompanyMembership.objects.filter(
                company=self.company,
                user=self.inactive_user,
            ).exists()
        )


class MemberRoleViewTests(TestCase):
    """Verify administrator-only role grants and historical revocations."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="role-view-grantor",
            password="secure-role-view-password",
        )
        cls.admin_user = User.objects.create_user(
            username="role-view-admin",
            password="secure-role-view-password",
        )
        cls.target_user = User.objects.create_user(
            username="role-view-target",
            password="secure-role-view-password",
        )
        cls.company = Company.objects.create(
            legal_name="Role View Company",
            trade_name="Role Views",
            cnpj="11444777000323",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Role View Company",
            trade_name="Other Role Views",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
        )
        cls.target_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.target_user,
        )
        cls.other_membership = CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.target_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )

    def detail_url(
        self,
        membership_id: int | None = None,
        company_id: int | None = None,
    ) -> str:
        """Return the company-scoped member detail URL."""

        return reverse(
            "companies:member_detail",
            kwargs={
                "company_id": company_id or self.company.pk,
                "membership_id": membership_id or self.target_membership.pk,
            },
        )

    def role_new_url(
        self,
        membership_id: int | None = None,
        company_id: int | None = None,
    ) -> str:
        """Return the company-scoped role grant URL."""

        return reverse(
            "companies:member_role_new",
            kwargs={
                "company_id": company_id or self.company.pk,
                "membership_id": membership_id or self.target_membership.pk,
            },
        )

    def revoke_url(
        self,
        role_id: int,
        membership_id: int | None = None,
        company_id: int | None = None,
    ) -> str:
        """Return the company-scoped role revocation URL."""

        return reverse(
            "companies:member_role_revoke",
            kwargs={
                "company_id": company_id or self.company.pk,
                "membership_id": membership_id or self.target_membership.pk,
                "role_id": role_id,
            },
        )

    def test_role_form_has_only_role_and_checks_duplicate_active_roles(self) -> None:
        form = MembershipRoleForm(membership=self.target_membership)

        self.assertEqual(set(form.fields), {"role"})
        MembershipRole.objects.create(
            membership=self.target_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        duplicate_form = MembershipRoleForm(
            {"role": MembershipRole.Role.RECEIVING},
            membership=self.target_membership,
        )

        self.assertFalse(duplicate_form.is_valid())
        self.assertIn("role", duplicate_form.errors)

    def test_administrator_can_grant_role_and_history_is_recorded(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.role_new_url(),
            {"role": MembershipRole.Role.RECEIVING},
        )

        self.assertRedirects(response, self.detail_url())
        role = MembershipRole.objects.get(
            membership=self.target_membership,
            role=MembershipRole.Role.RECEIVING,
            active=True,
        )
        self.assertEqual(role.granted_by, self.admin_user)
        history = AccessChange.objects.get(
            membership=self.target_membership,
            action=AccessChange.Action.ROLE_GRANTED,
        )
        self.assertEqual(history.actor, self.admin_user)
        self.assertEqual(history.new_value["role"], MembershipRole.Role.RECEIVING)
        self.assertContains(self.client.get(self.detail_url()), "Receber grãos")

    def test_duplicate_active_role_is_rejected(self) -> None:
        MembershipRole.objects.create(
            membership=self.target_membership,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=self.grantor,
        )
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.role_new_url(),
            {"role": MembershipRole.Role.REGISTRATION},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            MembershipRole.objects.filter(
                membership=self.target_membership,
                role=MembershipRole.Role.REGISTRATION,
                active=True,
            ).count(),
            1,
        )
        self.assertIn("role", response.context["form"].errors)

    def test_administrator_cannot_grant_role_to_themselves(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(
            self.role_new_url(membership_id=self.admin_membership.pk)
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            MembershipRole.objects.filter(
                membership=self.admin_membership,
                role=MembershipRole.Role.RECEIVING,
            ).exists()
        )

    def test_non_administrator_cannot_grant_or_revoke_roles(self) -> None:
        self.client.force_login(self.target_user)

        grant_response = self.client.get(self.role_new_url())

        self.assertEqual(grant_response.status_code, 403)

        role = MembershipRole.objects.create(
            membership=self.target_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        revoke_response = self.client.post(self.revoke_url(role.pk))

        self.assertEqual(revoke_response.status_code, 403)
        role.refresh_from_db()
        self.assertTrue(role.active)

    def test_member_from_another_company_returns_not_found(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(
            self.role_new_url(
                membership_id=self.other_membership.pk,
                company_id=self.company.pk,
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_administrator_can_revoke_role_without_deleting_it(self) -> None:
        role = MembershipRole.objects.create(
            membership=self.target_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.grantor,
        )
        self.client.force_login(self.admin_user)

        response = self.client.post(self.revoke_url(role.pk))

        self.assertRedirects(response, self.detail_url())
        role.refresh_from_db()
        self.assertFalse(role.active)
        self.assertIsNotNone(role.revoked_at)
        history = AccessChange.objects.get(
            membership=self.target_membership,
            action=AccessChange.Action.ROLE_REVOKED,
        )
        self.assertEqual(history.actor, self.admin_user)
        self.assertEqual(history.previous_value["role"], MembershipRole.Role.RECEIVING)
        self.assertTrue(MembershipRole.objects.filter(pk=role.pk).exists())

    def test_revoked_role_can_be_granted_again_as_a_new_active_record(self) -> None:
        role = MembershipRole.objects.create(
            membership=self.target_membership,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=self.grantor,
        )
        role.active = False
        role.save()
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.role_new_url(),
            {"role": MembershipRole.Role.REGISTRATION},
        )

        self.assertRedirects(response, self.detail_url())
        self.assertEqual(
            MembershipRole.objects.filter(
                membership=self.target_membership,
                role=MembershipRole.Role.REGISTRATION,
                active=True,
            ).count(),
            1,
        )

        # Removed tokenization roles are rejected by MembershipRoleForm
        for legacy_role in (
            "issuance",
            "auditor",
            "withdrawal_authorizer",
            "withdrawal_completer",
        ):
            form = MembershipRoleForm(
                data={"role": legacy_role},
                membership=self.target_membership,
            )
            self.assertFalse(form.is_valid())
            self.assertIn("role", form.errors)


class MemberUnitAccessViewTests(TestCase):
    """Verify company-scoped SaaS permissions for a member and unit."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="unit-access-grantor",
            password="secure-unit-access-password",
        )
        cls.admin_user = User.objects.create_user(
            username="unit-access-admin",
            password="secure-unit-access-password",
        )
        cls.target_user = User.objects.create_user(
            username="unit-access-target",
            password="secure-unit-access-password",
        )
        cls.company = Company.objects.create(
            legal_name="Unit Access Company",
            trade_name="Unit Access",
            cnpj="11444777000323",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other Unit Access Company",
            trade_name="Other Unit Access",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
        )
        cls.target_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.target_user,
        )
        cls.other_membership = CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.target_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )
        cls.unit = Unit.objects.create(
            company=cls.company,
            name="Unit Access Warehouse",
            code="ACCESS",
            cnpj="11444777000404",
        )
        cls.other_unit = Unit.objects.create(
            company=cls.other_company,
            name="Other Company Warehouse",
            code="OTHER",
            cnpj="11444777000757",
        )

    def detail_url(self) -> str:
        """Return the target member detail URL."""

        return reverse(
            "companies:member_detail",
            kwargs={
                "company_id": self.company.pk,
                "membership_id": self.target_membership.pk,
            },
        )

    def access_url(
        self,
        unit_id: int | None = None,
        membership_id: int | None = None,
        company_id: int | None = None,
    ) -> str:
        """Return a company-scoped member-unit access URL."""

        return reverse(
            "companies:member_unit_access",
            kwargs={
                "company_id": company_id or self.company.pk,
                "membership_id": membership_id or self.target_membership.pk,
                "unit_id": unit_id or self.unit.pk,
            },
        )

    def test_form_exposes_only_four_saas_flags(self) -> None:
        form = UnitAccessForm()

        self.assertEqual(
            set(form.fields),
            {
                "can_view",
                "can_receive",
                "can_issue",
                "can_audit",
                "can_authorize_withdrawal",
                "can_complete_withdrawal",
            },
        )
        self.assertFalse(form.initial)

    def test_administrator_can_create_access_for_company_unit(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.access_url(),
            {"can_view": "on", "can_receive": "on"},
        )

        self.assertRedirects(response, self.detail_url())
        access = UnitAccess.objects.get(
            membership=self.target_membership,
            unit=self.unit,
        )
        self.assertTrue(access.active)
        self.assertTrue(access.can_view)
        self.assertTrue(access.can_receive)
        self.assertFalse(access.can_issue)
        self.assertFalse(access.can_audit)
        history = AccessChange.objects.get(
            membership=self.target_membership,
            unit=self.unit,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
        )
        self.assertEqual(history.actor, self.admin_user)
        self.assertEqual(history.new_value["can_receive"], True)

    def test_updating_existing_access_persists_withdrawal_flags(self) -> None:
        self.client.force_login(self.admin_user)
        UnitAccess.objects.create(
            membership=self.target_membership,
            unit=self.unit,
            can_view=True,
            can_receive=True,
            active=True,
        )

        response = self.client.post(
            self.access_url(),
            {
                "can_view": "on",
                "can_receive": "on",
                "can_authorize_withdrawal": "on",
                "can_complete_withdrawal": "on",
            },
        )

        self.assertRedirects(response, self.detail_url())
        access = UnitAccess.objects.get(
            membership=self.target_membership,
            unit=self.unit,
        )
        self.assertTrue(access.can_authorize_withdrawal)
        self.assertTrue(access.can_complete_withdrawal)

        form_page = self.client.get(self.access_url())
        self.assertTrue(form_page.context["form"].initial["can_authorize_withdrawal"])
        self.assertTrue(form_page.context["form"].initial["can_complete_withdrawal"])

    def test_onchain_unit_redirects_directly_without_wallet_onboarding_modal(self) -> None:
        self.unit.chain_unit_id = 1
        self.unit.save(update_fields=["chain_unit_id"])
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.access_url(),
            {"can_view": "on", "can_authorize_withdrawal": "on"},
        )

        self.assertRedirects(response, self.detail_url())
        form_page = self.client.get(self.access_url())
        self.assertFalse(form_page.context["show_wallet_onboarding_modal"])
        self.assertNotContains(form_page, "Ir para permissões de carteira da unidade")

    def test_onchain_unit_skips_wallet_onboarding_modal_for_saas_only_flags(self) -> None:
        self.unit.chain_unit_id = 1
        self.unit.save(update_fields=["chain_unit_id"])
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.access_url(),
            {"can_view": "on", "can_audit": "on"},
        )

        self.assertRedirects(response, self.detail_url())

    def test_detail_shows_units_and_configuration_link_to_administrator(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.detail_url())

        self.assertContains(response, self.unit.name)
        self.assertContains(response, "1. O que essa pessoa pode VER?")
        self.assertContains(response, "2. O que essa pessoa pode FAZER?")
        self.assertContains(response, "Salvar permissões")

    def test_all_flags_false_deactivates_access_without_deleting_record(self) -> None:
        access = UnitAccess.objects.create(
            membership=self.target_membership,
            unit=self.unit,
            can_view=True,
            can_receive=True,
        )
        self.client.force_login(self.admin_user)

        response = self.client.post(self.access_url(), {})

        self.assertRedirects(response, self.detail_url())
        access.refresh_from_db()
        self.assertFalse(access.active)
        self.assertTrue(UnitAccess.objects.filter(pk=access.pk).exists())
        history = AccessChange.objects.filter(
            membership=self.target_membership,
            unit=self.unit,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
        ).latest("occurred_at")
        self.assertEqual(history.new_value, {"active": False})

    def test_existing_access_can_be_updated_and_reactivated(self) -> None:
        access = UnitAccess.objects.create(
            membership=self.target_membership,
            unit=self.unit,
            can_view=True,
            active=False,
        )
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.access_url(),
            {"can_issue": "on"},
        )

        self.assertRedirects(response, self.detail_url())
        access.refresh_from_db()
        self.assertTrue(access.active)
        self.assertFalse(access.can_view)
        self.assertTrue(access.can_issue)

    def test_saas_access_changes_do_not_create_blockchain_transactions(self) -> None:
        """Changing SaaS access flags must not create blockchain transactions."""

        self.client.force_login(self.admin_user)
        transaction_count = BlockchainTransaction.objects.count()

        grant_response = self.client.post(
            self.access_url(),
            {"can_view": "on", "can_receive": "on"},
        )
        self.assertRedirects(grant_response, self.detail_url())
        access = UnitAccess.objects.get(membership=self.target_membership, unit=self.unit)

        revoke_response = self.client.post(self.access_url(), {})
        self.assertRedirects(revoke_response, self.detail_url())

        self.assertEqual(BlockchainTransaction.objects.count(), transaction_count)
        access.refresh_from_db()
        self.assertFalse(access.active)

    def test_unit_from_another_company_returns_not_found_and_is_not_assigned(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.post(
            self.access_url(unit_id=self.other_unit.pk),
            {"can_view": "on"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            UnitAccess.objects.filter(
                membership=self.target_membership,
                unit=self.other_unit,
            ).exists()
        )

    def test_membership_from_another_company_returns_not_found(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(
            self.access_url(membership_id=self.other_membership.pk)
        )

        self.assertEqual(response.status_code, 404)

    def test_non_administrator_cannot_manage_unit_access(self) -> None:
        self.client.force_login(self.target_user)

        response = self.client.get(self.access_url())

        self.assertEqual(response.status_code, 403)

    def test_inactive_membership_cannot_receive_active_unit_access(self) -> None:
        self.target_membership.active = False
        self.target_membership.save()
        self.client.force_login(self.admin_user)

        response = self.client.get(self.access_url())

        self.assertEqual(response.status_code, 403)


class AccessHistoryViewTests(TestCase):
    """Verify the company-scoped, read-only access-history screen."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.grantor = User.objects.create_user(
            username="history-grantor",
            password="secure-history-password",
        )
        cls.admin_user = User.objects.create_user(
            username="history-admin",
            password="secure-history-password",
        )
        cls.member_user = User.objects.create_user(
            username="history-member",
            password="secure-history-password",
        )
        cls.company = Company.objects.create(
            legal_name="History Company",
            trade_name="History",
            cnpj="11444777000323",
        )
        cls.other_company = Company.objects.create(
            legal_name="Other History Company",
            trade_name="Other History",
            cnpj="11444777000676",
        )
        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
        )
        cls.member_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.member_user,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.grantor,
        )
        cls.unit = Unit.objects.create(
            company=cls.company,
            name="History Warehouse",
            code="HISTORY",
            cnpj="11444777000404",
        )
        cls.outside_unit = Unit.objects.create(
            company=cls.other_company,
            name="Outside History Warehouse",
            code="OUTSIDE-HISTORY",
            cnpj="11444777000757",
        )
        AccessChange.objects.create(
            company=cls.company,
            membership=cls.member_membership,
            actor=cls.admin_user,
            action=AccessChange.Action.ROLE_GRANTED,
            new_value={"active": True, "role": MembershipRole.Role.RECEIVING},
        )
        AccessChange.objects.create(
            company=cls.company,
            membership=cls.member_membership,
            unit=cls.unit,
            actor=cls.admin_user,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
            previous_value={"active": False},
            new_value={"active": True, "can_view": True},
        )
        AccessChange.objects.create(
            company=cls.other_company,
            membership=CompanyMembership.objects.create(
                company=cls.other_company,
                user=cls.grantor,
            ),
            unit=cls.outside_unit,
            actor=cls.grantor,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
            new_value={"active": True},
        )

    def history_url(self, company_id: int | None = None) -> str:
        """Return the company-scoped history URL."""

        return reverse(
            "companies:history",
            kwargs={"company_id": company_id or self.company.pk},
        )

    def test_administrator_can_consult_company_history(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.history_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Função concedida")
        self.assertContains(response, "Acesso à unidade reativado")
        self.assertContains(response, self.member_user.username)
        self.assertContains(response, self.unit.name)
        self.assertContains(response, "Visualização")
        self.assertContains(response, "Concedida")
        self.assertNotContains(response, "can_view")
        self.assertNotContains(response, "previous_value")
        self.assertNotContains(response, self.outside_unit.name)

    def test_new_unit_access_shows_permissions_without_repeated_previous_state(self) -> None:
        """New access presents each recorded permission once, with no invented history."""
        AccessChange.objects.create(
            company=self.company,
            membership=self.member_membership,
            unit=self.unit,
            actor=self.admin_user,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
            new_value={"active": True, "can_view": True, "can_receive": False,
                       "can_issue": False, "can_audit": False},
        )
        self.client.force_login(self.admin_user)
        response = self.client.get(self.history_url())
        self.assertContains(response, "Acesso à unidade criado")
        self.assertContains(response, "Não concedida")
        self.assertNotContains(response, "Não configurada")
        self.assertNotContains(response, "can_receive")

    def test_regular_member_cannot_consult_access_history(self) -> None:
        self.client.force_login(self.member_user)

        response = self.client.get(self.history_url())

        self.assertEqual(response.status_code, 403)

    def test_history_route_cannot_cross_company_scope(self) -> None:
        self.client.force_login(self.admin_user)

        response = self.client.get(self.history_url(self.other_company.pk))

        self.assertEqual(response.status_code, 404)


class AdminAccessHistoryTests(TestCase):
    """Verify that assisted Admin changes append immutable access history."""

    def setUp(self) -> None:
        """Create an isolated company, actor, member and unit for each test."""

        self.actor = User.objects.create_user(
            username="admin-history-actor",
            password="secure-admin-history-password",
        )
        self.member_user = User.objects.create_user(
            username="admin-history-member",
            password="secure-admin-history-password",
        )
        self.company = Company.objects.create(
            legal_name="Admin History Company",
            trade_name="Admin History",
            cnpj="11444777000323",
        )
        self.membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.member_user,
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Admin History Warehouse",
            code="ADMIN-HISTORY",
            cnpj="11444777000404",
        )
        self.site = AdminSite()

    def admin_request(self) -> HttpRequest:
        """Return a request carrying the user who performed the Admin action."""

        request = RequestFactory().post("/admin/")
        request.user = self.actor
        return request

    def test_admin_creation_and_updates_are_recorded_without_deletion(self) -> None:
        """Record membership, role and unit-grant changes with before/after data."""

        request = self.admin_request()
        membership_admin = CompanyMembershipAdmin(CompanyMembership, self.site)
        role_admin = MembershipRoleAdmin(MembershipRole, self.site)
        unit_access_admin = UnitAccessAdmin(UnitAccess, self.site)
        access_change_admin = AccessChangeAdmin(AccessChange, self.site)

        membership_admin.save_model(
            request,
            self.membership,
            form=None,  # type: ignore[arg-type]
            change=False,
        )
        membership_history = AccessChange.objects.get(
            membership=self.membership,
            action=AccessChange.Action.MEMBERSHIP_GRANTED,
        )
        self.assertEqual(membership_history.actor, self.actor)
        self.assertEqual(membership_history.new_value["active"], True)

        role = MembershipRole(
            membership=self.membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=self.actor,
        )
        role_admin.save_model(request, role, form=None, change=False)  # type: ignore[arg-type]
        role_history = AccessChange.objects.get(
            membership=self.membership,
            action=AccessChange.Action.ROLE_GRANTED,
        )
        self.assertEqual(role_history.new_value["role"], MembershipRole.Role.RECEIVING)

        unit_access = UnitAccess(
            membership=self.membership,
            unit=self.unit,
            can_view=True,
        )
        unit_access_admin.save_model(
            request,
            unit_access,
            form=None,  # type: ignore[arg-type]
            change=False,
        )
        unit_history = AccessChange.objects.get(
            membership=self.membership,
            unit=self.unit,
            action=AccessChange.Action.UNIT_ACCESS_UPDATED,
        )
        self.assertEqual(unit_history.new_value["can_view"], True)

        self.membership.active = False
        membership_admin.save_model(
            request,
            self.membership,
            form=None,  # type: ignore[arg-type]
            change=True,
        )
        self.assertTrue(
            AccessChange.objects.filter(
                membership=self.membership,
                action=AccessChange.Action.MEMBERSHIP_REVOKED,
            ).exists()
        )

        role.active = False
        role_admin.save_model(request, role, form=None, change=True)  # type: ignore[arg-type]
        self.assertTrue(
            AccessChange.objects.filter(
                membership=self.membership,
                action=AccessChange.Action.ROLE_REVOKED,
            ).exists()
        )

        unit_access.active = False
        unit_access_admin.save_model(
            request,
            unit_access,
            form=None,  # type: ignore[arg-type]
            change=True,
        )
        self.assertEqual(
            AccessChange.objects.filter(
                membership=self.membership,
                unit=self.unit,
                action=AccessChange.Action.UNIT_ACCESS_UPDATED,
            ).count(),
            2,
        )
        self.assertFalse(
            membership_admin.has_delete_permission(request, self.membership)
        )
        self.assertFalse(role_admin.has_delete_permission(request, role))
        self.assertFalse(unit_access_admin.has_delete_permission(request, unit_access))
        self.assertFalse(access_change_admin.has_add_permission(request))
        self.assertFalse(access_change_admin.has_delete_permission(request))


class RoleAccessTests(TestCase):
    """Verify staff functions and unit-level operational permissions."""

    @classmethod
    def setUpTestData(cls):
        cls.grantor = User.objects.create_user(
            username="platform-grantor",
            password="secure-role-password",
        )
        cls.company = Company.objects.create(
            legal_name="Role Company",
            trade_name="Roles",
            cnpj="11444777000323",
        )
        cls.outside_company = Company.objects.create(
            legal_name="Outside Company",
            trade_name="Outside",
            cnpj="11444777000676",
        )
        cls.admin_user = User.objects.create_user(
            username="company-admin",
            password="secure-role-password",
        )
        cls.registration_user = User.objects.create_user(
            username="registration-user",
            password="secure-role-password",
        )
        cls.receiving_user = User.objects.create_user(
            username="receiving-user",
            password="secure-role-password",
        )
        cls.issuance_user = User.objects.create_user(
            username="issuance-user",
            password="secure-role-password",
        )
        cls.auditor_user = User.objects.create_user(
            username="auditor-user",
            password="secure-role-password",
        )
        cls.target_user = User.objects.create_user(
            username="target-user",
            password="secure-role-password",
        )

        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company, user=cls.admin_user
        )
        cls.registration_membership = CompanyMembership.objects.create(
            company=cls.company, user=cls.registration_user
        )
        cls.receiving_membership = CompanyMembership.objects.create(
            company=cls.company, user=cls.receiving_user
        )
        cls.target_membership = CompanyMembership.objects.create(
            company=cls.company, user=cls.target_user
        )

        role_values = (
            (cls.admin_membership, MembershipRole.Role.ADMINISTRATOR),
            (cls.registration_membership, MembershipRole.Role.REGISTRATION),
            (cls.receiving_membership, MembershipRole.Role.RECEIVING),
        )
        for membership, role in role_values:
            MembershipRole.objects.create(
                membership=membership,
                role=role,
                granted_by=cls.grantor,
            )

        cls.unit = Unit.objects.create(
            company=cls.company,
            name="Main warehouse",
            code="MAIN",
            cnpj="11444777000404",
        )
        cls.other_unit = Unit.objects.create(
            company=cls.company,
            name="Other warehouse",
            code="OTHER",
            cnpj="11444777000595",
        )
        cls.outside_unit = Unit.objects.create(
            company=cls.outside_company,
            name="Outside warehouse",
            code="OUTSIDE",
            cnpj="11444777000757",
        )
        cls.receiving_access = UnitAccess.objects.create(
            membership=cls.receiving_membership,
            unit=cls.unit,
            can_view=True,
            can_receive=True,
        )

    def test_each_staff_function_allows_only_its_operation(self):
        self.assertEqual(
            require_administrator_access(self.admin_user, self.company.pk),
            self.admin_membership,
        )
        self.assertEqual(
            require_registration_access(self.registration_user, self.company.pk),
            self.registration_membership,
        )
        self.assertEqual(
            require_receiving_access(
                self.receiving_user, self.company.pk, self.unit.pk
            )[1],
            self.unit,
        )

    def test_wrong_function_or_unit_grant_is_denied(self):
        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.registration_user, self.company.pk, self.unit.pk
            )
        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.receiving_user, self.company.pk, self.other_unit.pk
            )

        self.receiving_access.can_receive = False
        self.receiving_access.save()
        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.receiving_user, self.company.pk, self.unit.pk
            )

    def test_inactive_role_no_longer_authorizes_its_operation(self):
        role = self.receiving_membership.roles.get(
            role=MembershipRole.Role.RECEIVING,
            active=True,
        )
        role.active = False
        role.save()

        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.receiving_user,
                self.company.pk,
                self.unit.pk,
            )

    def test_inactive_membership_and_unit_grant_no_longer_authorize_operations(self):
        self.receiving_access.active = False
        self.receiving_access.save()
        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.receiving_user,
                self.company.pk,
                self.unit.pk,
            )

        self.receiving_access.active = True
        self.receiving_access.save()
        self.receiving_membership.active = False
        self.receiving_membership.save()
        with self.assertRaises(Http404):
            require_receiving_access(
                self.receiving_user,
                self.company.pk,
                self.unit.pk,
            )

    def test_inactive_company_blocks_operational_functions(self):
        self.company.active = False
        self.company.save()

        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.receiving_user, self.company.pk, self.unit.pk
            )

    def test_inactive_unit_blocks_new_operations(self):
        self.unit.active = False
        self.unit.save()

        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.receiving_user, self.company.pk, self.unit.pk
            )

    def test_unit_from_another_company_cannot_be_used(self):
        with self.assertRaises(Http404):
            get_unit_for_membership(self.receiving_membership, self.outside_unit.pk)

    def test_unit_access_cannot_cross_company_boundaries(self):
        with self.assertRaises(ValidationError):
            UnitAccess.objects.create(
                membership=self.receiving_membership,
                unit=self.outside_unit,
                can_receive=True,
            )

    def test_user_cannot_grant_a_function_to_themselves(self):
        with self.assertRaises(ValidationError):
            MembershipRole.objects.create(
                membership=self.admin_membership,
                role=MembershipRole.Role.REGISTRATION,
                granted_by=self.admin_user,
            )
        with self.assertRaises(PermissionDenied):
            require_role_grant_access(self.admin_user, self.admin_membership)

    def test_only_an_administrator_can_grant_a_function_to_another_user(self):
        self.assertEqual(
            require_role_grant_access(self.admin_user, self.target_membership),
            self.admin_membership,
        )
        with self.assertRaises(PermissionDenied):
            require_role_grant_access(self.registration_user, self.target_membership)


class UnifiedMemberPermissionsTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username="unified_admin",
            email="unified_admin@example.com",
            password="pass",
        )
        self.member_user = User.objects.create_user(
            username="unified_member",
            email="unified_member@example.com",
            password="pass",
        )
        self.second_admin_user = User.objects.create_user(
            username="unified_admin2",
            email="unified_admin2@example.com",
            password="pass",
        )
        self.company = Company.objects.create(
            legal_name="Empresa Unificada LTDA",
            trade_name="Empresa Unificada",
            cnpj="12345678000195",
        )
        self.other_company = Company.objects.create(
            legal_name="Empresa Externa LTDA",
            trade_name="Empresa Externa",
            cnpj="98765432000198",
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Sul",
            cnpj="12345678000276",
            is_warehouse=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Norte",
            cnpj="12345678000357",
            is_warehouse=False,
        )
        self.outside_unit = Unit.objects.create(
            company=self.other_company,
            name="Filial Externa",
            cnpj="98765432000279",
            is_warehouse=True,
        )
        self.admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        MembershipRole.objects.create(
            membership=self.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=self.second_admin_user,
        )
        self.member_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.member_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
        )
        UnitAccess.objects.create(
            membership=self.member_membership,
            unit=self.unit_a,
            can_view=True,
        )

    def test_invite_selected_units_and_own_records_validation_and_acceptance(self):
        self.client.force_login(self.admin_user)
        invite_url = reverse("companies:member_new", kwargs={"company_id": self.company.pk})

        # selected_units without any unit selected must fail form validation
        bad_resp = self.client.post(
            invite_url,
            {
                "email": "novomembro@example.com",
                "visibility_scope": CompanyMembership.VisibilityScope.SELECTED_UNITS,
                "can_manage_orders": "on",
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertFormError(
            bad_resp.context["form"],
            "units",
            "Selecione ao menos uma unidade para o membro visualizar.",
        )

        # own_records with cross-company unit ID must be rejected
        cross_resp = self.client.post(
            invite_url,
            {
                "email": "externo@example.com",
                "visibility_scope": CompanyMembership.VisibilityScope.OWN_RECORDS,
                "units": [self.outside_unit.pk],
                "can_manage_producers": "on",
            },
        )
        self.assertEqual(cross_resp.status_code, 200)
        self.assertTrue(cross_resp.context["form"].errors.get("units"))

        # Valid OWN_RECORDS invitation with Filial Norte + producers & cprs
        ok_resp = self.client.post(
            invite_url,
            {
                "email": "consultor.norte@example.com",
                "visibility_scope": CompanyMembership.VisibilityScope.OWN_RECORDS,
                "units": [self.unit_b.pk],
                "can_manage_producers": "on",
                "can_manage_cprs": "on",
            },
        )
        self.assertRedirects(ok_resp, invite_url)

        invitation = CompanyInvitation.objects.get(email="consultor.norte@example.com")
        self.assertEqual(
            invitation.visibility_scope,
            CompanyMembership.VisibilityScope.OWN_RECORDS,
        )
        self.assertFalse(invitation.is_admin)
        self.assertTrue(invitation.can_manage_producers)
        self.assertFalse(invitation.can_manage_orders)
        self.assertTrue(invitation.can_manage_cprs)
        self.assertFalse(invitation.can_manage_contracts)
        self.assertFalse(invitation.can_receive_grains)

        # Generate a fresh deterministic raw token via service for end-to-end acceptance
        from companies.services.invitations import create_and_send_company_invitation

        create_and_send_company_invitation(
            company=self.company,
            email="consultor2@example.com",
            actor=self.admin_user,
            site_base_url="http://testserver",
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            is_admin=False,
            unit_ids=[self.unit_b.pk],
            module_permissions={
                "can_manage_producers": True,
                "can_manage_cprs": True,
            },
        )
        token = mail.outbox[-1].body.split("/companies/invitations/")[1].split("/")[0]
        invited_user_2 = User.objects.create_user(
            username="consultor2",
            email="consultor2@example.com",
            password="pass",
        )
        self.client.force_login(invited_user_2)
        resp_accept = self.client.post(
            reverse("companies:invitation_accept", kwargs={"token": token}),
        )
        self.assertEqual(resp_accept.status_code, 302)

        accepted_membership = CompanyMembership.objects.get(
            company=self.company,
            user=invited_user_2,
        )
        self.assertEqual(
            accepted_membership.visibility_scope,
            CompanyMembership.VisibilityScope.OWN_RECORDS,
        )
        self.assertTrue(accepted_membership.can_manage_producers)
        self.assertTrue(accepted_membership.can_manage_cprs)
        self.assertFalse(accepted_membership.can_manage_orders)
        self.assertFalse(
            accepted_membership.roles.filter(
                role=MembershipRole.Role.ADMINISTRATOR,
                active=True,
            ).exists()
        )
        self.assertEqual(
            list(
                UnitAccess.objects.filter(
                    membership=accepted_membership, active=True
                ).values_list("unit_id", flat=True)
            ),
            [self.unit_b.pk],
        )

    def test_admin_can_receive_grains_without_explicit_unit_access(self):
        # Administrators are no longer blocked from receiving grain loads
        membership, unit, _access = require_receiving_access(
            self.admin_user,
            self.company.pk,
            self.unit_a.pk,
        )
        self.assertEqual(membership, self.admin_membership)
        self.assertEqual(unit, self.unit_a)

        # Inactive unit still blocks receiving even for admin
        self.unit_b.active = False
        self.unit_b.save(update_fields=("active", "updated_at"))
        with self.assertRaises(PermissionDenied):
            require_receiving_access(
                self.admin_user,
                self.company.pk,
                self.unit_b.pk,
            )

    def test_member_detail_edit_guards_self_demotion_last_admin_and_non_admin_post(self):
        # Create legacy registration role on member to verify cleanup on unified edit
        legacy_role = MembershipRole.objects.create(
            membership=self.member_membership,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=self.admin_user,
        )

        # Non-admin user cannot POST permission edits
        self.client.force_login(self.member_user)
        member_url = reverse(
            "companies:member_detail",
            kwargs={
                "company_id": self.company.pk,
                "membership_id": self.member_membership.pk,
            },
        )
        resp_forbidden = self.client.post(
            member_url,
            {
                "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                "is_admin": "on",
            },
        )
        self.assertEqual(resp_forbidden.status_code, 403)

        # Admin edits member to ALL_UNITS + can_receive_grains (not admin)
        self.client.force_login(self.admin_user)
        resp_update = self.client.post(
            member_url,
            {
                "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                "can_receive_grains": "on",
                "can_manage_contracts": "on",
            },
        )
        self.assertRedirects(ok_url := resp_update, member_url)
        self.member_membership.refresh_from_db()
        legacy_role.refresh_from_db()
        self.assertFalse(legacy_role.active)
        self.assertEqual(
            self.member_membership.visibility_scope,
            CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        self.assertTrue(self.member_membership.can_receive_grains)
        self.assertTrue(self.member_membership.can_manage_contracts)
        self.assertFalse(self.member_membership.can_manage_orders)
        self.assertTrue(
            AccessChange.objects.filter(
                company=self.company,
                membership=self.member_membership,
            ).exists()
        )

        # Self-demotion guard on admin_membership: disabled form keeps admin active
        admin_url = reverse(
            "companies:member_detail",
            kwargs={
                "company_id": self.company.pk,
                "membership_id": self.admin_membership.pk,
            },
        )
        self_demote_resp = self.client.post(
            admin_url,
            {
                "visibility_scope": CompanyMembership.VisibilityScope.SELECTED_UNITS,
                "units": [self.unit_a.pk],
                # is_admin omitted
            },
        )
        self.assertRedirects(self_demote_resp, admin_url)
        self.admin_membership.refresh_from_db()
        self.assertEqual(
            self.admin_membership.visibility_scope,
            CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        self.assertTrue(
            self.admin_membership.roles.filter(
                role=MembershipRole.Role.ADMINISTRATOR,
                active=True,
            ).exists()
        )

        # Direct service call blocks removing the sole admin (self-demotion / last admin)
        from companies.services.access_history import update_member_permissions

        with self.assertRaises(ValidationError):
            update_member_permissions(
                membership=self.admin_membership,
                actor=self.admin_user,
                visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
                is_admin=False,
            )

        # Granting a second admin allows demoting the second admin, while leaving the last admin intact
        second_admin_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.second_admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=second_admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=self.admin_user,
        )
        update_member_permissions(
            membership=second_admin_membership,
            actor=self.admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            unit_ids=[self.unit_a.pk],
            is_admin=False,
        )
        self.assertFalse(
            second_admin_membership.roles.filter(
                role=MembershipRole.Role.ADMINISTRATOR,
                active=True,
            ).exists()
        )

    def test_tokenization_roles_are_hidden_from_ui_forms(self):
        self.client.force_login(self.admin_user)
        resp_invite = self.client.get(
            reverse("companies:member_new", kwargs={"company_id": self.company.pk})
        )
        self.assertEqual(resp_invite.status_code, 200)
        html_invite = resp_invite.content.decode()
        for legacy_label in ("Auditor", "Emissao", "Retirada"):
            self.assertNotIn(legacy_label, html_invite)

        resp_role = self.client.get(
            reverse(
                "companies:member_role_new",
                kwargs={
                    "company_id": self.company.pk,
                    "membership_id": self.member_membership.pk,
                },
            )
        )
        self.assertEqual(resp_role.status_code, 200)
        role_choices = [
            choice[0] for choice in resp_role.context["form"].fields["role"].choices
        ]
        self.assertNotIn("issuance", role_choices)
        self.assertNotIn("auditor", role_choices)
        self.assertNotIn("withdrawal_authorizer", role_choices)
        self.assertNotIn("withdrawal_completer", role_choices)
        self.assertNotIn("issuance", MembershipRole.Role.values)
        self.assertNotIn("auditor", MembershipRole.Role.values)
        self.assertNotIn("withdrawal_authorizer", MembershipRole.Role.values)
        self.assertNotIn("withdrawal_completer", MembershipRole.Role.values)


class WorkspaceModelAndConstraintsTests(TestCase):
    """Verify workspace_type schema, DB constraints, and founder role invariants."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner_a = User.objects.create_user(
            username="personal-owner-a",
            email="owner-a@example.com",
            password="secure-password-123",
        )
        cls.owner_b = User.objects.create_user(
            username="personal-owner-b",
            email="owner-b@example.com",
            password="secure-password-123",
        )

    def test_company_defaults_to_business_workspace_type(self) -> None:
        company = Company(legal_name="Empresa Padrão Ltda", cnpj="11.222.333/0001-81")
        company.full_clean()
        company.save()

        self.assertEqual(company.workspace_type, Company.WorkspaceType.COMPANY)
        self.assertIsNone(company.personal_owner)
        self.assertEqual(company.cnpj, "11222333000181")
        self.assertEqual(str(company), "Empresa Padrão Ltda (11222333000181)")

    def test_multiple_personal_workspaces_allow_null_cnpj_without_collision(self) -> None:
        personal_a = Company(
            workspace_type=Company.WorkspaceType.PERSONAL,
            personal_owner=self.owner_a,
            legal_name="Conta Pessoal",
        )
        personal_a.full_clean()
        personal_a.save()

        personal_b = Company(
            workspace_type=Company.WorkspaceType.PERSONAL,
            personal_owner=self.owner_b,
            legal_name="Conta Pessoal B",
            cnpj="",
        )
        personal_b.full_clean()
        personal_b.save()

        self.assertIsNone(personal_a.cnpj)
        self.assertIsNone(personal_b.cnpj)
        self.assertEqual(str(personal_a), "Conta Pessoal")
        self.assertEqual(str(personal_b), "Conta Pessoal B")

    def test_personal_owner_one_to_one_prevents_second_personal_workspace(self) -> None:
        Company.objects.create(
            workspace_type=Company.WorkspaceType.PERSONAL,
            personal_owner=self.owner_a,
            legal_name="Conta Pessoal",
        )
        duplicate_personal = Company(
            workspace_type=Company.WorkspaceType.PERSONAL,
            personal_owner=self.owner_a,
            legal_name="Segunda Conta Pessoal",
        )
        with self.assertRaises(ValidationError):
            duplicate_personal.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            duplicate_personal.save()

    def test_personal_workspace_rejects_cnpj_and_requires_personal_owner(self) -> None:
        with_cnpj = Company(
            workspace_type=Company.WorkspaceType.PERSONAL,
            personal_owner=self.owner_a,
            legal_name="Conta Pessoal",
            cnpj="11222333000181",
        )
        with self.assertRaises(ValidationError) as ctx:
            with_cnpj.full_clean()
        self.assertIn("cnpj", ctx.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            with_cnpj.save()

        missing_owner = Company(
            workspace_type=Company.WorkspaceType.PERSONAL,
            legal_name="Conta Sem Dono",
        )
        with self.assertRaises(ValidationError) as ctx_owner:
            missing_owner.full_clean()
        self.assertIn("personal_owner", ctx_owner.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            missing_owner.save()

    def test_business_workspace_enforces_valid_unique_cnpj_and_no_personal_owner(self) -> None:
        Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Empresa Matriz",
            cnpj="11222333000181",
        )

        duplicate_cnpj = Company(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Empresa Duplicada",
            cnpj="11222333000181",
        )
        with self.assertRaises(ValidationError):
            duplicate_cnpj.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            duplicate_cnpj.save()

        missing_cnpj = Company(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Empresa Sem CNPJ",
        )
        with self.assertRaises(ValidationError) as ctx:
            missing_cnpj.full_clean()
        self.assertIn("cnpj", ctx.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            missing_cnpj.save()

        with_personal_owner = Company(
            workspace_type=Company.WorkspaceType.COMPANY,
            personal_owner=self.owner_a,
            legal_name="Empresa Com Dono Pessoal",
            cnpj="11444777000161",
        )
        with self.assertRaises(ValidationError) as ctx_owner:
            with_personal_owner.full_clean()
        self.assertIn("personal_owner", ctx_owner.exception.message_dict)
        with self.assertRaises(IntegrityError), transaction.atomic():
            with_personal_owner.save()

    def test_company_form_still_requires_valid_cnpj_even_though_model_is_nullable(self) -> None:
        form = CompanyForm(
            {
                "legal_name": "Empresa Form Sem CNPJ",
                "trade_name": "Sem CNPJ",
                "cnpj": "",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("cnpj", form.errors)

    def test_founder_admin_role_allows_null_granted_by_while_non_admin_and_self_grant_reject(self) -> None:
        personal = Company.objects.create(
            workspace_type=Company.WorkspaceType.PERSONAL,
            personal_owner=self.owner_a,
            legal_name="Conta Pessoal",
        )
        membership = CompanyMembership.objects.create(
            company=personal,
            user=self.owner_a,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )

        # Founder / Personal bootstrap ADMINISTRATOR role allows granted_by=None
        founder_role = MembershipRole.objects.create(
            membership=membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=None,
        )
        self.assertIsNone(founder_role.granted_by)

        # Non-admin role cannot omit granted_by
        with self.assertRaises(ValidationError) as ctx_non_admin:
            MembershipRole(
                membership=membership,
                role=MembershipRole.Role.RECEIVING,
                granted_by=None,
            ).full_clean()
        self.assertIn("granted_by", ctx_non_admin.exception.message_dict)

        with self.assertRaises(IntegrityError), transaction.atomic():
            MembershipRole.objects.bulk_create(
                [
                    MembershipRole(
                        membership=membership,
                        role=MembershipRole.Role.REGISTRATION,
                        granted_by=None,
                    )
                ]
            )

        # Self-grant with explicit granted_by == membership.user remains blocked
        with self.assertRaises(ValidationError) as ctx_self:
            MembershipRole(
                membership=membership,
                role=MembershipRole.Role.RECEIVING,
                granted_by=self.owner_a,
            ).full_clean()
        self.assertIn("granted_by", ctx_self.exception.message_dict)


class WorkspaceServiceAndGuardrailsTests(TestCase):
    """Verify workspace creation/upgrade services and Personal Account guardrails."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.founder = User.objects.create_user(
            username="workspace-founder",
            email="founder@example.com",
            password="secure-password-123",
        )
        cls.second_user = User.objects.create_user(
            username="workspace-second",
            email="second@example.com",
            password="secure-password-123",
        )
        cls.inactive_user = User.objects.create_user(
            username="workspace-inactive",
            email="inactive@example.com",
            password="secure-password-123",
            is_active=False,
        )

    def test_create_personal_workspace_provisions_founder_and_is_idempotent(self) -> None:
        company, membership = create_personal_workspace(user=self.founder)

        self.assertEqual(company.workspace_type, Company.WorkspaceType.PERSONAL)
        self.assertEqual(company.personal_owner, self.founder)
        self.assertIsNone(company.cnpj)
        self.assertEqual(company.legal_name, "Conta Pessoal")
        self.assertTrue(company.active)

        self.assertEqual(
            membership.visibility_scope,
            CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        self.assertTrue(membership.can_manage_producers)
        self.assertTrue(membership.can_manage_orders)
        self.assertTrue(membership.can_manage_cprs)
        self.assertTrue(membership.can_manage_contracts)
        self.assertTrue(membership.can_receive_grains)

        admin_role = MembershipRole.objects.get(
            membership=membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )
        self.assertIsNone(admin_role.granted_by)
        self.assertTrue(
            AccessChange.objects.filter(
                company=company,
                membership=membership,
                action=AccessChange.Action.MEMBERSHIP_GRANTED,
            ).exists()
        )
        self.assertTrue(
            AccessChange.objects.filter(
                company=company,
                membership=membership,
                action=AccessChange.Action.ROLE_GRANTED,
            ).exists()
        )

        # Idempotent guard: never creates a second Personal Account for the same user
        company_again, membership_again = create_personal_workspace(user=self.founder)
        self.assertEqual(company_again.pk, company.pk)
        self.assertEqual(membership_again.pk, membership.pk)
        self.assertEqual(Company.objects.filter(personal_owner=self.founder).count(), 1)

        with self.assertRaises(ValidationError):
            create_personal_workspace(user=self.inactive_user)

    def test_create_business_workspace_validates_cnpj_and_provisions_founder(self) -> None:
        business, membership = create_business_workspace(
            user=self.founder,
            legal_name="  Agro Horizonte Ltda  ",
            trade_name=" Agro Horizonte ",
            cnpj="11.222.333/0001-81",
        )

        self.assertEqual(business.workspace_type, Company.WorkspaceType.COMPANY)
        self.assertIsNone(business.personal_owner)
        self.assertEqual(business.legal_name, "Agro Horizonte Ltda")
        self.assertEqual(business.trade_name, "Agro Horizonte")
        self.assertEqual(business.cnpj, "11222333000181")
        self.assertEqual(membership.user, self.founder)
        self.assertTrue(
            MembershipRole.objects.filter(
                membership=membership,
                role=MembershipRole.Role.ADMINISTRATOR,
                active=True,
                granted_by=None,
            ).exists()
        )

        # Duplicate CNPJ rejected cleanly
        with self.assertRaises(ValidationError) as ctx_dup:
            create_business_workspace(
                user=self.second_user,
                legal_name="Duplicada Ltda",
                cnpj="11.222.333/0001-81",
            )
        self.assertIn("cnpj", ctx_dup.exception.message_dict)

        # Invalid CNPJ rejected cleanly
        with self.assertRaises(ValidationError) as ctx_invalid:
            create_business_workspace(
                user=self.second_user,
                legal_name="Invalida Ltda",
                cnpj="11.222.333/0001-80",
            )
        self.assertIn("cnpj", ctx_invalid.exception.message_dict)

    def test_personal_workspace_guardrails_block_invites_memberships_and_units(self) -> None:
        personal, membership = create_personal_workspace(user=self.founder)

        # Secondary / foreign memberships rejected at model Clean and service layers
        with self.assertRaises(ValidationError) as ctx_model:
            CompanyMembership(
                company=personal,
                user=self.second_user,
            ).full_clean()
        self.assertIn("user", ctx_model.exception.message_dict)

        with self.assertRaises(ValidationError):
            add_company_membership(
                company=personal,
                user=self.second_user,
                actor=self.founder,
            )

        # Invitation service, model, form, and views reject Personal Accounts
        with self.assertRaises(ValidationError):
            create_and_send_company_invitation(
                company=personal,
                email="convidado@example.com",
                actor=self.founder,
                site_base_url="https://example.com/",
                visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
                module_permissions={"can_manage_producers": True},
            )

        with self.assertRaises(ValidationError):
            CompanyInvitation(
                company=personal,
                email="convidado@example.com",
                invited_by=self.founder,
                token_digest="a" * 64,
                expires_at=timezone.now() + timedelta(days=7),
            ).full_clean()

        invite_form = CompanyInvitationForm(
            {
                "email": "convidado@example.com",
                "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                "can_manage_producers": True,
            },
            company=personal,
            actor=self.founder,
        )
        self.assertFalse(invite_form.is_valid())
        self.assertEqual(CompanyInvitation.objects.filter(company=personal).count(), 0)

        # Unit model, registration service, and views reject Personal Accounts
        with self.assertRaises(ValidationError):
            Unit(
                company=personal,
                name="Filial Pessoal",
                cnpj="11222333000181",
            ).full_clean()

        with self.assertRaises(ValidationError):
            save_unit_registration(
                Unit(company=personal),
                {
                    "name": "Filial Pessoal",
                    "cnpj": "11.222.333/0001-81",
                    "state_registration": "123456",
                    "postal_code": "76801-000",
                    "state": "RO",
                    "municipality": "Porto Velho",
                    "street_address": "Rua das Flores",
                    "address_number": "10",
                },
            )

        self.client.force_login(self.founder)
        member_new_url = reverse(
            "companies:member_new", kwargs={"company_id": personal.pk}
        )
        self.assertEqual(self.client.get(member_new_url).status_code, 403)
        self.assertEqual(
            self.client.post(
                member_new_url,
                {
                    "email": "convidado@example.com",
                    "visibility_scope": CompanyMembership.VisibilityScope.ALL_UNITS,
                },
            ).status_code,
            403,
        )

        unit_new_url = reverse(
            "companies:unit_new", kwargs={"company_id": personal.pk}
        )
        self.assertEqual(self.client.get(unit_new_url).status_code, 403)
        self.assertEqual(
            self.client.post(
                unit_new_url,
                {"name": "Filial Bloqueada", "cnpj": "11.222.333/0001-81"},
            ).status_code,
            403,
        )
        self.assertEqual(Unit.objects.filter(company=personal).count(), 0)

    def test_migrate_to_business_workspace_promotes_atomically_and_unlocks_features(self) -> None:
        create_business_workspace(
            user=self.second_user,
            legal_name="Empresa Existente Ltda",
            cnpj="11.444.777/0001-61",
        )
        personal, membership = create_personal_workspace(user=self.founder)
        original_company_id = personal.pk

        # Invalid or conflicting CNPJ fails and leaves Personal Account intact
        with self.assertRaises(ValidationError) as ctx_dup:
            migrate_to_business_workspace(
                membership=membership,
                legal_name="Conflitante Ltda",
                cnpj="11.444.777/0001-61",
            )
        self.assertIn("cnpj", ctx_dup.exception.message_dict)
        personal.refresh_from_db()
        self.assertEqual(personal.workspace_type, Company.WorkspaceType.PERSONAL)
        self.assertEqual(personal.personal_owner, self.founder)
        self.assertIsNone(personal.cnpj)

        # Successful atomic upgrade preserves PK and membership, clears personal_owner, unlocks invites & units
        upgraded = migrate_to_business_workspace(
            membership=membership,
            legal_name="Soja Independência Agro Ltda",
            trade_name="Soja Independência",
            cnpj="11.222.333/0001-81",
        )

        self.assertEqual(upgraded.pk, original_company_id)
        self.assertEqual(upgraded.workspace_type, Company.WorkspaceType.COMPANY)
        self.assertIsNone(upgraded.personal_owner)
        self.assertEqual(upgraded.legal_name, "Soja Independência Agro Ltda")
        self.assertEqual(upgraded.trade_name, "Soja Independência")
        self.assertEqual(upgraded.cnpj, "11222333000181")

        migration_log = AccessChange.objects.get(
            company=upgraded,
            action=AccessChange.Action.WORKSPACE_MIGRATED,
        )
        self.assertEqual(migration_log.actor, self.founder)
        self.assertEqual(migration_log.previous_value["workspace_type"], Company.WorkspaceType.PERSONAL)
        self.assertEqual(migration_log.new_value["workspace_type"], Company.WorkspaceType.COMPANY)

        # Now invites and unit creation succeed on the same Company ID
        invitation = create_and_send_company_invitation(
            company=upgraded,
            email="equipe@example.com",
            actor=self.founder,
            site_base_url="https://example.com/",
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            module_permissions={"can_manage_producers": True},
        )
        self.assertEqual(invitation.company_id, original_company_id)

        self.client.force_login(self.founder)
        self.assertEqual(
            self.client.get(
                reverse("companies:member_new", kwargs={"company_id": upgraded.pk})
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("companies:unit_new", kwargs={"company_id": upgraded.pk})
            ).status_code,
            200,
        )
        unit = save_unit_registration(
            Unit(company=upgraded),
            {
                "name": "Matriz",
                "cnpj": "11.222.333/0001-81",
                "state_registration": "123456789",
                "postal_code": "76801-000",
                "state": "RO",
                "municipality": "Porto Velho",
                "street_address": "Rua das Flores",
                "address_number": "10",
            },
        )
        self.assertEqual(unit.company_id, original_company_id)

        # Second migration attempt fails cleanly
        with self.assertRaises(ValidationError):
            migrate_to_business_workspace(
                membership=membership,
                legal_name="Outra Ltda",
                cnpj="22.333.444/0001-12",
            )

        # Corporate non-founder self-grant guard remains enforced after upgrade
        membership.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            require_role_grant_access(self.founder, membership)

    def test_migrate_to_business_workspace_requires_active_admin_and_owner_actor(self) -> None:
        personal, membership = create_personal_workspace(user=self.founder)

        # Mismatched actor gets PermissionDenied (403)
        with self.assertRaises(PermissionDenied):
            migrate_to_business_workspace(
                membership=membership,
                legal_name="Invasor Ltda",
                cnpj="11.222.333/0001-81",
                actor=self.second_user,
            )

        # Revoking admin role makes upgrade raise PermissionDenied (403)
        admin_role = MembershipRole.objects.get(
            membership=membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )
        admin_role.active = False
        admin_role.save()

        with self.assertRaises(PermissionDenied):
            migrate_to_business_workspace(
                membership=membership,
                legal_name="Sem Admin Ltda",
                cnpj="11.222.333/0001-81",
            )

        personal.refresh_from_db()
        self.assertEqual(personal.workspace_type, Company.WorkspaceType.PERSONAL)


class BusinessWorkspaceUiAndIsolationTests(TestCase):
    """Verify UI create/upgrade flows, switcher badges, nav visibility, and 3-workspace isolation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.external_admin = User.objects.create_user(
            username="external-admin",
            email="ext-admin@example.com",
            password="Str0ng-External-Pass!1",
        )
        cls.external_company, _ = create_business_workspace(
            user=cls.external_admin,
            legal_name="Cooperativa Externa S.A.",
            trade_name="Cooperativa Externa",
            cnpj="27.865.757/0001-02",
        )

    def _create_workspace_records(self, *, company: Company, actor: User, tag: str) -> dict[str, object]:
        from decimal import Decimal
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

        producer = Participant.objects.create(
            company=company,
            created_by=actor,
            name=f"Produtor {tag}",
            document="52998224725",
            person_type=Participant.PersonType.INDIVIDUAL,
        )
        farm = FarmProperty.objects.create(
            company=company,
            participant=producer,
            created_by=actor,
            name=f"Fazenda {tag}",
            municipality="Sorriso",
            state_uf="MT",
        )
        plot = FieldPlot.objects.create(
            farm_property=farm,
            created_by=actor,
            name=f"Talhao {tag}",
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
            company=company,
            created_by=actor,
            participant=producer,
            order_number=f"PED-{tag}",
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=6000,
            package_value=Decimal("12000.00"),
            due_date=timezone.localdate() + timedelta(days=90),
        )
        cpr = CPR.objects.create(
            company=company,
            created_by=actor,
            participant=producer,
            issuer_name=producer.name,
            issuer_document="52998224725",
            cpr_number=f"CPR-{tag}",
            modality=CPR.Modality.PHYSICAL,
            commodity="Soja",
            crop_year="2026/2027",
            initial_kg=6000,
            currency=Currency.BRL,
            issue_date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=90),
        )
        trading = TradingCompany.objects.create(
            company=company,
            created_by=actor,
            name=f"Trading {tag}",
            cnpj="11222333000181",
        )
        warehouse = TradingWarehouse.objects.create(
            company=company,
            created_by=actor,
            trading_company=trading,
            name=f"Armazem {tag}",
            city="Sorriso",
            state="MT",
            branch_cnpj="11222333000181",
            state_registration="123456789",
            address="BR-163",
        )
        contract = TradingContract.objects.create(
            company=company,
            created_by=actor,
            participant=producer,
            trading_company=trading,
            warehouse=warehouse,
            trading_name=trading.name,
            trading_cnpj=trading.cnpj,
            contract_number=f"CTR-{tag}",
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
        return {
            "producer": producer,
            "farm": farm,
            "plot": plot,
            "order": order,
            "cpr": cpr,
            "contract": contract,
        }

    def test_create_business_account_from_ui_preserves_personal_account_and_badges(self) -> None:
        from accounts.services.signup import register_independent_account

        user, personal_company, _ = register_independent_account(
            full_name="Marina Consultora",
            email="marina@example.com",
            username="marina_agro",
            password="Str0ng-Marina-Pass!9",
        )
        self.client.force_login(user)

        dash_personal = self.client.get(
            reverse("dashboard:home", kwargs={"company_id": personal_company.pk})
        )
        self.assertEqual(dash_personal.status_code, 200)
        self.assertContains(dash_personal, "CONTA PESSOAL")
        self.assertContains(dash_personal, "Marina Consultora")
        self.assertContains(dash_personal, "Pessoal")
        self.assertContains(dash_personal, "Criar conta empresarial")
        self.assertNotContains(dash_personal, "Conta Pessoal")
        self.assertNotContains(dash_personal, reverse("companies:unit_list", kwargs={"company_id": personal_company.pk}))
        self.assertNotContains(dash_personal, reverse("companies:member_list", kwargs={"company_id": personal_company.pk}))

        # Create a separate Business Account via UI (+ Criar conta empresarial)
        create_url = reverse("companies:create")
        self.assertEqual(self.client.get(create_url).status_code, 200)

        post_resp = self.client.post(
            create_url,
            {
                "legal_name": "Marina Consultoria Agro Ltda",
                "trade_name": "Marina Agro",
                "cnpj": "11.222.333/0001-81",
            },
        )
        business_company = Company.objects.get(cnpj="11222333000181")
        self.assertRedirects(
            post_resp,
            reverse("dashboard:home", kwargs={"company_id": business_company.pk}),
        )

        # Personal Account stays intact alongside the Business Account
        personal_company.refresh_from_db()
        self.assertEqual(personal_company.workspace_type, Company.WorkspaceType.PERSONAL)
        self.assertEqual(personal_company.personal_owner, user)
        self.assertIsNone(personal_company.cnpj)

        # Business dashboard shows Empresarial badge and team/unit navigation
        dash_business = self.client.get(
            reverse("dashboard:home", kwargs={"company_id": business_company.pk})
        )
        self.assertContains(dash_business, "CONTA EMPRESARIAL")
        self.assertContains(dash_business, "Empresarial")
        self.assertContains(dash_business, reverse("companies:unit_list", kwargs={"company_id": business_company.pk}))
        self.assertContains(dash_business, reverse("companies:member_list", kwargs={"company_id": business_company.pk}))

        # Switching context updates session cleanly, and company chooser shows badges without 'CNPJ None'
        self.client.get(reverse("companies:select", kwargs={"company_id": personal_company.pk}))
        self.assertEqual(self.client.session["active_company_id"], personal_company.pk)

        session = self.client.session
        session.pop("active_company_id", None)
        session.save()
        chooser_resp = self.client.get(reverse("companies:list"))
        self.assertEqual(chooser_resp.status_code, 200)
        self.assertContains(chooser_resp, "Marina Consultora")
        self.assertContains(chooser_resp, "Pessoal")
        self.assertContains(chooser_resp, "Empresarial")
        self.assertNotContains(chooser_resp, "CNPJ None")
        self.assertContains(chooser_resp, "Criar conta empresarial")

    def test_migrate_personal_to_business_ui_preserves_records_and_blocks_non_admin(self) -> None:
        from accounts.services.signup import register_independent_account

        user, personal_company, membership = register_independent_account(
            full_name="Lucas Produtor",
            email="lucas@example.com",
            username="lucas_prod",
            password="Str0ng-Lucas-Pass!9",
        )
        records = self._create_workspace_records(
            company=personal_company,
            actor=user,
            tag="MIG-01",
        )
        self.client.force_login(user)

        detail_url = reverse("companies:detail", kwargs={"company_id": personal_company.pk})
        edit_url = reverse("companies:edit", kwargs={"company_id": personal_company.pk})
        migrate_url = reverse(
            "companies:migrate_to_business",
            kwargs={"company_id": personal_company.pk},
        )
        detail_resp = self.client.get(detail_url)
        self.assertContains(detail_resp, "Lucas Produtor")
        self.assertContains(detail_resp, "lucas@example.com")
        self.assertContains(detail_resp, "lucas_prod")
        self.assertContains(detail_resp, reverse("accounts:profile"))
        self.assertContains(detail_resp, "Editar perfil")
        self.assertContains(detail_resp, "Migrar para Conta Empresarial")
        self.assertNotContains(detail_resp, "Nome da conta")
        self.assertNotContains(detail_resp, "Nome de exibição")
        self.assertRedirects(self.client.get(edit_url), reverse("accounts:profile"))
        self.assertRedirects(self.client.post(edit_url, {"legal_name": "X"}), reverse("accounts:profile"))
        self.assertContains(
            self.client.get(reverse("companies:unit_list", kwargs={"company_id": personal_company.pk})),
            "Migrar para Conta Empresarial",
        )
        self.assertContains(
            self.client.get(reverse("companies:member_list", kwargs={"company_id": personal_company.pk})),
            "Migrar para Conta Empresarial",
        )

        # Reject conflicting corporate CNPJ cleanly without partial upgrade
        conflict_resp = self.client.post(
            migrate_url,
            {
                "legal_name": "Conflito Ltda",
                "trade_name": "Conflito",
                "cnpj": "27.865.757/0001-02",
            },
        )
        self.assertEqual(conflict_resp.status_code, 200)
        self.assertIn("cnpj", conflict_resp.context["form"].errors)
        personal_company.refresh_from_db()
        self.assertEqual(personal_company.workspace_type, Company.WorkspaceType.PERSONAL)

        # Valid upgrade promotes workspace, preserves all records, and unlocks invites/units
        ok_resp = self.client.post(
            migrate_url,
            {
                "legal_name": "Fazendas Lucas S.A.",
                "trade_name": "Fazendas Lucas",
                "cnpj": "11.444.777/0001-61",
            },
        )
        self.assertRedirects(ok_resp, detail_url)

        personal_company.refresh_from_db()
        self.assertEqual(personal_company.workspace_type, Company.WorkspaceType.COMPANY)
        self.assertIsNone(personal_company.personal_owner)
        self.assertEqual(personal_company.cnpj, "11444777000161")

        # All previously created records remain linked to the promoted workspace
        for obj in records.values():
            obj.refresh_from_db()
        self.assertEqual(records["producer"].company_id, personal_company.pk)
        self.assertEqual(records["farm"].company_id, personal_company.pk)
        self.assertEqual(records["order"].company_id, personal_company.pk)
        self.assertEqual(records["cpr"].company_id, personal_company.pk)
        self.assertEqual(records["contract"].company_id, personal_company.pk)

        # Team invites & units are now unlocked
        self.assertEqual(
            self.client.get(reverse("companies:member_new", kwargs={"company_id": personal_company.pk})).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("companies:unit_new", kwargs={"company_id": personal_company.pk})).status_code,
            200,
        )

        # Non-admin user gets 403 on migrate endpoint
        other_user, other_personal, other_membership = register_independent_account(
            full_name="Outro Usuario",
            email="outro@example.com",
            username="outro_user",
            password="Str0ng-Outro-Pass!9",
        )
        MembershipRole.objects.filter(
            membership=other_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        ).update(active=False)
        self.client.force_login(other_user)
        other_migrate_url = reverse(
            "companies:migrate_to_business",
            kwargs={"company_id": other_personal.pk},
        )
        self.assertEqual(self.client.get(other_migrate_url).status_code, 403)
        self.assertEqual(
            self.client.post(
                other_migrate_url,
                {"legal_name": "Sem Admin", "cnpj": "11.222.333/0001-81"},
            ).status_code,
            403,
        )

    def test_three_workspace_isolation_personal_owned_business_and_invited_external(self) -> None:
        from accounts.services.signup import register_independent_account

        # 1) User registers independently -> receives Personal Account
        user, personal_company, _ = register_independent_account(
            full_name="Helena Trader",
            email="helena@example.com",
            username="helena_trader",
            password="Str0ng-Helena-Pass!9",
        )

        # 2) External admin invites Helena to external_company and she accepts via invitation flow
        mail.outbox.clear()
        create_and_send_company_invitation(
            company=self.external_company,
            email="helena@example.com",
            actor=self.external_admin,
            site_base_url="https://example.com/",
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            module_permissions={
                "can_manage_producers": True,
                "can_manage_orders": True,
                "can_manage_cprs": True,
                "can_manage_contracts": True,
            },
        )
        invite_link = next(
            line.split(": ", 1)[1]
            for line in mail.outbox[0].body.splitlines()
            if "/companies/invitations/" in line
        )
        invite_token = invite_link.rstrip("/").rsplit("/", 1)[-1]

        self.client.force_login(user)
        accept_resp = self.client.post(
            reverse("companies:invitation_accept", kwargs={"token": invite_token})
        )
        self.assertRedirects(
            accept_resp,
            reverse("dashboard:home", kwargs={"company_id": self.external_company.pk}),
        )

        # 3) Helena also creates her own Business Account via UI
        self.client.post(
            reverse("companies:create"),
            {
                "legal_name": "Helena Mesa Agro Ltda",
                "trade_name": "Helena Agro",
                "cnpj": "11.222.333/0001-81",
            },
        )
        owned_business = Company.objects.get(cnpj="11222333000181")

        # Seed distinct records inside each of the 3 workspaces
        self._create_workspace_records(company=personal_company, actor=user, tag="PERS")
        self._create_workspace_records(company=owned_business, actor=user, tag="OWN")
        self._create_workspace_records(
            company=self.external_company,
            actor=self.external_admin,
            tag="EXT",
        )

        workspaces = (
            (personal_company, "PERS", ("OWN", "EXT")),
            (owned_business, "OWN", ("PERS", "EXT")),
            (self.external_company, "EXT", ("PERS", "OWN")),
        )
        for company, own_tag, forbidden_tags in workspaces:
            self.client.get(reverse("companies:select", kwargs={"company_id": company.pk}))
            for url_name in (
                "participants:list",
                "geomonitoring:erp_dashboard",
                "barter:orders_list",
                "barter:cprs_list",
                "barter:contracts_list",
            ):
                resp = self.client.get(
                    reverse(url_name, kwargs={"company_id": company.pk})
                )
                self.assertEqual(resp.status_code, 200)
                html = resp.content.decode()
                self.assertIn(own_tag, html)
                for forbidden in forbidden_tags:
                    self.assertNotIn(forbidden, html)


class OwnRecordsResponsibleOwnershipTests(TestCase):
    """Verify responsible_user defaults, OWN_RECORDS filtering, and neutral labels."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.company = Company.objects.create(
            legal_name="Revenda Carteira Agro Ltda",
            trade_name="Revenda Carteira",
            cnpj="11222333000181",
        )
        cls.unit_a = Unit.objects.create(
            company=cls.company,
            name="Filial Sul",
            code="F-SUL",
            cnpj="11222333000262",
            municipality="Sorriso",
            state="MT",
            is_warehouse=True,
        )
        cls.admin_user = User.objects.create_user(
            username="own_admin",
            password="Str0ng-Test-Password!1",
        )
        cls.manager_user = User.objects.create_user(
            username="own_branch_manager",
            password="Str0ng-Test-Password!1",
        )
        cls.creator_user = User.objects.create_user(
            username="own_creator",
            password="Str0ng-Test-Password!1",
        )
        cls.owner_user = User.objects.create_user(
            username="own_assignee",
            password="Str0ng-Test-Password!1",
        )

        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=None,
        )

        cls.manager_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.manager_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=cls.manager_membership,
            unit=cls.unit_a,
            can_view=True,
            can_receive=True,
        )

        cls.creator_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.creator_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=cls.creator_membership,
            unit=cls.unit_a,
            can_view=True,
            can_receive=True,
        )

        cls.owner_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.owner_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=cls.owner_membership,
            unit=cls.unit_a,
            can_view=True,
            can_receive=True,
        )

    def _create_portfolio_bundle(
        self,
        *,
        tag: str,
        created_by,
        responsible_user=None,
    ) -> dict[str, object]:
        from decimal import Decimal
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
        from receipts.models import Receipt

        extra = {"responsible_user": responsible_user} if responsible_user is not None else {}
        participant = Participant.objects.create(
            company=self.company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name=f"Produtor {tag}",
            created_by=created_by,
            **extra,
        )
        participant.units.add(self.unit_a)

        farm = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=participant,
            name=f"Fazenda {tag}",
            created_by=created_by,
            **extra,
        )
        poly = MultiPolygon(
            Polygon(
                (
                    (-55.70, -12.55),
                    (-55.69, -12.55),
                    (-55.69, -12.54),
                    (-55.70, -12.54),
                    (-55.70, -12.55),
                )
            )
        )
        plot = FieldPlot.objects.create(
            farm_property=farm,
            name=f"Talhao {tag}",
            geom=poly,
            area_ha=Decimal("100.00"),
            created_by=created_by,
        )
        order = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=participant,
            farm_property=farm,
            order_number=f"PED-{tag}",
            crop_year="2026/2027",
            package_value=Decimal("100000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=60_000,
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=created_by,
            **extra,
        )
        cpr = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=participant,
            cpr_number=f"CPR-{tag}",
            commodity="Soja",
            crop_year="2026/2027",
            initial_kg=60_000,
            currency=Currency.BRL,
            issue_date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=60),
            created_by=created_by,
            **extra,
        )
        trading = TradingCompany.objects.create(
            company=self.company,
            created_by=created_by,
            name=f"Trading {tag}",
            cnpj="11444777000242",
        )
        warehouse = TradingWarehouse.objects.create(
            company=self.company,
            created_by=created_by,
            trading_company=trading,
            name=f"Armazem {tag}",
            city="Sorriso",
            state="MT",
            branch_cnpj="11444777000242",
            state_registration="123456789",
            address="BR-163",
        )
        contract = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=participant,
            trading_company=trading,
            warehouse=warehouse,
            trading_name=trading.name,
            trading_cnpj=trading.cnpj,
            contract_number=f"CCV-{tag}",
            delivery_location=warehouse.display_location,
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            freight_mode=TradingContract.FreightMode.CIF,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("125.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=created_by,
            **extra,
        )
        receipt = Receipt.objects.create(
            company=self.company,
            participant=participant,
            unit=self.unit_a,
            crop_year="2026/2027",
            status=Receipt.Status.CONFIRMED,
            created_by=created_by,
            **extra,
        )
        return {
            "participant": participant,
            "farm": farm,
            "plot": plot,
            "order": order,
            "cpr": cpr,
            "contract": contract,
            "receipt": receipt,
        }

    def test_records_default_responsible_user_from_created_by(self) -> None:
        from barter.models import BarterOrder
        from participants.models import Participant

        # Unsaved clean/full_clean defaults responsible_user from created_by
        unsaved_participant = Participant(
            company=self.company,
            name="Unsaved Produtor",
            created_by=self.creator_user,
        )
        unsaved_participant.full_clean()
        self.assertEqual(unsaved_participant.responsible_user, self.creator_user)

        bundle = self._create_portfolio_bundle(tag="DEFAULT", created_by=self.creator_user)
        for key in ("participant", "farm", "order", "cpr", "contract", "receipt"):
            record = bundle[key]
            self.assertEqual(record.created_by, self.creator_user, key)
            self.assertEqual(record.responsible_user, self.creator_user, key)

        # Unsaved BarterOrder validation also auto-populates responsible_user
        unsaved_order = BarterOrder(
            company=self.company,
            unit=self.unit_a,
            participant=bundle["participant"],
            order_number="PED-UNSAVED",
            crop_year="2026/2027",
            package_value="1000.00",
            locked_price_per_bag="100.00",
            locked_kg=600,
            due_date=timezone.localdate() + timedelta(days=10),
            created_by=self.creator_user,
        )
        unsaved_order.full_clean()
        self.assertEqual(unsaved_order.responsible_user, self.creator_user)

    def test_own_records_follows_responsible_user_rather_than_created_by(self) -> None:
        from barter.models import BarterOrder, CPR, TradingContract
        from companies.rules.permissions import (
            can_membership_see_participant,
            can_membership_see_record,
            visible_participants_for_membership,
            visible_queryset_for_membership,
        )
        from dashboard.services import build_home_snapshot
        from geomonitoring.models import FarmProperty
        from geomonitoring.rules.access import visible_farms_for_user, visible_plots_for_user
        from receipts.models import Receipt

        bundle = self._create_portfolio_bundle(
            tag="REASSIGNED",
            created_by=self.creator_user,
            responsible_user=self.owner_user,
        )
        participant = bundle["participant"]
        farm = bundle["farm"]
        plot = bundle["plot"]
        order = bundle["order"]
        cpr = bundle["cpr"]
        contract = bundle["contract"]
        receipt = bundle["receipt"]

        # Original creator (OWN_RECORDS) cannot see records assigned to owner_user
        self.assertFalse(can_membership_see_participant(self.creator_membership, participant))
        self.assertFalse(visible_participants_for_membership(self.creator_membership).filter(pk=participant.pk).exists())
        self.assertFalse(visible_farms_for_user(self.creator_user, company=self.company).filter(pk=farm.pk).exists())
        self.assertFalse(visible_plots_for_user(self.creator_user, company=self.company).filter(pk=plot.pk).exists())

        for model_cls, obj in (
            (FarmProperty, farm),
            (BarterOrder, order),
            (CPR, cpr),
            (TradingContract, contract),
            (Receipt, receipt),
        ):
            self.assertFalse(can_membership_see_record(self.creator_membership, obj), model_cls.__name__)
            self.assertFalse(
                visible_queryset_for_membership(
                    model_cls.objects.filter(company=self.company),
                    self.creator_membership,
                ).filter(pk=obj.pk).exists(),
                model_cls.__name__,
            )

        creator_snapshot = build_home_snapshot(self.company, self.creator_membership)
        self.assertEqual({m.label: m.value for m in creator_snapshot.metrics}["Pedidos em barter ativos"], 0)
        self.assertEqual({m.label: m.value for m in creator_snapshot.metrics}["CPRs em aberto"], 0)
        self.assertEqual({m.label: m.value for m in creator_snapshot.metrics}["Recebimentos confirmados"], 0)
        self.assertEqual(len(creator_snapshot.recent_receipts), 0)

        # Current responsible_user (OWN_RECORDS) sees every record + dashboard count
        self.assertTrue(can_membership_see_participant(self.owner_membership, participant))
        self.assertTrue(visible_participants_for_membership(self.owner_membership).filter(pk=participant.pk).exists())
        self.assertTrue(visible_farms_for_user(self.owner_user, company=self.company).filter(pk=farm.pk).exists())
        self.assertTrue(visible_plots_for_user(self.owner_user, company=self.company).filter(pk=plot.pk).exists())

        for model_cls, obj in (
            (FarmProperty, farm),
            (BarterOrder, order),
            (CPR, cpr),
            (TradingContract, contract),
            (Receipt, receipt),
        ):
            self.assertTrue(can_membership_see_record(self.owner_membership, obj), model_cls.__name__)
            self.assertTrue(
                visible_queryset_for_membership(
                    model_cls.objects.filter(company=self.company),
                    self.owner_membership,
                ).filter(pk=obj.pk).exists(),
                model_cls.__name__,
            )

        owner_snapshot = build_home_snapshot(self.company, self.owner_membership)
        owner_metrics = {m.label: m.value for m in owner_snapshot.metrics}
        self.assertEqual(owner_metrics["Pedidos em barter ativos"], 1)
        self.assertEqual(owner_metrics["CPRs em aberto"], 1)
        self.assertEqual(owner_metrics["Recebimentos confirmados"], 1)
        self.assertEqual(len(owner_snapshot.recent_receipts), 1)

        # Branch manager (SELECTED_UNITS) & Admin (ALL_UNITS) still see all unit records
        for upper_membership in (self.manager_membership, self.admin_membership):
            self.assertTrue(can_membership_see_participant(upper_membership, participant))
            self.assertTrue(can_membership_see_record(upper_membership, order))
            self.assertTrue(can_membership_see_record(upper_membership, cpr))
            self.assertTrue(can_membership_see_record(upper_membership, contract))
            self.assertTrue(can_membership_see_record(upper_membership, farm))
            self.assertTrue(can_membership_see_record(upper_membership, receipt))

        # HTTP views enforce the same responsible_user isolation
        self.client.force_login(self.creator_user)
        for list_url_name, label in (
            ("participants:list", "Produtor REASSIGNED"),
            ("geomonitoring:erp_dashboard", "Fazenda REASSIGNED"),
            ("barter:orders_list", "PED-REASSIGNED"),
            ("barter:cprs_list", "CPR-REASSIGNED"),
            ("barter:contracts_list", "CCV-REASSIGNED"),
            ("receipts:list", "Produtor REASSIGNED"),
        ):
            self.assertNotContains(
                self.client.get(reverse(list_url_name, kwargs={"company_id": self.company.pk})),
                label,
            )

        self.client.force_login(self.owner_user)
        for list_url_name, label in (
            ("participants:list", "Produtor REASSIGNED"),
            ("geomonitoring:erp_dashboard", "Fazenda REASSIGNED"),
            ("barter:orders_list", "PED-REASSIGNED"),
            ("barter:cprs_list", "CPR-REASSIGNED"),
            ("barter:contracts_list", "CCV-REASSIGNED"),
            ("receipts:list", "Produtor REASSIGNED"),
        ):
            self.assertContains(
                self.client.get(reverse(list_url_name, kwargs={"company_id": self.company.pk})),
                label,
            )

    def test_offboarded_responsible_user_does_not_break_record_updates_or_neutral_labels(self) -> None:
        from companies.rules.permissions import summarize_membership_permissions

        bundle = self._create_portfolio_bundle(
            tag="OFFBOARD",
            created_by=self.admin_user,
            responsible_user=self.owner_user,
        )
        # Deactivate responsible_user's membership to simulate offboarding before transfer
        self.owner_membership.active = False
        self.owner_membership.save(update_fields=["active", "updated_at"])

        order = bundle["order"]
        order.package_description = "Atualizado enquanto pendente de transferencia"
        order.save()
        order.refresh_from_db()
        self.assertEqual(order.responsible_user, self.owner_user)
        self.assertEqual(order.created_by, self.admin_user)

        # Role-agnostic labels on OWN_RECORDS scope
        self.assertEqual(
            CompanyMembership.VisibilityScope.OWN_RECORDS.label,
            "Só registros sob sua responsabilidade",
        )
        self.assertNotIn("consultor", CompanyMembership.VisibilityScope.OWN_RECORDS.label.lower())
        summary = summarize_membership_permissions(self.creator_membership)
        self.assertEqual(summary["scope_label"], "Sob sua responsabilidade")

        self.client.force_login(self.admin_user)
        invite_page = self.client.get(
            reverse("companies:member_new", kwargs={"company_id": self.company.pk})
        )
        self.assertContains(invite_page, "Só registros sob sua responsabilidade")


class PortfolioTransferAndAssignmentTests(TestCase):
    """Verify Business Account portfolio transfer, assignment guards, and Personal Account hiding."""

    @classmethod
    def setUpTestData(cls) -> None:
        from accounts.services.signup import register_independent_account

        cls.company = Company.objects.create(
            legal_name="Revenda Horizonte Agro Ltda",
            trade_name="Revenda Horizonte",
            cnpj="11222333000181",
        )
        cls.unit_sul = Unit.objects.create(
            company=cls.company,
            name="Filial Sul",
            code="FIL-SUL",
            cnpj="11222333000262",
            municipality="Sorriso",
            state="MT",
            is_warehouse=True,
        )
        cls.admin_user = User.objects.create_user(
            username="pt_admin",
            password="Str0ng-Test-Password!1",
        )
        cls.member_a = User.objects.create_user(
            username="pt_member_a",
            password="Str0ng-Test-Password!1",
        )
        cls.member_b = User.objects.create_user(
            username="pt_member_b",
            password="Str0ng-Test-Password!1",
        )
        cls.branch_manager_old = User.objects.create_user(
            username="pt_mgr_old",
            password="Str0ng-Test-Password!1",
        )
        cls.branch_manager_new = User.objects.create_user(
            username="pt_mgr_new",
            password="Str0ng-Test-Password!1",
        )

        cls.admin_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.admin_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=None,
        )

        cls.member_a_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.member_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=cls.member_a_membership,
            unit=cls.unit_sul,
            can_view=True,
            can_receive=True,
        )

        cls.member_b_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.member_b,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=cls.member_b_membership,
            unit=cls.unit_sul,
            can_view=True,
            can_receive=True,
        )

        cls.mgr_old_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.branch_manager_old,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=cls.mgr_old_membership,
            unit=cls.unit_sul,
            can_view=True,
            can_receive=True,
        )

        cls.other_company = Company.objects.create(
            legal_name="Outra Revenda S/A",
            cnpj="11444777000161",
        )
        cls.outsider_user = User.objects.create_user(
            username="pt_outsider",
            password="Str0ng-Test-Password!1",
        )
        CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.outsider_user,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )

        cls.personal_user, cls.personal_company, _ = register_independent_account(
            full_name="Produtor Autonomo",
            email="autonomo@example.com",
            username="pt_personal",
            password="Str0ng-Personal-Pass!9",
        )

    def _seed_bundle(self, *, owner, tag: str) -> dict[str, object]:
        from decimal import Decimal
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
        from receipts.models import Receipt

        participant = Participant.objects.create(
            company=self.company,
            person_type=Participant.PersonType.INDIVIDUAL,
            name=f"Cliente {tag}",
            created_by=owner,
            responsible_user=owner,
        )
        participant.units.add(self.unit_sul)
        farm = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_sul,
            participant=participant,
            name=f"Fazenda {tag}",
            created_by=owner,
            responsible_user=owner,
        )
        poly = MultiPolygon(
            Polygon(
                (
                    (-55.70, -12.55),
                    (-55.69, -12.55),
                    (-55.69, -12.54),
                    (-55.70, -12.54),
                    (-55.70, -12.55),
                )
            )
        )
        plot = FieldPlot.objects.create(
            farm_property=farm,
            name=f"Talhao {tag}",
            geom=poly,
            area_ha=Decimal("50.00"),
            created_by=owner,
        )
        order = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_sul,
            participant=participant,
            farm_property=farm,
            order_number=f"PED-{tag}",
            crop_year="2026/2027",
            package_value=Decimal("60000.00"),
            locked_price_per_bag=Decimal("100.00"),
            locked_kg=36_000,
            due_date=timezone.localdate() + timedelta(days=30),
            created_by=owner,
            responsible_user=owner,
        )
        cpr = CPR.objects.create(
            company=self.company,
            unit=self.unit_sul,
            participant=participant,
            cpr_number=f"CPR-{tag}",
            commodity="Soja",
            crop_year="2026/2027",
            initial_kg=36_000,
            currency=Currency.BRL,
            issue_date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=45),
            created_by=owner,
            responsible_user=owner,
        )
        trading = TradingCompany.objects.create(
            company=self.company,
            created_by=owner,
            name=f"Trading {tag}",
            cnpj="11444777000242",
        )
        warehouse = TradingWarehouse.objects.create(
            company=self.company,
            created_by=owner,
            trading_company=trading,
            name=f"Armazem {tag}",
            city="Sorriso",
            state="MT",
            branch_cnpj="11444777000242",
            state_registration="123456789",
            address="BR-163",
        )
        contract = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_sul,
            participant=participant,
            trading_company=trading,
            warehouse=warehouse,
            trading_name=trading.name,
            trading_cnpj=trading.cnpj,
            contract_number=f"CCV-{tag}",
            delivery_location=warehouse.display_location,
            crop_year="2026/2027",
            total_contract_kg=36_000,
            assigned_to_revenda_kg=36_000,
            freight_mode=TradingContract.FreightMode.CIF,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=owner,
            responsible_user=owner,
        )
        receipt = Receipt.objects.create(
            company=self.company,
            participant=participant,
            unit=self.unit_sul,
            crop_year="2026/2027",
            status=Receipt.Status.CONFIRMED,
            created_by=owner,
            responsible_user=owner,
        )
        return {
            "participant": participant,
            "farm": farm,
            "plot": plot,
            "order": order,
            "cpr": cpr,
            "contract": contract,
            "receipt": receipt,
        }

    def test_admin_bulk_portfolio_transfer_moves_offboarded_member_records_with_audit(self) -> None:
        from companies.rules.permissions import (
            can_membership_see_participant,
            can_membership_see_record,
        )
        from geomonitoring.rules.access import visible_plots_for_user

        bundle = self._seed_bundle(owner=self.member_a, tag="BULK")

        # Simulate departing employee deactivation prior to portfolio transfer
        self.member_a_membership.active = False
        self.member_a_membership.save(update_fields=["active", "updated_at"])

        self.client.force_login(self.admin_user)
        transfer_url = reverse(
            "companies:portfolio_transfer",
            kwargs={"company_id": self.company.pk},
        )
        get_resp = self.client.get(f"{transfer_url}?source={self.member_a.pk}")
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Observação: o que é transferir uma carteira?")
        self.assertContains(get_resp, "Transferência completa de responsabilidade")
        self.assertContains(get_resp, "pt_member_a")

        post_resp = self.client.post(
            transfer_url,
            {
                "source_user": str(self.member_a.pk),
                "target_user": str(self.member_b.pk),
            },
            follow=True,
        )
        self.assertRedirects(
            post_resp,
            reverse("companies:member_list", kwargs={"company_id": self.company.pk}),
        )
        self.assertContains(post_resp, "Carteira transferida com sucesso")
        self.assertContains(post_resp, 'data-slide-dismiss="true"')
        self.assertContains(post_resp, "toast_slide.js")

        # Every entity moved to member_b while preserving original created_by and unit
        for key in ("participant", "farm", "order", "cpr", "contract", "receipt"):
            record = bundle[key]
            record.refresh_from_db()
            self.assertEqual(record.responsible_user, self.member_b, key)
            self.assertEqual(record.created_by, self.member_a, key)
            if hasattr(record, "unit_id"):
                self.assertEqual(record.unit_id, self.unit_sul.pk, key)

        # Visibility switched cleanly to member_b (including plot via farm_property)
        self.assertTrue(can_membership_see_participant(self.member_b_membership, bundle["participant"]))
        self.assertTrue(can_membership_see_record(self.member_b_membership, bundle["order"]))
        self.assertTrue(can_membership_see_record(self.member_b_membership, bundle["cpr"]))
        self.assertTrue(can_membership_see_record(self.member_b_membership, bundle["contract"]))
        self.assertTrue(can_membership_see_record(self.member_b_membership, bundle["receipt"]))
        self.assertTrue(
            visible_plots_for_user(self.member_b, company=self.company)
            .filter(pk=bundle["plot"].pk)
            .exists()
        )

        # Audit entry written and rendered cleanly on history page
        change = AccessChange.objects.filter(
            company=self.company,
            action=AccessChange.Action.PORTFOLIO_TRANSFERRED,
        ).latest("pk")
        self.assertEqual(change.actor, self.admin_user)
        self.assertEqual(change.membership, self.member_b_membership)
        self.assertEqual(change.previous_value["from_user_id"], self.member_a.pk)
        self.assertEqual(change.new_value["to_user_id"], self.member_b.pk)
        self.assertEqual(change.new_value["total"], 6)

        history_resp = self.client.get(
            reverse("companies:history", kwargs={"company_id": self.company.pk})
        )
        self.assertEqual(history_resp.status_code, 200)
        self.assertContains(history_resp, "Carteira transferida")
        self.assertContains(history_resp, "Carteira completa do membro")

    def test_admin_assign_on_create_and_participant_cascade_reassignment(self) -> None:
        from participants.models import Participant

        self.client.force_login(self.admin_user)
        create_url = reverse("participants:create", kwargs={"company_id": self.company.pk})
        resp = self.client.post(
            create_url,
            {
                "person_type": Participant.PersonType.INDIVIDUAL,
                "name": "Produtor Atribuido Admin",
                "document": "52998224725",
                "postal_code": "78890000",
                "street_address": "Linha Principal",
                "address_number": "10",
                "neighborhood": "Rural",
                "city": "Sorriso",
                "state_uf": "MT",
                "units": [str(self.unit_sul.pk)],
                "responsible_user": str(self.member_a.pk),
            },
        )
        participant = Participant.objects.get(company=self.company, name="Produtor Atribuido Admin")
        self.assertRedirects(
            resp,
            reverse(
                "participants:detail",
                kwargs={"company_id": self.company.pk, "participant_id": participant.pk},
            ),
        )
        self.assertEqual(participant.created_by, self.admin_user)
        self.assertEqual(participant.responsible_user, self.member_a)

        detail_resp = self.client.get(
            reverse(
                "participants:detail",
                kwargs={"company_id": self.company.pk, "participant_id": participant.pk},
            )
        )
        self.assertContains(detail_resp, "Responsável:")
        self.assertContains(detail_resp, "pt_member_a")

        # Seed linked records under member_a and reassign via ParticipantUpdateView
        bundle = self._seed_bundle(owner=self.member_a, tag="CASCADE")
        for key in ("farm", "order", "cpr", "contract", "receipt"):
            model_obj = bundle[key]
            model_obj.participant = participant
            model_obj.save()

        edit_url = reverse(
            "participants:update",
            kwargs={"company_id": self.company.pk, "participant_id": participant.pk},
        )
        edit_resp = self.client.post(
            edit_url,
            {
                "person_type": Participant.PersonType.INDIVIDUAL,
                "name": "Produtor Atribuido Admin",
                "document": "52998224725",
                "postal_code": "78890000",
                "street_address": "Linha Principal",
                "address_number": "10",
                "neighborhood": "Rural",
                "city": "Sorriso",
                "state_uf": "MT",
                "units": [str(self.unit_sul.pk)],
                "active": "on",
                "responsible_user": str(self.member_b.pk),
                "cascade_responsible_user": "on",
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        participant.refresh_from_db()
        self.assertEqual(participant.responsible_user, self.member_b)
        self.assertEqual(participant.created_by, self.admin_user)
        for key in ("farm", "order", "cpr", "contract", "receipt"):
            obj = bundle[key]
            obj.refresh_from_db()
            self.assertEqual(obj.responsible_user, self.member_b, key)
            self.assertEqual(obj.created_by, self.member_a, key)

        # Business detail pages display Responsável alongside Cadastrado por
        for detail_url in (
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": self.company.pk, "farm_id": bundle["farm"].pk},
            ),
            reverse(
                "barter:order_detail",
                kwargs={"company_id": self.company.pk, "order_id": bundle["order"].pk},
            ),
            reverse(
                "barter:cpr_detail",
                kwargs={"company_id": self.company.pk, "cpr_id": bundle["cpr"].pk},
            ),
            reverse(
                "barter:contract_detail",
                kwargs={"company_id": self.company.pk, "contract_id": bundle["contract"].pk},
            ),
        ):
            page = self.client.get(detail_url)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, "Responsável:")
            self.assertContains(page, "pt_member_b")

        # Admin can assign responsible_user directly on farm/order/CPR/contract creation
        from barter.models import BarterOrder, CPR, TradingContract
        from geomonitoring.models import FarmProperty

        self.client.post(
            reverse("geomonitoring:erp_farm_create", kwargs={"company_id": self.company.pk}),
            {
                "name": "Fazenda Atribuida Admin",
                "participant": str(participant.pk),
                "unit": str(self.unit_sul.pk),
                "car_status": FarmProperty.CarStatus.NOT_INFORMED,
                "responsible_user": str(self.member_a.pk),
            },
        )
        created_farm = FarmProperty.objects.get(company=self.company, name="Fazenda Atribuida Admin")
        self.assertEqual(created_farm.responsible_user, self.member_a)
        self.assertEqual(created_farm.created_by, self.admin_user)

        self.client.post(
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            {
                "order_number": "PED-ADMIN-ASSIGN",
                "unit": str(self.unit_sul.pk),
                "responsible_user": str(self.member_a.pk),
                "participant": str(participant.pk),
                "crop_year": "2026/2027",
                "due_date": (timezone.localdate() + timedelta(days=20)).isoformat(),
                "delivery_mode": BarterOrder.DeliveryMode.OWN_UNIT,
                "delivery_unit": str(self.unit_sul.pk),
                "currency": "BRL",
                "locked_bags": "100.00",
                "locked_price_per_bag": "120.00",
            },
        )
        created_order = BarterOrder.objects.get(company=self.company, order_number="PED-ADMIN-ASSIGN")
        self.assertEqual(created_order.responsible_user, self.member_a)
        self.assertEqual(created_order.created_by, self.admin_user)

        cpr_create_resp = self.client.post(
            reverse("barter:cpr_create", kwargs={"company_id": self.company.pk}),
            {
                "cpr_number": "CPR-ADMIN-ASSIGN",
                "unit": str(self.unit_sul.pk),
                "responsible_user": str(self.member_a.pk),
                "modality": CPR.Modality.PHYSICAL,
                "participant": str(participant.pk),
                "issuer_name": participant.name,
                "issuer_document": participant.document,
                "original_creditor_type": CPR.CreditorType.OWN_COMPANY,
                "holder_status": CPR.HolderStatus.IN_PORTFOLIO,
                "commodity": "Soja em grão",
                "crop_year": "2026/2027",
                "initial_bags": "100.00",
                "currency": "BRL",
                "issue_date": timezone.localdate().isoformat(),
                "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
                "delivery_unit": str(self.unit_sul.pk),
                "priority": "1",
                "registration_status": CPR.RegistrationStatus.AWAITING_SIGNATURE,
                "registry_entity": CPR.RegistryEntity.UNREGISTERED,
            },
        )
        self.assertEqual(cpr_create_resp.status_code, 302)
        created_cpr = CPR.objects.get(company=self.company, cpr_number="CPR-ADMIN-ASSIGN")
        self.assertEqual(created_cpr.responsible_user, self.member_a)
        self.assertEqual(created_cpr.created_by, self.admin_user)

        contract_create_resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "contract_number": "CCV-ADMIN-ASSIGN",
                "unit": str(self.unit_sul.pk),
                "responsible_user": str(self.member_a.pk),
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": str(participant.pk),
                "trading_name": "Trading Admin",
                "trading_cnpj": "11444777000242",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "100",
                "assigned_to_revenda_kg": "100",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": "BRL",
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(contract_create_resp.status_code, 302)
        created_contract = TradingContract.objects.get(
            company=self.company,
            contract_number="CCV-ADMIN-ASSIGN",
        )
        self.assertEqual(created_contract.responsible_user, self.member_a)
        self.assertEqual(created_contract.created_by, self.admin_user)

    def test_branch_manager_replacement_retains_unit_visibility_without_transfer(self) -> None:
        from companies.rules.permissions import (
            can_membership_see_participant,
            can_membership_see_record,
        )

        bundle = self._seed_bundle(owner=self.member_a, tag="MGRUNIT")
        self.mgr_old_membership.active = False
        self.mgr_old_membership.save(update_fields=["active", "updated_at"])

        mgr_new_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.branch_manager_new,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
        )
        UnitAccess.objects.create(
            membership=mgr_new_membership,
            unit=self.unit_sul,
            can_view=True,
        )
        self.assertTrue(can_membership_see_participant(mgr_new_membership, bundle["participant"]))
        self.assertTrue(can_membership_see_record(mgr_new_membership, bundle["order"]))
        self.assertTrue(can_membership_see_record(mgr_new_membership, bundle["cpr"]))
        self.assertTrue(can_membership_see_record(mgr_new_membership, bundle["contract"]))

    def test_security_boundaries_non_admins_tampering_cross_company_and_personal_workspace(self) -> None:
        from companies.services.ownership import transfer_user_portfolio
        from geomonitoring.models import FarmProperty
        from participants.models import Participant

        self._seed_bundle(owner=self.member_a, tag="SEC")

        # 1. Non-admins (both OWN_RECORDS and SELECTED_UNITS) get 403 on transfer route
        transfer_url = reverse(
            "companies:portfolio_transfer",
            kwargs={"company_id": self.company.pk},
        )
        for non_admin in (self.member_a, self.branch_manager_old):
            self.client.force_login(non_admin)
            self.assertEqual(self.client.get(transfer_url).status_code, 403)
            self.assertEqual(
                self.client.post(
                    transfer_url,
                    {
                        "source_user": str(self.member_a.pk),
                        "target_user": str(self.member_b.pk),
                    },
                ).status_code,
                403,
            )

        # 2. Non-admin cannot see responsible_user field or tamper with POST
        self.client.force_login(self.member_a)
        p_create_url = reverse("participants:create", kwargs={"company_id": self.company.pk})
        self.assertNotContains(self.client.get(p_create_url), 'name="responsible_user"')
        tamper_participant = self.client.post(
            p_create_url,
            {
                "person_type": Participant.PersonType.INDIVIDUAL,
                "name": "Produtor Tamper",
                "document": "52998224725",
                "postal_code": "78890000",
                "street_address": "Linha 1",
                "address_number": "1",
                "neighborhood": "Centro",
                "city": "Sorriso",
                "state_uf": "MT",
                "units": [str(self.unit_sul.pk)],
                "responsible_user": str(self.member_b.pk),
            },
        )
        self.assertEqual(tamper_participant.status_code, 403)
        self.assertFalse(Participant.objects.filter(name="Produtor Tamper").exists())

        farm_create_url = reverse(
            "geomonitoring:erp_farm_create",
            kwargs={"company_id": self.company.pk},
        )
        self.assertNotContains(self.client.get(farm_create_url), 'name="responsible_user"')
        tamper_farm = self.client.post(
            farm_create_url,
            {
                "name": "Fazenda Tamper",
                "unit": str(self.unit_sul.pk),
                "car_status": FarmProperty.CarStatus.NOT_INFORMED,
                "responsible_user": str(self.member_b.pk),
            },
        )
        self.assertEqual(tamper_farm.status_code, 403)
        self.assertFalse(FarmProperty.objects.filter(name="Fazenda Tamper").exists())

        # 3. Cross-company and inactive target rejections at service layer
        with self.assertRaises(ValidationError):
            transfer_user_portfolio(
                company=self.company,
                actor=self.admin_user,
                source_user=self.member_a,
                target_user=self.outsider_user,
            )
        self.member_b_membership.active = False
        self.member_b_membership.save(update_fields=["active", "updated_at"])
        with self.assertRaises(ValidationError):
            transfer_user_portfolio(
                company=self.company,
                actor=self.admin_user,
                source_user=self.member_a,
                target_user=self.member_b,
            )

        # 4. Personal Accounts hide transfer UI, hide responsible_user, and reject transfer URL (403)
        self.client.force_login(self.personal_user)
        personal_transfer_url = reverse(
            "companies:portfolio_transfer",
            kwargs={"company_id": self.personal_company.pk},
        )
        self.assertEqual(self.client.get(personal_transfer_url).status_code, 403)
        self.assertNotContains(
            self.client.get(
                reverse("companies:member_list", kwargs={"company_id": self.personal_company.pk})
            ),
            "Transferir carteira",
        )
        self.assertNotContains(
            self.client.get(
                reverse("participants:create", kwargs={"company_id": self.personal_company.pk})
            ),
            'name="responsible_user"',
        )
        self.assertNotContains(
            self.client.get(
                reverse("barter:order_create", kwargs={"company_id": self.personal_company.pk})
            ),
            'name="responsible_user"',
        )

    def test_member_deactivate_and_reactivate_preserves_personal_account_and_records(self) -> None:
        from companies.services.access_history import deactivate_membership

        # Personal Account user joins Business Account, registers data there, then gets deactivated
        dual_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.personal_user,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            can_manage_producers=True,
        )
        UnitAccess.objects.create(
            membership=dual_membership,
            unit=self.unit_sul,
            can_view=True,
        )
        bundle = self._seed_bundle(owner=self.personal_user, tag="DEACT")

        # Non-admin cannot deactivate/reactivate -> 403
        deactivate_url = reverse(
            "companies:member_deactivate",
            kwargs={"company_id": self.company.pk, "membership_id": dual_membership.pk},
        )
        reactivate_url = reverse(
            "companies:member_reactivate",
            kwargs={"company_id": self.company.pk, "membership_id": dual_membership.pk},
        )
        self.client.force_login(self.member_a)
        self.assertEqual(self.client.post(deactivate_url).status_code, 403)
        self.assertEqual(self.client.post(reactivate_url).status_code, 403)

        # Personal workspace blocks deactivate/reactivate URLs -> 403
        personal_owner_membership = CompanyMembership.objects.get(
            company=self.personal_company,
            user=self.personal_user,
        )
        self.client.force_login(self.personal_user)
        self.assertEqual(
            self.client.post(
                reverse(
                    "companies:member_deactivate",
                    kwargs={
                        "company_id": self.personal_company.pk,
                        "membership_id": personal_owner_membership.pk,
                    },
                )
            ).status_code,
            403,
        )

        # Business Admin deactivates dual_membership via member_detail button
        self.client.force_login(self.admin_user)
        detail_url = reverse(
            "companies:member_detail",
            kwargs={"company_id": self.company.pk, "membership_id": dual_membership.pk},
        )
        before_detail = self.client.get(detail_url)
        self.assertContains(before_detail, "Desativar membro")

        deact_resp = self.client.post(deactivate_url, follow=True)
        self.assertRedirects(deact_resp, detail_url)
        dual_membership.refresh_from_db()
        self.assertFalse(dual_membership.active)
        self.assertContains(deact_resp, "desativado na empresa")
        self.assertContains(deact_resp, "Este membro está inativo, mas possui registros sob sua responsabilidade.")
        self.assertContains(deact_resp, "Transferir carteira agora")
        self.assertContains(deact_resp, "Reativar membro")

        # Cannot self-deactivate admin
        self.client.post(
            reverse(
                "companies:member_deactivate",
                kwargs={"company_id": self.company.pk, "membership_id": self.admin_membership.pk},
            )
        )
        self.admin_membership.refresh_from_db()
        self.assertTrue(self.admin_membership.active)

        # Cannot deactivate the last active admin even via another caller/service guard
        with self.assertRaises(ValidationError):
            deactivate_membership(self.admin_membership, self.admin_user)

        # Deactivated user loses Business Account access immediately, while Personal Account stays active
        self.client.force_login(self.personal_user)
        self.assertEqual(
            self.client.get(
                reverse("dashboard:home", kwargs={"company_id": self.company.pk})
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("dashboard:home", kwargs={"company_id": self.personal_company.pk})
            ).status_code,
            200,
        )

        # Company records stay inside the Business Account intact (not moved to Personal Account)
        for key in ("participant", "farm", "order", "cpr", "contract", "receipt"):
            obj = bundle[key]
            obj.refresh_from_db()
            if hasattr(obj, "company_id"):
                self.assertEqual(obj.company_id, self.company.pk, key)

        # Business Admin reactivates membership and history renders both events
        self.client.force_login(self.admin_user)
        react_resp = self.client.post(reactivate_url, follow=True)
        self.assertRedirects(react_resp, detail_url)
        dual_membership.refresh_from_db()
        self.assertTrue(dual_membership.active)
        self.assertContains(react_resp, "reativado na empresa")

        history_resp = self.client.get(
            reverse("companies:history", kwargs={"company_id": self.company.pk})
        )
        self.assertContains(history_resp, "Membro desativado")
        self.assertContains(history_resp, "Membro reativado")






