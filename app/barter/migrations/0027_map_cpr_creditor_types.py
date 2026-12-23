"""Migrate legacy CPR.original_creditor_type values to own_company / third_party."""

from django.db import migrations


def forwards_map_creditor_types(apps, schema_editor):
    CPR = apps.get_model("barter", "CPR")
    CPR.objects.filter(original_creditor_type="revenda").update(
        original_creditor_type="own_company"
    )
    CPR.objects.filter(
        original_creditor_type__in=["trading", "cooperative"]
    ).update(original_creditor_type="third_party")


def backwards_map_creditor_types(apps, schema_editor):
    CPR = apps.get_model("barter", "CPR")
    CPR.objects.filter(original_creditor_type="own_company").update(
        original_creditor_type="revenda"
    )
    CPR.objects.filter(original_creditor_type="third_party").update(
        original_creditor_type="trading"
    )


class Migration(migrations.Migration):

    dependencies = [
        (
            "barter",
            "0026_alter_cpr_original_creditor_type_thirdpartycreditor_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            forwards_map_creditor_types,
            backwards_map_creditor_types,
        ),
    ]
