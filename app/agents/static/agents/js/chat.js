/**
 * SojaCoin AI Copilot interactive client.
 *
 * Security & architecture invariants:
 * - Builds all DOM nodes strictly via ``document.createElement`` and ``textContent``
 *   with zero raw HTML string injection.
 * - Links in Markdown accept only ``http:`` and ``https:`` URLs.
 * - Internal provider or infrastructure terms are never displayed to users.
 * - Streaming uses native ``EventSource`` with ``Last-Event-ID`` cursor replay,
 *   bounded reconnect fallback, and cooperative run cancellation.
 */
(function () {
    "use strict";

    const DEFAULT_SAFE_ERROR =
        "O AI Copilot está temporariamente indisponível. Tente novamente em alguns instantes.";

    const INTERNAL_ERROR_RE =
        /(openrouter|api[_ ]?key|chat[_ ]?model|postgressaver|postgresql|postgres|psycopg|sqlite|checkpointer|conninfo|celery|redis|langgraph|langchain|pydantic|traceback|database|fila de ia|settings\.|deepseek|openai|anthropic|exception|environ|sk-or-)/i;

    const TOOL_LABELS = Object.freeze({
        get_dashboard_summary: "Resumo do painel",
        list_producers: "Lista de produtores",
        get_producer: "Detalhes do produtor",
        get_contracts_summary: "Resumo de contratos Trading",
        list_contracts: "Lista de contratos Trading",
        get_contract: "Detalhes do contrato Trading",
        get_barter_orders_summary: "Resumo de pedidos Barter",
        list_barter_orders: "Lista de pedidos Barter",
        get_barter_order: "Detalhes do pedido Barter",
        get_cprs_summary: "Resumo de CPRs",
        list_cprs: "Lista de CPRs",
        get_cpr: "Detalhes da CPR",
        get_geomonitoring_summary: "Resumo de geomonitoramento",
        list_farms: "Lista de fazendas",
        list_plots: "Lista de talhões",
        get_farm_analysis: "Análise de fazenda e índices",
        get_plot_temporal_analysis: "Histórico temporal do talhão",
        compare_plot_seasons: "Comparativo de safras",
        get_plot_compliance: "Conformidade e EUDR",
    });

    const STATUS_LABELS = Object.freeze({
        queued: "Preparando…",
        running: "Pensando…",
        compacting: "Organizando conversa…",
        compacted: "Conversa organizada",
        cancelled: "Resposta interrompida",
        reconnecting: "Reconectando…",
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
            return new Intl.DateTimeFormat("pt-BR", {
                hour: "2-digit",
                minute: "2-digit",
            }).format(dt);
        } catch (_err) {
            return "";
        }
    }

    function toolDisplayName(toolName) {
        const key = String(toolName || "").trim();
        return TOOL_LABELS[key] || "Consulta de dados";
    }

    function appendInlineNodes(parent, text) {
        const source = String(text || "");
        const pattern =
            /(`[^`\n]+`|\*\*[^*\n]+?\*\*|__[^_\n]+?__|\*[^*\n]+?\*|\[[^\]\n]+\]\([^)\s]+\))/g;
        let lastIndex = 0;
        let match;

        while ((match = pattern.exec(source)) !== null) {
            if (match.index > lastIndex) {
                parent.appendChild(
                    document.createTextNode(source.slice(lastIndex, match.index))
                );
            }

            const token = match[0];
            if (token.startsWith("`") && token.endsWith("`")) {
                const code = document.createElement("code");
                code.textContent = token.slice(1, -1);
                parent.appendChild(code);
            } else if (
                (token.startsWith("**") && token.endsWith("**")) ||
                (token.startsWith("__") && token.endsWith("__"))
            ) {
                const strong = document.createElement("strong");
                strong.textContent = token.slice(2, -2);
                parent.appendChild(strong);
            } else if (token.startsWith("*") && token.endsWith("*")) {
                const em = document.createElement("em");
                em.textContent = token.slice(1, -1);
                parent.appendChild(em);
            } else if (token.startsWith("[")) {
                const linkMatch = /^\[([^\]\n]+)\]\(([^)\s]+)\)$/.exec(token);
                if (linkMatch && isSafeHttpUrl(linkMatch[2])) {
                    const anchor = document.createElement("a");
                    anchor.href = linkMatch[2];
                    anchor.target = "_blank";
                    anchor.rel = "noopener noreferrer";
                    anchor.textContent = linkMatch[1];
                    parent.appendChild(anchor);
                } else {
                    parent.appendChild(document.createTextNode(token));
                }
            } else {
                parent.appendChild(document.createTextNode(token));
            }
            lastIndex = pattern.lastIndex;
        }

        if (lastIndex < source.length) {
            parent.appendChild(document.createTextNode(source.slice(lastIndex)));
        }
    }

    function splitTableRow(line) {
        let trimmed = line.trim();
        if (trimmed.startsWith("|")) {
            trimmed = trimmed.slice(1);
        }
        if (trimmed.endsWith("|")) {
            trimmed = trimmed.slice(0, -1);
        }
        return trimmed.split("|").map(function (cell) {
            return cell.trim();
        });
    }

    function isTableSeparatorLine(line) {
        const trimmed = line.trim();
        if (!trimmed.includes("-")) {
            return false;
        }
        const cells = splitTableRow(trimmed);
        return cells.length > 0 && cells.every(function (cell) {
            return /^:?-{3,}:?$/.test(cell);
        });
    }

    function buildCodeBlock(lang, codeText) {
        const wrapper = document.createElement("div");
        wrapper.className = "copilot-code-block";

        const header = document.createElement("div");
        header.className = "copilot-code-header";

        const label = document.createElement("span");
        label.textContent = lang ? lang : "texto";
        header.appendChild(label);

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className =
            "cursor-pointer rounded px-1.5 py-0.5 text-[11px] font-medium text-[#465349] transition hover:bg-white hover:text-[#17211A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
        copyBtn.textContent = "Copiar";
        copyBtn.addEventListener("click", function () {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard
                    .writeText(codeText)
                    .then(function () {
                        copyBtn.textContent = "Copiado";
                        window.setTimeout(function () {
                            copyBtn.textContent = "Copiar";
                        }, 1500);
                    })
                    .catch(function () {});
            }
        });
        header.appendChild(copyBtn);

        const pre = document.createElement("pre");
        const code = document.createElement("code");
        code.textContent = codeText;
        pre.appendChild(code);

        wrapper.appendChild(header);
        wrapper.appendChild(pre);
        return wrapper;
    }

    function renderSafeMarkdown(container, markdownText) {
        const fragment = document.createDocumentFragment();
        const normalized = String(markdownText || "").replace(/\r\n?/g, "\n");
        const lines = normalized.split("\n");
        let idx = 0;

        while (idx < lines.length) {
            const rawLine = lines[idx];
            const trimmed = rawLine.trim();

            if (!trimmed) {
                idx += 1;
                continue;
            }

            const fenceMatch = /^```([a-zA-Z0-9_+-]*)\s*$/.exec(trimmed);
            if (fenceMatch) {
                const lang = fenceMatch[1] || "";
                const codeLines = [];
                idx += 1;
                while (idx < lines.length && !/^```\s*$/.test(lines[idx].trim())) {
                    codeLines.push(lines[idx]);
                    idx += 1;
                }
                if (idx < lines.length) {
                    idx += 1;
                }
                fragment.appendChild(buildCodeBlock(lang, codeLines.join("\n")));
                continue;
            }

            if (/^([-*_]){3,}$/.test(trimmed)) {
                fragment.appendChild(document.createElement("hr"));
                idx += 1;
                continue;
            }

            const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
            if (headingMatch) {
                const level = headingMatch[1].length;
                const heading = document.createElement("h" + level);
                appendInlineNodes(heading, headingMatch[2]);
                fragment.appendChild(heading);
                idx += 1;
                continue;
            }

            if (
                rawLine.includes("|") &&
                idx + 1 < lines.length &&
                isTableSeparatorLine(lines[idx + 1])
            ) {
                const headerCells = splitTableRow(rawLine);
                idx += 2;
                const bodyRows = [];
                while (idx < lines.length) {
                    const rowLine = lines[idx].trim();
                    if (!rowLine || !rowLine.includes("|")) {
                        break;
                    }
                    bodyRows.push(splitTableRow(rowLine));
                    idx += 1;
                }

                const tableWrap = document.createElement("div");
                tableWrap.className = "copilot-table-wrap";
                const table = document.createElement("table");
                const thead = document.createElement("thead");
                const headTr = document.createElement("tr");
                headerCells.forEach(function (cellText) {
                    const th = document.createElement("th");
                    appendInlineNodes(th, cellText);
                    headTr.appendChild(th);
                });
                thead.appendChild(headTr);
                table.appendChild(thead);

                if (bodyRows.length > 0) {
                    const tbody = document.createElement("tbody");
                    bodyRows.forEach(function (rowCells) {
                        const tr = document.createElement("tr");
                        for (let col = 0; col < headerCells.length; col += 1) {
                            const td = document.createElement("td");
                            appendInlineNodes(td, rowCells[col] || "");
                            tr.appendChild(td);
                        }
                        tbody.appendChild(tr);
                    });
                    table.appendChild(tbody);
                }

                tableWrap.appendChild(table);
                fragment.appendChild(tableWrap);
                continue;
            }

            if (trimmed.startsWith(">")) {
                const quoteLines = [];
                while (idx < lines.length && lines[idx].trim().startsWith(">")) {
                    quoteLines.push(lines[idx].trim().replace(/^>\s?/, ""));
                    idx += 1;
                }
                const quote = document.createElement("blockquote");
                quoteLines.forEach(function (qLine, qIdx) {
                    if (qIdx > 0) {
                        quote.appendChild(document.createElement("br"));
                    }
                    appendInlineNodes(quote, qLine);
                });
                fragment.appendChild(quote);
                continue;
            }

            if (/^[-*+]\s+/.test(trimmed)) {
                const ul = document.createElement("ul");
                while (idx < lines.length && /^[-*+]\s+/.test(lines[idx].trim())) {
                    const li = document.createElement("li");
                    appendInlineNodes(li, lines[idx].trim().replace(/^[-*+]\s+/, ""));
                    ul.appendChild(li);
                    idx += 1;
                }
                fragment.appendChild(ul);
                continue;
            }

            if (/^\d+\.\s+/.test(trimmed)) {
                const ol = document.createElement("ol");
                while (idx < lines.length && /^\d+\.\s+/.test(lines[idx].trim())) {
                    const li = document.createElement("li");
                    appendInlineNodes(li, lines[idx].trim().replace(/^\d+\.\s+/, ""));
                    ol.appendChild(li);
                    idx += 1;
                }
                fragment.appendChild(ol);
                continue;
            }

            const paraLines = [];
            while (idx < lines.length) {
                const candidate = lines[idx];
                const candidateTrimmed = candidate.trim();
                if (
                    !candidateTrimmed ||
                    /^```/.test(candidateTrimmed) ||
                    /^#{1,4}\s+/.test(candidateTrimmed) ||
                    /^[-*+]\s+/.test(candidateTrimmed) ||
                    /^\d+\.\s+/.test(candidateTrimmed) ||
                    candidateTrimmed.startsWith(">") ||
                    /^([-*_]){3,}$/.test(candidateTrimmed) ||
                    (candidate.includes("|") &&
                        idx + 1 < lines.length &&
                        isTableSeparatorLine(lines[idx + 1]))
                ) {
                    break;
                }
                paraLines.push(candidate);
                idx += 1;
            }
            const p = document.createElement("p");
            paraLines.forEach(function (pLine, pIdx) {
                if (pIdx > 0) {
                    p.appendChild(document.createElement("br"));
                }
                appendInlineNodes(p, pLine);
            });
            fragment.appendChild(p);
        }

        container.replaceChildren(fragment);
    }

    document.addEventListener("DOMContentLoaded", function () {
        const initialState = readInitialState();
        if (!initialState) {
            return;
        }

        const els = {
            appSidebar: document.getElementById("app-sidebar"),
            appBackdrop: document.getElementById("app-sidebar-backdrop"),
            openAppBtn: document.getElementById("open-app-drawer-btn"),
            closeAppBtn: document.getElementById("close-app-drawer-btn"),

            threadsRail: document.getElementById("copilot-threads-rail"),
            threadsBackdrop: document.getElementById("copilot-threads-backdrop"),
            openThreadsBtn: document.getElementById("open-threads-drawer-btn"),
            closeThreadsBtn: document.getElementById("close-threads-drawer-btn"),

            headerTitle: document.getElementById("copilot-header-title"),
            threadList: document.getElementById("copilot-thread-list"),
            newChatBtn: document.getElementById("copilot-new-chat-btn"),

            stage: document.getElementById("copilot-stage"),
            messagesScroll: document.getElementById("copilot-messages-scroll"),
            messagesList: document.getElementById("copilot-messages-list"),
            scrollBottomBtn: document.getElementById("copilot-scroll-bottom-btn"),

            errorBanner: document.getElementById("copilot-error-banner"),
            errorText: document.getElementById("copilot-error-text"),
            errorDismiss: document.getElementById("copilot-error-dismiss"),

            composerForm: document.getElementById("copilot-composer-form"),
            promptInput: document.getElementById("copilot-prompt-input"),
            sendBtn: document.getElementById("copilot-send-btn"),
            cancelBtn: document.getElementById("copilot-cancel-btn"),
        };

        const state = {
            submitUrl: initialState.submit_url,
            threadsUrl: initialState.threads_url,
            threads: Array.isArray(initialState.threads) ? initialState.threads.slice() : [],
            activeThread: initialState.thread || null,
            messages: Array.isArray(initialState.messages) ? initialState.messages.slice() : [],
            activeRun: initialState.active_run || null,
            eventSource: null,
            lastEventId: null,
            reconnectTimer: null,
            reconnectAttempts: 0,
            isSubmitting: false,
            liveCard: null,
        };

        function threadDetailUrl(threadId) {
            return state.threadsUrl + encodeURIComponent(threadId) + "/";
        }

        function threadArchiveUrl(threadId) {
            return state.threadsUrl + encodeURIComponent(threadId) + "/archive/";
        }

        function setMode(mode) {
            if (els.stage) {
                els.stage.setAttribute("data-mode", mode === "chat" ? "chat" : "empty");
            }
        }

        function syncHeaderTitle() {
            if (!els.headerTitle) {
                return;
            }
            els.headerTitle.textContent = state.activeThread
                ? state.activeThread.title || "AI Copilot"
                : "AI Copilot";
        }

        function showError(message) {
            if (!els.errorBanner || !els.errorText) {
                return;
            }
            els.errorText.textContent = safeErrorText(message);
            els.errorBanner.hidden = false;
        }

        function hideError() {
            if (els.errorBanner) {
                els.errorBanner.hidden = true;
            }
            if (els.errorText) {
                els.errorText.textContent = "";
            }
        }

        function isNearBottom() {
            if (!els.messagesScroll) {
                return true;
            }
            const distance =
                els.messagesScroll.scrollHeight -
                els.messagesScroll.scrollTop -
                els.messagesScroll.clientHeight;
            return distance < 100;
        }

        function scrollToBottom(force) {
            if (!els.messagesScroll) {
                return;
            }
            if (!force && !isNearBottom()) {
                if (els.scrollBottomBtn) {
                    els.scrollBottomBtn.hidden = false;
                }
                return;
            }
            els.messagesScroll.scrollTop = els.messagesScroll.scrollHeight;
            if (els.scrollBottomBtn) {
                els.scrollBottomBtn.hidden = true;
            }
        }

        // --- Overlay Drawers (Main Navigation & Mobile Conversations) ---

        function openAppDrawer() {
            if (!els.appSidebar) {
                return;
            }
            closeThreadsDrawer(true);
            els.appSidebar.classList.remove("hidden");
            els.appSidebar.classList.add("flex");
            els.appSidebar.setAttribute("aria-hidden", "false");
            if (els.appBackdrop) {
                els.appBackdrop.hidden = false;
            }
            if (els.openAppBtn) {
                els.openAppBtn.setAttribute("aria-expanded", "true");
            }
            if (els.closeAppBtn) {
                els.closeAppBtn.focus();
            }
        }

        function closeAppDrawer(skipFocusReturn) {
            if (!els.appSidebar || els.appSidebar.classList.contains("hidden")) {
                return;
            }
            els.appSidebar.classList.add("hidden");
            els.appSidebar.classList.remove("flex");
            els.appSidebar.setAttribute("aria-hidden", "true");
            if (els.appBackdrop) {
                els.appBackdrop.hidden = true;
            }
            if (els.openAppBtn) {
                els.openAppBtn.setAttribute("aria-expanded", "false");
                if (!skipFocusReturn) {
                    els.openAppBtn.focus();
                }
            }
        }

        function openThreadsDrawer() {
            if (!els.threadsRail) {
                return;
            }
            closeAppDrawer(true);
            els.threadsRail.classList.remove("hidden");
            els.threadsRail.classList.add("flex");
            if (els.threadsBackdrop) {
                els.threadsBackdrop.hidden = false;
            }
            if (els.openThreadsBtn) {
                els.openThreadsBtn.setAttribute("aria-expanded", "true");
            }
            if (els.closeThreadsBtn) {
                els.closeThreadsBtn.focus();
            }
        }

        function closeThreadsDrawer(skipFocusReturn) {
            if (!els.threadsRail) {
                return;
            }
            const isMobileOpen = !els.threadsRail.classList.contains("hidden");
            if (window.innerWidth < 1024 && isMobileOpen) {
                els.threadsRail.classList.add("hidden");
                els.threadsRail.classList.remove("flex");
            }
            if (els.threadsBackdrop) {
                els.threadsBackdrop.hidden = true;
            }
            if (els.openThreadsBtn) {
                els.openThreadsBtn.setAttribute("aria-expanded", "false");
                if (!skipFocusReturn && isMobileOpen && window.innerWidth < 1024) {
                    els.openThreadsBtn.focus();
                }
            }
        }

        // --- Composer Controls (single Send / Stop slot) ---

        function resizeTextarea() {
            if (!els.promptInput) {
                return;
            }
            els.promptInput.style.height = "auto";
            els.promptInput.style.height = Math.min(els.promptInput.scrollHeight, 180) + "px";
        }

        function syncComposerControls() {
            const hasActiveRun = Boolean(state.activeRun && state.activeRun.is_active);
            const hasText = Boolean(els.promptInput && els.promptInput.value.trim().length > 0);
            if (els.sendBtn) {
                els.sendBtn.hidden = hasActiveRun;
                els.sendBtn.disabled = state.isSubmitting || !hasText;
            }
            if (els.cancelBtn) {
                els.cancelBtn.hidden = !hasActiveRun;
                els.cancelBtn.disabled =
                    !hasActiveRun || Boolean(state.activeRun && state.activeRun.cancel_requested);
            }
        }

        // --- Conversation Rail ---

        function renderThreadList() {
            if (!els.threadList) {
                return;
            }
            const activeId = state.activeThread ? state.activeThread.id : null;
            const fragment = document.createDocumentFragment();

            if (state.threads.length === 0) {
                const empty = document.createElement("p");
                empty.id = "copilot-no-threads";
                empty.className = "px-3 py-3 text-[12px] text-[#7A857D]";
                empty.textContent = "Suas conversas aparecerão aqui.";
                fragment.appendChild(empty);
                els.threadList.replaceChildren(fragment);
                return;
            }

            state.threads.forEach(function (thread) {
                const isActive = thread.id === activeId;
                const row = document.createElement("div");
                row.className =
                    "group relative flex items-center rounded-lg transition " +
                    (isActive ? "bg-[#E7ECE5]" : "hover:bg-[#ECEFE9]");
                row.setAttribute("data-thread-item", thread.id);
                row.setAttribute("role", "listitem");

                const link = document.createElement("a");
                link.href = thread.url;
                link.setAttribute("data-thread-link", thread.id);
                if (isActive) {
                    link.setAttribute("aria-current", "page");
                }
                link.className =
                    "min-w-0 flex-1 rounded-lg px-2.5 py-2 text-[13px] leading-snug focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";

                const titleEl = document.createElement("span");
                titleEl.className =
                    "block truncate " +
                    (isActive ? "font-medium text-[#17211A]" : "text-[#3F4C42]");
                titleEl.textContent = thread.title || "Nova conversa";
                link.appendChild(titleEl);

                const archiveBtn = document.createElement("button");
                archiveBtn.type = "button";
                archiveBtn.setAttribute("data-archive-thread", thread.id);
                archiveBtn.setAttribute(
                    "aria-label",
                    "Arquivar conversa: " + (thread.title || "Nova conversa")
                );
                archiveBtn.title = "Arquivar";
                archiveBtn.className =
                    "copilot-thread-archive mr-1 inline-flex size-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-[#7A857D] opacity-0 transition group-hover:opacity-100 group-focus-within:opacity-100 hover:bg-white/80 hover:text-[#9C352A] focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";

                const icon = document.createElement("i");
                icon.className = "fa-solid fa-box-archive text-[10.5px]";
                icon.setAttribute("aria-hidden", "true");
                archiveBtn.appendChild(icon);

                row.appendChild(link);
                row.appendChild(archiveBtn);
                fragment.appendChild(row);
            });

            els.threadList.replaceChildren(fragment);
        }

        function upsertThreadInRail(thread) {
            if (!thread || !thread.id) {
                return;
            }
            const remaining = state.threads.filter(function (item) {
                return item.id !== thread.id;
            });
            state.threads = [thread].concat(remaining);
            renderThreadList();
        }

        // --- Message & Open-Canvas Assistant Rendering (Pure Safe DOM) ---

        function buildUserBubble(message) {
            const wrapper = document.createElement("div");
            wrapper.className = "copilot-msg-enter flex justify-end";
            if (message.id) {
                wrapper.setAttribute("data-message-id", message.id);
            }

            const bubble = document.createElement("div");
            bubble.className =
                "max-w-[82%] rounded-[20px] rounded-br-[6px] bg-[#F2F5F1] px-4 py-2.5 text-[14.5px] leading-[1.55] text-[#17211A] sm:max-w-[72%]";

            const body = document.createElement("div");
            body.className = "whitespace-pre-wrap break-words";
            body.textContent = message.content || "";

            bubble.appendChild(body);
            wrapper.appendChild(bubble);
            return wrapper;
        }

        function createAssistantTurn(initialOptions) {
            const opts = initialOptions || {};
            const article = document.createElement("article");
            article.className = "copilot-msg-enter group w-full";
            if (opts.id) {
                article.setAttribute("data-message-id", opts.id);
            }

            // Quiet inline activity / steps row (open canvas, zero heavy card box)
            const statusRow = document.createElement("div");
            statusRow.className =
                "mb-2 flex items-center gap-2 text-[12.5px] font-medium text-[#5C685E]";
            statusRow.hidden = !opts.streaming;
            const liveDot = document.createElement("span");
            liveDot.className = "copilot-live-dot";
            liveDot.setAttribute("aria-hidden", "true");
            const statusLabel = document.createElement("span");
            statusLabel.textContent = STATUS_LABELS.queued;
            statusRow.appendChild(liveDot);
            statusRow.appendChild(statusLabel);
            article.appendChild(statusRow);

            // Collapsible steps summary for tools and thinking
            const stepsDetails = document.createElement("details");
            stepsDetails.className = "copilot-steps mb-2.5";
            const stepsSummary = document.createElement("summary");
            stepsSummary.className =
                "inline-flex cursor-pointer select-none items-center gap-1.5 rounded-md py-0.5 text-[12px] font-medium text-[#6B766E] transition hover:text-[#17211A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
            const summaryText = document.createElement("span");
            summaryText.textContent = "";
            const chevron = document.createElement("i");
            chevron.className =
                "copilot-steps-chevron fa-solid fa-chevron-right text-[9px] transition-transform duration-150";
            chevron.setAttribute("aria-hidden", "true");
            stepsSummary.appendChild(summaryText);
            stepsSummary.appendChild(chevron);

            const stepsBody = document.createElement("div");
            stepsBody.className =
                "mt-1.5 space-y-1.5 border-l border-[#E4E8E2] pl-3 text-[12px] text-[#5C685E]";
            const toolsList = document.createElement("ul");
            toolsList.className = "space-y-1";
            const thinkingBox = document.createElement("div");
            thinkingBox.className =
                "whitespace-pre-wrap pt-1 text-[12px] leading-relaxed text-[#6E7871]";
            thinkingBox.hidden = true;
            stepsBody.appendChild(toolsList);
            stepsBody.appendChild(thinkingBox);
            stepsDetails.appendChild(stepsSummary);
            stepsDetails.appendChild(stepsBody);

            const trackedTools = Array.isArray(opts.tools)
                ? opts.tools.map(function (t) {
                      return {
                          tool: String(t.tool || ""),
                          call_id: String(t.call_id || ""),
                          status: String(t.status || "completed"),
                      };
                  })
                : [];
            let thinkingBuffer = "";
            let isCompacted = Boolean(opts.compacted);

            function syncStepsDisclosure() {
                const count = trackedTools.length;
                if (count === 0 && !thinkingBuffer) {
                    stepsDetails.hidden = true;
                    return;
                }
                stepsDetails.hidden = false;
                if (count > 0) {
                    summaryText.textContent =
                        count === 1 ? "Consultou 1 fonte" : "Consultou " + count + " fontes";
                } else {
                    summaryText.textContent = "Raciocínio";
                }

                const listFrag = document.createDocumentFragment();
                trackedTools.forEach(function (item) {
                    const li = document.createElement("li");
                    li.className = "flex items-center gap-2";
                    const icon = document.createElement("i");
                    icon.className =
                        item.status === "completed"
                            ? "fa-solid fa-check text-[10px] text-[#1E6B3C]"
                            : "fa-solid fa-circle-notch fa-spin text-[10px] text-[#1E6B3C]";
                    icon.setAttribute("aria-hidden", "true");
                    const label = document.createElement("span");
                    label.textContent = toolDisplayName(item.tool);
                    li.appendChild(icon);
                    li.appendChild(label);
                    listFrag.appendChild(li);
                });
                toolsList.replaceChildren(listFrag);
            }

            syncStepsDisclosure();
            article.appendChild(stepsDetails);

            // Response body directly on open white canvas
            const body = document.createElement("div");
            body.className = "copilot-prose";
            let rawMarkdown = String(opts.content || "");
            if (rawMarkdown) {
                renderSafeMarkdown(body, rawMarkdown);
            }
            article.appendChild(body);

            // Single calm inline notice for cancelled or error outcomes
            const noticeWrap = document.createElement("div");
            noticeWrap.className = "mt-2 flex flex-wrap items-center gap-2";
            noticeWrap.hidden = true;
            const notice = document.createElement("div");
            notice.hidden = true;
            noticeWrap.appendChild(notice);

            let currentRetryPrompt = String(opts.retryPrompt || "").trim();

            function buildRetryButton(prominent) {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.setAttribute("aria-label", "Tentar novamente");
                btn.title = "Tentar novamente";
                btn.className = prominent
                    ? "inline-flex cursor-pointer items-center gap-1.5 rounded-xl border border-[#E2E5DE] bg-white px-3 py-1.5 text-[12.5px] font-medium text-[#1D2720] transition hover:bg-[#F4F5F4] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]"
                    : "inline-flex cursor-pointer items-center gap-1.5 rounded-md px-1.5 py-1 transition hover:bg-[#F4F5F4] hover:text-[#17211A] focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
                const icon = document.createElement("i");
                icon.className = "fa-solid fa-rotate-right text-[11px]";
                icon.setAttribute("aria-hidden", "true");
                const label = document.createElement("span");
                label.textContent = "Tentar novamente";
                btn.appendChild(icon);
                btn.appendChild(label);
                btn.addEventListener("click", function () {
                    if (!currentRetryPrompt || state.isSubmitting) {
                        return;
                    }
                    if (state.activeRun && state.activeRun.is_active) {
                        return;
                    }
                    submitPrompt(currentRetryPrompt);
                });
                return btn;
            }

            const inlineRetryBtn = buildRetryButton(true);
            inlineRetryBtn.hidden = true;
            noticeWrap.appendChild(inlineRetryBtn);
            article.appendChild(noticeWrap);

            function syncRetryVisibility(forceProminent) {
                inlineRetryBtn.hidden = !(forceProminent && currentRetryPrompt);
                retryBtn.hidden = !currentRetryPrompt;
            }

            function renderNotice(kind, text, showRetry) {
                noticeWrap.hidden = false;
                notice.hidden = false;
                if (kind === "error") {
                    notice.className =
                        "inline-flex max-w-full items-start gap-2 rounded-xl border border-[#F0CFCB] bg-[#FDF4F3] px-3.5 py-2.5 text-[13px] leading-snug text-[#8F2E24]";
                    const icon = document.createElement("i");
                    icon.className = "fa-solid fa-circle-exclamation mt-0.5 shrink-0 text-[12px]";
                    icon.setAttribute("aria-hidden", "true");
                    const msgSpan = document.createElement("span");
                    msgSpan.textContent = safeErrorText(text);
                    notice.replaceChildren(icon, msgSpan);
                    syncRetryVisibility(Boolean(showRetry));
                    return;
                }
                notice.className = "text-[12.5px] text-[#6E7871]";
                notice.textContent = text;
                syncRetryVisibility(Boolean(showRetry));
            }

            // Quiet action row under completed responses (ChatGPT / Claude / Perplexity style)
            const actionsRow = document.createElement("div");
            actionsRow.className =
                "copilot-msg-actions mt-2.5 flex items-center gap-3 text-[11.5px] text-[#7A857D] opacity-0 transition group-hover:opacity-100 group-focus-within:opacity-100";
            actionsRow.hidden = !rawMarkdown;

            const copyBtn = document.createElement("button");
            copyBtn.type = "button";
            copyBtn.ariaLabel = "Copiar resposta";
            copyBtn.title = "Copiar";
            copyBtn.className =
                "inline-flex cursor-pointer items-center gap-1.5 rounded-md px-1.5 py-1 transition hover:bg-[#F2F5F1] hover:text-[#17211A] focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
            const copyIcon = document.createElement("i");
            copyIcon.className = "fa-regular fa-copy text-[11.5px]";
            copyIcon.setAttribute("aria-hidden", "true");
            const copyLabel = document.createElement("span");
            copyLabel.textContent = "Copiar";
            copyBtn.appendChild(copyIcon);
            copyBtn.appendChild(copyLabel);
            actionsRow.appendChild(copyBtn);

            const retryBtn = buildRetryButton(false);
            retryBtn.hidden = !currentRetryPrompt;
            actionsRow.appendChild(retryBtn);

            if (opts.status === "cancelled") {
                renderNotice("muted", "Resposta interrompida.", Boolean(currentRetryPrompt));
            } else if (opts.status === "timeout") {
                renderNotice(
                    "error",
                    "A resposta demorou mais do que o esperado. Tente novamente.",
                    true
                );
            } else if (opts.status === "error") {
                renderNotice(
                    "error",
                    "Não foi possível concluir a resposta.",
                    true
                );
            } else if (opts.status === "empty") {
                syncRetryVisibility(true);
                noticeWrap.hidden = !currentRetryPrompt;
                notice.hidden = true;
            }

            const timeSpan = document.createElement("span");
            timeSpan.className = "tabular-nums";
            timeSpan.textContent = opts.createdAt ? formatShortTime(opts.createdAt) : "";
            actionsRow.appendChild(timeSpan);

            const compactNote = document.createElement("span");
            compactNote.className = "text-[11px] text-[#8B958D]";
            compactNote.textContent = "· Conversa organizada";
            compactNote.hidden = !isCompacted;
            actionsRow.appendChild(compactNote);

            article.appendChild(actionsRow);

            copyBtn.addEventListener("click", function () {
                if (!rawMarkdown || !navigator.clipboard || !navigator.clipboard.writeText) {
                    return;
                }
                navigator.clipboard
                    .writeText(rawMarkdown)
                    .then(function () {
                        copyLabel.textContent = "Copiado";
                        window.setTimeout(function () {
                            copyLabel.textContent = "Copiar";
                        }, 1500);
                    })
                    .catch(function () {});
            });

            let renderQueued = false;

            function flushBodyRender() {
                renderQueued = false;
                if (rawMarkdown) {
                    statusRow.hidden = true;
                    renderSafeMarkdown(body, rawMarkdown);
                    actionsRow.hidden = false;
                    scrollToBottom(false);
                }
            }

            return {
                element: article,
                setStatus: function (stageKey) {
                    if (!stageKey) {
                        statusRow.hidden = true;
                        return;
                    }
                    statusRow.hidden = false;
                    statusLabel.textContent = STATUS_LABELS[stageKey] || "Pensando…";
                },
                markCompacted: function () {
                    isCompacted = true;
                    compactNote.hidden = false;
                },
                appendThinking: function (delta) {
                    if (!delta) {
                        return;
                    }
                    thinkingBuffer += delta;
                    thinkingBox.hidden = false;
                    thinkingBox.textContent = thinkingBuffer;
                    syncStepsDisclosure();
                },
                addToolStart: function (toolName, callId) {
                    trackedTools.push({
                        tool: String(toolName || ""),
                        call_id: String(callId || ""),
                        status: "running",
                    });
                    statusRow.hidden = false;
                    statusLabel.textContent = "Consultando " + toolDisplayName(toolName).toLowerCase() + "…";
                    syncStepsDisclosure();
                    scrollToBottom(false);
                },
                markToolEnd: function (toolName, callId) {
                    for (let i = trackedTools.length - 1; i >= 0; i -= 1) {
                        const item = trackedTools[i];
                        if (
                            (callId && item.call_id === callId) ||
                            (!callId && item.tool === (toolName || ""))
                        ) {
                            item.status = "completed";
                            break;
                        }
                    }
                    syncStepsDisclosure();
                },
                appendToken: function (delta) {
                    if (!delta) {
                        return;
                    }
                    rawMarkdown += delta;
                    if (!renderQueued) {
                        renderQueued = true;
                        window.requestAnimationFrame(flushBodyRender);
                    }
                },
                finalizeDone: function (finalContent, createdAtIso) {
                    if (finalContent) {
                        rawMarkdown = finalContent;
                    }
                    if (createdAtIso) {
                        timeSpan.textContent = formatShortTime(createdAtIso);
                    }
                    statusRow.hidden = true;
                    if (rawMarkdown) {
                        renderSafeMarkdown(body, rawMarkdown);
                        actionsRow.hidden = false;
                    }
                    scrollToBottom(false);
                },
                finalizeCancelled: function () {
                    statusRow.hidden = true;
                    if (rawMarkdown) {
                        renderSafeMarkdown(body, rawMarkdown);
                        actionsRow.hidden = false;
                    }
                    renderNotice("muted", "Resposta interrompida.", Boolean(currentRetryPrompt));
                },
                finalizeError: function (errorMsg, retryPromptOverride) {
                    if (retryPromptOverride) {
                        currentRetryPrompt = String(retryPromptOverride).trim();
                    }
                    statusRow.hidden = true;
                    if (rawMarkdown) {
                        renderSafeMarkdown(body, rawMarkdown);
                        actionsRow.hidden = false;
                    } else {
                        body.replaceChildren();
                    }
                    renderNotice("error", errorMsg, true);
                },
            };
        }

        function renderTranscript() {
            if (!els.messagesList) {
                return;
            }
            const fragment = document.createDocumentFragment();
            let lastUserPrompt = "";
            state.messages.forEach(function (msg) {
                if (msg.role === "user") {
                    lastUserPrompt = String(msg.content || "").trim();
                    fragment.appendChild(buildUserBubble(msg));
                } else {
                    const meta = msg.metadata || {};
                    const turn = createAssistantTurn({
                        id: msg.id,
                        content: msg.content,
                        createdAt: msg.created_at,
                        tools: meta.tools || [],
                        compacted: Boolean(meta.compacted),
                        status: meta.status || "completed",
                        retryPrompt: lastUserPrompt,
                    });
                    fragment.appendChild(turn.element);
                }
            });
            els.messagesList.replaceChildren(fragment);

            const hasContent =
                state.messages.length > 0 || Boolean(state.activeRun && state.activeRun.is_active);
            setMode(hasContent ? "chat" : "empty");
            syncHeaderTitle();
        }

        // --- Live SSE Stream ---

        function closeActiveStream() {
            if (state.reconnectTimer !== null) {
                window.clearTimeout(state.reconnectTimer);
                state.reconnectTimer = null;
            }
            if (state.eventSource) {
                state.eventSource.close();
                state.eventSource = null;
            }
        }

        function parseEventPayload(rawData) {
            try {
                return JSON.parse(rawData || "{}");
            } catch (_err) {
                return {};
            }
        }

        function finishRunLifecycle() {
            closeActiveStream();
            state.activeRun = null;
            state.liveCard = null;
            state.lastEventId = null;
            state.reconnectAttempts = 0;
            syncComposerControls();
        }

        function syncThreadFallback(threadId) {
            if (!threadId) {
                finishRunLifecycle();
                return;
            }
            fetch(threadDetailUrl(threadId), {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
            })
                .then(function (resp) {
                    if (!resp.ok) {
                        throw new Error("HTTP " + resp.status);
                    }
                    return resp.json();
                })
                .then(function (data) {
                    if (state.activeThread && state.activeThread.id !== threadId) {
                        return;
                    }
                    state.activeThread = data.thread || state.activeThread;
                    state.messages = Array.isArray(data.messages) ? data.messages : state.messages;
                    state.activeRun = data.active_run || null;
                    renderThreadList();
                    renderTranscript();
                    scrollToBottom(true);

                    if (state.activeRun && state.activeRun.is_active) {
                        openRunStream(state.activeRun);
                    } else {
                        finishRunLifecycle();
                    }
                })
                .catch(function () {
                    finishRunLifecycle();
                    showError("Conexão interrompida. Recarregue a página para atualizar.");
                });
        }

        function getLastUserPrompt() {
            for (let i = state.messages.length - 1; i >= 0; i -= 1) {
                if (state.messages[i] && state.messages[i].role === "user") {
                    return String(state.messages[i].content || "").trim();
                }
            }
            return "";
        }

        function ensureLiveTurn() {
            if (state.liveCard) {
                return state.liveCard;
            }
            setMode("chat");
            const turn = createAssistantTurn({
                streaming: true,
                retryPrompt: getLastUserPrompt(),
            });
            state.liveCard = turn;
            if (els.messagesList) {
                els.messagesList.appendChild(turn.element);
            }
            scrollToBottom(true);
            return turn;
        }

        function openRunStream(run) {
            if (!run || !run.stream_url) {
                return;
            }
            closeActiveStream();
            state.activeRun = run;
            setMode("chat");
            syncComposerControls();
            const turn = ensureLiveTurn();
            turn.setStatus(run.status || "queued");

            let targetUrl = run.stream_url;
            if (state.lastEventId) {
                const separator = targetUrl.includes("?") ? "&" : "?";
                targetUrl +=
                    separator + "last_event_id=" + encodeURIComponent(state.lastEventId);
            }

            const es = new EventSource(targetUrl, { withCredentials: true });
            state.eventSource = es;

            function trackEventId(event) {
                if (event && event.lastEventId) {
                    state.lastEventId = event.lastEventId;
                }
                state.reconnectAttempts = 0;
            }

            es.addEventListener("status", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                const stage = String(payload.stage || "").toLowerCase();
                if (stage === "compacted") {
                    turn.markCompacted();
                    return;
                }
                if (stage === "cancelled") {
                    turn.finalizeCancelled();
                    finishRunLifecycle();
                    return;
                }
                if (stage) {
                    turn.setStatus(stage);
                }
            });

            es.addEventListener("thinking", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                if (payload.content) {
                    turn.appendThinking(String(payload.content));
                }
            });

            es.addEventListener("tool_start", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                turn.addToolStart(String(payload.tool || ""), String(payload.call_id || ""));
            });

            es.addEventListener("tool_end", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                turn.markToolEnd(String(payload.tool || ""), String(payload.call_id || ""));
            });

            es.addEventListener("token", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                if (payload.content) {
                    turn.appendToken(String(payload.content));
                }
            });

            es.addEventListener("done", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                turn.finalizeDone(String(payload.content || ""), payload.ts || "");
                finishRunLifecycle();
            });

            es.addEventListener("error", function (event) {
                if (event && typeof event.data === "string" && event.data) {
                    trackEventId(event);
                    const payload = parseEventPayload(event.data);
                    turn.finalizeError(safeErrorText(payload.message));
                    finishRunLifecycle();
                    return;
                }

                if (!state.activeRun || state.eventSource !== es) {
                    return;
                }
                es.close();
                state.eventSource = null;
                state.reconnectAttempts += 1;

                if (state.reconnectAttempts > 4) {
                    syncThreadFallback(state.activeRun.thread_id);
                    return;
                }

                turn.setStatus("reconnecting");
                const delayMs = Math.min(4000, 600 * state.reconnectAttempts);
                state.reconnectTimer = window.setTimeout(function () {
                    if (state.activeRun && state.activeRun.is_active) {
                        openRunStream(state.activeRun);
                    }
                }, delayMs);
            });

            es.addEventListener("approval_required", function (event) {
                trackEventId(event);
                const payload = parseEventPayload(event.data);
                turn.finalizeError(
                    safeErrorText(
                        payload.message,
                        "Esta ação requer confirmação antes de continuar."
                    )
                );
                finishRunLifecycle();
            });
        }

        // --- Thread Actions ---

        function switchToEmptyDraft() {
            closeActiveStream();
            hideError();
            state.activeThread = null;
            state.messages = [];
            state.activeRun = null;
            state.liveCard = null;
            state.lastEventId = null;
            renderThreadList();
            renderTranscript();
            syncComposerControls();
            closeThreadsDrawer(true);

            const baseChatUrl = state.threadsUrl.replace(/api\/threads\/$/, "");
            if (baseChatUrl && window.location.pathname !== baseChatUrl) {
                window.history.pushState({ threadId: null }, "", baseChatUrl);
            }
            if (els.promptInput) {
                els.promptInput.focus();
            }
        }

        function loadThread(threadId, skipPushState) {
            if (!threadId) {
                switchToEmptyDraft();
                return;
            }
            hideError();
            closeActiveStream();
            state.liveCard = null;
            state.lastEventId = null;

            fetch(threadDetailUrl(threadId), {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
            })
                .then(function (resp) {
                    return resp.json().then(function (data) {
                        if (!resp.ok) {
                            throw new Error(
                                safeErrorText(
                                    data.error,
                                    "Não foi possível carregar a conversa."
                                )
                            );
                        }
                        return data;
                    });
                })
                .then(function (data) {
                    if (data.thread && data.thread.is_archived) {
                        switchToEmptyDraft();
                        return;
                    }
                    state.activeThread = data.thread;
                    state.messages = Array.isArray(data.messages) ? data.messages : [];
                    state.activeRun = data.active_run || null;
                    renderThreadList();
                    renderTranscript();
                    scrollToBottom(true);
                    closeThreadsDrawer(true);

                    if (!skipPushState && data.thread && data.thread.url) {
                        window.history.pushState(
                            { threadId: data.thread.id },
                            "",
                            data.thread.url
                        );
                    }

                    if (state.activeRun && state.activeRun.is_active) {
                        openRunStream(state.activeRun);
                    } else {
                        syncComposerControls();
                    }
                })
                .catch(function (err) {
                    showError(err.message);
                });
        }

        function archiveThreadById(threadId) {
            if (!threadId) {
                return;
            }
            hideError();
            fetch(threadArchiveUrl(threadId), {
                method: "POST",
                headers: {
                    "X-CSRFToken": getCsrfToken(),
                    Accept: "application/json",
                },
                credentials: "same-origin",
            })
                .then(function (resp) {
                    return resp.json().then(function (data) {
                        if (!resp.ok) {
                            throw new Error(
                                safeErrorText(
                                    data.error,
                                    "Não foi possível arquivar a conversa."
                                )
                            );
                        }
                        return data;
                    });
                })
                .then(function () {
                    state.threads = state.threads.filter(function (t) {
                        return t.id !== threadId;
                    });
                    if (state.activeThread && state.activeThread.id === threadId) {
                        if (state.threads.length > 0) {
                            loadThread(state.threads[0].id, false);
                        } else {
                            switchToEmptyDraft();
                        }
                    } else {
                        renderThreadList();
                    }
                })
                .catch(function (err) {
                    showError(err.message);
                });
        }

        // --- Submit & Cancel ---

        function submitPrompt(rawText) {
            const content = String(rawText || "").trim();
            if (!content || state.isSubmitting) {
                return;
            }
            if (state.activeRun && state.activeRun.is_active) {
                return;
            }

            hideError();
            state.isSubmitting = true;
            setMode("chat");

            const targetThreadId = state.activeThread ? state.activeThread.id : null;

            if (els.promptInput) {
                els.promptInput.value = "";
                resizeTextarea();
            }
            syncComposerControls();

            const optimisticMsg = { id: "", role: "user", content: content };
            state.messages.push(optimisticMsg);
            if (els.messagesList) {
                els.messagesList.appendChild(buildUserBubble(optimisticMsg));
            }
            const pendingTurn = createAssistantTurn({
                streaming: true,
                retryPrompt: content,
            });
            state.liveCard = pendingTurn;
            if (els.messagesList) {
                els.messagesList.appendChild(pendingTurn.element);
            }
            scrollToBottom(true);

            fetch(state.submitUrl, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(),
                    Accept: "application/json",
                },
                credentials: "same-origin",
                body: JSON.stringify({
                    thread_id: targetThreadId,
                    content: content,
                }),
            })
                .then(function (resp) {
                    return resp.json().then(function (data) {
                        if (!resp.ok) {
                            throw new Error(
                                safeErrorText(
                                    data.error,
                                    "Não foi possível enviar sua mensagem."
                                )
                            );
                        }
                        return data;
                    });
                })
                .then(function (data) {
                    state.isSubmitting = false;
                    if (data.thread) {
                        state.activeThread = data.thread;
                        upsertThreadInRail(data.thread);
                        syncHeaderTitle();
                        if (data.thread.url && !targetThreadId) {
                            window.history.replaceState(
                                { threadId: data.thread.id },
                                "",
                                data.thread.url
                            );
                        }
                    }
                    if (data.message) {
                        optimisticMsg.id = data.message.id;
                    }
                    if (data.run) {
                        state.lastEventId = null;
                        openRunStream(data.run);
                    } else {
                        syncComposerControls();
                    }
                })
                .catch(function (err) {
                    state.isSubmitting = false;
                    pendingTurn.finalizeError(err.message, content);
                    state.liveCard = null;
                    if (els.promptInput) {
                        els.promptInput.value = content;
                        resizeTextarea();
                        els.promptInput.focus();
                    }
                    syncComposerControls();
                });
        }

        function cancelActiveRun() {
            if (
                !state.activeRun ||
                !state.activeRun.cancel_url ||
                state.activeRun.cancel_requested
            ) {
                return;
            }
            state.activeRun.cancel_requested = true;
            syncComposerControls();

            fetch(state.activeRun.cancel_url, {
                method: "POST",
                headers: {
                    "X-CSRFToken": getCsrfToken(),
                    Accept: "application/json",
                },
                credentials: "same-origin",
            })
                .then(function (resp) {
                    return resp.json().then(function (data) {
                        if (!resp.ok) {
                            throw new Error(
                                safeErrorText(
                                    data.error,
                                    "Não foi possível interromper a resposta."
                                )
                            );
                        }
                        return data;
                    });
                })
                .then(function (data) {
                    if (data.run && data.run.status === "cancelled") {
                        if (state.liveCard) {
                            state.liveCard.finalizeCancelled();
                        }
                        finishRunLifecycle();
                    }
                })
                .catch(function (err) {
                    if (state.activeRun) {
                        state.activeRun.cancel_requested = false;
                    }
                    syncComposerControls();
                    showError(err.message);
                });
        }

        // --- Event Wiring ---

        if (els.openAppBtn) {
            els.openAppBtn.addEventListener("click", openAppDrawer);
        }
        if (els.closeAppBtn) {
            els.closeAppBtn.addEventListener("click", function () {
                closeAppDrawer(false);
            });
        }
        if (els.appBackdrop) {
            els.appBackdrop.addEventListener("click", function () {
                closeAppDrawer(false);
            });
        }

        if (els.openThreadsBtn) {
            els.openThreadsBtn.addEventListener("click", openThreadsDrawer);
        }
        if (els.closeThreadsBtn) {
            els.closeThreadsBtn.addEventListener("click", function () {
                closeThreadsDrawer(false);
            });
        }
        if (els.threadsBackdrop) {
            els.threadsBackdrop.addEventListener("click", function () {
                closeThreadsDrawer(false);
            });
        }

        document.addEventListener("keydown", function (event) {
            if (event.key !== "Escape") {
                return;
            }
            if (els.appSidebar && !els.appSidebar.classList.contains("hidden")) {
                closeAppDrawer(false);
                return;
            }
            if (
                window.innerWidth < 1024 &&
                els.threadsRail &&
                !els.threadsRail.classList.contains("hidden")
            ) {
                closeThreadsDrawer(false);
            }
        });

        window.addEventListener("resize", function () {
            if (window.innerWidth >= 1024 && els.threadsBackdrop) {
                els.threadsBackdrop.hidden = true;
            }
        });

        if (els.threadList) {
            els.threadList.addEventListener("click", function (event) {
                const archiveBtn = event.target.closest("[data-archive-thread]");
                if (archiveBtn) {
                    event.preventDefault();
                    archiveThreadById(archiveBtn.getAttribute("data-archive-thread"));
                    return;
                }
                const threadLink = event.target.closest("[data-thread-link]");
                if (threadLink) {
                    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
                        return;
                    }
                    event.preventDefault();
                    loadThread(threadLink.getAttribute("data-thread-link"), false);
                }
            });
        }

        if (els.newChatBtn) {
            els.newChatBtn.addEventListener("click", switchToEmptyDraft);
        }

        document.querySelectorAll("[data-starter-prompt]").forEach(function (btn) {
            btn.addEventListener("click", function (event) {
                const promptText = btn.getAttribute("data-starter-prompt") || "";
                if (!promptText) {
                    return;
                }
                if (event.shiftKey && els.promptInput) {
                    els.promptInput.value = promptText;
                    resizeTextarea();
                    syncComposerControls();
                    els.promptInput.focus();
                    return;
                }
                submitPrompt(promptText);
            });
        });

        if (els.composerForm) {
            els.composerForm.addEventListener("submit", function (event) {
                event.preventDefault();
                if (els.promptInput) {
                    submitPrompt(els.promptInput.value);
                }
            });
        }

        if (els.promptInput) {
            els.promptInput.addEventListener("input", function () {
                resizeTextarea();
                syncComposerControls();
            });
            els.promptInput.addEventListener("keydown", function (event) {
                if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
                    event.preventDefault();
                    submitPrompt(els.promptInput.value);
                }
            });
        }

        if (els.cancelBtn) {
            els.cancelBtn.addEventListener("click", cancelActiveRun);
        }
        if (els.errorDismiss) {
            els.errorDismiss.addEventListener("click", hideError);
        }
        if (els.messagesScroll) {
            els.messagesScroll.addEventListener("scroll", function () {
                if (els.scrollBottomBtn) {
                    els.scrollBottomBtn.hidden = isNearBottom();
                }
            });
        }
        if (els.scrollBottomBtn) {
            els.scrollBottomBtn.addEventListener("click", function () {
                scrollToBottom(true);
            });
        }

        window.addEventListener("popstate", function (event) {
            const targetId =
                event.state && Object.prototype.hasOwnProperty.call(event.state, "threadId")
                    ? event.state.threadId
                    : null;
            if (targetId) {
                loadThread(targetId, true);
            } else {
                switchToEmptyDraft();
            }
        });

        // Hydrate SSR state cleanly
        renderThreadList();
        renderTranscript();
        syncComposerControls();
        if (state.messages.length > 0) {
            scrollToBottom(true);
        }
        if (state.activeRun && state.activeRun.is_active) {
            openRunStream(state.activeRun);
        }
    });
})();
