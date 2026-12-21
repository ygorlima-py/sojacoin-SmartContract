# Geomonitoring (`geomonitoring`)

Módulo off-chain do SojaCoin responsável pelo **monitoramento geoespacial por satélite** (óptico Sentinel-2 e radar Sentinel-1 SAR), **análise de uso do solo e EUDR** (MapBiomas) e **verificação de conformidade socioambiental** em PostGIS local (IBAMA, SICAR/CAR, PRODES, FUNAI e ICMBio).

O módulo é desacoplado da camada blockchain e atende propriedades e talhões vinculados a uma `Company` (e opcionalmente a um `Participant`), oferecendo acompanhamento contínuo tanto para originação quanto para gestão de lavouras no ERP.

---

## Principais Capacidades

### 1. Cadastro e Gestão Geoespacial (`FarmProperty` e `FieldPlot`)
- Importação de polígonos nos formatos `.kml`, `.kmz`, `.geojson` e `.zip` (Shapefile) via `services/geo_import.py`, ou desenho/edição diretamente no mapa Leaflet (`geomonitoring_maps.js`).
- Normalização geométrica em `MultiPolygonField` (SRID `4326`), cálculo automático de área em hectares e armazenamento seguro dos arquivos originais em `private_media/`.

### 2. Conformidade Socioambiental Local (PostGIS)
- **Sincronização em background (`clients/` + `services/layer_sync.py`):** download e ingestão periódica das bases públicas oficiais (Embargos IBAMA, PRODES/INPE, Terras Indígenas FUNAI, Unidades de Conservação ICMBio e perímetros SICAR/CAR) na tabela `ReferenceGeoLayerPolygon` com índice espacial `GiST`.
- **Cruzamento sob demanda (`services/compliance.py`):** calcula interseções e áreas sobrepostas em hectares diretamente no PostGIS local (sem depender da disponibilidade de APIs externas no momento da consulta), persistindo snapshots em `ComplianceCheck` (`clean`, `warning`, `blocked`).

### 3. Monitoramento Multiespectral, Radar e Uso do Solo
- **Série óptica semanal (`PlotOpticalObservation`):** coleta via Google Earth Engine (Sentinel-2 `COPERNICUS/S2_SR_HARMONIZED` com máscara Cloud Score+ e buffer interno de `-15 m`), registrando cobertura de pixels válidos e estatísticas (`mean`, `std_dev`, `p10`, `p50`, `p90`) para `NDVI`, `NDRE`, `EVI`, `NDMI`, `BSI` e `NBR`.
- **Série radar (`PlotSarObservation`):** leituras Sentinel-1 SAR (`VV`, `VH`, `VH-VV`, `DpRVI`) separadas por órbita para acompanhamento estrutural e de colheita mesmo sob cobertura de nuvens.
- **Histórico MapBiomas e EUDR (`PlotLandUseHistory`):** série anual de uso e cobertura do solo (soja, outras culturas, pastagem, vegetação nativa) e indicador de perda de vegetação nativa pós-2020 (`eudr_conversion_alert`).

### 4. Insights Agronômicos e Visão da Fazenda (`PlotInsight`)
- Classificação de cobertura em 4 estágios fenológicos (`Solo exposto / Pré-plantio`, `Emergência / Desenvolvimento inicial`, `Crescimento vegetativo`, `Dossel fechado / Pico vegetativo`, além de `Sem leitura`).
- Detecção de desuniformidade espacial (`ndvi_std_dev` e `p90 - p10`) e comparação de umidade foliar (`NDMI`) em relação aos talhões pares da mesma fazenda (mediana e MAD).
- Consolidação em hectares na página da fazenda (`erp_farm_detail.html`): balanço de conformidade/EUDR, foto atual da cobertura e composição histórica MapBiomas.

### 5. Mapas de Vigor por Pixel sob Demanda (`services/optical_tiles.py`)
- Geração sob demanda de camadas raster temporárias no Google Earth Engine (`getMapId`) para `NDVI`, `NDMI`, `NDRE`, `EVI`, `BSI` e `NBR`, recortadas ao polígono do talhão sem armazenar arquivos raster pesados no banco.
- Cache em Redis (TTL de 60 minutos) e deduplicação de requisições simultâneas via lock em Redis.
- Geração assíncrona na fila Celery (`fetch_optical_tile_layer_task`) com retorno `202 Accepted` e polling automático no frontend (`ErpCeleryTaskStatusView`).
- Disponível nas abas `Compliance / Limites` | `Mapa de Vigor (NDVI)` do detalhe do talhão e em modal interativo (`#vigor-map-modal`) ao clicar nos pontos dos gráficos de monitoramento.

### 6. Comparação Multissafras (`services/season_history.py`)
- Comparação assíncrona entre safras anteriores por talhão (`compare_previous_seasons_task` + `ErpPlotSeasonComparisonView`), permitindo sobrepor curvas históricas nos gráficos do painel.

### 7. Filas Assíncronas e Agendamento (`tasks.py` + `django-celery-beat`)
- Coleta inicial imediata ao cadastrar novos talhões (`collect_initial_plot_satellite_task`).
- Tarefas periódicas gerenciáveis via Django Admin (`DatabaseScheduler`):
  - `geomonitoring-weekly-satellite` (`collect_weekly_satellite_task`)
  - `geomonitoring-sync-geo-layers` (`sync_geo_layers_task`)

---

## Estrutura do Módulo

```text
app/geomonitoring/
├── README.md
├── admin.py                  # Registro no Django Admin
├── apps.py                   # GeomonitoringConfig
├── exceptions.py             # Exceções de domínio do módulo
├── forms.py                  # Formulários de fazenda e talhão
├── models.py                 # FarmProperty, FieldPlot, ReferenceGeoLayerPolygon, ComplianceCheck,
│                             # PlotOpticalObservation, PlotSarObservation, PlotLandUseHistory, PlotInsight
├── tasks.py                  # Tasks Celery (satélite, camadas geo, safras, optical tiles)
├── types.py                  # Contratos tipados e limiares (InsightThresholds, DTOs)
├── urls.py                   # Rotas ERP com escopo de company_id
├── clients/                  # Clientes das bases públicas (IBAMA, PRODES, FUNAI, ICMBio, SICAR, WFS)
├── management/commands/      # Comandos CLI (collect_satellite, sync_geo_layers)
├── rules/                    # Regras de autorização e acesso por empresa/usuário
├── services/                 # Regras de negócio desacopladas de views/HTTP
│   ├── compliance.py         # Cruzamento espacial PostGIS
│   ├── farms.py              # Operações e métricas de propriedades
│   ├── geo_import.py         # Parse e validação de KML/KMZ/GeoJSON/Shapefile
│   ├── insights.py           # Cálculo puro de estágios, alertas e MapBiomas
│   ├── layer_sync.py         # Sincronização de camadas públicas no PostGIS
│   ├── optical_tiles.py      # Cache, lock Redis e geração de tile URLs (GEE)
│   ├── plots.py              # Ciclo de vida de talhões e snapshots
│   ├── presentation.py       # Serialização de payloads para UI/gráficos
│   ├── satellite_sync.py     # Orquestração de coleta óptica, SAR e MapBiomas
│   └── season_history.py     # Consulta e comparação entre safras
├── static/geomonitoring/     # CSS, mapas Leaflet (geomonitoring_maps.js) e Chart.js (satellite_charts.js)
├── templates/geomonitoring/  # Templates ERP (dashboard, fazenda, talhão, modais e parciais)
├── tests/                    # Testes unitários, de integração, views, Celery e UI
├── utils/                    # Utilitários geométricos
└── views/                    # Views ERP (erp_farms.py, erp_plots.py, mixins.py)
```

---

## Comandos de Manutenção

```bash
# Sincronizar camadas socioambientais oficiais no PostGIS
python manage.py sync_geo_layers

# Executar coleta de satélite para os talhões ativos
python manage.py collect_satellite
```

Em produção/Docker, essas rotinas são executadas automaticamente pelos workers **Celery** e agendadas pelo **Celery Beat** (`django-celery-beat`).

---

## Variáveis de Ambiente Relacionadas (`app/.env`)

- `GEOMONITORING_MAX_GEO_FILE_SIZE`: limite em bytes para arquivos geoespaciais enviados (padrão `10 MiB`).
- `GEOMONITORING_NDVI_INTERVAL_DAYS`: intervalo padrão de monitoramento semanal por satélite (padrão `7` dias).
- `GEE_SERVICE_ACCOUNT_EMAIL` / `GEE_PRIVATE_KEY_PATH`: credenciais da Service Account para o conector Google Earth Engine (`app/integrations/satellite.py`). Para geração de mapas de vigor sob demanda (`getMapId`), a conta de serviço precisa da permissão `roles/earthengine.writer` no projeto GCP.
