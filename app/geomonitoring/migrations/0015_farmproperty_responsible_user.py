import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F


def backfill_farm_responsible_user(apps, schema_editor) -> None:
    FarmProperty = apps.get_model("geomonitoring", "FarmProperty")
    FarmProperty.objects.filter(responsible_user__isnull=True).update(
        responsible_user=F("created_by")
    )


class Migration(migrations.Migration):

    dependencies = [
        ("geomonitoring", "0014_farmproperty_unit_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="farmproperty",
            name="responsible_user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_farm_properties",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.RunPython(
            backfill_farm_responsible_user,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="farmproperty",
            name="responsible_user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_farm_properties",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AddIndex(
            model_name="farmproperty",
            index=models.Index(
                fields=["company", "responsible_user"],
                name="geo_farm_company_resp_idx",
            ),
        ),
    ]
