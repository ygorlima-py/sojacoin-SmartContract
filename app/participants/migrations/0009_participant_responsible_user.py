import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F


def backfill_participant_responsible_user(apps, schema_editor) -> None:
    Participant = apps.get_model("participants", "Participant")
    Participant.objects.filter(responsible_user__isnull=True).update(
        responsible_user=F("created_by")
    )


class Migration(migrations.Migration):

    dependencies = [
        ("participants", "0008_participant_units"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="participant",
            name="responsible_user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_participants",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.RunPython(
            backfill_participant_responsible_user,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="participant",
            name="responsible_user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_participants",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Responsável",
            ),
        ),
        migrations.AddIndex(
            model_name="participant",
            index=models.Index(
                fields=("company", "responsible_user"),
                name="participant_company_resp_idx",
            ),
        ),
    ]
