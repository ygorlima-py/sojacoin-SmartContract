/**
 * Shared constants, sanitization, and formatting helpers for SojaCoin AI Copilot.
 *
 * Attached to ``window.SojaCopilot`` so classic ``defer`` scripts stay modular
 * without requiring a bundler. Internal provider/infra names are never surfaced.
 */
(function (global) {
    "use strict";

    const ns = (global.SojaCopilot = global.SojaCopilot || {});

    const DEFAULT_SAFE_ERROR = gettext(
        "O AI Copilot está temporariamente indisponível. Tente novamente em alguns instantes."
    );

    const INTERNAL_ERROR_RE =
        /(openrouter|api[_ ]?key|chat[_ ]?model|postgressaver|postgresql|postgres|psycopg|sqlite|checkpointer|conninfo|celery|redis|langgraph|langchain|pydantic|traceback|database|fila de ia|settings\.|deepseek|openai|anthropic|exception|environ|sk-or-|deepinfra|alibaba|inference-net|wafer|relace|fireworks|together|siliconflow|reka)/i;

    const TOOL_LABELS = Object.freeze({
        get_dashboard_summary: gettext("Resumo do painel"),
        list_producers: gettext("Lista de produtores"),
        get_producer: gettext("Detalhes do produtor"),
        get_contracts_summary: gettext("Resumo de contratos Trading"),
        list_contracts: gettext("Lista de contratos Trading"),
        get_contract: gettext("Detalhes do contrato Trading"),
        get_barter_orders_summary: gettext("Resumo de pedidos Barter"),
        list_barter_orders: gettext("Lista de pedidos Barter"),
        get_barter_order: gettext("Detalhes do pedido Barter"),
        get_cprs_summary: gettext("Resumo de CPRs"),
        list_cprs: gettext("Lista de CPRs"),
        get_cpr: gettext("Detalhes da CPR"),
        get_geomonitoring_summary: gettext("Resumo de geomonitoramento"),
        list_farms: gettext("Lista de fazendas"),
        list_plots: gettext("Lista de talhões"),
        get_farm_analysis: gettext("Análise de fazenda e índices"),
        get_plot_temporal_analysis: gettext("Histórico temporal do talhão"),
        compare_plot_seasons: gettext("Comparativo de safras"),
        get_plot_compliance: gettext("Conformidade e EUDR"),
        create_producer: gettext("Cadastro de produtor"),
        update_producer: gettext("Edição de produtor"),
        create_farm: gettext("Cadastro de fazenda"),
        update_farm: gettext("Edição de fazenda"),
        cancel_barter_order: gettext("Cancelamento de pedido Barter"),
        cancel_cpr: gettext("Cancelamento de CPR"),
        cancel_trading_contract: gettext("Cancelamento de contrato Trading"),
        load_skill: gettext("Consultando roteiro de análise"),
    });

    const STATUS_LABELS = Object.freeze({
        queued: gettext("Preparando…"),
        running: gettext("Pensando…"),
        compacting: gettext("Organizando conversa…"),
        compacted: gettext("Conversa organizada"),
        cancelled: gettext("Resposta interrompida"),
        reconnecting: gettext("Reconectando…"),
        waiting_approval: gettext("Aguardando sua confirmação"),
        resuming: gettext("Aplicando alteração…"),
        rejecting: gettext("Cancelando alteração…"),
    });

    function safeErrorText(rawMessage, fallback) {
        const text = String(rawMessage || "").trim();
        const safeFallback = fallback || DEFAULT_SAFE_ERROR;
        if (!text || INTERNAL_ERROR_RE.test(text)) {
            return safeFallback;
        }
        return text;
    }

    function readInitialState() {
        const scriptEl = document.getElementById("agents-initial-state");
        if (!scriptEl || !scriptEl.textContent) {
            return null;
        }
        try {
            return JSON.parse(scriptEl.textContent);
        } catch (_err) {
            return null;
        }
    }

    function getCsrfToken() {
        const input = document.querySelector("[name=csrfmiddlewaretoken]");
        return input ? String(input.value || "") : "";
    }

    function isSafeHttpUrl(rawHref) {
        try {
            const parsed = new URL(String(rawHref || "").trim());
            return parsed.protocol === "http:" || parsed.protocol === "https:";
        } catch (_err) {
            return false;
        }
    }

    function formatShortTime(isoString) {
        if (!isoString) {
            return "";
        }
        const dt = new Date(isoString);
        if (Number.isNaN(dt.getTime())) {
            return "";
        }
        try {
            const locale = document.documentElement.lang || "pt-BR";
            return new Intl.DateTimeFormat(locale, {
                hour: "2-digit",
                minute: "2-digit",
            }).format(dt);
        } catch (_err) {
            return "";
        }
    }

    function toolDisplayName(toolName) {
        const key = String(toolName || "").trim();
        return TOOL_LABELS[key] || gettext("Consulta de dados");
    }

    function parseEventPayload(rawData) {
        try {
            return JSON.parse(rawData || "{}");
        } catch (_err) {
            return {};
        }
    }

    ns.DEFAULT_SAFE_ERROR = DEFAULT_SAFE_ERROR;
    ns.TOOL_LABELS = TOOL_LABELS;
    ns.STATUS_LABELS = STATUS_LABELS;
    ns.safeErrorText = safeErrorText;
    ns.readInitialState = readInitialState;
    ns.getCsrfToken = getCsrfToken;
    ns.isSafeHttpUrl = isSafeHttpUrl;
    ns.formatShortTime = formatShortTime;
    ns.toolDisplayName = toolDisplayName;
    ns.parseEventPayload = parseEventPayload;
})(window);
