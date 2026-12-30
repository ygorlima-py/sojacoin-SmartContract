# SojaCoin

[English](README.md) | **Português**

O SojaCoin é uma plataforma SaaS para o agronegócio brasileiro voltada a revendas agrícolas, originadores/hedgers independentes e operações de campo. O sistema reúne **gestão comercial de Barter**, **garantias em CPR Física**, **contratos e liquidações com Tradings**, **recebimento físico em armazém** e **monitoramento geoespacial e por satélite** em uma arquitetura multi-tenant.

---

## Principais Funcionalidades

1. **Contas e Workspaces (`accounts`, `companies`):**
   - Cadastro self-service (`/accounts/signup/`) com criação automática de **Conta Pessoal** para operar produtores, fazendas, talhões, pedidos em barter, CPRs e contratos de forma individual.
   - Criação de **Contas Empresariais** (`/companies/new/`) e migração de Conta Pessoal para Empresarial (`/companies/<company_id>/migrate/`) mantendo os dados existentes e liberando unidades/armazéns e convites de equipe.
2. **Controle de Acesso e Permissões (`companies`):**
   - Permissões em dois eixos por colaborador: **alcance de visualização** (tudo da empresa, unidades selecionadas ou apenas registros sob responsabilidade do usuário) e **permissões por módulo** (produtores, pedidos, CPRs, contratos e recebimento no armazém).
   - Administradores de Contas Empresariais podem definir ou transferir carteiras completas de responsabilidade entre membros (mantendo histórico `created_by` e filial intactos) e desativar ou reativar vínculos na equipe sem afetar a Conta Pessoal do usuário.
   - Trilha de auditoria imutável registrando alterações de vínculo, permissões, acessos, transferências de carteira e migração de conta.
3. **Cadastro de Produtores (`participants`):**
   - Cadastro de produtores e contrapartes por empresa (PF/PJ, validação de CPF/CNPJ, busca de endereço por CEP e vínculo com filiais e propriedades).
4. **Geomonitoramento e Satélite (`geomonitoring`):**
   - Cadastro geoespacial de fazendas e talhões em PostGIS com importação de `.kml`, `.kmz`, `.geojson` e `.zip` (Shapefile) e edição interativa em mapa Leaflet.
   - Cruzamento local de conformidade socioambiental com bases IBAMA, SICAR/CAR, PRODES, FUNAI e ICMBio.
   - Coleta semanal Sentinel-2 (`NDVI`, `NDMI`, `NDRE`, `EVI`, `BSI`, `NBR`), radar Sentinel-1 SAR, histórico MapBiomas / EUDR, comparativo multi-safra e mapas de vigor sob demanda via Google Earth Engine processados de forma assíncrona com Celery e Redis.
5. **Barter, CPR Física e Contratos na Trading (`barter`):**
   - **Pedidos em Barter:** pacotes de insumos convertidos em sacas de soja (`60 kg/sc`), com anexo de múltiplas NF-e por leitura XML ou OCR assíncrono via OpenRouter.
   - **CPR Física:** títulos de garantia vinculados aos pedidos, fazendas de origem (com alertas EUDR) e terceiros credores.
   - **Contratos e Liquidações na Trading:** contratos (`CCV` + cessão de crédito), controle de entregas/romaneios, liquidações financeiras em R$ e abatimento automático a partir de recebimentos confirmados em armazém próprio.
   - Recálculo diário de vencimentos e inadimplência via Celery Beat.
6. **Recebimento em Armazém Próprio (`receipts`):**
   - Recebimento físico em empresas com armazém próprio, com registro de pesagem, descontos de classificação, PDFs privados de NF-e e romaneio (com extração opcional via OCR), confirmação e baixa direta em pedidos Barter e CPRs.
7. **Agente de IA Conversacional e Runtime Multi-Tenant (`agents`):**
   - Camada multi-tenant somente leitura e runtime LangGraph validados a cada execução no PostgreSQL por um `ExecutionContext` em três portas (usuário/perfil ativo, empresa ativa e vínculo ativo), espelhando isolamento entre Conta Pessoal e Empresarial, visibilidade (`ALL_UNITS`, `SELECTED_UNITS`, `OWN_RECORDS`) e permissões de módulo.
   - Reúne 6 toolkits de domínio (`Dashboard`, `Producers`, `TradingContracts`, `BarterOrders`, `CPRs` e `Geomonitoring` com análises espectrais/SAR/fenológicas/EUDR), 19 adaptadores LangGraph `@tool` (`READ_TOOLS`) com schemas Pydantic estritos, `ChatAgent` com checkpointers `PostgresSaver`/`InMemorySaver`, compactação de contexto `300k -> <= 25k`, histórico durável em PostgreSQL (`AgentThread`, `AgentRun`, `AgentMessage`), worker Celery `-Q ai` e Redis Streams entregues via SSE assíncrono em ASGI `uvicorn`.

Os documentos privados enviados pelos usuários ficam armazenados fora de diretórios públicos em `app/private_media/`.

---

## Requisitos

- **Docker e Docker Compose** (recomendado: sobe PostGIS 17, Redis 7, servidor web Django, worker Celery padrão, worker de OCR e Celery Beat).
- **Para execução local sem Docker:**
  - Python **3.14+** e [uv](https://docs.astral.sh/uv/getting-started/installation/).
  - Node.js e npm para o build do Tailwind CSS v4 (`app/package.json`).
  - PostgreSQL + PostGIS e Redis (sem `POSTGRES_HOST`, o Django usa SQLite local sem camadas espaciais PostGIS).
- **Variáveis opcionais (`app/.env`):**
  - `OPENROUTER_API_KEY`, `OPENROUTER_OCR_MODEL` e `OPENROUTER_CHAT_MODEL`: habilitam extração estruturada via OCR para NF-e/romaneios em PDF e configuram o modelo OpenRouter em `agents.conf` (junto às variáveis `AGENTS_*` de runtime).
  - `GEE_SERVICE_ACCOUNT_EMAIL` e `GEE_PRIVATE_KEY_PATH`: habilitam ingestão de imagens de satélite e mapas de vigor no Google Earth Engine.

---

## Como rodar com Docker Compose

Na raiz do repositório:

```bash
git clone https://github.com/ygorlima-py/sojacoin-SmartContract.git
cd sojacoin-SmartContract
docker compose up -d --build
docker compose exec web python manage.py migrate
docker compose exec web python manage.py createsuperuser
```

Serviços expostos pelo Docker Compose:
- **Aplicação Web (ASGI):** `http://127.0.0.1:8001/` via `uvicorn` (login em `/accounts/login/`, cadastro em `/accounts/signup/`, admin em `/admin/`)
- **PostgreSQL / PostGIS:** `127.0.0.1:5433` (ajustável via `POSTGRES_HOST_PORT`)
- **Workers e agendador:** `redis`, `celery-worker`, `celery-ocr` (`-Q ocr`), `celery-ai` (`-Q ai`) e `celery-beat` (`DatabaseScheduler`)

### Execução local em Python (Sem Docker)

```bash
cd sojacoin-SmartContract/app
uv sync
npm ci
npm run css:build
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver 127.0.0.1:8001
```

Sempre que alterar classes nos templates HTML, execute `npm run css:build` dentro de `app/` (o arquivo compilado `app/static/css/app.css` não é versionado no Git).

---

## Tarefas Agendadas (`CELERY_BEAT_SCHEDULE`)

Configuradas em [`app/config/settings.py`](app/config/settings.py):

- `geomonitoring-weekly-satellite` — Coleta semanal Sentinel-2 / SAR (domingo, `03:00 UTC`)
- `geomonitoring-sync-geo-layers` — Sincronização semanal das camadas de conformidade (segunda, `04:00 UTC`)
- `barter-daily-overdue-recalculation` — Atualização diária de vencimentos em pedidos Barter e CPRs (`03:15 UTC`)
- `integrations-cleanup-ocr-temp` — Limpeza diária de arquivos temporários de OCR (`03:30 UTC`)

---

## Estrutura do projeto e documentação

- [`app/`](app/) — aplicação Django 6.1, build Tailwind CSS v4 e traduções EN/PT-BR ([`app/README.md`](app/README.md)).
- [`app/accounts/`](app/accounts/README.md) — autenticação, cadastro self-service, recuperação de senha e perfil.
- **Agentes de IA (`app/agents/`)** — Assistente conversacional LangGraph, ferramentas multi-tenant, persistência e streaming em tempo real:
  - [`app/agents/README.md`](app/agents/README.md) — Visão geral do módulo, estrutura de diretórios, variáveis de runtime (`AGENTS_*`) e fluxo do grafo.
  - [`app/agents/docs/toolkit.md`](app/agents/docs/toolkit.md) — 6 toolkits de domínio, `ExecutionContext` no PostgreSQL, guardrails de visibilidade e schemas de retorno.
  - [`app/agents/docs/tools.md`](app/agents/docs/tools.md) — 19 schemas Pydantic estritos (`READ_TOOLS`), wrappers LangGraph `@tool` e contratos de erro.
  - [`app/agents/docs/agent.md`](app/agents/docs/agent.md) — `BaseAgent`/`ChatAgent`, cliente OpenRouter, checkpointers `PostgresSaver`/`InMemorySaver`, prompts versionados e compactação de contexto `300k -> <= 25k`.
  - [`app/agents/docs/persistence_and_streaming.md`](app/agents/docs/persistence_and_streaming.md) — Modelos PostgreSQL de thread/run/mensagem, limites de concorrência, fila Celery `-Q ai`, Redis Streams limitados, endpoints ASGI `uvicorn` SSE e cancelamento cooperativo.
- [`app/companies/`](app/companies/docs/overview.md) — workspaces, unidades/armazéns, convites, permissões e histórico de acessos ([`docs/`](app/companies/docs/overview.md)).
- [`app/participants/`](app/participants/README.md) — cadastro de produtores e contrapartes por empresa.
- [`app/geomonitoring/`](app/geomonitoring/README.md) — fazendas/talhões em PostGIS, conformidade socioambiental, Sentinel-2/SAR, MapBiomas/EUDR e mapas de vigor GEE.
- [`app/barter/`](app/barter/README.md) — pedidos em barter, NF-e, CPR Física, contratos com Tradings, entregas, liquidações e especificações em [`app/barter/docs/`](app/barter/docs/contract.md).
- [`app/receipts/`](app/receipts/README.md) — recebimento físico em armazém próprio, romaneios, documentos privados e abatimento no Barter.
- [`app/integrations/`](app/integrations/) — extração estruturada via OCR (OpenRouter em fila `-Q ocr`) e conectores Google Earth Engine.
- [`app/dashboard/`](app/dashboard/README.md) — indicadores gerais e atalhos filtrados por conta e permissões.
- [`app/blockchain/`](app/blockchain/README.md) e [`contracts/`](contracts/README.pt-BR.md) — contratos Solidity, suíte Foundry e camada Django de registro on-chain ([English](contracts/README.md), [arquitetura](contracts/docs/arquitetura.md)).

A interface suporta Português (`pt-br`, padrão) e Inglês (`en`). Consulte [`app/README.md`](app/README.md) para detalhes de build CSS e traduções.

## Licença

O SojaCoin está licenciado sob a [MIT License](LICENSE).
