"""Tests for TradingCompany and TradingWarehouse CRUD, quick-create endpoints, and contract sync."""

from __future__ import annotations

from django.urls import reverse

from barter.models import (
    Currency,
    TradingCompany,
    TradingContract,
    TradingWarehouse,
)
from barter.tests.base import BarterViewTestCase


class TradingCompanyAndWarehouseTests(BarterViewTestCase):
    """Verify TradingCompany/TradingWarehouse management and TradingContract field sync."""

    def test_trading_company_and_warehouse_crud_and_contract_sync(self) -> None:
        # 1. List and create Trading via UI views
        list_url = reverse("barter:tradings_list", kwargs={"company_id": self.company.pk})
        self.assertEqual(self.client.get(list_url).status_code, 200)
        create_url = reverse("barter:trading_create", kwargs={"company_id": self.company.pk})
        resp = self.client.post(
            create_url,
            {
                "name": "Amaggi Exportação",
                "cnpj": "77.294.254/0001-94",
                "is_active": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        trading = TradingCompany.objects.get(company=self.company, cnpj="77294254000194")
        detail_url = reverse(
            "barter:trading_detail",
            kwargs={"company_id": self.company.pk, "trading_id": trading.pk},
        )
        self.assertEqual(self.client.get(detail_url).status_code, 200)

        # 2. Add a warehouse on trading_detail
        wh_resp = self.client.post(
            detail_url,
            {
                "action": "create_warehouse",
                "name": "Armazém Vilhena",
                "city": "Vilhena",
                "state": "RO",
                "cda_code": "CDA-RO-01",
                "address": "Rod. BR-364, Km 12",
                "branch_cnpj": "77.294.254/0001-94",
                "state_registration": "123456789",
                "contact_name": "Carlos Originador",
                "contact_phone": "(69) 99999-1234",
                "contact_email": "NFE.VILHENA@AMAGGI.COM.BR",
            },
        )
        self.assertEqual(wh_resp.status_code, 302)
        wh = TradingWarehouse.objects.get(trading_company=trading, name="Armazém Vilhena")
        self.assertEqual(wh.display_location, "Armazém Vilhena (Vilhena/RO)")
        self.assertEqual(wh.contact_name, "Carlos Originador")
        self.assertEqual(wh.contact_phone, "(69) 99999-1234")
        self.assertEqual(wh.contact_email, "nfe.vilhena@amaggi.com.br")
        detail_after = self.client.get(detail_url)
        self.assertContains(detail_after, "Carlos Originador")
        self.assertContains(detail_after, "nfe.vilhena@amaggi.com.br")

        # 3. Quick-create another Trading + Warehouse via AJAX endpoints
        qc_trading_resp = self.client.post(
            reverse("barter:trading_quick_create", kwargs={"company_id": self.company.pk}),
            {"name": "Bunge Alimentos", "cnpj": "84046101000193"},
        )
        self.assertEqual(qc_trading_resp.status_code, 201)
        bunge_id = qc_trading_resp.json()["trading"]["id"]

        qc_wh_resp = self.client.post(
            reverse("barter:warehouse_quick_create", kwargs={"company_id": self.company.pk}),
            {
                "trading_company_id": bunge_id,
                "name": "Unidade Sorriso",
                "city": "Sorriso",
                "state": "MT",
                "address": "Rod. BR-163, Km 745",
                "branch_cnpj": "84046101000193",
                "state_registration": "987654321",
            },
        )
        self.assertEqual(qc_wh_resp.status_code, 201)
        bunge_wh_id = qc_wh_resp.json()["warehouse"]["id"]

        # 4. Creating contract with mismatched warehouse fails validation
        bad_contract_resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "trading_company": trading.pk,
                "warehouse": bunge_wh_id,
                "contract_number": "CCV-MISMATCH-01",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "1000",
                "assigned_to_revenda_kg": "1000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
            },
        )
        self.assertEqual(bad_contract_resp.status_code, 200)
        self.assertContains(bad_contract_resp, "não pertence à trading escolhida")

        # 5. Creating contract selecting trading_company + warehouse auto-fills text fields
        good_resp = self.client.post(
            reverse("barter:contract_create", kwargs={"company_id": self.company.pk}),
            {
                "contract_holder": TradingContract.ContractHolder.PRODUCER,
                "participant": self.participant.pk,
                "trading_company": trading.pk,
                "warehouse": wh.pk,
                "contract_number": "CCV-TRADING-SEL-01",
                "freight_mode": TradingContract.FreightMode.CIF,
                "crop_year": "2026/2027",
                "volume_unit": "sc",
                "total_contract_kg": "1000",
                "assigned_to_revenda_kg": "1000",
                "currency": Currency.BRL,
                "pricing_type": TradingContract.PricingType.FIXED,
                "price_per_bag": "120.00",
            },
        )
        self.assertEqual(good_resp.status_code, 302)
        contract = TradingContract.objects.get(
            company=self.company, contract_number="CCV-TRADING-SEL-01"
        )
        self.assertEqual(contract.trading_company_id, trading.pk)
        self.assertEqual(contract.warehouse_id, wh.pk)
        self.assertEqual(contract.trading_name, "Amaggi Exportação")
        self.assertEqual(contract.trading_cnpj, "77294254000194")
        self.assertEqual(contract.delivery_location, "Armazém Vilhena (Vilhena/RO)")
