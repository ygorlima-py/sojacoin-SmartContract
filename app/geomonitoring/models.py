from decimal import Decimal

from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from geomonitoring.services.geometry import calculate_area_ha, normalize_to_multipolygon


class FieldPlot(models.Model):
    """Agricultural field plot (talhão) monitored off-chain via PostGIS and satellite NDVI.

    Designed to serve both standalone monitoring users (`company=None`) and
    ERP warehouse companies (`company` + optional `participant`) without
    duplicating geospatial logic or recording data on-chain.
    """

    class SourceFormat(models.TextChoices):
        DRAWN = "drawn", _("Desenhado no mapa")
        KML = "kml", "KML"
        KMZ = "kmz", "KMZ"
        GEOJSON = "geojson", "GeoJSON"
        SHAPEFILE = "shapefile", "Shapefile (.zip)"

    owner_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="field_plots",
        verbose_name=_("Usuário responsável"),
        help_text=_(
            "Usuário autenticado dono do cadastro do talhão. "
            "Permite uso independente da plataforma sem vínculo obrigatório com empresa."
        ),
    )
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="field_plots",
        verbose_name=_("Empresa"),
        help_text=_(
            "Empresa/armazém opcional do ERP SojaCoin. "
            "Fica vazio quando o usuário utiliza apenas o serviço avulso de monitoramento."
        ),
    )
    participant = models.ForeignKey(
        "participants.Participant",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="field_plots",
        verbose_name=_("Participante / Produtor"),
        help_text=_(
            "Produtor/participante opcional vinculado à empresa, "
            "usado para cruzar alertas socioambientais e NDVI no recebimento de cargas."
        ),
    )
    name = models.CharField(
        _("Nome do talhão"),
        max_length=120,
        help_text=_("Identificação amigável do talhão (ex.: Talhão 04 - Pivô Norte)."),
    )
    crop_season = models.CharField(
        _("Safra"),
        max_length=32,
        blank=True,
        default="",
        help_text=_("Safra de referência opcional (ex.: 2026/2027)."),
    )
    source_format = models.CharField(
        _("Origem da geometria"),
        max_length=16,
        choices=SourceFormat.choices,
        default=SourceFormat.DRAWN,
        help_text=_("Formato original pelo qual o polígono do talhão foi informado."),
    )
    source_file = models.FileField(
        _("Arquivo geoespacial original"),
        upload_to="geomonitoring/plots/%Y/%m/",
        null=True,
        blank=True,
        help_text=_(
            "Arquivo original (.kml, .kmz, .geojson ou .zip Shapefile) salvo em "
            "armazenamento privado. Fica vazio quando desenhado diretamente no mapa."
        ),
    )
    geom = gis_models.MultiPolygonField(
        _("Geometria (WGS84)"),
        srid=4326,
        spatial_index=True,
        help_text=_(
            "Polígono(s) do talhão em coordenadas geográficas WGS84 (SRID 4326), "
            "indexado com GiST no PostGIS para cruzamentos espaciais rápidos."
        ),
    )
    area_ha = models.DecimalField(
        _("Área (ha)"),
        max_digits=12,
        decimal_places=4,
        blank=True,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text=_(
            "Área do talhão em hectares. Calculada automaticamente no PostGIS "
            "sobre o elipsoide WGS84 (geography) caso não seja informada."
        ),
    )
    is_monitoring_active = models.BooleanField(
        _("Monitoramento NDVI ativo"),
        default=True,
        help_text=_(
            "Indica se o worker periódico de satélite (a cada 7 dias) deve "
            "coletar novas leituras de NDVI para este talhão."
        ),
    )
    created_at = models.DateTimeField(
        _("Criado em"),
        auto_now_add=True,
    )
    updated_at = models.DateTimeField(
        _("Atualizado em"),
        auto_now=True,
    )

    class Meta:
        verbose_name = _("Talhão")
        verbose_name_plural = _("Talhões")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["owner_user", "-created_at"], name="geo_plot_owner_created_idx"),
            models.Index(fields=["company", "-created_at"], name="geo_plot_company_created_idx"),
            models.Index(fields=["is_monitoring_active"], name="geo_plot_active_idx"),
        ]

    def __str__(self) -> str:
        if self.area_ha is not None:
            return f"{self.name} ({self.area_ha} ha)"
        return self.name

    def clean(self) -> None:
        super().clean()

        if self.participant_id and self.company_id != self.participant.company_id:
            raise ValidationError(
                {
                    "participant": _(
                        "O participante selecionado deve pertencer à mesma empresa vinculada ao talhão."
                    )
                }
            )

        if self.geom is not None:
            self.geom = normalize_to_multipolygon(self.geom)

    def save(self, *args, **kwargs) -> None:
        if self.geom is not None:
            self.geom = normalize_to_multipolygon(self.geom)
            if self.area_ha is None:
                self.area_ha = calculate_area_ha(self.geom)
        super().save(*args, **kwargs)
