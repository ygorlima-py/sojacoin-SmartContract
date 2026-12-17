# Geomonitoring (`geomonitoring`)

Módulo off-chain do SojaCoin voltado ao **monitoramento geoespacial por satélite** (NDVI) e **cruzamento socioambiental** (IBAMA, CAR, PRODES, FUNAI e ICMBio) de talhões agrícolas.

Este módulo **não grava transações na blockchain** e foi desenhado para atender três níveis de uso sem duplicação de código:

1. **Landing page aberta (sem login):** checagem pontual de conformidade socioambiental (IBAMA / CAR / PRODES / Terras Indígenas / Unidades de Conservação) consultando exclusivamente o **PostGIS local** (custo zero de API externa, resposta em milissegundos, protegida por rate-limit).
2. **Usuário logado avulso ("só monitoramento"):** conta autenticada que cadastra propriedades/talhões sem precisar ter empresa, unidade ou contratos blockchain no SojaCoin.
3. **Armazém / ERP Blockchain (SojaCoin):** talhões e verificações ligados opcionalmente a uma `Company` e a um `Participant`, exibindo alertas socioambientais e histórico de NDVI diretamente na jornada de recebimento de cargas.

---

## Os 2 fluxos principais

### Fluxo 1 — NDVI (somente usuários logados)
- O usuário **importa** o polígono do talhão (`.kml`, `.kmz`, `.geojson`, `.zip` Shapefile) ou **desenha** no mapa (Leaflet) e salva no banco.
- Um serviço agendado em **Docker** roda a cada **7 dias** (`GEOMONITORING_NDVI_INTERVAL_DAYS = 7`), aciona o conector de satélite (`app/integrations/satellite.py` → Google Earth Engine / coleção Sentinel-2 `COPERNICUS/S2_SR_HARMONIZED`, ou alternativa aberta) e salva a leitura (`ndvi_mean`, `ndvi_min`, `ndvi_max`, cobertura de nuvens, data da imagem) no banco.
- Uma coleta inicial é disparada logo após o cadastro do talhão para não aguardar 7 dias pela primeira série histórica.

### Fluxo 2 — Conformidade IBAMA, CAR e desmatamento (base em background + Tool sob demanda)
- **Atualização em background (Docker semanal):** comando Django baixa as bases públicas gratuitas oficiais (Áreas Embargadas do IBAMA, PRODES/INPE, FUNAI, ICMBio e perímetros do SICAR/CAR) e importa no **PostGIS** com índice espacial **GiST**.
- **Tool sob demanda (`check_polygon_compliance(geom)`):** acionada tanto pela landing aberta quanto ao salvar o talhão / registrar recebimento no ERP. Consulta o **PostGIS local** para calcular interseção e área sobreposta em hectares sem depender da disponibilidade dos portais governamentais no momento do clique.

---

## Esboço dos models (GeoDjango / PostGIS)

> **Desacoplamento:** `company` e `participant` permanecem opcionais (`null=True`) para que o mesmo modelo atenda usuários independentes e empresas do ERP.

- **`FarmProperty`** — `owner_user`, `company` (nullable), `participant` (nullable), `name`, `car_code`, `car_status`, `area_ha`, `geom` (`MultiPolygonField`, SRID `4326`).
- **`FieldPlot`** — `created_by`, `farm_property` (nullable), `name`, `source_format`, `source_file` (`private_media/`), `area_ha`, `geom` (`MultiPolygonField`, SRID `4326`), `is_monitoring_active`.
- **`ReferenceGeoLayerPolygon`** (ou tabelas separadas por camada) — polígonos públicos de referência (`ibama_embargo`, `prodes`, `car`, `indigenous_land`, `conservation_unit`) com índice `GIST`.
- **`ComplianceCheck`** — snapshot de cruzamento (`field_plot` nullable para checagens da landing, status `clean` / `warning` / `blocked`, hectares sobrepostos por camada, `details_json`, `created_at`).
- **`PlotOpticalObservation`** *(evolution of `NdviObservation`)* — weekly optical time-series (Sentinel-2 + Cloud Score+ + `-15 m` interior buffer) per plot (`field_plot`, `observed_at`, `window_start`, `window_end`, `valid_pixel_pct`, `cloud_score_threshold`, mean/std_dev/p10/p50/p90 for `ndvi`, `ndre`, `evi`, `ndmi`, `bsi`, `nbr`).
- **`PlotSarObservation`** — Sentinel-1 SAR radar readings separated by orbit (`field_plot`, `observed_at`, `orbit_pass`, `relative_orbit_number`, `vv_db`, `vh_db`, `vh_vv_diff_db`, `dp_rvi`) to detect harvest and structural changes even under cloud cover.
- **`PlotLandUseHistory`** — annual MapBiomas land-use history (`field_plot`, `mapbiomas_collection`, `year`, `total_area_ha`, `native_veg_ha`, `native_veg_pct`, `agriculture_pct`, `pasture_pct`, `class_breakdown_json`, `native_veg_pct_2020`, `post_2020_native_veg_loss_pct`, `eudr_conversion_alert`).
- **`PlotInsight`** — precomputed agronomic, compliance, and MapBiomas summary per plot (`field_plot`, `coverage_stage`, `latest_observed_at`, `days_since_optical`, `latest_ndvi`, `latest_ndre`, `latest_ndmi`, `latest_bsi`, `compliance_status`, `eudr_alert`, `soy_pct`, `other_crops_pct`, `pasture_pct`, `native_veg_pct`, `alert_level`, `alert_codes`, `alert_reasons`, `computed_at`).

---

## Estrutura inicial do app

```text
app/geomonitoring/
├── README.md                 # Este esboço arquitetural
├── apps.py                   # GeomonitoringConfig
├── urls.py                   # Namespace 'geomonitoring' (rotas públicas e autenticadas)
├── models.py                 # Models GeoDjango (após ativação do PostGIS)
├── views.py                  # Views da landing aberta e painel de monitoramento
├── services/                 # Regras puras (importação geo, tool PostGIS, NDVI)
└── management/commands/      # Jobs Docker (sync_geo_layers, collect_ndvi)
```

---

## Variáveis de ambiente previstas (`app/.env`)

- `GEOMONITORING_MAX_GEO_FILE_SIZE`: limite em bytes para arquivos KML/KMZ/GeoJSON/Shapefile (padrão `10 MiB`).
- `GEOMONITORING_NDVI_INTERVAL_DAYS`: frequência padrão de coleta NDVI pelo worker (padrão `7` dias).
- `GEE_SERVICE_ACCOUNT_EMAIL` / `GEE_PRIVATE_KEY_PATH`: credenciais opcionais para o conector Google Earth Engine.

---

## Roadmap de implementação por etapas

1. **Etapa 1 — Infraestrutura PostGIS + Docker:** configurar `docker-compose.yml` com PostgreSQL + PostGIS, instalar dependências espaciais (`GDAL`/`GEOS`/`PROJ` + `psycopg[binary]`) e habilitar `django.contrib.gis` em `config/settings.py`.
2. **Etapa 2 — Cadastro e desenho de talhões:** upload de KML/KMZ/GeoJSON/Shapefile + desenho no mapa Leaflet + cálculo de área em hectares.
3. **Etapa 3 — Sync IBAMA / CAR / PRODES + Tool de conformidade:** comando `sync_geo_layers` + serviço `check_polygon_compliance(geom)` + rota pública para landing e painel logado.
4. **Etapa 4 — Conector NDVI + Worker Docker (7 dias):** módulo `app/integrations/satellite.py` + comando `collect_ndvi` + gráficos temporais e alerta no módulo `receipts`.
