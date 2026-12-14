# Generated manually for clean RenameField + FarmProperty creation.

import django.contrib.gis.db.models.fields
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("companies", "0011_remove_companyinvitationunitaccess_invite_unit_access_has_perm_and_more"),
        ("geomonitoring", "0004_ndviobservation"),
        ("participants", "0004_participant_email_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="FarmProperty",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "producer_name",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Nome livre do produtor rural responsável pela fazenda (usado no modo avulso sem vínculo com participante da blockchain).",
                        max_length=150,
                        verbose_name="Nome do produtor",
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        help_text="Nome de identificação da propriedade rural (ex.: Fazenda Santa Maria).",
                        max_length=150,
                        verbose_name="Nome da fazenda",
                    ),
                ),
                (
                    "state_registration",
                    models.CharField(
                        blank=True,
                        db_index=True,
                        default="",
                        help_text="Inscrição Estadual (IE) do produtor/imóvel rural para conferência fiscal, opcional.",
                        max_length=32,
                        verbose_name="Inscrição Estadual (IE)",
                    ),
                ),
                (
                    "car_code",
                    models.CharField(
                        blank=True,
                        db_index=True,
                        default="",
                        help_text="Número de registro no Cadastro Ambiental Rural (SICAR/CAR), opcional.",
                        max_length=64,
                        verbose_name="Código CAR",
                    ),
                ),
                (
                    "car_status",
                    models.CharField(
                        choices=[
                            ("not_informed", "Não informado"),
                            ("active", "Ativo"),
                            ("pending", "Pendente"),
                            ("suspended", "Suspenso"),
                            ("cancelled", "Cancelado"),
                        ],
                        default="not_informed",
                        help_text="Situação cadastral informada ou consultada para o CAR da propriedade.",
                        max_length=20,
                        verbose_name="Situação do CAR",
                    ),
                ),
                (
                    "municipality",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Município onde a fazenda está localizada (opcional).",
                        max_length=120,
                        verbose_name="Município",
                    ),
                ),
                (
                    "state_uf",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Sigla do estado brasileiro (ex.: MT, GO, PR), opcional.",
                        max_length=2,
                        verbose_name="UF",
                    ),
                ),
                (
                    "location",
                    django.contrib.gis.db.models.fields.PointField(
                        blank=True,
                        help_text="Ponto geográfico de referência da fazenda/sede (longitude, latitude em WGS84 / SRID 4326), opcional.",
                        null=True,
                        srid=4326,
                        verbose_name="Coordenada da fazenda (WGS84)",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Criado em")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Atualizado em")),
                (
                    "company",
                    models.ForeignKey(
                        blank=True,
                        help_text="Empresa/armazém opcional do ERP SojaCoin. Fica vazio no modo avulso (sem blockchain).",
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="farm_properties",
                        to="companies.company",
                        verbose_name="Empresa",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        help_text="Usuário autenticado que cadastrou a fazenda na plataforma (produtor avulso, consultor ou operador do armazém).",
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="farm_properties",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="Cadastrado por",
                    ),
                ),
                (
                    "participant",
                    models.ForeignKey(
                        blank=True,
                        help_text="Participante opcional vinculado à empresa no ERP/blockchain. Fica vazio quando o usuário utiliza apenas o monitoramento avulso.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="farm_properties",
                        to="participants.participant",
                        verbose_name="Produtor (participante ERP)",
                    ),
                ),
            ],
            options={
                "verbose_name": "Fazenda / Propriedade",
                "verbose_name_plural": "Fazendas / Propriedades",
                "ordering": ["name"],
            },
        ),
        migrations.RemoveIndex(
            model_name="fieldplot",
            name="geo_plot_owner_created_idx",
        ),
        migrations.RemoveIndex(
            model_name="fieldplot",
            name="geo_plot_company_created_idx",
        ),
        migrations.RenameField(
            model_name="fieldplot",
            old_name="owner_user",
            new_name="created_by",
        ),
        migrations.AlterField(
            model_name="fieldplot",
            name="created_by",
            field=models.ForeignKey(
                help_text="Usuário autenticado que cadastrou o talhão na plataforma (produtor avulso, consultor ou operador do armazém).",
                on_delete=django.db.models.deletion.CASCADE,
                related_name="field_plots",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Cadastrado por",
            ),
        ),
        migrations.RemoveField(
            model_name="fieldplot",
            name="company",
        ),
        migrations.RemoveField(
            model_name="fieldplot",
            name="participant",
        ),
        migrations.AddField(
            model_name="fieldplot",
            name="farm_property",
            field=models.ForeignKey(
                blank=True,
                help_text="Fazenda opcional à qual este talhão pertence (agrupamento por nome, produtor, IE e CAR).",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="field_plots",
                to="geomonitoring.farmproperty",
                verbose_name="Fazenda / Propriedade",
            ),
        ),
        migrations.AddIndex(
            model_name="farmproperty",
            index=models.Index(fields=["created_by", "name"], name="geo_farm_creator_name_idx"),
        ),
        migrations.AddIndex(
            model_name="farmproperty",
            index=models.Index(fields=["company", "name"], name="geo_farm_company_name_idx"),
        ),
        migrations.AddIndex(
            model_name="fieldplot",
            index=models.Index(fields=["created_by", "-created_at"], name="geo_plot_creator_created_idx"),
        ),
    ]
