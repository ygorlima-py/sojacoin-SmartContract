import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F


def backfill_barter_responsible_users(apps, schema_editor) -> None:
    for model_name in ("BarterOrder", "CPR", "TradingContract"):
        model = apps.get_model("barter", model_name)
        model.objects.filter(responsible_user__isnull=True).update(
            responsible_user=F("created_by")
        )


class Migration(migrations.Migration):

    dependencies = [
        ("barter", "0033_remove_ownunitorderdelivery_issuance_batch"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="barterorder",
            name="responsible_user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_barter_orders",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AddField(
            model_name="cpr",
            name="responsible_user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_cprs",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AddField(
            model_name="tradingcontract",
            name="responsible_user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_trading_contracts",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.RunPython(
            backfill_barter_responsible_users,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="barterorder",
            name="responsible_user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_barter_orders",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AlterField(
            model_name="cpr",
            name="responsible_user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_cprs",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AlterField(
            model_name="tradingcontract",
            name="responsible_user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_trading_contracts",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AddIndex(
            model_name="barterorder",
            index=models.Index(
                fields=("company", "responsible_user"),
                name="barter_order_resp_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="cpr",
            index=models.Index(
                fields=("company", "responsible_user"),
                name="barter_cpr_resp_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="tradingcontract",
            index=models.Index(
                fields=("company", "responsible_user"),
                name="barter_contract_resp_idx",
            ),
        ),
    ]
