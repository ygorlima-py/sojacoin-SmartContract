from decimal import Decimal

from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from geomonitoring.utils.geometry import calculate_area_ha, normalize_to_multipolygon
from utils.ownership import ResponsibleOwnershipMixin, sync_default_responsible_user


class FarmProperty(ResponsibleOwnershipMixin, models.Model):
    """Rural farm/property registry used to group FieldPlots without requiring a farm polygon.

    Serves as the optional link between geospatial monitoring and the ERP/blockchain
    domain (`company` / `participant`). In standalone monitoring mode, `company` and
    `participant` remain null and `producer_name` stores the farmer's name freely.
    """

    class CarStatus(models.TextChoices):
        NOT_INFORMED = "not_informed", _("Não informado")
        ACTIVE = "active", _("Ativo")
        PENDING = "pending", _("Pendente")
        SUSPENDED = "suspended", _("Suspenso")
        CANCELLED = "cancelled", _("Cancelado")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="farm_properties",
        verbose_name=_("Cadastrado por"),
        help_text=_(
            "Usuário autenticado que cadastrou a fazenda na plataforma "
            "(produtor avulso, consultor ou operador do armazém)."
        ),
    )
    # Current portfolio owner for OWN_RECORDS visibility; defaults from created_by
    # while leaving created_by immutable for audit.
    responsible_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="responsible_farm_properties",
        verbose_name=_("Responsável"),
    )
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="farm_properties",
        verbose_name=_("Empresa"),
        help_text=_(
            "Empresa/armazém opcional do ERP SojaCoin. "
            "Fica vazio no modo avulso (sem blockchain)."
        ),
    )
    unit = models.ForeignKey(
        "companies.Unit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="farm_properties",
        verbose_name=_("Unidade / Filial"),
        help_text=_(
            "Filial responsável pela fazenda dentro da empresa (vazio para visão geral da matriz)."
        ),
    )
    participant = models.ForeignKey(
        "participants.Participant",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="farm_properties",
        verbose_name=_("Produtor (participante ERP)"),
        help_text=_(
            "Participante opcional vinculado à empresa no ERP/blockchain. "
            "Fica vazio quando o usuário utiliza apenas o monitoramento avulso."
        ),
    )
    producer_name = models.CharField(
        _("Nome do produtor"),
        max_length=150,
        blank=True,
        default="",
        help_text=_(
            "Nome livre do produtor rural responsável pela fazenda "
            "(usado no modo avulso sem vínculo com participante da blockchain)."
        ),
    )
    name = models.CharField(
        _("Nome da fazenda"),
        max_length=150,
        help_text=_("Nome de identificação da propriedade rural (ex.: Fazenda Santa Maria)."),
    )
    state_registration = models.CharField(
        _("Inscrição Estadual (IE)"),
        max_length=32,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Inscrição Estadual (IE) do produtor/imóvel rural para conferência fiscal, opcional."),
    )
    car_code = models.CharField(
        _("Código CAR"),
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Número de registro no Cadastro Ambiental Rural (SICAR/CAR), opcional."),
    )
    car_status = models.CharField(
        _("Situação do CAR"),
        max_length=20,
        choices=CarStatus.choices,
        default=CarStatus.NOT_INFORMED,
        help_text=_("Situação cadastral informada ou consultada para o CAR da propriedade."),
    )
    municipality = models.CharField(
        _("Município"),
        max_length=120,
        blank=True,
        default="",
        help_text=_("Município onde a fazenda está localizada (opcional)."),
    )
    state_uf = models.CharField(
        _("UF"),
        max_length=2,
        blank=True,
        default="",
        help_text=_("Sigla do estado brasileiro (ex.: MT, GO, PR), opcional."),
    )
    location = gis_models.PointField(
        _("Coordenada da fazenda (WGS84)"),
        srid=4326,
        null=True,
        blank=True,
        spatial_index=True,
        help_text=_(
            "Ponto geográfico de referência da fazenda/sede (longitude, latitude em WGS84 / SRID 4326), opcional."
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
        verbose_name = _("Fazenda / Propriedade")
        verbose_name_plural = _("Fazendas / Propriedades")
        ordering = ["name"]
        indexes = [
            models.Index(fields=["created_by", "name"], name="geo_farm_creator_name_idx"),
            models.Index(fields=["company", "name"], name="geo_farm_company_name_idx"),
            models.Index(fields=["company", "unit"], name="geo_farm_company_unit_idx"),
            models.Index(fields=["company", "responsible_user"], name="geo_farm_company_resp_idx"),
        ]

    def __str__(self) -> str:
        if self.state_uf:
            return f"{self.name} ({self.state_uf})"
        return self.name

    def _normalize_fields(self) -> None:
        sync_default_responsible_user(self)
        if self.producer_name:
            self.producer_name = self.producer_name.strip()
        if self.state_uf:
            self.state_uf = self.state_uf.strip().upper()
        if self.state_registration:
            self.state_registration = self.state_registration.strip()
        if self.car_code:
            self.car_code = self.car_code.strip().upper()
        if self.location is not None:
            if self.location.srid is None:
                self.location.srid = 4326
            elif self.location.srid != 4326:
                self.location = self.location.transform(4326, clone=True)

    def clean(self) -> None:
        super().clean()
        if self.participant_id and self.company_id != self.participant.company_id:
            raise ValidationError(
                {
                    "participant": _(
                        "O participante selecionado deve pertencer à mesma empresa vinculada à fazenda."
                    )
                }
            )
        if self.unit_id:
            if not self.company_id or self.unit.company_id != self.company_id:
                raise ValidationError(
                    {
                        "unit": _(
                            "A filial selecionada deve pertencer à mesma empresa vinculada à fazenda."
                        )
                    }
                )
        self._normalize_fields()

    def save(self, *args, **kwargs) -> None:
        self._normalize_fields()
        super().save(*args, **kwargs)


class FieldPlot(models.Model):
    """Agricultural field plot (talhão) monitored off-chain via PostGIS and satellite NDVI.

    Links to the authenticated creator (`created_by`) and optionally to a `FarmProperty`
    (which carries any optional ERP `company`/`participant` association). Loose polygons
    can also be uploaded directly without a farm in standalone monitoring mode.
    """

    class SourceFormat(models.TextChoices):
        DRAWN = "drawn", _("Desenhado no mapa")
        KML = "kml", "KML"
        KMZ = "kmz", "KMZ"
        GEOJSON = "geojson", "GeoJSON"
        SHAPEFILE = "shapefile", "Shapefile (.zip)"

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="field_plots",
        verbose_name=_("Cadastrado por"),
        help_text=_(
            "Usuário autenticado que cadastrou o talhão na plataforma "
            "(produtor avulso, consultor ou operador do armazém)."
        ),
    )
    farm_property = models.ForeignKey(
        FarmProperty,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="field_plots",
        verbose_name=_("Fazenda / Propriedade"),
        help_text=_(
            "Fazenda opcional à qual este talhão pertence (agrupamento por nome, produtor, IE e CAR)."
        ),
    )
    name = models.CharField(
        _("Nome do talhão"),
        max_length=120,
        help_text=_("Identificação amigável do talhão (ex.: Talhão 04 - Pivô Norte)."),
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
    season_comparison_cycles = models.PositiveSmallIntegerField(
        _("Ciclos da última comparação"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text=_(
            "Quantidade de safras da última comparação concluída para reabrir "
            "automaticamente o gráfico a partir do cache local."
        ),
    )
    season_comparison_start = models.CharField(
        _("Início da última janela comparada (MM-DD)"),
        max_length=5,
        blank=True,
        default="",
    )
    season_comparison_end = models.CharField(
        _("Fim da última janela comparada (MM-DD)"),
        max_length=5,
        blank=True,
        default="",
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
            models.Index(fields=["created_by", "-created_at"], name="geo_plot_creator_created_idx"),
            models.Index(fields=["is_monitoring_active"], name="geo_plot_active_idx"),
        ]

    def __str__(self) -> str:
        if self.area_ha is not None:
            return f"{self.name} ({self.area_ha} ha)"
        return self.name

    def clean(self) -> None:
        super().clean()
        if self.geom is not None:
            self.geom = normalize_to_multipolygon(self.geom)

    def save(self, *args, **kwargs) -> None:
        if self.geom is not None:
            self.geom = normalize_to_multipolygon(self.geom)
            if self.area_ha is None:
                self.area_ha = calculate_area_ha(self.geom)
        super().save(*args, **kwargs)


class ReferenceGeoLayerPolygon(models.Model):
    """Public geospatial reference polygon synced locally into PostGIS for compliance checks.

    Stores official polygons from IBAMA, PRODES/INPE, SICAR/CAR, FUNAI, and ICMBio
    so both the public landing page and authenticated ERP checks run in milliseconds
    against local PostGIS GiST indexes without depending on external gov APIs at query time.
    """

    class LayerType(models.TextChoices):
        IBAMA_EMBARGO = "ibama_embargo", _("IBAMA — Área Embargada")
        PRODES = "prodes", _("PRODES/INPE — Desmatamento")
        CAR = "car", _("SICAR/CAR — Imóvel Rural")
        INDIGENOUS_LAND = "indigenous_land", _("FUNAI — Terra Indígena")
        CONSERVATION_UNIT = "conservation_unit", _("ICMBio — Unidade de Conservação")

    layer = models.CharField(
        _("Camada de referência"),
        max_length=32,
        choices=LayerType.choices,
        db_index=True,
        help_text=_("Base pública oficial de origem do polígono (IBAMA, PRODES, CAR, FUNAI ou ICMBio)."),
    )
    external_id = models.CharField(
        _("Identificador oficial"),
        max_length=128,
        help_text=_(
            "Código único do registro na base oficial (ex.: número do TAD/embargo no IBAMA, "
            "código do imóvel no SICAR/CAR ou código da Terra Indígena na FUNAI)."
        ),
    )
    name = models.CharField(
        _("Nome / Descrição"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("Nome legível da área ou propriedade na base de origem, quando disponível."),
    )
    state_uf = models.CharField(
        _("UF"),
        max_length=2,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Sigla opcional do estado brasileiro (ex.: MT, PA, GO) para filtros e sincronizações regionais."),
    )
    reference_date = models.DateField(
        _("Data de referência"),
        null=True,
        blank=True,
        help_text=_("Data oficial do embargo, detecção de desmatamento ou vigência informada pela base."),
    )
    attributes_json = models.JSONField(
        _("Atributos originais (JSON)"),
        default=dict,
        blank=True,
        help_text=_(
            "Metadados extras preservados da fonte oficial (ex.: situação do CAR, "
            "ano PRODES, bioma, município ou enquadramento legal)."
        ),
    )
    geom = gis_models.MultiPolygonField(
        _("Geometria (WGS84)"),
        srid=4326,
        spatial_index=True,
        help_text=_(
            "Geometria de referência em WGS84 (SRID 4326) com índice espacial GiST no PostGIS "
            "para cruzamentos rápidos de interseção."
        ),
    )
    is_active = models.BooleanField(
        _("Ativo na base atual"),
        default=True,
        db_index=True,
        help_text=_(
            "Indica se o polígono continua vigente na última sincronização semanal. "
            "Permite desativar registros revogados sem perder histórico."
        ),
    )
    created_at = models.DateTimeField(
        _("Criado em"),
        auto_now_add=True,
    )
    updated_at = models.DateTimeField(
        _("Atualizado em"),
        auto_now=True,
        help_text=_("Data e hora da última atualização ou sincronização deste polígono no banco."),
    )

    class Meta:
        verbose_name = _("Polígono de Camada de Referência")
        verbose_name_plural = _("Polígonos de Camadas de Referência")
        ordering = ["layer", "external_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["layer", "external_id"],
                name="uniq_ref_geo_layer_external_id",
            )
        ]
        indexes = [
            models.Index(fields=["layer", "is_active"], name="geo_ref_layer_active_idx"),
        ]

    def __str__(self) -> str:
        label = self.name or self.external_id
        return f"[{self.get_layer_display()}] {label}"

    def clean(self) -> None:
        super().clean()
        if self.state_uf:
            self.state_uf = self.state_uf.strip().upper()
        if self.geom is not None:
            self.geom = normalize_to_multipolygon(self.geom)

    def save(self, *args, **kwargs) -> None:
        if self.state_uf:
            self.state_uf = self.state_uf.strip().upper()
        if self.geom is not None:
            self.geom = normalize_to_multipolygon(self.geom)
        super().save(*args, **kwargs)


class ComplianceCheck(models.Model):
    """Point-in-time snapshot of a PostGIS socio-environmental compliance check.

    Stores overlap results against local ReferenceGeoLayerPolygon datasets
    (IBAMA, PRODES, FUNAI, ICMBio, and SICAR/CAR). Supports both authenticated
    FieldPlot checks and anonymous public landing-page checks (`field_plot=None`).
    """

    class Status(models.TextChoices):
        CLEAN = "clean", _("Conforme")
        WARNING = "warning", _("Atenção / Alerta")
        BLOCKED = "blocked", _("Irregular / Bloqueado")

    class Origin(models.TextChoices):
        LANDING_PUBLIC = "landing_public", _("Landing page pública")
        PLOT_SAVE = "plot_save", _("Cadastro/edição de talhão")
        ERP_RECEIPT = "erp_receipt", _("Recebimento de carga (ERP)")
        MANUAL = "manual", _("Reavaliação manual")

    field_plot = models.ForeignKey(
        FieldPlot,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="compliance_checks",
        verbose_name=_("Talhão"),
        help_text=_(
            "Talhão cadastrado associado à checagem. "
            "Fica vazio em consultas avulsas feitas na landing page pública."
        ),
    )
    checked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="compliance_checks",
        verbose_name=_("Solicitado por"),
        help_text=_("Usuário autenticado que disparou a checagem; nulo em consultas anônimas."),
    )
    origin = models.CharField(
        _("Origem da checagem"),
        max_length=24,
        choices=Origin.choices,
        default=Origin.LANDING_PUBLIC,
        help_text=_("Contexto em que a verificação socioambiental foi executada."),
    )
    checked_geom = gis_models.MultiPolygonField(
        _("Geometria analisada (WGS84)"),
        srid=4326,
        spatial_index=True,
        help_text=_(
            "Snapshot da geometria verificada em WGS84 (SRID 4326), preservado mesmo "
            "se o talhão for alterado depois ou se a consulta vier da landing page."
        ),
    )
    checked_area_ha = models.DecimalField(
        _("Área analisada (ha)"),
        max_digits=12,
        decimal_places=4,
        blank=True,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text=_("Área total da geometria analisada em hectares, calculada via PostGIS."),
    )
    status = models.CharField(
        _("Status de conformidade"),
        max_length=16,
        choices=Status.choices,
        default=Status.CLEAN,
        db_index=True,
        help_text=_("Classificação consolidada da checagem: conforme, atenção ou bloqueado."),
    )
    ibama_overlap_ha = models.DecimalField(
        _("Sobreposição IBAMA (ha)"),
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área em hectares sobreposta a polígonos de embargo do IBAMA."),
    )
    prodes_overlap_ha = models.DecimalField(
        _("Sobreposição PRODES (ha)"),
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área em hectares sobreposta a alertas/polígonos PRODES/INPE."),
    )
    indigenous_overlap_ha = models.DecimalField(
        _("Sobreposição Terra Indígena (ha)"),
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área em hectares sobreposta a Terras Indígenas (FUNAI)."),
    )
    conservation_overlap_ha = models.DecimalField(
        _("Sobreposição Unidade de Conservação (ha)"),
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área em hectares sobreposta a Unidades de Conservação (ICMBio)."),
    )
    car_overlap_ha = models.DecimalField(
        _("Sobreposição SICAR/CAR (ha)"),
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área em hectares sobreposta a perímetros cadastrados no SICAR/CAR."),
    )
    details_json = models.JSONField(
        _("Detalhes das interseções (JSON)"),
        default=dict,
        blank=True,
        help_text=_(
            "Lista estruturada dos polígonos atingidos (camada, external_id, nome, "
            "hectares sobrepostos e data de referência) para exibição em relatório."
        ),
    )
    created_at = models.DateTimeField(
        _("Criado em"),
        auto_now_add=True,
        db_index=True,
    )
    updated_at = models.DateTimeField(
        _("Atualizado em"),
        auto_now=True,
    )

    class Meta:
        verbose_name = _("Checagem de Conformidade")
        verbose_name_plural = _("Checagens de Conformidade")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["field_plot", "-created_at"], name="geo_check_plot_time_idx"),
            models.Index(fields=["status", "-created_at"], name="geo_check_status_time_idx"),
        ]

    def __str__(self) -> str:
        target = self.field_plot.name if self.field_plot_id else str(_("Consulta pública"))
        return f"{target} — {self.get_status_display()}"

    def clean(self) -> None:
        super().clean()
        if self.checked_geom is not None:
            self.checked_geom = normalize_to_multipolygon(self.checked_geom)

    def save(self, *args, **kwargs) -> None:
        if self.checked_geom is not None:
            self.checked_geom = normalize_to_multipolygon(self.checked_geom)
            if self.checked_area_ha is None:
                self.checked_area_ha = calculate_area_ha(self.checked_geom)
        super().save(*args, **kwargs)


def _optical_stat_field(
    verbose_name: str,
    help_text: str,
    *,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
) -> models.DecimalField:
    """Create a nullable 4-decimal spectral index metric field for PlotOpticalObservation."""
    validators = []
    if min_val is not None:
        validators.append(MinValueValidator(min_val))
    if max_val is not None:
        validators.append(MaxValueValidator(max_val))
    return models.DecimalField(
        verbose_name,
        max_digits=6,
        decimal_places=4,
        null=True,
        blank=True,
        validators=validators,
        help_text=help_text,
    )


class PlotOpticalObservation(models.Model):
    """Weekly multispectral optical observation (Sentinel-2 + Cloud Score+) for a FieldPlot.

    Evolution of the legacy `NdviObservation`: stores valid pixel coverage after
    Cloud Score+ masking and a -15 m interior edge buffer, plus mean, standard
    deviation, and percentiles (p10, p50, p90) for NDVI, NDRE, EVI, NDMI, BSI,
    and NBR to track vigor, uniformity, canopy moisture, and bare soil.
    """

    class Source(models.TextChoices):
        GEE = "gee", "Google Earth Engine"
        STAC = "stac", "STAC / Copernicus"
        MANUAL = "manual", _("Manual / Teste")

    class SeriesKind(models.TextChoices):
        MONITORING = "monitoring", _("Monitoramento contínuo")
        SEASON_HISTORY = "season_history", _("Histórico de safras")

    field_plot = models.ForeignKey(
        FieldPlot,
        on_delete=models.CASCADE,
        related_name="optical_observations",
        verbose_name=_("Talhão"),
        help_text=_("Talhão monitorado ao qual pertence esta leitura óptica multiespectral."),
    )
    series_kind = models.CharField(
        _("Tipo de série"),
        max_length=20,
        choices=SeriesKind.choices,
        default=SeriesKind.MONITORING,
        db_index=True,
        help_text=_(
            "Separa leituras contínuas de monitoramento (7 em 7 dias) das "
            "janelas históricas usadas na comparação entre safras."
        ),
    )
    observed_at = models.DateField(
        _("Data da observação"),
        db_index=True,
        help_text=_("Data da cena de satélite (ou data final da janela quando sem pixels válidos)."),
    )
    window_start = models.DateField(
        _("Início da janela"),
        null=True,
        blank=True,
        help_text=_("Data inicial da janela semanal consultada no provedor de satélite."),
    )
    window_end = models.DateField(
        _("Fim da janela"),
        null=True,
        blank=True,
        help_text=_("Data final da janela semanal consultada no provedor de satélite."),
    )
    satellite = models.CharField(
        _("Satélite / Sensor"),
        max_length=40,
        default="Sentinel-2",
        help_text=_("Constelação ou sensor de origem da imagem (ex.: Sentinel-2, Landsat-8)."),
    )
    source = models.CharField(
        _("Provedor de coleta"),
        max_length=24,
        choices=Source.choices,
        default=Source.GEE,
        help_text=_("Conector utilizado para extrair as métricas espectrais."),
    )
    scene_id = models.CharField(
        _("ID da cena"),
        max_length=128,
        blank=True,
        default="",
        help_text=_("Identificador da cena no provedor de satélite para rastreabilidade."),
    )
    total_pixels = models.PositiveIntegerField(
        _("Total de pixels"),
        default=0,
        help_text=_("Quantidade total de pixels avaliados dentro da geometria com buffer."),
    )
    valid_pixels = models.PositiveIntegerField(
        _("Pixels válidos"),
        default=0,
        help_text=_("Pixels livres de nuvem/sombra aprovados pela máscara Cloud Score+."),
    )
    valid_pixel_pct = models.DecimalField(
        _("Pixels válidos (%)"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual de pixels válidos dentro do polígono (0,00% a 100,00%)."),
    )
    cloud_score_threshold = models.DecimalField(
        _("Limiar Cloud Score+"),
        max_digits=4,
        decimal_places=2,
        default=Decimal("0.65"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("1"))],
        help_text=_("Limiar mínimo da banda Cloud Score+ utilizado para aceitar o pixel."),
    )
    scale_m = models.PositiveSmallIntegerField(
        _("Resolução (m)"),
        default=20,
        help_text=_("Escala espacial em metros usada na redução no provedor."),
    )
    buffer_applied_m = models.DecimalField(
        _("Buffer interno aplicado (m)"),
        max_digits=6,
        decimal_places=2,
        default=Decimal("-15.00"),
        help_text=_("Buffer negativo aplicado na borda do talhão para evitar pixels mistos."),
    )

    # NDVI (overall vegetative vigor and early canopy cover)
    ndvi_mean = _optical_stat_field(
        _("NDVI médio"), _("Média de NDVI no talhão."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndvi_std_dev = _optical_stat_field(
        _("NDVI desvio padrão"), _("Desvio padrão espacial de NDVI (uniformidade do talhão)."), min_val=Decimal("0")
    )
    ndvi_p10 = _optical_stat_field(
        _("NDVI p10"), _("Percentil 10 de NDVI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndvi_p50 = _optical_stat_field(
        _("NDVI mediana (p50)"), _("Percentil 50 de NDVI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndvi_p90 = _optical_stat_field(
        _("NDVI p90"), _("Percentil 90 de NDVI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )

    # NDRE (chlorophyll-sensitive during reproductive stages R1-R5)
    ndre_mean = _optical_stat_field(
        _("NDRE médio"), _("Média de NDRE no talhão."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndre_std_dev = _optical_stat_field(
        _("NDRE desvio padrão"), _("Desvio padrão espacial de NDRE."), min_val=Decimal("0")
    )
    ndre_p10 = _optical_stat_field(
        _("NDRE p10"), _("Percentil 10 de NDRE."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndre_p50 = _optical_stat_field(
        _("NDRE mediana (p50)"), _("Percentil 50 de NDRE."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndre_p90 = _optical_stat_field(
        _("NDRE p90"), _("Percentil 90 de NDRE."), min_val=Decimal("-1"), max_val=Decimal("1")
    )

    # EVI (dense canopy biomass without early saturation)
    evi_mean = _optical_stat_field(_("EVI médio"), _("Média de EVI no talhão."))
    evi_std_dev = _optical_stat_field(
        _("EVI desvio padrão"), _("Desvio padrão espacial de EVI."), min_val=Decimal("0")
    )
    evi_p10 = _optical_stat_field(_("EVI p10"), _("Percentil 10 de EVI."))
    evi_p50 = _optical_stat_field(_("EVI mediana (p50)"), _("Percentil 50 de EVI."))
    evi_p90 = _optical_stat_field(_("EVI p90"), _("Percentil 90 de EVI."))

    # NDMI (canopy moisture / water stress)
    ndmi_mean = _optical_stat_field(
        _("NDMI médio"), _("Média de NDMI no talhão."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndmi_std_dev = _optical_stat_field(
        _("NDMI desvio padrão"), _("Desvio padrão espacial de NDMI."), min_val=Decimal("0")
    )
    ndmi_p10 = _optical_stat_field(
        _("NDMI p10"), _("Percentil 10 de NDMI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndmi_p50 = _optical_stat_field(
        _("NDMI mediana (p50)"), _("Percentil 50 de NDMI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    ndmi_p90 = _optical_stat_field(
        _("NDMI p90"), _("Percentil 90 de NDMI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )

    # BSI (bare soil index before planting and post-harvest)
    bsi_mean = _optical_stat_field(
        _("BSI médio"), _("Média de BSI no talhão."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    bsi_std_dev = _optical_stat_field(
        _("BSI desvio padrão"), _("Desvio padrão espacial de BSI."), min_val=Decimal("0")
    )
    bsi_p10 = _optical_stat_field(
        _("BSI p10"), _("Percentil 10 de BSI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    bsi_p50 = _optical_stat_field(
        _("BSI mediana (p50)"), _("Percentil 50 de BSI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    bsi_p90 = _optical_stat_field(
        _("BSI p90"), _("Percentil 90 de BSI."), min_val=Decimal("-1"), max_val=Decimal("1")
    )

    # NBR (burn scar / severe disturbance)
    nbr_mean = _optical_stat_field(
        _("NBR médio"), _("Média de NBR no talhão."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    nbr_std_dev = _optical_stat_field(
        _("NBR desvio padrão"), _("Desvio padrão espacial de NBR."), min_val=Decimal("0")
    )
    nbr_p10 = _optical_stat_field(
        _("NBR p10"), _("Percentil 10 de NBR."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    nbr_p50 = _optical_stat_field(
        _("NBR mediana (p50)"), _("Percentil 50 de NBR."), min_val=Decimal("-1"), max_val=Decimal("1")
    )
    nbr_p90 = _optical_stat_field(
        _("NBR p90"), _("Percentil 90 de NBR."), min_val=Decimal("-1"), max_val=Decimal("1")
    )

    created_at = models.DateTimeField(_("Criado em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizado em"), auto_now=True)

    class Meta:
        verbose_name = _("Observação óptica (Sentinel-2)")
        verbose_name_plural = _("Observações ópticas (Sentinel-2)")
        ordering = ["-observed_at", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["field_plot", "observed_at", "satellite", "series_kind"],
                name="uniq_optical_plot_date_satellite",
            )
        ]
        indexes = [
            models.Index(fields=["field_plot", "-observed_at"], name="geo_opt_plot_date_idx"),
            models.Index(
                fields=["field_plot", "series_kind", "-observed_at"],
                name="geo_opt_plot_kind_date_idx",
            ),
        ]

    def __str__(self) -> str:
        ndvi_label = self.ndvi_mean if self.ndvi_mean is not None else "-"
        return f"{self.field_plot.name} — {self.observed_at} (NDVI {ndvi_label})"

    def clean(self) -> None:
        super().clean()
        if self.window_start and self.window_end and self.window_start > self.window_end:
            raise ValidationError(
                {"window_end": _("O fim da janela não pode ser anterior ao início.")}
            )
        if self.total_pixels > 0 and self.valid_pixels > self.total_pixels:
            raise ValidationError(
                {"valid_pixels": _("Pixels válidos não podem exceder o total de pixels.")}
            )
        for prefix in ("ndvi", "ndre", "evi", "ndmi", "bsi", "nbr"):
            p10 = getattr(self, f"{prefix}_p10")
            p50 = getattr(self, f"{prefix}_p50")
            p90 = getattr(self, f"{prefix}_p90")
            if p10 is not None and p50 is not None and p10 > p50:
                raise ValidationError(
                    {f"{prefix}_p10": _("O percentil 10 não pode ser maior que a mediana (p50).")}
                )
            if p50 is not None and p90 is not None and p90 < p50:
                raise ValidationError(
                    {f"{prefix}_p90": _("O percentil 90 não pode ser menor que a mediana (p50).")}
                )


class PlotSarObservation(models.Model):
    """Orbit-separated Sentinel-1 SAR radar observation for cloud-penetrating monitoring.

    Stores VV and VH backscatter in decibels (converted from linear power in GEE),
    VH-VV dB ratio, and dpRVI, keeping separate series per `orbit_pass` and
    `relative_orbit_number` to detect harvest or structural changes during rainy
    periods without false positives from incidence-angle shifts.
    """

    class OrbitPass(models.TextChoices):
        ASCENDING = "ASCENDING", _("Ascendente (ASCENDING)")
        DESCENDING = "DESCENDING", _("Descendente (DESCENDING)")

    class Source(models.TextChoices):
        GEE = "gee", "Google Earth Engine"
        STAC = "stac", "STAC / Copernicus"
        MANUAL = "manual", _("Manual / Teste")

    field_plot = models.ForeignKey(
        FieldPlot,
        on_delete=models.CASCADE,
        related_name="sar_observations",
        verbose_name=_("Talhão"),
        help_text=_("Talhão monitorado ao qual pertence esta leitura de radar SAR."),
    )
    observed_at = models.DateField(
        _("Data da passagem"),
        db_index=True,
        help_text=_("Data de aquisição da cena Sentinel-1."),
    )
    satellite = models.CharField(
        _("Satélite / Sensor"),
        max_length=40,
        default="Sentinel-1",
        help_text=_("Sensor SAR de origem (ex.: Sentinel-1)."),
    )
    source = models.CharField(
        _("Provedor de coleta"),
        max_length=24,
        choices=Source.choices,
        default=Source.GEE,
        help_text=_("Conector utilizado para extrair os valores de radar."),
    )
    scene_id = models.CharField(
        _("ID da cena"),
        max_length=128,
        blank=True,
        default="",
        help_text=_("Identificador da cena SAR no provedor para rastreabilidade."),
    )
    orbit_pass = models.CharField(
        _("Direção da órbita"),
        max_length=16,
        choices=OrbitPass.choices,
        db_index=True,
        help_text=_("Direção orbital do satélite (ASCENDING ou DESCENDING)."),
    )
    relative_orbit_number = models.PositiveSmallIntegerField(
        _("Número da órbita relativa"),
        null=True,
        blank=True,
        help_text=_("Órbita relativa para comparar apenas passagens com geometria idêntica."),
    )
    valid_pixels = models.PositiveIntegerField(
        _("Pixels válidos"),
        default=0,
        help_text=_("Quantidade de pixels válidos avaliados na geometria do talhão."),
    )
    vv_db = models.DecimalField(
        _("VV (dB)"),
        max_digits=7,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_("Média espacial de retroespalhamento VV convertida para decibéis (dB)."),
    )
    vh_db = models.DecimalField(
        _("VH (dB)"),
        max_digits=7,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_("Média espacial de retroespalhamento VH convertida para decibéis (dB)."),
    )
    vh_vv_diff_db = models.DecimalField(
        _("Diferença VH - VV (dB)"),
        max_digits=7,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_("Razão polarimétrica VH/VV expressa em dB (VH_dB - VV_dB)."),
    )
    dp_rvi = models.DecimalField(
        _("dpRVI"),
        max_digits=6,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("1"))],
        help_text=_("Dual-Pol Radar Vegetation Index (0,0000 a 1,0000)."),
    )
    created_at = models.DateTimeField(_("Criado em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizado em"), auto_now=True)

    class Meta:
        verbose_name = _("Observação SAR (Sentinel-1)")
        verbose_name_plural = _("Observações SAR (Sentinel-1)")
        ordering = ["-observed_at", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["field_plot", "observed_at", "orbit_pass", "relative_orbit_number"],
                nulls_distinct=False,
                name="uniq_sar_plot_date_orbit",
            )
        ]
        indexes = [
            models.Index(
                fields=["field_plot", "orbit_pass", "-observed_at"],
                name="geo_sar_plot_orbit_date_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.field_plot.name} — {self.observed_at} ({self.orbit_pass})"


class PlotLandUseHistory(models.Model):
    """Annual MapBiomas land-use/land-cover history and EUDR risk for a FieldPlot.

    Recorded on plot creation/update and refreshed once per year to identify
    consolidated cropland, recent pasture conversion, and any native vegetation
    loss after the EUDR cutoff date (2020-12-31).
    """

    field_plot = models.ForeignKey(
        FieldPlot,
        on_delete=models.CASCADE,
        related_name="land_use_histories",
        verbose_name=_("Talhão"),
        help_text=_("Talhão avaliado no histórico anual do MapBiomas."),
    )
    mapbiomas_collection = models.CharField(
        _("Coleção MapBiomas"),
        max_length=40,
        default="collection9",
        help_text=_("Identificador da coleção MapBiomas utilizada (ex.: collection9)."),
    )
    year = models.PositiveSmallIntegerField(
        _("Ano de referência"),
        db_index=True,
        validators=[MinValueValidator(1985), MaxValueValidator(2100)],
        help_text=_("Ano da classificação anual de uso do solo."),
    )
    total_area_ha = models.DecimalField(
        _("Área total classificada (ha)"),
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área total contabilizada nos pixels do MapBiomas dentro do talhão."),
    )
    native_veg_ha = models.DecimalField(
        _("Vegetação nativa (ha)"),
        max_digits=12,
        decimal_places=4,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_("Área ocupada por classes de vegetação nativa no ano."),
    )
    native_veg_pct = models.DecimalField(
        _("Vegetação nativa (%)"),
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual de vegetação nativa no ano."),
    )
    agriculture_pct = models.DecimalField(
        _("Agricultura (%)"),
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual de classes agrícolas (ex.: soja, lavoura temporária) no ano."),
    )
    pasture_pct = models.DecimalField(
        _("Pastagem (%)"),
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual de pastagem no ano."),
    )
    other_pct = models.DecimalField(
        _("Outros usos (%)"),
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual das demais classes de cobertura no ano."),
    )
    class_breakdown_json = models.JSONField(
        _("Detalhamento por classe MapBiomas"),
        default=dict,
        blank=True,
        help_text=_("Dicionário JSON com área (ha) e percentual por código de classe MapBiomas."),
    )
    native_veg_pct_2020 = models.DecimalField(
        _("Vegetação nativa em 2020 (%)"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual de vegetação nativa registrado na linha de base EUDR (2020)."),
    )
    post_2020_native_veg_loss_pct = models.DecimalField(
        _("Perda de vegetação pós-2020 (%)"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Redução percentual de vegetação nativa comparada à linha de base de 2020."),
    )
    eudr_conversion_alert = models.BooleanField(
        _("Alerta de conversão pós-2020 (EUDR)"),
        default=False,
        db_index=True,
        help_text=_("Indica possível conversão de vegetação nativa após 31/12/2020."),
    )
    created_at = models.DateTimeField(_("Criado em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizado em"), auto_now=True)

    class Meta:
        verbose_name = _("Histórico de uso do solo (MapBiomas)")
        verbose_name_plural = _("Históricos de uso do solo (MapBiomas)")
        ordering = ["-year", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["field_plot", "mapbiomas_collection", "year"],
                name="uniq_land_use_plot_col_year",
            )
        ]
        indexes = [
            models.Index(fields=["field_plot", "-year"], name="geo_land_use_plot_year_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.field_plot.name} — {self.year} ({self.mapbiomas_collection})"


def _pct_field(verbose_name: str, help_text: str) -> models.DecimalField:
    """Create a nullable 2-decimal percentage field in [0, 100]."""
    return models.DecimalField(
        verbose_name,
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=help_text,
    )


class PlotInsight(models.Model):
    """Precomputed agronomic, compliance, and land-use summary row per FieldPlot.

    Populated asynchronously after satellite/compliance updates so farm dashboards
    with 50+ plots can filter, rank attention items, and sum hectares directly from
    PostgreSQL without recomputing time-series metrics on page load.
    """

    class CoverageStage(models.TextChoices):
        NO_READING = "no_reading", _("Sem leitura")
        BARE_SOIL = "bare_soil", _("Solo exposto / Pré-plantio")
        EMERGENCE = "emergence", _("Emergência / Desenvolvimento inicial")
        VEGETATIVE = "vegetative", _("Crescimento vegetativo")
        DENSE_CANOPY = "dense_canopy", _("Dossel fechado / Pico vegetativo")

    class AlertLevel(models.TextChoices):
        NONE = "none", _("Sem alerta")
        INFO = "info", _("Informativo")
        WARNING = "warning", _("Atenção")
        CRITICAL = "critical", _("Crítico")

    field_plot = models.OneToOneField(
        FieldPlot,
        on_delete=models.CASCADE,
        related_name="insight",
        verbose_name=_("Talhão"),
        help_text=_("Talhão ao qual este resumo pré-calculado pertence."),
    )
    coverage_stage = models.CharField(
        _("Faixa de cobertura"),
        max_length=24,
        choices=CoverageStage.choices,
        default=CoverageStage.NO_READING,
        db_index=True,
        help_text=_("Classificação espectral atual do talhão conforme último NDVI válido."),
    )
    latest_observed_at = models.DateField(
        _("Data da última leitura óptica"),
        null=True,
        blank=True,
        help_text=_("Data da observação Sentinel-2 válida mais recente considerada."),
    )
    days_since_optical = models.PositiveIntegerField(
        _("Dias sem leitura óptica"),
        null=True,
        blank=True,
        help_text=_("Dias entre a leitura óptica válida mais recente e o cálculo do resumo."),
    )
    latest_ndvi = _optical_stat_field(
        _("NDVI mais recente"),
        _("Média de NDVI na última leitura válida."),
        min_val=Decimal("-1"),
        max_val=Decimal("1"),
    )
    latest_ndre = _optical_stat_field(
        _("NDRE mais recente"),
        _("Média de NDRE na última leitura válida."),
        min_val=Decimal("-1"),
        max_val=Decimal("1"),
    )
    latest_ndmi = _optical_stat_field(
        _("NDMI mais recente"),
        _("Média de NDMI na última leitura válida."),
        min_val=Decimal("-1"),
        max_val=Decimal("1"),
    )
    latest_bsi = _optical_stat_field(
        _("BSI mais recente"),
        _("Média de BSI na última leitura válida."),
        min_val=Decimal("-1"),
        max_val=Decimal("1"),
    )
    ndvi_std_dev = _optical_stat_field(
        _("NDVI desvio padrão"), _("Desvio padrão espacial de NDVI na última leitura."), min_val=Decimal("0")
    )
    ndvi_spread = _optical_stat_field(
        _("Amplitude espacial NDVI (p90 - p10)"),
        _("Diferença entre p90 e p10 de NDVI na última leitura válida."),
        min_val=Decimal("0"),
    )
    compliance_status = models.CharField(
        _("Status de conformidade"),
        max_length=16,
        choices=ComplianceCheck.Status.choices,
        blank=True,
        default="",
        db_index=True,
        help_text=_("Status da checagem socioambiental mais recente do talhão."),
    )
    eudr_alert = models.BooleanField(
        _("Alerta EUDR pós-2020"),
        default=False,
        db_index=True,
        help_text=_("Indica perda relevante de vegetação nativa após 31/12/2020."),
    )
    land_use_year = models.PositiveSmallIntegerField(
        _("Ano base MapBiomas"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1985), MaxValueValidator(2100)],
        help_text=_("Ano mais recente do histórico MapBiomas considerado."),
    )
    soy_pct = _pct_field(
        _("Soja MapBiomas (%)"),
        _("Percentual do talhão classificado como Soja (código 39) no ano base."),
    )
    other_crops_pct = _pct_field(
        _("Outras lavouras MapBiomas (%)"),
        _("Percentual de outras classes agrícolas no histórico MapBiomas."),
    )
    pasture_pct = _pct_field(
        _("Pastagem MapBiomas (%)"),
        _("Percentual do talhão em pastagem no ano base do MapBiomas."),
    )
    native_veg_pct = _pct_field(
        _("Vegetação nativa MapBiomas (%)"),
        _("Percentual do talhão com vegetação nativa no ano base do MapBiomas."),
    )
    other_land_use_pct = _pct_field(
        _("Outros usos MapBiomas (%)"),
        _("Percentual das demais classes (água, urbano, infraestrutura etc.)."),
    )
    alert_level = models.CharField(
        _("Nível de alerta"),
        max_length=16,
        choices=AlertLevel.choices,
        default=AlertLevel.NONE,
        db_index=True,
        help_text=_("Severidade consolidada para priorização na tela da fazenda."),
    )
    alert_codes = models.JSONField(
        _("Códigos de alerta"),
        default=list,
        blank=True,
        help_text=_("Lista ordenada de códigos objetivos de atenção ativos no talhão."),
    )
    alert_reasons = models.JSONField(
        _("Motivos de alerta"),
        default=list,
        blank=True,
        help_text=_("Lista estruturada com código, nível e explicação legível de cada alerta."),
    )
    computed_at = models.DateTimeField(
        _("Calculado em"),
        db_index=True,
        help_text=_("Data e hora em que este resumo foi recalculado."),
    )
    created_at = models.DateTimeField(_("Criado em"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Atualizado em"), auto_now=True)

    class Meta:
        verbose_name = _("Resumo analítico do talhão")
        verbose_name_plural = _("Resumos analíticos dos talhões")
        ordering = ["-computed_at", "-created_at"]
        indexes = [
            models.Index(fields=["alert_level", "-computed_at"], name="geo_insight_alert_time_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.field_plot.name} — {self.get_coverage_stage_display()} ({self.get_alert_level_display()})"
