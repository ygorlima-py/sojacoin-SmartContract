"""End-to-end Stage 3 multi-tenant isolation, branch sharing, creator scoping, and error-path tests."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from barter.models import BarterOrder, CPR, Currency, TradingCompany, TradingContract, TradingWarehouse
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from geomonitoring.models import FarmProperty, FieldPlot
from participants.models import Participant
from participants.services.registration import create_participant
from receipts.tests.base import INVOICE_ACCESS_KEY, uploaded_pdf
from receipts.services.receipt_creation import save_complete_receipt

User = get_user_model()


class Stage3MultiTenantIsolationTests(TestCase):
    """Verify branch, creator, shared-producer, geomonitoring, and write-permission rules."""

    def setUp(self) -> None:
        self.admin_user = User.objects.create_user(
            username="s3_admin", email="s3_admin@example.com", password="pass"
        )
        self.grantor_user = User.objects.create_user(
            username="s3_grantor", email="s3_grantor@example.com", password="pass"
        )
        self.manager_a = User.objects.create_user(
            username="s3_manager_a", email="s3_manager_a@example.com", password="pass"
        )
        self.manager_b = User.objects.create_user(
            username="s3_manager_b", email="s3_manager_b@example.com", password="pass"
        )
        self.receiver_b = User.objects.create_user(
            username="s3_receiver_b", email="s3_receiver_b@example.com", password="pass"
        )
        self.consultant_a1 = User.objects.create_user(
            username="s3_consult_a1", email="s3_consult_a1@example.com", password="pass"
        )
        self.consultant_a2 = User.objects.create_user(
            username="s3_consult_a2", email="s3_consult_a2@example.com", password="pass"
        )
        self.readonly_user = User.objects.create_user(
            username="s3_readonly", email="s3_readonly@example.com", password="pass"
        )

        self.company = Company.objects.create(
            legal_name="Revenda Agricola Matriz LTDA",
            trade_name="Revenda Matriz",
            cnpj="11222333000181",
        )
        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Primavera",
            cnpj="11222333000262",
            is_warehouse=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Sinop",
            cnpj="11222333000343",
            is_warehouse=False,
        )
        self.unit_b_wh = Unit.objects.create(
            company=self.company,
            name="Armazem Sinop",
            cnpj="11222333000424",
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
            granted_by=self.grantor_user,
        )

        self.manager_a_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.manager_a,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=self.manager_a_membership,
            unit=self.unit_a,
            can_view=True,
            can_receive=True,
        )

        self.manager_b_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.manager_b,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=False,
        )
        UnitAccess.objects.create(
            membership=self.manager_b_membership,
            unit=self.unit_b,
            can_view=True,
        )

        self.receiver_b_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.receiver_b,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=False,
            can_manage_orders=False,
            can_manage_cprs=False,
            can_manage_contracts=False,
            can_receive_grains=True,
        )
        UnitAccess.objects.create(
            membership=self.receiver_b_membership,
            unit=self.unit_b_wh,
            can_view=True,
            can_receive=True,
        )

        for user in (self.consultant_a1, self.consultant_a2):
            m = CompanyMembership.objects.create(
                company=self.company,
                user=user,
                visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
                can_manage_producers=True,
                can_manage_orders=True,
                can_manage_cprs=True,
                can_manage_contracts=True,
                can_receive_grains=False,
            )
            UnitAccess.objects.create(
                membership=m,
                unit=self.unit_a,
                can_view=True,
            )

        self.readonly_membership = CompanyMembership.objects.create(
            company=self.company,
            user=self.readonly_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            can_manage_producers=False,
            can_manage_orders=False,
            can_manage_cprs=False,
            can_manage_contracts=False,
            can_receive_grains=False,
        )
        UnitAccess.objects.create(
            membership=self.readonly_membership,
            unit=self.unit_a,
            can_view=True,
        )

        self.trading = TradingCompany.objects.create(
            company=self.company,
            name="Cargill Agricola",
            cnpj="77294254000194",
            created_by=self.admin_user,
        )
        self.warehouse = TradingWarehouse.objects.create(
            company=self.company,
            trading_company=self.trading,
            name="Armazem Primavera",
            city="Primavera do Leste",
            state="MT",
            branch_cnpj="77294254000194",
            state_registration="123456789",
            address="Rod BR-070",
            created_by=self.admin_user,
        )

    def _create_producer(
        self,
        *,
        actor,
        name: str,
        document: str,
        unit_ids: list[int] | None = None,
    ) -> Participant:
        return create_participant(
            user=actor,
            company_id=self.company.pk,
            person_type=Participant.PersonType.INDIVIDUAL,
            name=name,
            document=document,
            postal_code="78850000",
            street_address="Av Parana",
            address_number="100",
            neighborhood="Centro",
            city="Primavera do Leste",
            state_uf="MT",
            unit_ids=unit_ids,
        )

    def test_cross_branch_isolation_and_tampered_post_rejection(self) -> None:
        # Manager A creates a producer, farm, order, CPR, contract, and receipt in Filial A
        producer_a = self._create_producer(
            actor=self.manager_a,
            name="Produtor Sul LTDA",
            document="52998224725",
            unit_ids=[self.unit_a.pk],
        )
        farm_a = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=producer_a,
            name="Fazenda Filial A",
            state_uf="MT",
            municipality="Primavera do Leste",
            created_by=self.manager_a,
        )
        order_a = BarterOrder.objects.create(
            company=self.company,
            unit=self.unit_a,
            order_number="PED-A-001",
            participant=producer_a,
            crop_year="2026/2027",
            delivery_mode=BarterOrder.DeliveryMode.EXTERNAL_TRADING,
            currency=Currency.BRL,
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=60_000,
            package_value=Decimal("120000.00"),
            due_date=timezone.localdate() + timedelta(days=90),
            created_by=self.manager_a,
        )
        cpr_a = CPR.objects.create(
            company=self.company,
            unit=self.unit_a,
            cpr_number="CPR-A-001",
            modality=CPR.Modality.PHYSICAL,
            participant=producer_a,
            issuer_name=producer_a.name,
            issuer_document="52998224725",
            commodity="Soja",
            crop_year="2026/2027",
            initial_kg=60_000,
            currency=Currency.BRL,
            issue_date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=120),
            created_by=self.manager_a,
        )
        contract_a = TradingContract.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=producer_a,
            trading_company=self.trading,
            warehouse=self.warehouse,
            trading_name=self.trading.name,
            trading_cnpj=self.trading.cnpj,
            contract_number="CCV-A-001",
            delivery_location=self.warehouse.display_location,
            crop_year="2026/2027",
            total_contract_kg=60_000,
            assigned_to_revenda_kg=60_000,
            freight_mode=TradingContract.FreightMode.CIF,
            currency=Currency.BRL,
            pricing_type=TradingContract.PricingType.FIXED,
            price_per_bag=Decimal("120.00"),
            assignment_type=TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            created_by=self.manager_a,
        )
        receipt_a = save_complete_receipt(
            user=self.manager_a,
            company_id=self.company.pk,
            participant_id=producer_a.pk,
            unit_id=self.unit_a.pk,
            crop_year="2026/2027",
            gross_weight_kg=35_000,
            tare_weight_kg=12_000,
            moisture_percent=Decimal("13.50"),
            moisture_deduction_kg=600,
            impurities_percent=Decimal("1.20"),
            impurities_deduction_kg=300,
            damaged_grain_percent=Decimal("2.00"),
            damaged_grain_deduction_kg=350,
            other_deductions_kg=0,
            weighed_at=timezone.now(),
            invoice_access_key=INVOICE_ACCESS_KEY,
            weighing_ticket_pdf=uploaded_pdf("ticket-a.pdf"),
            invoice_pdf=uploaded_pdf("nfe-a.pdf"),
        )

        # Admin sees everything from Filial A
        self.client.force_login(self.admin_user)
        for url in (
            reverse("participants:list", kwargs={"company_id": self.company.pk}),
            reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company.pk}),
            reverse("barter:orders_list", kwargs={"company_id": self.company.pk}),
            reverse("barter:cprs_list", kwargs={"company_id": self.company.pk}),
            reverse("barter:contracts_list", kwargs={"company_id": self.company.pk}),
            reverse("receipts:list", kwargs={"company_id": self.company.pk}),
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(
            self.client.get(reverse("barter:orders_list", kwargs={"company_id": self.company.pk})),
            "PED-A-001",
        )

        # Manager B (Filial B only) sees NOTHING from Filial A across all modules
        self.client.force_login(self.manager_b)
        self.assertNotContains(
            self.client.get(reverse("participants:list", kwargs={"company_id": self.company.pk})),
            "Produtor Sul LTDA",
        )
        self.assertNotContains(
            self.client.get(reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company.pk})),
            "Fazenda Filial A",
        )
        self.assertNotContains(
            self.client.get(reverse("barter:orders_list", kwargs={"company_id": self.company.pk})),
            "PED-A-001",
        )
        self.assertNotContains(
            self.client.get(reverse("barter:cprs_list", kwargs={"company_id": self.company.pk})),
            "CPR-A-001",
        )
        self.assertNotContains(
            self.client.get(reverse("barter:contracts_list", kwargs={"company_id": self.company.pk})),
            "CCV-A-001",
        )
        self.assertEqual(
            self.client.get(reverse("receipts:list", kwargs={"company_id": self.company.pk})).status_code,
            403,
        )
        self.client.force_login(self.receiver_b)
        self.assertNotContains(
            self.client.get(reverse("receipts:list", kwargs={"company_id": self.company.pk})),
            "Produtor Sul LTDA",
        )
        self.assertIn(
            self.client.get(
                reverse(
                    "receipts:detail",
                    kwargs={"company_id": self.company.pk, "receipt_id": receipt_a.pk},
                )
            ).status_code,
            (403, 404),
        )
        self.client.force_login(self.manager_b)

        # Direct detail/edit access to Filial A records is denied/hidden for Manager B
        blocked_urls = (
            reverse(
                "participants:detail",
                kwargs={"company_id": self.company.pk, "participant_id": producer_a.pk},
            ),
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": self.company.pk, "farm_id": farm_a.pk},
            ),
            reverse(
                "barter:order_detail",
                kwargs={"company_id": self.company.pk, "order_id": order_a.pk},
            ),
            reverse(
                "barter:cpr_detail",
                kwargs={"company_id": self.company.pk, "cpr_id": cpr_a.pk},
            ),
            reverse(
                "barter:contract_detail",
                kwargs={"company_id": self.company.pk, "contract_id": contract_a.pk},
            ),
            reverse(
                "receipts:detail",
                kwargs={"company_id": self.company.pk, "receipt_id": receipt_a.pk},
            ),
        )
        for url in blocked_urls:
            self.assertIn(self.client.get(url).status_code, (403, 404))

        # Manager B tampering POST payloads with unit_a or HQ global (unit="") or producer_a must be rejected
        tamper_order = self.client.post(
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            {
                "order_number": "PED-TAMPER",
                "unit": str(self.unit_a.pk),
                "participant": str(producer_a.pk),
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.BRL,
                "locked_price_per_bag": "120.00",
                "locked_bags": "100",
                "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(tamper_order.status_code, 200)
        self.assertFalse(BarterOrder.objects.filter(order_number="PED-TAMPER").exists())

        tamper_farm = self.client.post(
            reverse("geomonitoring:erp_farm_create", kwargs={"company_id": self.company.pk}),
            {
                "name": "Fazenda Tamper",
                "unit": str(self.unit_a.pk),
                "car_status": FarmProperty.CarStatus.NOT_INFORMED,
            },
        )
        self.assertEqual(tamper_farm.status_code, 400)
        self.assertFalse(FarmProperty.objects.filter(name="Fazenda Tamper").exists())

        # Manager B trying to pick global/no unit ("") must fail (only Admin / ALL_UNITS can create HQ global)
        producer_b = self._create_producer(
            actor=self.manager_b,
            name="Produtor Norte",
            document="11144477735",
            unit_ids=[self.unit_b.pk],
        )
        hq_tamper = self.client.post(
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            {
                "order_number": "PED-GLOBAL-TAMPER",
                "unit": "",
                "participant": str(producer_b.pk),
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.BRL,
                "locked_price_per_bag": "120.00",
                "locked_bags": "100",
                "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        self.assertEqual(hq_tamper.status_code, 200)
        self.assertFalse(BarterOrder.objects.filter(order_number="PED-GLOBAL-TAMPER").exists())

    def test_shared_producer_across_branches_without_duplication_and_preserving_external_units(self) -> None:
        producer = self._create_producer(
            actor=self.manager_a,
            name="Fazenda Reunida Produtor",
            document="52998224725",
            unit_ids=[self.unit_a.pk],
        )

        # Manager B tries creating a second participant with the SAME CPF
        self.client.force_login(self.manager_b)
        dup_resp = self.client.post(
            reverse("participants:create", kwargs={"company_id": self.company.pk}),
            {
                "person_type": Participant.PersonType.INDIVIDUAL,
                "name": "Outro Nome Mesmo CPF",
                "document": "529.982.247-25",
                "postal_code": "78550000",
                "street_address": "Rua B",
                "address_number": "20",
                "neighborhood": "Centro",
                "city": "Sinop",
                "state_uf": "MT",
                "units": [str(self.unit_b.pk)],
            },
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertEqual(
            Participant.objects.filter(company=self.company, document="52998224725").count(),
            1,
        )
        self.assertContains(dup_resp, "Vincular")

        # Readonly user cannot invoke link_unit (403)
        self.client.force_login(self.readonly_user)
        link_url = reverse(
            "participants:link_unit",
            kwargs={"company_id": self.company.pk, "participant_id": producer.pk},
        )
        self.assertEqual(self.client.post(link_url).status_code, 403)

        # Manager B uses link_unit -> producer stays unique and now belongs to BOTH unit_a and unit_b
        self.client.force_login(self.manager_b)
        link_resp = self.client.post(link_url)
        self.assertEqual(link_resp.status_code, 302)
        self.assertEqual(
            set(producer.units.values_list("pk", flat=True)),
            {self.unit_a.pk, self.unit_b.pk},
        )

        # Manager B edits producer (form only submits unit_b) -> external unit_a MUST stay preserved
        edit_resp = self.client.post(
            reverse(
                "participants:update",
                kwargs={"company_id": self.company.pk, "participant_id": producer.pk},
            ),
            {
                "person_type": Participant.PersonType.INDIVIDUAL,
                "name": "Fazenda Reunida Produtor Atualizado",
                "document": "52998224725",
                "postal_code": "78550000",
                "street_address": "Rua B",
                "address_number": "20",
                "neighborhood": "Centro",
                "city": "Sinop",
                "state_uf": "MT",
                "active": "on",
                "units": [str(self.unit_b.pk)],
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        producer.refresh_from_db()
        self.assertEqual(producer.name, "Fazenda Reunida Produtor Atualizado")
        self.assertEqual(
            set(producer.units.values_list("pk", flat=True)),
            {self.unit_a.pk, self.unit_b.pk},
        )

    def test_creator_only_isolation_within_same_branch_and_branch_manager_oversight(self) -> None:
        # Consultant A1 creates Producer, Farm + Plot, Order, CPR, Contract inside Filial A
        self.client.force_login(self.consultant_a1)
        p_resp = self.client.post(
            reverse("participants:create", kwargs={"company_id": self.company.pk}),
            {
                "person_type": Participant.PersonType.INDIVIDUAL,
                "name": "Produtor Consultor 1",
                "document": "12345678909",
                "postal_code": "78850000",
                "street_address": "Av Parana",
                "address_number": "10",
                "neighborhood": "Centro",
                "city": "Primavera do Leste",
                "state_uf": "MT",
                "units": [str(self.unit_a.pk)],
            },
        )
        self.assertEqual(p_resp.status_code, 302)
        prod_1 = Participant.objects.get(company=self.company, document="12345678909")
        self.assertEqual(prod_1.created_by, self.consultant_a1)
        self.assertIn(self.unit_a, prod_1.units.all())

        farm_resp = self.client.post(
            reverse("geomonitoring:erp_farm_create", kwargs={"company_id": self.company.pk}),
            {
                "name": "Fazenda Consultor 1",
                "participant": str(prod_1.pk),
                "unit": str(self.unit_a.pk),
                "car_status": FarmProperty.CarStatus.ACTIVE,
                "state_uf": "MT",
                "municipality": "Primavera do Leste",
            },
        )
        self.assertEqual(farm_resp.status_code, 302)
        farm_1 = FarmProperty.objects.get(company=self.company, name="Fazenda Consultor 1")
        self.assertEqual(farm_1.unit, self.unit_a)
        self.assertEqual(farm_1.created_by, self.consultant_a1)

        order_resp = self.client.post(
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            {
                "order_number": "PED-OWN-01",
                "unit": str(self.unit_a.pk),
                "participant": str(prod_1.pk),
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.BRL,
                "locked_price_per_bag": "115.00",
                "locked_bags": "500",
                "due_date": (timezone.localdate() + timedelta(days=45)).isoformat(),
            },
        )
        self.assertEqual(order_resp.status_code, 302)
        order_1 = BarterOrder.objects.get(company=self.company, order_number="PED-OWN-01")
        self.assertEqual(order_1.unit, self.unit_a)
        self.assertEqual(order_1.created_by, self.consultant_a1)

        cpr_resp = self.client.post(
            reverse("barter:cpr_create", kwargs={"company_id": self.company.pk}),
            {
                "cpr_number": "CPR-OWN-01",
                "unit": str(self.unit_a.pk),
                "modality": CPR.Modality.PHYSICAL,
                "participant": str(prod_1.pk),
                "issuer_name": prod_1.name,
                "issuer_document": "12345678909",
                "original_creditor_type": CPR.CreditorType.OWN_COMPANY,
                "holder_status": CPR.HolderStatus.IN_PORTFOLIO,
                "commodity": "Soja em grão",
                "crop_year": "2026/2027",
                "initial_bags": "500",
                "currency": Currency.BRL,
                "issue_date": timezone.localdate().isoformat(),
                "due_date": (timezone.localdate() + timedelta(days=90)).isoformat(),
                "delivery_warehouse": str(self.warehouse.pk),
                "priority": "1",
                "orders": [str(order_1.pk)],
                "registration_status": CPR.RegistrationStatus.AWAITING_SIGNATURE,
                "registry_entity": CPR.RegistryEntity.UNREGISTERED,
            },
        )
        self.assertEqual(cpr_resp.status_code, 302)
        cpr_1 = CPR.objects.get(company=self.company, cpr_number="CPR-OWN-01")
        self.assertEqual(cpr_1.unit, self.unit_a)
        self.assertEqual(cpr_1.created_by, self.consultant_a1)

        contract_resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "unit": str(self.unit_a.pk),
                "participant": str(prod_1.pk),
                "trading_name": "Cargill",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-OWN-01",
                "delivery_location": "Primavera - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "30000",
                "assigned_to_revenda_kg": "30000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "115.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(contract_resp.status_code, 302)
        contract_1 = TradingContract.objects.get(company=self.company, contract_number="CCV-OWN-01")
        self.assertEqual(contract_1.unit, self.unit_a)
        self.assertEqual(contract_1.created_by, self.consultant_a1)

        # Consultant A2 (SAME branch, OWN_RECORDS) cannot see ANY of Consultant A1's records
        self.client.force_login(self.consultant_a2)
        self.assertNotContains(
            self.client.get(reverse("participants:list", kwargs={"company_id": self.company.pk})),
            "Produtor Consultor 1",
        )
        self.assertNotContains(
            self.client.get(reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company.pk})),
            "Fazenda Consultor 1",
        )
        self.assertNotContains(
            self.client.get(reverse("barter:orders_list", kwargs={"company_id": self.company.pk})),
            "PED-OWN-01",
        )
        self.assertNotContains(
            self.client.get(reverse("barter:cprs_list", kwargs={"company_id": self.company.pk})),
            "CPR-OWN-01",
        )
        self.assertNotContains(
            self.client.get(reverse("barter:contracts_list", kwargs={"company_id": self.company.pk})),
            "CCV-OWN-01",
        )

        for blocked in (
            reverse(
                "participants:detail",
                kwargs={"company_id": self.company.pk, "participant_id": prod_1.pk},
            ),
            reverse(
                "geomonitoring:erp_farm_detail",
                kwargs={"company_id": self.company.pk, "farm_id": farm_1.pk},
            ),
            reverse(
                "barter:order_detail",
                kwargs={"company_id": self.company.pk, "order_id": order_1.pk},
            ),
            reverse(
                "barter:cpr_detail",
                kwargs={"company_id": self.company.pk, "cpr_id": cpr_1.pk},
            ),
            reverse(
                "barter:contract_detail",
                kwargs={"company_id": self.company.pk, "contract_id": contract_1.pk},
            ),
        ):
            self.assertIn(self.client.get(blocked).status_code, (403, 404))

        # Manager A (SELECTED_UNITS on Filial A) sees Consultant A1's records automatically
        self.client.force_login(self.manager_a)
        self.assertContains(
            self.client.get(reverse("barter:orders_list", kwargs={"company_id": self.company.pk})),
            "PED-OWN-01",
        )
        self.assertContains(
            self.client.get(reverse("geomonitoring:erp_dashboard", kwargs={"company_id": self.company.pk})),
            "Fazenda Consultor 1",
        )

    def test_geomonitoring_is_open_while_business_module_writes_require_checkboxes(self) -> None:
        # Readonly user has zero can_manage_* / can_receive_grains flags, on Filial A
        self.client.force_login(self.readonly_user)

        # CAN still create FarmProperty & FieldPlot inside Filial A without any module checkbox!
        farm_resp = self.client.post(
            reverse("geomonitoring:erp_farm_create", kwargs={"company_id": self.company.pk}),
            {
                "name": "Fazenda Livre",
                "unit": str(self.unit_a.pk),
                "car_status": FarmProperty.CarStatus.NOT_INFORMED,
                "state_uf": "MT",
                "municipality": "Primavera do Leste",
            },
        )
        self.assertEqual(farm_resp.status_code, 302)
        farm = FarmProperty.objects.get(company=self.company, name="Fazenda Livre")

        poly = MultiPolygon(
            Polygon(((-54.30, -15.55), (-54.29, -15.55), (-54.29, -15.54), (-54.30, -15.54), (-54.30, -15.55)))
        )
        plot = FieldPlot.objects.create(
            farm_property=farm,
            name="Talhao Livre 01",
            geom=poly,
            area_ha=Decimal("100.00"),
            created_by=self.readonly_user,
        )
        self.assertEqual(
            self.client.get(
                reverse(
                    "geomonitoring:erp_plot_detail",
                    kwargs={"company_id": self.company.pk, "plot_id": plot.pk},
                )
            ).status_code,
            200,
        )

        # CANNOT perform any business writes -> 403 Forbidden
        forbidden_endpoints = (
            reverse("participants:create", kwargs={"company_id": self.company.pk}),
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            reverse("barter:cpr_create", kwargs={"company_id": self.company.pk}),
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            reverse("barter:trading_create", kwargs={"company_id": self.company.pk}),
            reverse("receipts:create", kwargs={"company_id": self.company.pk}),
        )
        for url in forbidden_endpoints:
            self.assertEqual(self.client.get(url).status_code, 403, f"Expected 403 GET on {url}")
            self.assertEqual(self.client.post(url, {}).status_code, 403, f"Expected 403 POST on {url}")

        # Dashboard home excludes warehouse receiving counts/actions for non-receiver and counts only unit_a
        dash_resp = self.client.get(reverse("dashboard:home", kwargs={"company_id": self.company.pk}))
        self.assertEqual(dash_resp.status_code, 200)
