/**
 * Human-in-the-Loop confirmation card builder for SojaCoin AI Copilot.
 *
 * Uses clean white surfaces (#FFFFFF) and neutral borders (#E2E5DE) per
 * AGENTS.md, builds DOM nodes strictly via ``createElement``/``textContent``,
 * and prevents double-clicks before posting to ``run.approve_url``.
 */
(function (global) {
    "use strict";

    const ns = (global.SojaCopilot = global.SojaCopilot || {});

    function buildApprovalCard(options) {
        const opts = options || {};
        const approval =
            opts.approval && typeof opts.approval === "object" ? opts.approval : {};
        const runObj = opts.run || null;
        const onDecisionAccepted =
            typeof opts.onDecisionAccepted === "function"
                ? opts.onDecisionAccepted
                : function () {};

        const isMediumRisk = String(approval.risk || "") === "medium";
        const confirmLabel = isMediumRisk
            ? gettext("Confirmar cancelamento")
            : gettext("Aprovar e salvar");

        const card = document.createElement("div");
        card.className = "copilot-approval-card";
        card.setAttribute("role", "region");
        card.setAttribute(
            "aria-label",
            String(approval.title || gettext("Confirmação necessária"))
        );

        const header = document.createElement("div");
        header.className = "flex items-start gap-2.5";

        const iconWrap = document.createElement("span");
        iconWrap.className = isMediumRisk
            ? "copilot-approval-icon copilot-approval-icon--danger"
            : "copilot-approval-icon";
        iconWrap.setAttribute("aria-hidden", "true");
        const icon = document.createElement("i");
        icon.className = isMediumRisk
            ? "fa-solid fa-triangle-exclamation text-[12px]"
            : "fa-solid fa-shield-halved text-[12px]";
        iconWrap.appendChild(icon);

        const headingBox = document.createElement("div");
        headingBox.className = "min-w-0 flex-1";
        const titleEl = document.createElement("p");
        titleEl.className = "text-[14px] font-semibold leading-snug text-[#17211A]";
        titleEl.textContent = String(approval.title || gettext("Confirmar ação"));

        const subtitleEl = document.createElement("p");
        subtitleEl.className = "mt-0.5 text-[12.5px] leading-snug text-[#5C685E]";
        subtitleEl.textContent = isMediumRisk
            ? gettext("Atenção: esta ação vai cancelar o registro. Nada foi alterado ainda.")
            : gettext("Confira os dados antes de confirmar. Nada foi alterado ainda.");
        headingBox.appendChild(titleEl);
        headingBox.appendChild(subtitleEl);

        header.appendChild(iconWrap);
        header.appendChild(headingBox);
        card.appendChild(header);

        const fields = Array.isArray(approval.fields) ? approval.fields : [];
        if (fields.length > 0) {
            const list = document.createElement("dl");
            list.className = "copilot-approval-fields";
            fields.forEach(function (field) {
                const row = document.createElement("div");
                row.className = "copilot-approval-row";

                const dt = document.createElement("dt");
                dt.className = "copilot-approval-label";
                dt.textContent = String(field.label || "");

                const dd = document.createElement("dd");
                dd.className = "copilot-approval-value";
                if (
                    Object.prototype.hasOwnProperty.call(field, "before") &&
                    Object.prototype.hasOwnProperty.call(field, "after")
                ) {
                    const beforeSpan = document.createElement("span");
                    beforeSpan.className = "copilot-approval-before";
                    beforeSpan.textContent = String(field.before || "—");
                    const arrow = document.createElement("span");
                    arrow.className = "copilot-approval-arrow";
                    arrow.setAttribute("aria-hidden", "true");
                    arrow.textContent = "→";
                    const afterSpan = document.createElement("strong");
                    afterSpan.className = "font-semibold text-[#17211A]";
                    afterSpan.textContent = String(field.after || "—");
                    dd.appendChild(beforeSpan);
                    dd.appendChild(arrow);
                    dd.appendChild(afterSpan);
                } else {
                    dd.textContent = String(field.value || "—");
                }

                row.appendChild(dt);
                row.appendChild(dd);
                list.appendChild(row);
            });
            card.appendChild(list);
        }

        const statusMsg = document.createElement("p");
        statusMsg.className = "copilot-approval-status";
        statusMsg.hidden = true;

        const btnRow = document.createElement("div");
        btnRow.className = "copilot-approval-actions";

        const approveBtn = document.createElement("button");
        approveBtn.type = "button";
        approveBtn.className = isMediumRisk
            ? "copilot-btn-danger"
            : "copilot-btn-approve";
        approveBtn.textContent = confirmLabel;

        const rejectBtn = document.createElement("button");
        rejectBtn.type = "button";
        rejectBtn.className = "copilot-btn-reject";
        rejectBtn.textContent = gettext("Cancelar");

        let decisionSent = false;

        function resetButtons() {
            decisionSent = false;
            approveBtn.disabled = false;
            rejectBtn.disabled = false;
            approveBtn.textContent = confirmLabel;
            rejectBtn.textContent = gettext("Cancelar");
        }

        function sendDecision(approved) {
            if (decisionSent || !runObj || !runObj.approve_url) {
                return;
            }
            decisionSent = true;
            approveBtn.disabled = true;
            rejectBtn.disabled = true;
            if (approved) {
                approveBtn.textContent = gettext("Enviando…");
            } else {
                rejectBtn.textContent = gettext("Cancelando…");
            }
            statusMsg.hidden = true;

            fetch(runObj.approve_url, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": ns.getCsrfToken(),
                    Accept: "application/json",
                },
                credentials: "same-origin",
                body: JSON.stringify({
                    approved: Boolean(approved),
                    interrupt_id: String(approval.interrupt_id || ""),
                }),
            })
                .then(function (resp) {
                    return resp.json().then(function (data) {
                        if (!resp.ok) {
                            throw new Error(
                                ns.safeErrorText(
                                    data.error,
                                    gettext("Não foi possível processar sua confirmação.")
                                )
                            );
                        }
                        return data;
                    });
                })
                .then(function (data) {
                    btnRow.hidden = true;
                    statusMsg.hidden = false;
                    statusMsg.className = "copilot-approval-status";
                    statusMsg.textContent = approved
                        ? gettext("Confirmado — processando alteração.")
                        : gettext("Cancelado — nenhuma alteração foi feita.");
                    onDecisionAccepted(data, approved);
                })
                .catch(function (err) {
                    resetButtons();
                    statusMsg.hidden = false;
                    statusMsg.className =
                        "copilot-approval-status copilot-approval-status--error";
                    statusMsg.textContent = ns.safeErrorText(err.message);
                });
        }

        approveBtn.addEventListener("click", function () {
            sendDecision(true);
        });
        rejectBtn.addEventListener("click", function () {
            sendDecision(false);
        });

        btnRow.appendChild(approveBtn);
        btnRow.appendChild(rejectBtn);
        card.appendChild(btnRow);
        card.appendChild(statusMsg);
        return card;
    }

    ns.buildApprovalCard = buildApprovalCard;
})(window);
