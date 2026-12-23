"""Django Admin configuration for commercial barter operations."""

from django.contrib import admin

from barter.models import (
    CPR,
    BarterOrder,
    BarterOrderInvoice,
    OwnUnitOrderDelivery,
    SettlementCPRAllocation,
    SettlementOrderAllocation,
    ThirdPartyCreditor,
    TradingContract,
    TradingContractAllocation,
    TradingDelivery,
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


class BarterOrderInvoiceInline(admin.TabularInline):
    model = BarterOrderInvoice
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
    inlines = (BarterOrderInvoiceInline,)


@admin.register(ThirdPartyCreditor)
class ThirdPartyCreditorAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "category",
        "document",
        "company",
        "is_active",
    )
    list_filter = ("company", "category", "is_active")
    search_fields = ("name", "document")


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
    )
    list_filter = ("trading_contract__company",)
    search_fields = ("romaneio_number", "nfe_number", "trading_contract__contract_number")


@admin.register(TradingSettlement)
class TradingSettlementAdmin(admin.ModelAdmin):
    list_display = (
        "trading_contract",
        "settled_at",
        "settled_kg",
        "net_received_brl",
    )
    list_filter = ("trading_contract__company", "settled_at")
    search_fields = ("trading_contract__contract_number",)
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
