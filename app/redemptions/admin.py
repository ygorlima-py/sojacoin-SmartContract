"""Read-only Django Admin views for SJC redemptions, documents, links and attempts."""

from django.contrib import admin
from django.http import HttpRequest

from .models import (
    Redemption,
    RedemptionAttempt,
    RedemptionParticipantLink,
    RedemptionReturnDocument,
)


class ReadOnlyRedemptionAdmin(admin.ModelAdmin):
    """Prevent Admin actions from bypassing redemption lifecycle validations."""

    def has_add_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        """Create redemption records exclusively through application workflows."""

        return False

    def has_change_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        """Preserve immutable snapshots and state-machine invariants."""

        return False

    def has_delete_permission(self, request: HttpRequest, obj: object | None = None) -> bool:
        """Keep redemption history and chain evidence intact for auditing."""

        return False


@admin.register(Redemption)
class RedemptionAdmin(ReadOnlyRedemptionAdmin):
    """Expose redemption scope, quantities, actors and on-chain status for support."""

    list_display = (
        "id",
        "chain_redemption_id",
        "company",
        "unit",
        "participant",
        "requested_amount_sjc",
        "status",
        "created_at",
    )
    list_filter = ("status", "origin", "resolved_by_arbitrator", "network", "company")
    search_fields = (
        "chain_redemption_id",
        "participant__name",
        "holder_address",
        "return_tax_invoice_key",
        "company__legal_name",
    )
    readonly_fields = tuple(field.name for field in Redemption._meta.fields)


@admin.register(RedemptionReturnDocument)
class RedemptionReturnDocumentAdmin(ReadOnlyRedemptionAdmin):
    """Display stored outbound PDF hashes and upload metadata without permitting edits."""

    list_display = (
        "redemption",
        "kind",
        "original_filename",
        "size_bytes",
        "uploaded_by",
        "created_at",
    )
    list_filter = ("kind", "created_at")
    search_fields = ("redemption__chain_redemption_id", "original_filename", "file_hash")
    readonly_fields = tuple(
        field.name for field in RedemptionReturnDocument._meta.fields
    )


@admin.register(RedemptionParticipantLink)
class RedemptionParticipantLinkAdmin(ReadOnlyRedemptionAdmin):
    """Show only the token digest and link usage timestamps, never the raw secret."""

    list_display = (
        "redemption",
        "purpose",
        "expires_at",
        "used_at",
        "canceled_at",
        "created_by",
        "created_at",
    )
    list_filter = ("purpose", "used_at", "canceled_at", "expires_at")
    search_fields = ("redemption__chain_redemption_id", "token_hash")
    readonly_fields = tuple(
        field.name for field in RedemptionParticipantLink._meta.fields
    )


@admin.register(RedemptionAttempt)
class RedemptionAttemptAdmin(ReadOnlyRedemptionAdmin):
    """Expose ABI calldata snapshots and BlockchainTransaction links for troubleshooting."""

    list_display = (
        "redemption",
        "kind",
        "transaction",
        "sender_address",
        "is_open",
        "created_at",
    )
    list_filter = ("kind", "is_open", "transaction__status", "transaction__network")
    search_fields = (
        "redemption__chain_redemption_id",
        "sender_address",
        "transaction__transaction_hash",
    )
    readonly_fields = tuple(field.name for field in RedemptionAttempt._meta.fields)
