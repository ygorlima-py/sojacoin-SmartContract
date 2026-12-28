"""Read-only Django Admin view for participant records."""

from django.contrib import admin
from django.http import HttpRequest

from .models import Participant


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    """Expose company, document, address, and creation metadata for support review."""

    list_display = (
        "name",
        "person_type",
        "document",
        "city",
        "state_uf",
        "company",
        "active",
        "created_at",
    )
    list_filter = ("company", "person_type", "state_uf", "active")
    search_fields = (
        "name",
        "trade_name",
        "document",
        "email",
        "wallet_address_normalized",
        "company__legal_name",
    )
    readonly_fields = tuple(field.name for field in Participant._meta.fields)

    def has_add_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        return False
