"""Automated tests for company-scoped participant registration and updates."""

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
from .services import create_participant, update_participant


User = get_user_model()
WALLET_ONE = Account.from_key("0x" + "01" * 32).address
WALLET_TWO = Account.from_key("0x" + "02" * 32).address
VALID_CPF_ONE = "52998224725"
VALID_CPF_TWO = "11144477735"
VALID_CNPJ_ONE = "11444777000161"


class ParticipantRegistrationTests(TestCase):
    """Verify full PF/PJ participant fields, validations, editing, and tenant scope."""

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
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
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
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        other_membership = CompanyMembership.objects.create(
            company=cls.other_company,
            user=cls.outsider,
            active=True,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
        )
        MembershipRole.objects.create(
            membership=other_membership,
            role=MembershipRole.Role.REGISTRATION,
            active=True,
            granted_by=cls.admin,
        )

    def _valid_payload(self, **overrides: object) -> dict[str, object]:
        data: dict[str, object] = {
            "person_type": Participant.PersonType.INDIVIDUAL,
            "name": "Produtor Rural Modelo",
            "trade_name": "Grupo Modelo",
            "document": "529.982.247-25",
            "phone": "(69) 99999-1234",
            "email": "contato@fazenda.com",
            "postal_code": "76997-000",
            "street_address": "Rodovia BR-435",
            "address_number": "Km 12",
            "neighborhood": "Zona Rural",
            "city": "Cerejeiras",
            "state_uf": "RO",
            "wallet_address": "",
            "notes": "Grupo familiar.",
        }
        data.update(overrides)
        return data

    def test_create_pf_and_pj_normalizes_fields_without_wallet_or_email(self) -> None:
        pf = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            person_type="PF",
            name="  João da Silva  ",
            document="529.982.247-25",
            postal_code="76997-000",
            street_address="Linha 04",
            address_number="S/N",
            neighborhood="Zona Rural",
            city="Cerejeiras",
            state_uf="ro",
        )
        pj = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            person_type="PJ",
            name="Agropecuária Primavera Ltda",
            trade_name="Fazenda Primavera",
            document="11.444.777/0001-61",
            postal_code="76997000",
            street_address="Av. Brasil",
            address_number="1500",
            neighborhood="Centro",
            city="Vilhena",
            state_uf="RO",
            wallet_address=WALLET_ONE.upper(),
            notes="Entrega direta",
        )

        self.assertEqual(pf.document, VALID_CPF_ONE)
        self.assertEqual(pf.formatted_document, "529.982.247-25")
        self.assertEqual(pf.postal_code, "76997000")
        self.assertEqual(pf.formatted_postal_code, "76997-000")
        self.assertEqual(pf.state_uf, "RO")
        self.assertTrue(pf.active)
        self.assertEqual(pf.wallet_address, "")

        self.assertEqual(pj.document, VALID_CNPJ_ONE)
        self.assertEqual(pj.formatted_document, "11.444.777/0001-61")
        self.assertEqual(pj.wallet_address_normalized, WALLET_ONE.lower())
        self.assertEqual(len(mail.outbox), 0)

    def test_required_fields_and_document_uniqueness_are_enforced(self) -> None:
        required_fields = (
            "name",
            "document",
            "postal_code",
            "street_address",
            "address_number",
            "neighborhood",
            "city",
            "state_uf",
        )
        for field in required_fields:
            with self.subTest(missing=field):
                payload = self._valid_payload(**{field: ""})
                form = ParticipantForm(data=payload, company_id=self.company.pk)
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)

        create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            **self._valid_payload(),
        )
        with self.assertRaises(ValidationError):
            create_participant(
                user=self.registrar,
                company_id=self.company.pk,
                **self._valid_payload(name="Duplicado"),
            )

        with self.assertRaises(ValidationError):
            create_participant(
                user=self.registrar,
                company_id=self.company.pk,
                **self._valid_payload(person_type="PJ", document=VALID_CPF_TWO),
            )

        other = create_participant(
            user=self.outsider,
            company_id=self.other_company.pk,
            **self._valid_payload(name="Mesmo CPF Outra Empresa"),
        )
        self.assertEqual(other.company, self.other_company)

    def test_update_participant_and_deactivate_without_delete(self) -> None:
        participant = create_participant(
            user=self.registrar,
            company_id=self.company.pk,
            **self._valid_payload(wallet_address=WALLET_TWO),
        )
        updated = update_participant(
            user=self.registrar,
            company_id=self.company.pk,
            participant_id=participant.pk,
            **self._valid_payload(
                name="Produtor Atualizado",
                document=VALID_CPF_TWO,
                city="Colorado do Oeste",
                wallet_address="",
                active=False,
            ),
        )
        self.assertEqual(updated.name, "Produtor Atualizado")
        self.assertEqual(updated.document, "11144477735")
        self.assertEqual(updated.city, "Colorado do Oeste")
        self.assertEqual(updated.wallet_address_normalized, "")
        self.assertFalse(updated.active)

        with self.assertRaises(ValidationError):
            updated.delete()

        with self.assertRaises(PermissionDenied):
            create_participant(
                user=self.viewer,
                company_id=self.company.pk,
                **self._valid_payload(document=VALID_CPF_ONE),
            )

    def test_list_create_update_and_detail_views_enforce_scope(self) -> None:
        self.client.force_login(self.registrar)
        list_url = reverse("participants:list", kwargs={"company_id": self.company.pk})
        create_url = reverse("participants:create", kwargs={"company_id": self.company.pk})

        response = self.client.post(create_url, data=self._valid_payload())
        created = Participant.objects.get(company=self.company, document=VALID_CPF_ONE)
        detail_url = reverse(
            "participants:detail",
            kwargs={"company_id": self.company.pk, "participant_id": created.pk},
        )
        update_url = reverse(
            "participants:update",
            kwargs={"company_id": self.company.pk, "participant_id": created.pk},
        )
        self.assertRedirects(response, detail_url)

        detail_resp = self.client.get(detail_url)
        self.assertContains(detail_resp, "529.982.247-25")
        self.assertContains(detail_resp, "76997-000")
        self.assertContains(detail_resp, "Cerejeiras")
        self.assertContains(detail_resp, "RO")

        edit_resp = self.client.post(
            update_url,
            data=self._valid_payload(
                name="Produtor Editado",
                notes="Observação editada",
                active=False,
            ),
        )
        self.assertRedirects(edit_resp, detail_url)
        created.refresh_from_db()
        self.assertFalse(created.active)
        self.assertEqual(created.notes, "Observação editada")

        # Default active filter hides inactive; status=inactive and UF/type filters show it
        self.assertNotContains(self.client.get(list_url), "Produtor Editado")
        self.assertContains(
            self.client.get(f"{list_url}?status=inactive&person_type=PF&state_uf=RO&q=529.982"),
            "Produtor Editado",
        )

        # Invalid POST renders focusable error summary
        invalid_resp = self.client.post(create_url, data=self._valid_payload(document="000"))
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertContains(invalid_resp, 'id="participant-error-summary"')

        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(create_url).status_code, 403)
        self.assertEqual(self.client.get(update_url).status_code, 403)

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(update_url).status_code, 404)
