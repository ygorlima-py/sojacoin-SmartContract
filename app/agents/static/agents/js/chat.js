/**
 * SojaCoin AI Copilot main controller (state, drawers, SSE streaming, turns).
 *
 * Depends on classic scripts loaded before this file:
 *   chat_utils.js -> chat_markdown.js -> chat_approval.js -> chat.js
 */
(function (global) {
    "use strict";

    const ns = global.SojaCopilot;
    if (!ns) {
        return;
    }

    const STATUS_LABELS = ns.STATUS_LABELS;
    const safeErrorText = ns.safeErrorText;
    const readInitialState = ns.readInitialState;
    const getCsrfToken = ns.getCsrfToken;
    const formatShortTime = ns.formatShortTime;
    const toolDisplayName = ns.toolDisplayName;
    const parseEventPayload = ns.parseEventPayload;
    const renderSafeMarkdown = ns.renderSafeMarkdown;
    const buildApprovalCard = ns.buildApprovalCard;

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
            threads: Array.isArray(initialState.threads)
                ? initialState.threads.slice()
                : [],
            activeThread: initialState.thread || null,
            messages: Array.isArray(initialState.messages)
                ? initialState.messages.slice()
                : [],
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

        // --- Overlay Drawers ---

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

        // --- Composer ---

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
                    (isActive ? "bg-[#ECEEEB]" : "hover:bg-[#F4F5F4]");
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

        // --- Messages & Assistant Turns ---

        function buildUserBubble(message) {
            const wrapper = document.createElement("div");
            wrapper.className = "copilot-msg-enter flex justify-end";
            if (message.id) {
                wrapper.setAttribute("data-message-id", message.id);
            }

            const bubble = document.createElement("div");
            bubble.className =
                "max-w-[82%] rounded-[20px] rounded-br-[6px] border border-[#E2E5DE] bg-[#F4F5F4] px-4 py-2.5 text-[14.5px] leading-[1.55] text-[#17211A] sm:max-w-[72%]";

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

            const stepsDetails = document.createElement("details");
            stepsDetails.className = "copilot-steps mb-2.5";
            const stepsSummary = document.createElement("summary");
            stepsSummary.className =
                "inline-flex cursor-pointer select-none items-center gap-1.5 rounded-md py-0.5 text-[12px] font-medium text-[#6B766E] transition hover:text-[#17211A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
            const summaryText = document.createElement("span");
            const chevron = document.createElement("i");
            chevron.className =
                "copilot-steps-chevron fa-solid fa-chevron-right text-[9px] transition-transform duration-150";
            chevron.setAttribute("aria-hidden", "true");
            stepsSummary.appendChild(summaryText);
            stepsSummary.appendChild(chevron);

            const stepsBody = document.createElement("div");
            stepsBody.className =
                "mt-1.5 space-y-1.5 border-l border-[#E2E5DE] pl-3 text-[12px] text-[#5C685E]";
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

            const body = document.createElement("div");
            body.className = "copilot-prose";
            let rawMarkdown = String(opts.content || "");
            if (rawMarkdown) {
                renderSafeMarkdown(body, rawMarkdown);
            }
            article.appendChild(body);

            const noticeWrap = document.createElement("div");
            noticeWrap.className = "mt-2 flex flex-wrap items-center gap-2";
            noticeWrap.hidden = true;
            const notice = document.createElement("div");
            notice.hidden = true;
            noticeWrap.appendChild(notice);

            const approvalHost = document.createElement("div");
            approvalHost.className = "mt-3";
            approvalHost.hidden = true;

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
            article.appendChild(approvalHost);

            const actionsRow = document.createElement("div");
            actionsRow.className =
                "copilot-msg-actions mt-2.5 flex items-center gap-3 text-[11.5px] text-[#7A857D] opacity-0 transition group-hover:opacity-100 group-focus-within:opacity-100";
            actionsRow.hidden = !rawMarkdown;

            const copyBtn = document.createElement("button");
            copyBtn.type = "button";
            copyBtn.setAttribute("aria-label", "Copiar resposta");
            copyBtn.title = "Copiar";
            copyBtn.className =
                "inline-flex cursor-pointer items-center gap-1.5 rounded-md px-1.5 py-1 transition hover:bg-[#F4F5F4] hover:text-[#17211A] focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#1E6B3C]";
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
                    icon.className =
                        "fa-solid fa-circle-exclamation mt-0.5 shrink-0 text-[12px]";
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

            if (opts.status === "cancelled") {
                renderNotice("muted", "Resposta interrompida.", Boolean(currentRetryPrompt));
            } else if (opts.status === "timeout") {
                renderNotice(
                    "error",
                    "A resposta demorou mais do que o esperado. Tente novamente.",
                    true
                );
            } else if (opts.status === "error") {
                renderNotice("error", "Não foi possível concluir a resposta.", true);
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
                    statusLabel.textContent =
                        "Consultando " + toolDisplayName(toolName).toLowerCase() + "…";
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
                renderApproval: function (approvalData, runObj) {
                    const card = buildApprovalCard({
                        approval: approvalData,
                        run: runObj,
                        onDecisionAccepted: function (data) {
                            if (data && data.run) {
                                // Reset client cursor so openRunStream uses the server-provided
                                // offset strictly after the old approval_required frame.
                                state.lastEventId = null;
                                openRunStream(data.run);
                            }
                        },
                    });
                    statusRow.hidden = false;
                    statusLabel.textContent = STATUS_LABELS.waiting_approval;
                    approvalHost.replaceChildren(card);
                    approvalHost.hidden = false;
                    scrollToBottom(true);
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

        // --- Live SSE Stream & HITL Resume ---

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

        function finishRunLifecycle() {
            closeActiveStream();
            state.activeRun = null;
            state.liveCard = null;
            state.lastEventId = null;
            state.reconnectAttempts = 0;
            syncComposerControls();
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

        function showPendingApproval(run) {
            if (!run || !run.pending_approval) {
                return;
            }
            closeActiveStream();
            state.activeRun = run;
            setMode("chat");
            syncComposerControls();
            const turn = ensureLiveTurn();
            turn.renderApproval(run.pending_approval, run);
        }

        function resumeOrRenderActiveRun(run) {
            if (!run || !run.is_active) {
                syncComposerControls();
                return;
            }
            if (run.status === "waiting_approval" && run.pending_approval) {
                showPendingApproval(run);
                return;
            }
            openRunStream(run);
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
                        resumeOrRenderActiveRun(state.activeRun);
                    } else {
                        finishRunLifecycle();
                    }
                })
                .catch(function () {
                    finishRunLifecycle();
                    showError("Conexão interrompida. Recarregue a página para atualizar.");
                });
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
                closeActiveStream();
                const approvalObj =
                    payload.approval && typeof payload.approval === "object"
                        ? payload.approval
                        : {
                              title: "Confirmar ação",
                              interrupt_id: String(payload.interrupt_id || ""),
                          };
                const pausedRun = Object.assign({}, state.activeRun || {}, {
                    status: "waiting_approval",
                    is_active: true,
                    pending_approval: approvalObj,
                });
                state.activeRun = pausedRun;
                syncComposerControls();
                turn.renderApproval(approvalObj, pausedRun);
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
                        resumeOrRenderActiveRun(state.activeRun);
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

        // Hydrate SSR state
        renderThreadList();
        renderTranscript();
        syncComposerControls();
        if (state.messages.length > 0) {
            scrollToBottom(true);
        }
        if (state.activeRun && state.activeRun.is_active) {
            resumeOrRenderActiveRun(state.activeRun);
        }
    });
})(window);
