"""Django Admin configuration for commercial barter operations."""

from django.contrib import admin

from barter.models import (
    CPR,
    BarterOrder,
    SettlementCPRAllocation,
    SettlementOrderAllocation,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
    OwnUnitOrderDelivery,
    TradingSettlement,
)


class TradingContractAllocationInline(admin.TabularInline):
    model = TradingContractAllocation
    extra = 0


class SettlementOrderAllocationInline(admin.TabularInline):
    model = SettlementOrderAllocation
    extra = 0


class SettlementCPRAllocationInline(admin.TabularInline):
    model = SettlementCPRAllocation
    extra = 0


@admin.register(BarterOrder)
class BarterOrderAdmin(admin.ModelAdmin):
    list_display = (
        "order_number",
        "company",
        "participant",
        "crop_year",
        "delivery_mode",
        "locked_kg",
        "delivered_physical_kg",
        "settled_financial_kg",
        "status",
        "due_date",
    )
    list_filter = ("company", "status", "delivery_mode", "crop_year")
    search_fields = ("order_number", "participant__name", "crop_year")


@admin.register(CPR)
class CPRAdmin(admin.ModelAdmin):
    list_display = (
        "cpr_number",
        "company",
        "participant",
        "crop_year",
        "initial_kg",
        "settled_kg",
        "priority",
        "status",
        "due_date",
    )
    list_filter = ("company", "status", "crop_year")
    search_fields = ("cpr_number", "participant__name", "crop_year")


@admin.register(TradingContract)
class TradingContractAdmin(admin.ModelAdmin):
    list_display = (
        "contract_number",
        "trading_name",
        "company",
        "participant",
        "crop_year",
        "assigned_to_revenda_kg",
        "delivered_physical_kg",
        "settled_financial_kg",
        "status",
    )
    list_filter = ("company", "status", "assignment_type", "crop_year")
    search_fields = ("contract_number", "trading_name", "trading_cnpj", "participant__name")
    inlines = (TradingContractAllocationInline,)


@admin.register(TradingDelivery)
class TradingDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "romaneio_number",
        "trading_contract",
        "delivered_at",
        "net_weight_kg",
        "nfe_number",
        "fiscal_status",
    )
    list_filter = ("fiscal_status", "trading_contract__company")
    search_fields = ("romaneio_number", "nfe_access_key", "nfe_contract_ref")
    readonly_fields = ("net_weight_kg", "fiscal_status")


@admin.register(TradingSettlement)
class TradingSettlementAdmin(admin.ModelAdmin):
    list_display = (
        "trading_contract",
        "settled_at",
        "settled_kg",
        "gross_amount_brl",
        "withholdings_brl",
        "net_received_brl",
        "payment_reference",
    )
    list_filter = ("trading_contract__company", "settled_at")
    search_fields = ("trading_contract__contract_number", "payment_reference")
    readonly_fields = ("net_received_brl",)
    inlines = (SettlementOrderAllocationInline, SettlementCPRAllocationInline)


@admin.register(OwnUnitOrderDelivery)
class OwnUnitOrderDeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "barter_order",
        "receipt",
        "issuance_batch",
        "allocated_kg",
        "physical_applied",
        "financial_settled",
    )
    list_filter = ("physical_applied", "financial_settled", "barter_order__company")
    readonly_fields = ("physical_applied", "financial_settled")
