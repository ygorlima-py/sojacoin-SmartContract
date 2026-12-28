"""Tests for TradingContract pricing, currency/PTAX, revenda ownership, and lifecycle."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from barter.models import (
    BarterOrder,
    Currency,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
)
from barter.tests.base import BarterViewTestCase
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotLandUseHistory,
)
from participants.models import Participant


class TradingContractTests(BarterViewTestCase):
    """Verify TradingContract creation, pricing formulas, EUDR compliance display, and lifecycle."""

    def test_usd_barter_order_contract_ptax_and_mismatch_alert(self) -> None:
        # Create a USD BarterOrder
        resp = self.client.post(
            reverse("barter:order_create", kwargs={"company_id": self.company.pk}),
            {
                "order_number": "PED-USD-01",
                "participant": self.participant.pk,
                "crop_year": "2026/2027",
                "delivery_mode": BarterOrder.DeliveryMode.EXTERNAL_TRADING,
                "currency": Currency.USD,
                "locked_price_per_bag": "22.50",
                "locked_bags": "1000",
                "due_date": (timezone.localdate() + timedelta(days=60)).isoformat(),
            },
        )
        self.assertEqual(resp.status_code, 302)
        usd_order = BarterOrder.objects.get(company=self.company, order_number="PED-USD-01")
        self.assertEqual(usd_order.currency, Currency.USD)
        self.assertEqual(usd_order.package_value, Decimal("22500.00"))

        # Create a BRL BarterOrder to test mismatch alert & separated KPIs
        brl_order = self.create_order(
            order_number="PED-BRL-01",
            crop_year="2025/2026",
            currency=Currency.BRL,
            locked_kg=30_000,
        )

        orders_resp = self.client.get(
            reverse("barter:orders_list", kwargs={"company_id": self.company.pk})
        )
        self.assertEqual(orders_resp.status_code, 200)
        self.assertContains(orders_resp, "US$ 22500")
        self.assertContains(orders_resp, "R$ 60000")

        usd_detail_resp = self.client.get(
            reverse("barter:order_detail", kwargs={"company_id": self.company.pk, "order_id": usd_order.pk})
        )
        self.assertEqual(usd_detail_resp.status_code, 200)
        self.assertContains(usd_detail_resp, "Valor do pedido")
        self.assertContains(usd_detail_resp, "US$ 22.500,00")

        brl_detail_resp = self.client.get(
            reverse("barter:order_detail", kwargs={"company_id": self.company.pk, "order_id": brl_order.pk})
        )
        self.assertEqual(brl_detail_resp.status_code, 200)
        self.assertContains(brl_detail_resp, "R$ 60.000,00")

        # Create a USD TradingContract
        resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-USD-01",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "90000",
                "assigned_to_revenda_kg": "90000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "22.50",
                "ptax_rule": "PTAX venda D-1",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        usd_contract = TradingContract.objects.get(company=self.company, contract_number="CCV-USD-01")
        self.assertEqual(usd_contract.ptax_rule, "PTAX venda D-1")
        contract_detail_url = resp["Location"]

        # Allocate BRL order to USD contract -> should show currency mismatch warning
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "allocate_order",
                    "barter_order": brl_order.pk,
                    "allocated_kg": "30000",
                },
            ).status_code,
            302,
        )
        detail_resp = self.client.get(contract_detail_url)
        self.assertContains(detail_resp, "descasamento de moeda")
        self.assertContains(detail_resp, "Regra PTAX: PTAX venda D-1")

        # Record settlement in BRL with PTAX
        self.assertEqual(
            self.client.post(
                contract_detail_url,
                {
                    "action": "record_settlement",
                    "settled_at": timezone.localdate().isoformat(),
                    "settled_kg": "30000",
                    "net_received_brl": "61875.00",
                    "ptax_rate": "5.5000",
                },
            ).status_code,
            302,
        )
        detail_resp = self.client.get(contract_detail_url)
        self.assertContains(detail_resp, "PTAX: 5,5000")

        # Verify custom "other" PTAX rule on fixed USD contract and clearing on BRL
        bad_other = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-USD-OTHER-BAD",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "22.50",
                "ptax_rule": "other",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(bad_other.status_code, 200)
        self.assertContains(bad_other, "Descreva a regra PTAX.")

        ok_other = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-USD-OTHER-OK",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "22.50",
                "ptax_rule": "other",
                "ptax_other": "PTAX compra fechamento D-2",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(ok_other.status_code, 302)
        custom_contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-USD-OTHER-OK"
        )
        self.assertEqual(custom_contract.ptax_rule, "PTAX compra fechamento D-2")

        ok_brl = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-BRL-NO-PTAX",
                "delivery_location": "Sorriso - MT",
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "freight_mode": TradingContract.FreightMode.CIF,
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
                "ptax_rule": "PTAX venda D-1",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(ok_brl.status_code, 302)
        brl_contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-BRL-NO-PTAX"
        )
        self.assertEqual(brl_contract.ptax_rule, "")

    def test_formula_pricing_fob_and_delivery_window_validation(self) -> None:
        # Missing fixing_party / formula notes must fail ValidationError on model
        with self.assertRaises(ValidationError):
            TradingContract.objects.create(
                company=self.company,
                participant=self.participant,
                trading_name="Bunge",
                trading_cnpj="84046101000193",
                contract_number="CCV-FORM-BAD",
                delivery_location="Fazenda Origem - MT",
                freight_mode=TradingContract.FreightMode.FOB,
                crop_year="2025/2026",
                total_contract_kg=60_000,
                assigned_to_revenda_kg=60_000,
                currency=Currency.USD,
                pricing_type=TradingContract.PricingType.FORMULA,
                created_by=self.user,
            )

        # Invalid delivery window (end < start) must fail
        with self.assertRaises(ValidationError):
            TradingContract.objects.create(
                company=self.company,
                participant=self.participant,
                trading_name="Bunge",
                trading_cnpj="84046101000193",
                contract_number="CCV-WIN-BAD",
                delivery_location="Fazenda Origem - MT",
                freight_mode=TradingContract.FreightMode.FOB,
                delivery_start_date=timezone.localdate() + timedelta(days=20),
                delivery_end_date=timezone.localdate() + timedelta(days=10),
                crop_year="2025/2026",
                total_contract_kg=60_000,
                assigned_to_revenda_kg=60_000,
                currency=Currency.USD,
                pricing_type=TradingContract.PricingType.FORMULA,
                pricing_formula_notes="CBOT + prêmio Paranaguá, PTAX D-1",
                created_by=self.user,
            )

        # Valid FORMULA + FOB + delivery window via POST without price_per_bag
        resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Bunge",
                "trading_cnpj": "84046101000193",
                "contract_number": "CCV-FORM-01",
                "delivery_location": "Fazenda Origem - MT",
                "freight_mode": TradingContract.FreightMode.FOB,
                "delivery_start_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "delivery_end_date": (timezone.localdate() + timedelta(days=40)).isoformat(),
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "currency": Currency.USD,
                "pricing_type": TradingContract.PricingType.FORMULA,
                "fixing_deadline": (timezone.localdate() + timedelta(days=30)).isoformat(),
                "pricing_formula_template": TradingContract.FormulaTemplate.CBOT_PREMIUM,
                "formula_cbot_month": "Jul (N)",
                "formula_cbot_year": str(timezone.localdate().year + 1),
                "formula_port": "Paranaguá (PR)",
                "formula_premium_value": "-0.20",
                "formula_premium_unit": "US$/bu",
                "formula_freight_unit": "R$/t",
                "formula_freight_value": "280.00",
                "formula_ptax_rule": "PTAX venda D-1",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        detail_resp = self.client.get(resp["Location"])
        self.assertEqual(detail_resp.status_code, 200)
        expected_year = timezone.localdate().year + 1
        self.assertContains(detail_resp, "FOB")
        self.assertContains(detail_resp, "A fixar")
        self.assertContains(detail_resp, f"CBOT Jul (N)/{expected_year}")
        contract = TradingContract.objects.get(company=self.company, contract_number="CCV-FORM-01")
        self.assertEqual(contract.pricing_formula_template, TradingContract.FormulaTemplate.CBOT_PREMIUM)
        self.assertEqual(contract.pricing_formula_params["cbot_month"], "Jul (N)")
        self.assertEqual(contract.pricing_formula_params["cbot_year"], str(expected_year))
        self.assertEqual(contract.pricing_formula_params["freight_unit"], "R$/t")

        # Also verify OTHER custom formula via POST
        resp_other = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Cofco",
                "trading_cnpj": "06315338000171",
                "contract_number": "CCV-OTHER-01",
                "delivery_location": "Sinop - MT",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "total_contract_kg": "60000",
                "assigned_to_revenda_kg": "60000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FORMULA,
                "pricing_formula_template": TradingContract.FormulaTemplate.OTHER,
                "pricing_formula_notes": "Preço mínimo R$ 110/sc + participação de 50% acima de R$ 120/sc",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp_other.status_code, 302)

    def test_contract_volume_unit_sacas_conversion(self) -> None:
        resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "participant": self.participant.pk,
                "trading_name": "Cargill",
                "trading_cnpj": "60498706000157",
                "contract_number": "CCV-SACAS-01",
                "delivery_location": "Sorriso - MT",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "1000",
                "assigned_to_revenda_kg": "500.50",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(resp.status_code, 302)
        contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-SACAS-01"
        )
        self.assertEqual(contract.total_contract_kg, 60_000)
        self.assertEqual(contract.assigned_to_revenda_kg, 30_030)

    def test_revenda_owned_contract_multi_producer_origin_compliance_and_order_sale(self) -> None:
        producer_b = Participant.objects.create(
            company=self.company,
            name="Produtor B",
            wallet_address="0x" + "66" * 20,
            created_by=self.user,
        )
        farm1 = FarmProperty.objects.create(
            created_by=self.user,
            company=self.company,
            participant=self.participant,
            name="Fazenda Santa Maria",
            state_registration="123456789",
            car_code="MT-5107925-AAAA1111",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sorriso",
            state_uf="MT",
        )
        farm2 = FarmProperty.objects.create(
            created_by=self.user,
            company=self.company,
            participant=producer_b,
            name="Fazenda Esperança",
            state_registration="987654321",
            car_code="MT-5107925-BBBB2222",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sinop",
            state_uf="MT",
        )
        poly = Polygon(
            ((-55.7, -12.5), (-55.69, -12.5), (-55.69, -12.49), (-55.7, -12.49), (-55.7, -12.5))
        )
        mpoly = MultiPolygon(poly)
        plot1 = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm1,
            name="Talhão 01",
            geom=mpoly,
        )
        PlotLandUseHistory.objects.create(
            field_plot=plot1,
            year=2023,
            total_area_ha=Decimal("100.0000"),
            native_veg_ha=Decimal("3.9000"),
            native_veg_pct=Decimal("3.90"),
            agriculture_pct=Decimal("96.10"),
            native_veg_pct_2020=Decimal("10.00"),
            post_2020_native_veg_loss_pct=Decimal("6.10"),
            eudr_conversion_alert=True,
        )
        ComplianceCheck.objects.create(
            field_plot=plot1,
            checked_by=self.user,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=mpoly,
            checked_area_ha=Decimal("100.0000"),
            status=ComplianceCheck.Status.WARNING,
            prodes_overlap_ha=Decimal("1.5000"),
            car_overlap_ha=Decimal("100.0000"),
            details_json={
                "hits": [
                    {
                        "layer": "car",
                        "external_id": "MT-5107925-AAAA1111",
                        "overlap_ha": "98.5000",
                    },
                    {
                        "layer": "car",
                        "external_id": "MT-5107925-VIZINHO",
                        "overlap_ha": "1.5000",
                    },
                ]
            },
        )

        order1 = self.create_order(
            order_number="PED-REV-01",
            farm_property=farm1,
            status=BarterOrder.Status.ACTIVE,
        )
        order2 = self.create_order(
            order_number="PED-REV-02",
            participant=producer_b,
            farm_property=farm2,
            status=BarterOrder.Status.ACTIVE,
        )

        create_url = reverse("barter:contract_create", kwargs={"company_id": self.company.pk})
        resp = self.client.post(
            create_url,
            {
                "contract_holder": TradingContract.ContractHolder.REVENDA,
                "origin_farms": [farm1.pk],
                "trading_name": "Amaggi",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-REV-01",
                "delivery_location": "Sorriso - MT",
                "freight_mode": TradingContract.FreightMode.CIF_REVENDA,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "2000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
            },
        )
        self.assertEqual(resp.status_code, 302)
        contract = TradingContract.objects.get(company=self.company, contract_number="CCV-REV-01")
        self.assertEqual(contract.contract_holder, TradingContract.ContractHolder.REVENDA)
        self.assertIsNone(contract.participant)
        self.assertEqual(contract.total_contract_kg, 120_000)
        self.assertEqual(contract.assigned_to_revenda_kg, 120_000)
        self.assertEqual(contract.assignment_type, "")
        self.assertIn(farm1, contract.origin_farms.all())

        detail_url = resp["Location"]
        for ord_obj in (order1, order2):
            self.assertEqual(
                self.client.post(
                    detail_url,
                    {
                        "action": "allocate_order",
                        "barter_order": ord_obj.pk,
                        "allocated_kg": "60000",
                    },
                ).status_code,
                302,
            )

        # Register delivery for Revenda-owned contract with farm + optional NF-e number and PDF
        nfe_doc = SimpleUploadedFile(
            "nfe-revenda.pdf", b"%PDF-1.4\n%nfe\n", content_type="application/pdf"
        )
        self.assertEqual(
            self.client.post(
                detail_url,
                {
                    "action": "record_delivery",
                    "farm_property": farm2.pk,
                    "romaneio_number": "ROM-REV-01",
                    "delivered_at": timezone.now().strftime("%Y-%m-%dT%H:%M"),
                    "delivered_bags": "500",
                    "nfe_number": "2001",
                    "nfe_document": nfe_doc,
                },
            ).status_code,
            302,
        )
        delivery = TradingDelivery.objects.get(trading_contract=contract, romaneio_number="ROM-REV-01")
        self.assertEqual(delivery.farm_property_id, farm2.pk)
        self.assertEqual(delivery.net_weight_kg, 30_000)
        self.assertEqual(delivery.nfe_number, "2001")

        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'id="delivery-nfe-dropzone"')
        self.assertContains(detail_resp, "Fazenda Santa Maria")
        self.assertContains(detail_resp, "Fazenda Esperança")
        self.assertContains(detail_resp, "MT-5107925-AAAA1111")
        self.assertContains(detail_resp, "MT-5107925-VIZINHO")
        self.assertContains(detail_resp, "MT-5107925-BBBB2222")
        self.assertContains(detail_resp, "Observação EUDR (MapBiomas pós-2020):")
        self.assertContains(detail_resp, "EUDR -6,1%")
        self.assertContains(detail_resp, "NF 2001")
        nfe_doc_url = reverse(
            "barter:contract_delivery_document",
            kwargs={
                "company_id": self.company.pk,
                "contract_id": contract.pk,
                "delivery_id": delivery.pk,
                "doc_kind": "nfe",
            },
        )
        self.assertContains(detail_resp, nfe_doc_url)
        self.assertEqual(self.client.get(nfe_doc_url).status_code, 200)

    def test_contract_update_and_cancel_views(self) -> None:
        farm = FarmProperty.objects.create(
            company=self.company,
            participant=self.participant,
            name="Fazenda Contrato Edit",
            car_code="RO-5100001-EDIT1111",
            created_by=self.user,
        )
        order = self.create_order(
            order_number="PED-CONTRACT-EDIT-01",
            due_date=timezone.localdate() + timedelta(days=30),
        )
        contract = self.create_contract(
            contract_number="CCV-EDIT-01",
            total_contract_kg=120_000,
        )
        contract.origin_farms.add(farm)

        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        edit_url = reverse(
            "barter:contract_edit",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        cancel_url = reverse(
            "barter:contract_cancel",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )

        # Open unallocated contract shows Editar contrato, Cancelar contrato, and modal
        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, edit_url)
        self.assertContains(detail_resp, "Editar contrato")
        self.assertContains(detail_resp, 'id="open-cancel-contract-modal-btn"')
        self.assertContains(detail_resp, 'id="cancel-contract-modal"')
        self.assertContains(
            detail_resp, "Tem certeza que deseja cancelar este contrato?"
        )
        self.assertContains(detail_resp, cancel_url)
        self.assertNotContains(detail_resp, "Contrato liquidado")

        # Edit GET prefills bags and preserves origin_farms checked
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Editar Contrato CCV-EDIT-01")
        self.assertEqual(
            edit_get.context["form"].initial["total_contract_kg"], Decimal("2000.00")
        )
        self.assertIn(farm.pk, edit_get.context["selected_origin_farm_ids"])

        # Cross-company access blocked
        other_edit_url = reverse(
            "barter:contract_edit",
            kwargs={"company_id": self.other_company.pk, "contract_id": contract.pk},
        )
        other_cancel_url = reverse(
            "barter:contract_cancel",
            kwargs={"company_id": self.other_company.pk, "contract_id": contract.pk},
        )
        self.assertIn(self.client.get(other_edit_url).status_code, (403, 404))
        self.assertIn(self.client.post(other_cancel_url).status_code, (403, 404))

        # Edit POST updates contract fields (entered in sc)
        edit_post = self.client.post(
            edit_url,
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "origin_farms": [farm.pk],
                "trading_name": "Amaggi Exportações",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-EDIT-01-REV",
                "delivery_location": "Vilhena - RO",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "2500",
                "assigned_to_revenda_kg": "2000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertRedirects(edit_post, detail_url)
        contract.refresh_from_db()
        self.assertEqual(contract.contract_number, "CCV-EDIT-01-REV")
        self.assertEqual(contract.delivery_location, "Vilhena - RO")
        self.assertEqual(contract.total_contract_kg, 150_000)
        self.assertEqual(contract.assigned_to_revenda_kg, 120_000)
        self.assertEqual(contract.price_per_bag, Decimal("125.00"))
        self.assertEqual(list(contract.origin_farms.values_list("pk", flat=True)), [farm.pk])

        # With allocation, cannot shrink assigned_to_revenda_kg below allocated or cancel
        alloc = TradingContractAllocation.objects.create(
            trading_contract=contract,
            barter_order=order,
            allocated_kg=60_000,
        )
        shrink_post = self.client.post(
            edit_url,
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "trading_name": "Amaggi Exportações",
                "trading_cnpj": "77294254000194",
                "contract_number": "CCV-EDIT-01-REV",
                "delivery_location": "Vilhena - RO",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "2500",
                "assigned_to_revenda_kg": "500",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "125.00",
                "assignment_type": TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
            },
        )
        self.assertEqual(shrink_post.status_code, 200)
        self.assertIn(
            "assigned_to_revenda_kg", shrink_post.context["form"].errors
        )

        self.assertRedirects(self.client.post(cancel_url), detail_url)
        contract.refresh_from_db()
        self.assertEqual(contract.status, TradingContract.Status.ACTIVE)

        # Remove allocation -> contract can now be canceled preserving record
        alloc.delete()
        self.assertRedirects(self.client.post(cancel_url), detail_url)
        contract.refresh_from_db()
        self.assertEqual(contract.status, TradingContract.Status.CANCELED)

        # Canceled contract hides edit/cancel actions and blocks direct edit URL
        canceled_detail = self.client.get(detail_url)
        self.assertNotContains(canceled_detail, 'id="open-cancel-contract-modal-btn"')
        self.assertNotContains(canceled_detail, "Editar contrato")
        self.assertNotContains(canceled_detail, "Contrato liquidado")
        self.assertRedirects(self.client.get(edit_url), detail_url)

    def test_settled_contract_shows_liquidated_badge_in_header(self) -> None:
        contract = self.create_contract(
            contract_number="CCV-SETTLED-01",
            total_contract_kg=120_000,
            settled_financial_kg=120_000,
            status=TradingContract.Status.SETTLED,
        )
        detail_url = reverse(
            "barter:contract_detail",
            kwargs={"company_id": self.company.pk, "contract_id": contract.pk},
        )
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Contrato liquidado")

        list_url = reverse("barter:contracts_list", kwargs={"company_id": self.company.pk})
        list_resp = self.client.get(list_url)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "bg-[#E9F2EC] text-[#1E6B3C]")
