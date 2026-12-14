# Generated manually for clean timestamp field renames across geomonitoring models.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("geomonitoring", "0005_farmproperty_and_simplify_fieldplot"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="compliancecheck",
            name="geo_check_plot_time_idx",
        ),
        migrations.RemoveIndex(
            model_name="compliancecheck",
            name="geo_check_status_time_idx",
        ),
        migrations.RenameField(
            model_name="referencegeolayerpolygon",
            old_name="synced_at",
            new_name="updated_at",
        ),
        migrations.AlterField(
            model_name="referencegeolayerpolygon",
            name="updated_at",
            field=models.DateTimeField(
                auto_now=True,
                help_text="Data e hora da última atualização ou sincronização deste polígono no banco.",
                verbose_name="Atualizado em",
            ),
        ),
        migrations.RenameField(
            model_name="compliancecheck",
            old_name="checked_at",
            new_name="created_at",
        ),
        migrations.AlterField(
            model_name="compliancecheck",
            name="created_at",
            field=models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Criado em"),
        ),
        migrations.AddField(
            model_name="compliancecheck",
            name="updated_at",
            field=models.DateTimeField(auto_now=True, verbose_name="Atualizado em"),
        ),
        migrations.AlterModelOptions(
            name="compliancecheck",
            options={
                "ordering": ["-created_at"],
                "verbose_name": "Checagem de Conformidade",
                "verbose_name_plural": "Checagens de Conformidade",
            },
        ),
        migrations.AddIndex(
            model_name="compliancecheck",
            index=models.Index(fields=["field_plot", "-created_at"], name="geo_check_plot_time_idx"),
        ),
        migrations.AddIndex(
            model_name="compliancecheck",
            index=models.Index(fields=["status", "-created_at"], name="geo_check_status_time_idx"),
        ),
        migrations.RenameField(
            model_name="ndviobservation",
            old_name="collected_at",
            new_name="created_at",
        ),
        migrations.AlterField(
            model_name="ndviobservation",
            name="created_at",
            field=models.DateTimeField(auto_now_add=True, verbose_name="Criado em"),
        ),
        migrations.AddField(
            model_name="ndviobservation",
            name="updated_at",
            field=models.DateTimeField(auto_now=True, verbose_name="Atualizado em"),
        ),
        migrations.AlterModelOptions(
            name="ndviobservation",
            options={
                "ordering": ["-acquired_date", "-created_at"],
                "verbose_name": "Observação NDVI",
                "verbose_name_plural": "Observações NDVI",
            },
        ),
    ]
