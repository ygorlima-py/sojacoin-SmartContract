from decimal import Decimal

from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from geomonitoring.utils.geometry import calculate_area_ha, normalize_to_multipolygon


class FarmProperty(models.Model):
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
        ]

    def __str__(self) -> str:
        if self.state_uf:
            return f"{self.name} ({self.state_uf})"
        return self.name

    def _normalize_fields(self) -> None:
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


class NdviObservation(models.Model):
    """Satellite NDVI time-series observation for an authenticated FieldPlot.

    Populated periodically (default every 7 days) by the Docker worker via
    Google Earth Engine or an open STAC/Copernicus connector, never exposed
    to unauthenticated landing-page queries.
    """

    class Source(models.TextChoices):
        GEE = "gee", "Google Earth Engine"
        STAC = "stac", "STAC / Copernicus"
        MANUAL = "manual", _("Manual / Teste")

    field_plot = models.ForeignKey(
        FieldPlot,
        on_delete=models.CASCADE,
        related_name="ndvi_observations",
        verbose_name=_("Talhão"),
        help_text=_("Talhão monitorado ao qual pertence esta leitura de índice de vegetação (NDVI)."),
    )
    acquired_date = models.DateField(
        _("Data da imagem"),
        db_index=True,
        help_text=_("Data de aquisição da cena de satélite sobre a área do talhão."),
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
        help_text=_("Conector utilizado para extrair os valores de NDVI."),
    )
    cloud_cover_pct = models.DecimalField(
        _("Cobertura de nuvens (%)"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=_("Percentual estimado de nuvens sobre a cena/talhão (0,00% a 100,00%)."),
    )
    ndvi_mean = models.DecimalField(
        _("NDVI médio"),
        max_digits=5,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("-1")), MaxValueValidator(Decimal("1"))],
        help_text=_("Valor médio de NDVI no polígono do talhão (escala de -1,0000 a +1,0000)."),
    )
    ndvi_min = models.DecimalField(
        _("NDVI mínimo"),
        max_digits=5,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("-1")), MaxValueValidator(Decimal("1"))],
        help_text=_("Menor valor de NDVI registrado dentro do polígono do talhão na data."),
    )
    ndvi_max = models.DecimalField(
        _("NDVI máximo"),
        max_digits=5,
        decimal_places=4,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("-1")), MaxValueValidator(Decimal("1"))],
        help_text=_("Maior valor de NDVI registrado dentro do polígono do talhão na data."),
    )
    scene_id = models.CharField(
        _("ID da cena"),
        max_length=128,
        blank=True,
        default="",
        help_text=_("Identificador opcional da cena no provedor de satélite para rastreabilidade."),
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
        verbose_name = _("Observação NDVI")
        verbose_name_plural = _("Observações NDVI")
        ordering = ["-acquired_date", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["field_plot", "acquired_date", "satellite"],
                name="uniq_ndvi_plot_date_satellite",
            )
        ]
        indexes = [
            models.Index(fields=["field_plot", "-acquired_date"], name="geo_ndvi_plot_date_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.field_plot.name} — {self.acquired_date} (NDVI {self.ndvi_mean})"

    def clean(self) -> None:
        super().clean()
        if (
            self.ndvi_min is not None
            and self.ndvi_mean is not None
            and self.ndvi_min > self.ndvi_mean
        ):
            raise ValidationError(
                {"ndvi_min": _("O NDVI mínimo não pode ser maior que o NDVI médio.")}
            )
        if (
            self.ndvi_max is not None
            and self.ndvi_mean is not None
            and self.ndvi_max < self.ndvi_mean
        ):
            raise ValidationError(
                {"ndvi_max": _("O NDVI máximo não pode ser menor que o NDVI médio.")}
            )
