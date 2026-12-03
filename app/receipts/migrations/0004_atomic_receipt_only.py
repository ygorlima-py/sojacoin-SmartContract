"""Remove multi-call receipt metadata from the current receipt model."""

from django.db import migrations, models
from django.db.models import Q


LEGACY_RECEIPT_OPERATION_TYPES = (
    "receipt_open",
    "receipt_invoice_link",
    "receipt_weighing_confirmation",
)


def quarantine_multi_call_operations(apps, schema_editor):
    """Preserve old transaction rows while disabling their incomplete operations."""

    alias = schema_editor.connection.alias
    Receipt = apps.get_model("receipts", "Receipt")
    Operation = apps.get_model("receipts", "ReceiptBlockchainOperation")
    Attempt = apps.get_model("receipts", "ReceiptBlockchainAttempt")
    legacy_operation_ids = list(
        Attempt.objects.using(alias)
        .filter(transaction__operation_type__in=LEGACY_RECEIPT_OPERATION_TYPES)
        .values_list("operation_id", flat=True)
        .distinct()
    )
    if not legacy_operation_ids:
        return

    # Existing submitted attempts remain as evidence, but the SaaS no longer
    # offers retry or recovery for the former multi-transaction operation.
    Attempt.objects.using(alias).filter(
        operation_id__in=legacy_operation_ids,
        is_open=True,
    ).update(is_open=False)

    for operation in Operation.objects.using(alias).filter(
        pk__in=legacy_operation_ids,
        status="in_progress",
    ):
        operation.status = "needs_review"
        operation.save(update_fields=("status",))
        Receipt.objects.using(alias).filter(
            pk=operation.receipt_id,
            status__in=("blockchain_in_progress", "blockchain_confirmed"),
        ).update(status="needs_review")


class Migration(migrations.Migration):
    """Keep transaction history while enforcing one atomic attempt per operation."""

    dependencies = [
        ("receipts", "0003_draft_receipts_and_atomic_call"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="receiptblockchainattempt",
            name="uniq_open_receipt_chain_attempt",
        ),
        migrations.RunPython(
            quarantine_multi_call_operations,
            migrations.RunPython.noop,
        ),
        migrations.RenameField(
            model_name="receiptblockchainoperation",
            old_name="opening_sender_address",
            new_name="sender_address",
        ),
        migrations.AlterField(
            model_name="receiptblockchainoperation",
            name="sender_address",
            field=models.CharField(
                max_length=42,
                verbose_name="Carteira que enviou o registro",
            ),
        ),
        migrations.RemoveField(
            model_name="receiptblockchainattempt",
            name="call_kind",
        ),
        migrations.AlterField(
            model_name="receiptblockchainattempt",
            name="sender_address",
            field=models.CharField(
                max_length=42,
                verbose_name="Carteira que enviou a transação",
            ),
        ),
        migrations.AddConstraint(
            model_name="receiptblockchainattempt",
            constraint=models.UniqueConstraint(
                condition=Q(is_open=True),
                fields=("operation",),
                name="uniq_open_atomic_receipt_attempt",
            ),
        ),
    ]
