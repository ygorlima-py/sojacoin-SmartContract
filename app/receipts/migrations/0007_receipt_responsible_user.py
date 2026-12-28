import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F


def backfill_receipt_responsible_user(apps, schema_editor) -> None:
    Receipt = apps.get_model("receipts", "Receipt")
    Receipt.objects.filter(responsible_user__isnull=True).update(
        responsible_user=F("created_by")
    )


class Migration(migrations.Migration):

    dependencies = [
        ("receipts", "0006_alter_receipt_status"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="receipt",
            name="responsible_user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_receipts",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.RunPython(
            backfill_receipt_responsible_user,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="receipt",
            name="responsible_user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_receipts",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AddIndex(
            model_name="receipt",
            index=models.Index(
                fields=("company", "responsible_user"),
                name="receipt_company_resp_idx",
            ),
        ),
    ]
