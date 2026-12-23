(function () {
    "use strict";

    const formEl = document.getElementById("cpr-form");
    if (!formEl) return;

    const alertEl = document.querySelector('[role="alert"][tabindex="-1"]');
    if (alertEl) {
        alertEl.focus({ preventScroll: false });
    }

    const byAttr = function (attr, fallbackId) {
        return document.getElementById(formEl.getAttribute(attr) || fallbackId);
    };

    const isEdit = formEl.getAttribute("data-is-edit") === "1";

    const modalityEl = byAttr("data-modality-id", "id_modality");
    const participantEl = byAttr("data-participant-id", "id_participant");
    const issuerNameEl = byAttr("data-issuer-name-id", "id_issuer_name");
    const issuerDocEl = byAttr("data-issuer-doc-id", "id_issuer_document");
    const creditorTypeEl = byAttr("data-creditor-type-id", "id_original_creditor_type");
    const creditorSelectEl = byAttr("data-creditor-select-id", "id_original_creditor");
    const thirdPartyWrapper = document.getElementById("cpr-third-party-wrapper");
    const holderStatusEl = byAttr("data-holder-status-id", "id_holder_status");
    const endorsedSelectEl = byAttr("data-endorsed-to-id", "id_endorsed_to_creditor");
    const endorsedWrapper = document.getElementById("endorsed-to-wrapper");
    const cropYearEl = byAttr("data-crop-year-id", "id_crop_year");
    const bagsEl = byAttr("data-bags-id", "id_initial_bags");
    const kgEl = byAttr("data-kg-id", "id_initial_kg");
    const currencyEl = byAttr("data-currency-id", "id_currency");
    const refValueEl = byAttr("data-ref-value-id", "id_reference_value");
    const unitEl = byAttr("data-delivery-unit-id", "id_delivery_unit");
    const whEl = byAttr("data-delivery-wh-id", "id_delivery_warehouse");
    const locEl = byAttr("data-delivery-loc-id", "id_delivery_location");
    const regStatusEl = byAttr("data-reg-status-id", "id_registration_status");
    const regEntityEl = byAttr("data-reg-entity-id", "id_registry_entity");

    const orderMetaScript = document.getElementById("cpr-order-metadata");
    const participantNamesScript = document.getElementById("cpr-participant-names");
    const participantDocsScript = document.getElementById("cpr-participant-documents");
    const deliveryAddressesScript = document.getElementById("cpr-delivery-addresses");
    const orderMetaMap = orderMetaScript ? JSON.parse(orderMetaScript.textContent || "{}") : {};
    const participantNames = participantNamesScript ? JSON.parse(participantNamesScript.textContent || "{}") : {};
    const participantDocs = participantDocsScript ? JSON.parse(participantDocsScript.textContent || "{}") : {};
    const deliveryAddresses = deliveryAddressesScript
        ? JSON.parse(deliveryAddressesScript.textContent || "{}")
        : { warehouses: {}, units: {} };

    let lastAutoParticipantId = participantEl ? participantEl.value : "";

    function formatCpfOrCnpj(value) {
        const digits = String(value || "").replace(/\D/g, "").slice(0, 14);
        if (digits.length <= 11) {
            if (digits.length <= 3) return digits;
            if (digits.length <= 6) return digits.slice(0, 3) + "." + digits.slice(3);
            if (digits.length <= 9) return digits.slice(0, 3) + "." + digits.slice(3, 6) + "." + digits.slice(6);
            return digits.slice(0, 3) + "." + digits.slice(3, 6) + "." + digits.slice(6, 9) + "-" + digits.slice(9, 11);
        }
        return window.BarterUI.formatCnpjMask(digits);
    }

    if (issuerDocEl) {
        if (issuerDocEl.value) {
            issuerDocEl.value = formatCpfOrCnpj(issuerDocEl.value);
        }
        issuerDocEl.addEventListener("input", function () {
            issuerDocEl.value = formatCpfOrCnpj(issuerDocEl.value);
        });
    }

    function filterOrderCheckboxes(resetMismatched) {
        const selectedPid = participantEl ? participantEl.value : "";
        const selectProducerMsg = document.getElementById("cpr-orders-select-producer-msg");
        const noOrdersMsg = document.getElementById("cpr-orders-no-orders-msg");
        let visibleCount = 0;

        document.querySelectorAll("[data-cpr-order-option]").forEach(function (labelEl) {
            const cb = labelEl.querySelector("input[type='checkbox']");
            if (!cb) return;
            const meta = orderMetaMap[cb.value];
            const matches = Boolean(selectedPid) && Boolean(meta) && meta.participant_id === selectedPid;
            if (resetMismatched && !matches && cb.checked) {
                cb.checked = false;
            }
            const show = matches || (Boolean(selectedPid) && cb.checked);
            labelEl.classList.toggle("hidden", !show);
            labelEl.classList.toggle("flex", show);
            if (show) visibleCount += 1;
        });

        if (selectProducerMsg) {
            selectProducerMsg.classList.toggle("hidden", Boolean(selectedPid));
        }
        if (noOrdersMsg) {
            noOrdersMsg.classList.toggle("hidden", !selectedPid || visibleCount > 0);
        }
    }

    function syncFromCheckedOrders() {
        const checked = Array.from(document.querySelectorAll("[data-cpr-order-option] input[type='checkbox']:checked"));
        if (!checked.length) return;

        const firstMeta = orderMetaMap[checked[0].value];
        if (!firstMeta) return;

        if (participantEl && !participantEl.value) {
            participantEl.value = firstMeta.participant_id;
            syncIssuerFromParticipant();
            filterOrderCheckboxes();
        }
        if (!isEdit) {
            if (cropYearEl && firstMeta.crop_year) cropYearEl.value = firstMeta.crop_year;
            if (currencyEl && firstMeta.currency) currencyEl.value = firstMeta.currency;

            let totalBags = 0;
            checked.forEach(function (cb) {
                const m = orderMetaMap[cb.value];
                if (m && m.suggested_bags) totalBags += parseFloat(m.suggested_bags) || 0;
            });
            if (bagsEl && totalBags > 0) {
                bagsEl.value = totalBags.toFixed(2);
            }
            if (unitEl && firstMeta.delivery_unit_id && !unitEl.value && !(whEl && whEl.value)) {
                unitEl.value = firstMeta.delivery_unit_id;
                syncDeliveryLocation(unitEl);
            } else if (whEl && firstMeta.delivery_warehouse_id && !whEl.value && !(unitEl && unitEl.value)) {
                whEl.value = firstMeta.delivery_warehouse_id;
                syncDeliveryLocation(whEl);
            } else if (locEl && !locEl.value && firstMeta.delivery_location) {
                locEl.value = firstMeta.delivery_location;
            }
        }
        updateSummaryAndCalculations();
    }

    function syncIssuerFromParticipant() {
        if (!participantEl) return;
        const pid = participantEl.value || "";
        if (issuerNameEl) {
            const prevName = participantNames[lastAutoParticipantId] || "";
            const nextName = participantNames[pid] || "";
            if (!issuerNameEl.value.trim() || issuerNameEl.value.trim() === prevName) {
                issuerNameEl.value = nextName;
            }
        }
        if (issuerDocEl) {
            const prevDoc = participantDocs[lastAutoParticipantId] || "";
            const nextDoc = participantDocs[pid] || "";
            if (!issuerDocEl.value.trim() || issuerDocEl.value.trim() === prevDoc) {
                issuerDocEl.value = nextDoc;
            }
        }
        lastAutoParticipantId = pid;
    }

    function syncEndorsementVisibility() {
        if (!holderStatusEl || !endorsedWrapper) return;
        const isEndorsed = holderStatusEl.value === "endorsed";
        endorsedWrapper.classList.toggle("hidden", !isEndorsed);
        if (!isEndorsed && endorsedSelectEl) {
            endorsedSelectEl.value = "";
        }
    }

    function syncOriginalCreditorVisibility() {
        if (!creditorTypeEl || !thirdPartyWrapper) return;
        const isThirdParty = creditorTypeEl.value === "third_party";
        thirdPartyWrapper.classList.toggle("hidden", !isThirdParty);
        if (!isThirdParty && creditorSelectEl) {
            creditorSelectEl.value = "";
        }
    }

    const quickCreditorModal = document.getElementById("quick-creditor-modal");
    const openCreditorBtns = document.querySelectorAll("[data-open-quick-creditor]");
    const creditorCategoryEl = document.getElementById("quick-creditor-category");
    let activeCreditorTarget = "original";
    const creditorTradingWrapper = document.getElementById("quick-creditor-trading-wrapper");
    const creditorTradingSelectEl = document.getElementById("quick-creditor-trading-select");
    const creditorManualWrapper = document.getElementById("quick-creditor-manual-wrapper");
    const creditorNameInput = document.getElementById("quick-creditor-name");
    const creditorDocInput = document.getElementById("quick-creditor-document");
    const creditorPhoneInput = document.getElementById("quick-creditor-phone");
    const creditorEmailInput = document.getElementById("quick-creditor-email");
    const creditorNotesInput = document.getElementById("quick-creditor-notes");
    const creditorErrorBox = document.getElementById("quick-creditor-error");
    const saveQuickCreditorBtn = document.getElementById("save-quick-creditor-btn");

    function toggleCreditorModal(open) {
        if (!quickCreditorModal) return;
        quickCreditorModal.classList.toggle("hidden", !open);
        quickCreditorModal.classList.toggle("flex", open);
    }

    function syncQuickCreditorCategoryUI() {
        if (!creditorCategoryEl) return;
        const isTrading = creditorCategoryEl.value === "trading";
        if (creditorTradingWrapper) creditorTradingWrapper.classList.toggle("hidden", !isTrading);
        if (creditorManualWrapper) creditorManualWrapper.classList.toggle("hidden", isTrading);
    }

    function formatModalErrors(errors) {
        if (!errors || typeof errors !== "object") return "Não foi possível salvar o credor.";
        return Object.keys(errors).map(function (key) {
            const val = errors[key];
            return Array.isArray(val) ? val.join(" ") : String(val);
        }).join(" ");
    }

    if (creditorDocInput) {
        creditorDocInput.addEventListener("input", function () {
            creditorDocInput.value = formatCpfOrCnpj(creditorDocInput.value);
        });
    }

    if (creditorCategoryEl) {
        creditorCategoryEl.addEventListener("change", syncQuickCreditorCategoryUI);
    }

    function upsertCreditorOption(selectEl, creditor, selectNow) {
        if (!selectEl || !creditor) return;
        const valueStr = String(creditor.id);
        let opt = Array.from(selectEl.options).find(function (item) {
            return item.value === valueStr;
        });
        if (!opt) {
            opt = document.createElement("option");
            opt.value = valueStr;
            opt.textContent = creditor.label;
            selectEl.appendChild(opt);
        }
        if (selectNow) {
            selectEl.value = valueStr;
        }
    }

    if (openCreditorBtns.length && quickCreditorModal) {
        openCreditorBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                activeCreditorTarget = btn.getAttribute("data-open-quick-creditor") || "original";
                if (creditorErrorBox) {
                    creditorErrorBox.textContent = "";
                    creditorErrorBox.classList.add("hidden");
                }
                if (creditorCategoryEl) creditorCategoryEl.value = "trading";
                if (creditorTradingSelectEl) creditorTradingSelectEl.value = "";
                if (creditorNameInput) creditorNameInput.value = "";
                if (creditorDocInput) creditorDocInput.value = "";
                if (creditorPhoneInput) creditorPhoneInput.value = "";
                if (creditorEmailInput) creditorEmailInput.value = "";
                if (creditorNotesInput) creditorNotesInput.value = "";
                syncQuickCreditorCategoryUI();
                toggleCreditorModal(true);
                if (creditorCategoryEl) creditorCategoryEl.focus();
            });
        });

        quickCreditorModal.querySelectorAll("[data-close-creditor-modal]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                toggleCreditorModal(false);
            });
        });

        quickCreditorModal.addEventListener("click", function (e) {
            if (e.target === quickCreditorModal) {
                toggleCreditorModal(false);
            }
        });

        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && !quickCreditorModal.classList.contains("hidden")) {
                toggleCreditorModal(false);
            }
        });
    }

    if (saveQuickCreditorBtn) {
        saveQuickCreditorBtn.addEventListener("click", async function () {
            const url = formEl.getAttribute("data-creditor-quick-create-url");
            if (!url) return;
            const csrfInput = formEl.querySelector("input[name='csrfmiddlewaretoken']");
            const csrfToken = csrfInput ? csrfInput.value : "";

            const body = new URLSearchParams();
            body.set("category", (creditorCategoryEl && creditorCategoryEl.value) || "");
            body.set("trading_company", (creditorTradingSelectEl && creditorTradingSelectEl.value) || "");
            body.set("name", (creditorNameInput && creditorNameInput.value) || "");
            body.set("document", (creditorDocInput && creditorDocInput.value) || "");
            body.set("phone", (creditorPhoneInput && creditorPhoneInput.value) || "");
            body.set("email", (creditorEmailInput && creditorEmailInput.value) || "");
            body.set("notes", (creditorNotesInput && creditorNotesInput.value) || "");

            saveQuickCreditorBtn.disabled = true;
            try {
                const resp = await fetch(url, {
                    method: "POST",
                    headers: {
                        "X-CSRFToken": csrfToken,
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    body: body.toString(),
                });
                const data = await resp.json();
                if (!resp.ok || !data.ok) {
                    if (creditorErrorBox) {
                        creditorErrorBox.textContent = formatModalErrors(data.errors);
                        creditorErrorBox.classList.remove("hidden");
                    }
                    return;
                }
                const creditor = data.creditor;
                const selectInEndorsed = activeCreditorTarget === "endorsed";
                upsertCreditorOption(creditorSelectEl, creditor, !selectInEndorsed);
                upsertCreditorOption(endorsedSelectEl, creditor, selectInEndorsed);
                if (selectInEndorsed && holderStatusEl) {
                    holderStatusEl.value = "endorsed";
                    syncEndorsementVisibility();
                } else if (!selectInEndorsed && creditorTypeEl) {
                    creditorTypeEl.value = "third_party";
                    syncOriginalCreditorVisibility();
                }
                toggleCreditorModal(false);
            } catch (_err) {
                if (creditorErrorBox) {
                    creditorErrorBox.textContent = "Erro de conexão ao cadastrar credor.";
                    creditorErrorBox.classList.remove("hidden");
                }
            } finally {
                saveQuickCreditorBtn.disabled = false;
            }
        });
    }

    function syncDeliveryLocation(changedEl) {
        if (!locEl) return;
        const warehousesMap = deliveryAddresses.warehouses || {};
        const unitsMap = deliveryAddresses.units || {};

        if (changedEl === whEl && whEl && whEl.value && unitEl) {
            unitEl.value = "";
        } else if (changedEl === unitEl && unitEl && unitEl.value && whEl) {
            whEl.value = "";
        }

        const whId = whEl ? whEl.value : "";
        const unitId = unitEl ? unitEl.value : "";
        if (whId) {
            locEl.value = warehousesMap[whId] || "";
        } else if (unitId) {
            locEl.value = unitsMap[unitId] || "";
        } else {
            locEl.value = "";
        }
    }

    function syncModalityUI() {
        const isFinancial = modalityEl && modalityEl.value === "financial";
        const bagsReq = document.getElementById("cpr-bags-required-mark");
        const refReq = document.getElementById("cprf-ref-required-mark");
        if (bagsReq) bagsReq.classList.toggle("hidden", isFinancial);
        if (refReq) refReq.classList.toggle("hidden", !isFinancial);
        updateSummaryAndCalculations();
    }

    function syncRegistrationUI() {
        const status = regStatusEl ? regStatusEl.value : "awaiting_signature";
        const entity = regEntityEl ? regEntityEl.value : "unregistered";
        const isRegistered = status === "registered";
        const isAwaiting = status === "awaiting_signature";

        const detailsWrapper = document.getElementById("registry-details-wrapper");
        const certSection = document.getElementById("certificate-doc-section");
        const signedHint = document.getElementById("signed-doc-status-hint");
        const alertBox = document.getElementById("cpr-registry-alert-box");

        const hasDetailErrors = detailsWrapper && Boolean(detailsWrapper.querySelector(".text-red-600"));
        const hasCertErrors = certSection && Boolean(certSection.querySelector(".text-red-600"));

        if (detailsWrapper) detailsWrapper.classList.toggle("hidden", !isRegistered && entity === "unregistered" && !hasDetailErrors);
        if (certSection) certSection.classList.toggle("hidden", !isRegistered && !hasCertErrors);
        if (signedHint) {
            signedHint.innerHTML = isAwaiting
                ? "Opcional enquanto <strong>Aguardando assinatura</strong>; obrigatório ao marcar como <strong>Assinada</strong> ou <strong>Registrada</strong>."
                : "<strong>Obrigatório:</strong> anexe o PDF da CPR assinada para este estágio.";
        }
        if (alertBox) {
            alertBox.classList.toggle("hidden", isRegistered && entity !== "unregistered");
        }
    }

    const intFormatter = new Intl.NumberFormat("pt-BR");
    const decFormatter = new Intl.NumberFormat("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

    function updateSummaryAndCalculations() {
        const bags = parseFloat((bagsEl && bagsEl.value) || "0") || 0;
        const kg = Math.round(bags * 60);
        if (kgEl) kgEl.value = kg > 0 ? String(kg) : "";

        const kgOutput = document.getElementById("cpr-kg-output");
        if (kgOutput) kgOutput.textContent = intFormatter.format(kg) + " kg";

        const modEl = document.getElementById("summary-cpr-modality");
        const volEl = document.getElementById("summary-cpr-volume");
        const isFinancial = modalityEl && modalityEl.value === "financial";
        if (modEl) modEl.textContent = isFinancial ? "Financeira (CPR-F)" : "Física";

        if (volEl) {
            const refVal = parseFloat((refValueEl && refValueEl.value) || "0") || 0;
            const currencyCode = (currencyEl && currencyEl.value) || "BRL";
            if (isFinancial && refVal > 0 && kg <= 0) {
                volEl.textContent = window.BarterUI.formatMoney(refVal, currencyCode);
            } else if (refVal > 0) {
                volEl.textContent = decFormatter.format(bags) + " sc · " + window.BarterUI.formatMoney(refVal, currencyCode);
            } else {
                volEl.textContent = decFormatter.format(bags) + " sc (" + intFormatter.format(kg) + " kg)";
            }
        }
    }

    document.querySelectorAll("[data-cpr-order-option] input[type='checkbox']").forEach(function (cb) {
        cb.addEventListener("change", syncFromCheckedOrders);
    });
    if (participantEl) {
        participantEl.addEventListener("change", function () {
            syncIssuerFromParticipant();
            filterOrderCheckboxes(true);
        });
    }
    if (creditorTypeEl) creditorTypeEl.addEventListener("change", syncOriginalCreditorVisibility);
    if (holderStatusEl) holderStatusEl.addEventListener("change", syncEndorsementVisibility);
    if (modalityEl) modalityEl.addEventListener("change", syncModalityUI);
    if (regStatusEl) regStatusEl.addEventListener("change", syncRegistrationUI);
    if (regEntityEl) regEntityEl.addEventListener("change", syncRegistrationUI);
    if (bagsEl) bagsEl.addEventListener("input", updateSummaryAndCalculations);
    if (refValueEl) refValueEl.addEventListener("input", updateSummaryAndCalculations);
    if (currencyEl) currencyEl.addEventListener("change", updateSummaryAndCalculations);
    if (whEl) whEl.addEventListener("change", function () { syncDeliveryLocation(whEl); });
    if (unitEl) unitEl.addEventListener("change", function () { syncDeliveryLocation(unitEl); });

    window.BarterUI.initDropzone({
        fileInput: byAttr("data-signed-doc-id", "id_signed_document"),
        dropzone: document.getElementById("cpr-signed-dropzone"),
        preview: document.getElementById("cpr-signed-file-preview"),
        fileNameEl: document.getElementById("cpr-signed-file-name"),
        clearBtn: document.getElementById("cpr-signed-file-clear"),
        dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
    });

    window.BarterUI.initDropzone({
        fileInput: byAttr("data-cert-doc-id", "id_registration_certificate"),
        dropzone: document.getElementById("cpr-cert-dropzone"),
        preview: document.getElementById("cpr-cert-file-preview"),
        fileNameEl: document.getElementById("cpr-cert-file-name"),
        clearBtn: document.getElementById("cpr-cert-file-clear"),
        dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
    });

    filterOrderCheckboxes();
    syncOriginalCreditorVisibility();
    syncEndorsementVisibility();
    syncModalityUI();
    syncRegistrationUI();
    if ((whEl && whEl.value) || (unitEl && unitEl.value)) {
        syncDeliveryLocation(whEl && whEl.value ? whEl : unitEl);
    }
    updateSummaryAndCalculations();
})();
