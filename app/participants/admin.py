"""Read-only Django Admin view for participant records."""

from django.contrib import admin
from django.http import HttpRequest

from .models import Participant


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    """Expose company, address and creation metadata for support review."""

    list_display = ("name", "email", "company", "wallet_address_normalized", "created_at")
    list_filter = ("company",)
    search_fields = ("name", "email", "wallet_address_normalized", "company__legal_name")
    readonly_fields = (
        "company",
        "name",
        "email",
        "wallet_address",
        "wallet_address_normalized",
        "created_by",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        return False
