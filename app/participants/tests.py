"""Automated tests for company-scoped participant registration."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from eth_account import Account

from companies.models import Company, CompanyMembership, MembershipRole

from .forms import ParticipantForm
from .models import Participant
from .services import create_participant


User = get_user_model()
WALLET_ONE = Account.from_key("0x" + "01" * 32).address
WALLET_TWO = Account.from_key("0x" + "02" * 32).address


class ParticipantRegistrationTests(TestCase):
    """Verify direct company registration, optional fields, and tenant isolation."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.company = Company.objects.create(
            legal_name="Cooperativa Central Ltda",
            cnpj="11444777000161",
        )
        cls.other_company = Company.objects.create(
            legal_name="Outra Empresa Ltda",
            cnpj="11444777000242",
        )
        cls.admin = User.objects.create_user(
            username="admin",
            email="admin@empresa.local",
            password="test-password-123!",
        )
        cls.registrar = User.objects.create_user(
            username="registrar",
            email="registrar@empresa.local",
            password="test-password-123!",
        )
        cls.viewer = User.objects.create_user(
            username="viewer",
            email="viewer@empresa.local",
            password="test-password-123!",
        )
        cls.outsider = User.objects.create_user(
            username="outsider",
            email="outsider@outra.local",
            password="test-password-123!",
        )

        registrar_membership = CompanyMembership.objects.create(
            company=cls.company,
            user=cls.registrar,
            active=True,
        )
        MembershipRole.objects.create(
            membership=registrar_membership,
            role=MembershipRole.Role.REGISTRATION,
            active=True,
            granted_by=cls.admin,
        )
        CompanyMembership.objects.create(
            company=cls.company,
            user=cls.viewer,
            active=True,
        )
        other_membership = CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.outsider,
            active=True,
        )
        MembershipRole.objects.create(
            membership=other_membership,
            role=MembershipRole.Role.REGISTRATION,
            active=True,
            granted_by=cls.admin,
        )

    def test_create_participant_without_email_or_wallet_succeeds_and_sends_no_mail(self) -> None:
        participant = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            name="  Produtor Sem Carteira  ",
        )
        second = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            name="Outro Produtor Sem Carteira",
        )

        self.assertEqual(participant.name, "Produtor Sem Carteira")
        self.assertEqual(participant.email, "")
        self.assertEqual(participant.wallet_address, "")
        self.assertEqual(participant.wallet_address_normalized, "")
        self.assertNotEqual(participant.pk, second.pk)
        self.assertEqual(len(mail.outbox), 0)

    def test_optional_wallet_is_validated_and_deduplicated_only_when_provided(self) -> None:
        first = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            name="Produtor Com Carteira",
            email="Produtor@Fazenda.Com ",
            wallet_address=WALLET_ONE.upper(),
        )
        self.assertEqual(first.email, "produtor@fazenda.com")
        self.assertEqual(first.wallet_address_normalized, WALLET_ONE.lower())

        with self.assertRaises(ValidationError):
            create_participant(
                user=self.registrar,
                company_id=self.company.pk,
                name="Duplicado",
                wallet_address=WALLET_ONE,
            )

        with self.assertRaises(ValidationError):
            create_participant(
                user=self.registrar,
                company_id=self.company.pk,
                name="Carteira Invalida",
                wallet_address="not-a-wallet",
            )

        cross_company = create_participant(
            user=self.outsider,
            company_id=self.other_company.pk,
            name="Mesma Carteira Outra Empresa",
            wallet_address=WALLET_ONE,
        )
        self.assertEqual(cross_company.company, self.other_company)

    def test_viewer_cannot_create_and_participant_cannot_be_deleted(self) -> None:
        with self.assertRaises(PermissionDenied):
            create_participant(
                user=self.viewer,
                company_id=self.company.pk,
                name="Nao Autorizado",
            )

        participant = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            name="Preservado",
            wallet_address=WALLET_TWO,
        )
        with self.assertRaises(ValidationError):
            participant.delete()

    def test_form_allows_optional_email_and_wallet(self) -> None:
        form = ParticipantForm(
            data={"name": "Produtor Via Form", "email": "", "wallet_address": ""},
            company_id=self.company.pk,
        )
        self.assertTrue(form.is_valid(), form.errors)

        create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            name="Ja Existe",
            wallet_address=WALLET_TWO,
        )
        duplicate_form = ParticipantForm(
            data={"name": "Duplicado", "wallet_address": WALLET_TWO.upper()},
            company_id=self.company.pk,
        )
        self.assertFalse(duplicate_form.is_valid())
        self.assertIn("wallet_address", duplicate_form.errors)

    def test_list_create_and_detail_views_enforce_company_scope(self) -> None:
        self.client.force_login(self.registrar)

        list_url = reverse("participants:list", kwargs={"company_id": self.company.pk})
        create_url = reverse("participants:create", kwargs={"company_id": self.company.pk})

        self.assertEqual(self.client.get(list_url).status_code, 200)
        self.assertEqual(self.client.get(create_url).status_code, 200)

        response = self.client.post(
            create_url,
            data={"name": "Produtor Cadastrado", "email": "", "wallet_address": ""},
        )
        created = Participant.objects.get(company=self.company, name="Produtor Cadastrado")
        self.assertRedirects(
            response,
            reverse(
                "participants:detail",
                kwargs={"company_id": self.company.pk, "participant_id": created.pk},
            ),
        )
        self.assertEqual(len(mail.outbox), 0)

        detail_response = self.client.get(
            reverse(
                "participants:detail",
                kwargs={"company_id": self.company.pk, "participant_id": created.pk},
            )
        )
        self.assertContains(detail_response, "Produtor Cadastrado")

        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(create_url).status_code, 403)

        self.client.force_login(self.outsider)
        self.assertEqual(
            self.client.get(
                reverse(
                    "participants:detail",
                    kwargs={"company_id": self.company.pk, "participant_id": created.pk},
                )
            ).status_code,
            404,
        )
