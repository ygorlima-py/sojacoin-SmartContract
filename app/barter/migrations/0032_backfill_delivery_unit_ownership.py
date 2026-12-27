from django.db import migrations
from django.db.models import F


def backfill_delivery_units(apps, schema_editor):
    BarterOrder = apps.get_model("barter", "BarterOrder")
    CPR = apps.get_model("barter", "CPR")

    BarterOrder.objects.filter(
        unit__isnull=True,
        delivery_unit__isnull=False,
    ).update(unit_id=F("delivery_unit_id"))

    CPR.objects.filter(
        unit__isnull=True,
        delivery_unit__isnull=False,
    ).update(unit_id=F("delivery_unit_id"))


class Migration(migrations.Migration):

    dependencies = [
        (
            "barter",
            "0031_barterorder_unit_cpr_unit_tradingcontract_unit_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            backfill_delivery_units,
            migrations.RunPython.noop,
        ),
    ]
