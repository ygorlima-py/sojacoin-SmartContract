"""Shared base classes and fixtures for the barter test suite."""

from __future__ import annotations

import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from barter.models import BarterOrder, Currency, TradingContract
from companies.models import Company, CompanyMembership, Unit
from participants.models import Participant


class _IsolatedMediaMixin:
    """Provide an isolated temporary MEDIA_ROOT per test case."""

    def _enable_isolated_media(self) -> None:
        self.media_directory = tempfile.TemporaryDirectory()
        self.media_override = override_settings(
            MEDIA_ROOT=Path(self.media_directory.name)
        )
        self.media_override.enable()
        self.addCleanup(self.media_directory.cleanup)
        self.addCleanup(self.media_override.disable)


class BarterWorkflowTestCase(_IsolatedMediaMixin, TestCase):
    """Base fixtures for barter domain workflow and service tests."""

    def setUp(self) -> None:
        super().setUp()
        self._enable_isolated_media()

        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="barter-operator",
            password="test-password",
        )
        self.company = Company.objects.create(
            legal_name="Revenda Agro MT Ltda",
            cnpj="11444777000323",
        )
        self.other_company = Company.objects.create(
            legal_name="Outra Revenda RO Ltda",
            cnpj="11444777000404",
        )
        self.unit = Unit.objects.create(
            company=self.company,
            name="Armazém Sorriso",
            code="SOR-01",
            cnpj="11444777000595",
            is_warehouse=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Fazenda Boa Esperança",
            wallet_address="0x" + "22" * 20,
            created_by=self.user,
        )
        self.other_participant = Participant.objects.create(
            company=self.other_company,
            name="Outro Produtor",
            wallet_address="0x" + "33" * 20,
            created_by=self.user,
        )

    def _create_order(
        self,
        *,
        order_number: str = "PED-001",
        locked_kg: int = 60_000,
        delivery_mode: str = BarterOrder.DeliveryMode.EXTERNAL_TRADING,
        delivery_unit: Unit | None = None,
        due_date: date | None = None,
    ) -> BarterOrder:
        return BarterOrder.objects.create(
            company=self.company,
            participant=self.participant,
            order_number=order_number,
            crop_year="2025/2026",
            package_description="Pacote defensivos + fertilizantes",
            package_value=Decimal("120000.00"),
            locked_price_per_bag=Decimal("120.00"),
            locked_kg=locked_kg,
            delivery_mode=delivery_mode,
            delivery_unit=delivery_unit,
            due_date=due_date or (timezone.localdate() + timedelta(days=90)),
            created_by=self.user,
        )


class BarterViewTestCase(_IsolatedMediaMixin, TestCase):
    """Base fixtures for company-scoped barter UI and view tests (no Units required)."""

    def setUp(self) -> None:
        super().setUp()
        self._enable_isolated_media()

        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="barter-ui-user",
            password="test-password",
        )
        # Company intentionally has NO Units to verify triangular barter access.
        self.company = Company.objects.create(
            legal_name="Revenda Sem Armazem Ltda",
            cnpj="11444777000323",
            active=True,
        )
        CompanyMembership.objects.create(
            company=self.company,
            user=self.user,
            active=True,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            can_manage_producers=True,
            can_manage_orders=True,
            can_manage_cprs=True,
            can_manage_contracts=True,
            can_receive_grains=True,
        )
        self.other_company = Company.objects.create(
            legal_name="Empresa Terceira Ltda",
            cnpj="11444777000404",
            active=True,
        )
        self.participant = Participant.objects.create(
            company=self.company,
            name="Produtor Triangular",
            wallet_address="0x" + "55" * 20,
            created_by=self.user,
        )
        self.client.force_login(self.user)

    def create_order(
        self,
        *,
        order_number: str = "PED-001",
        participant: Participant | None = None,
        crop_year: str = "2026/2027",
        currency: str = Currency.BRL,
        locked_price_per_bag: Decimal = Decimal("120.00"),
        locked_kg: int = 60_000,
        package_value: Decimal | None = None,
        delivery_mode: str = BarterOrder.DeliveryMode.EXTERNAL_TRADING,
        due_date: date | None = None,
        **extra: Any,
    ) -> BarterOrder:
        """Create a company-scoped BarterOrder with sensible test defaults."""
        if package_value is None:
            package_value = (Decimal(locked_kg) / Decimal("60")) * locked_price_per_bag
        return BarterOrder.objects.create(
            company=self.company,
            participant=participant or self.participant,
            order_number=order_number,
            crop_year=crop_year,
            currency=currency,
            package_value=package_value,
            locked_price_per_bag=locked_price_per_bag,
            locked_kg=locked_kg,
            delivery_mode=delivery_mode,
            due_date=due_date or (timezone.localdate() + timedelta(days=60)),
            created_by=self.user,
            **extra,
        )

    def create_contract(
        self,
        *,
        contract_number: str = "CCV-001",
        participant: Participant | None = None,
        trading_name: str = "Amaggi Exportações",
        trading_cnpj: str = "77294254000194",
        delivery_location: str = "Cerejeiras - RO",
        crop_year: str = "2026/2027",
        total_contract_kg: int = 60_000,
        assigned_to_revenda_kg: int | None = None,
        currency: str = Currency.BRL,
        price_per_bag: Decimal = Decimal("120.00"),
        assignment_type: str = TradingContract.AssignmentType.IRREVOCABLE_PAYMENT_ORDER,
        **extra: Any,
    ) -> TradingContract:
        """Create a company-scoped TradingContract with sensible test defaults."""
        return TradingContract.objects.create(
            company=self.company,
            participant=participant or self.participant,
            trading_name=trading_name,
            trading_cnpj=trading_cnpj,
            contract_number=contract_number,
            delivery_location=delivery_location,
            crop_year=crop_year,
            total_contract_kg=total_contract_kg,
            assigned_to_revenda_kg=(
                total_contract_kg
                if assigned_to_revenda_kg is None
                else assigned_to_revenda_kg
            ),
            currency=currency,
            price_per_bag=price_per_bag,
            assignment_type=assignment_type,
            created_by=self.user,
            **extra,
        )
