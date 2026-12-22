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
    const defaultCreditor = formEl.getAttribute("data-default-creditor") || "";

    const modalityEl = byAttr("data-modality-id", "id_modality");
    const participantEl = byAttr("data-participant-id", "id_participant");
    const issuerNameEl = byAttr("data-issuer-name-id", "id_issuer_name");
    const issuerDocEl = byAttr("data-issuer-doc-id", "id_issuer_document");
    const creditorTypeEl = byAttr("data-creditor-type-id", "id_original_creditor_type");
    const creditorNameEl = byAttr("data-creditor-name-id", "id_original_creditor_name");
    const holderStatusEl = byAttr("data-holder-status-id", "id_holder_status");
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
    const orderMetaMap = orderMetaScript ? JSON.parse(orderMetaScript.textContent || "{}") : {};
    const participantNames = participantNamesScript ? JSON.parse(participantNamesScript.textContent || "{}") : {};
    const participantDocs = participantDocsScript ? JSON.parse(participantDocsScript.textContent || "{}") : {};

    let lastAutoParticipantId = participantEl ? participantEl.value : "";
    let lastAutoLocation = locEl ? locEl.value : "";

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
            if (unitEl && firstMeta.delivery_unit_id && !unitEl.value) {
                unitEl.value = firstMeta.delivery_unit_id;
            }
            if (whEl && firstMeta.delivery_warehouse_id && !whEl.value) {
                whEl.value = firstMeta.delivery_warehouse_id;
            }
            if (locEl && firstMeta.delivery_location && (!locEl.value || locEl.value === lastAutoLocation)) {
                locEl.value = firstMeta.delivery_location;
                lastAutoLocation = firstMeta.delivery_location;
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
        endorsedWrapper.classList.toggle("hidden", holderStatusEl.value !== "endorsed");
    }

    function syncCreditorName() {
        if (!creditorTypeEl || !creditorNameEl) return;
        if (creditorTypeEl.value === "revenda" && !creditorNameEl.value.trim() && defaultCreditor) {
            creditorNameEl.value = defaultCreditor;
        }
    }

    function syncDeliveryLocation(selectEl) {
        if (!selectEl || !locEl || !selectEl.value) return;
        const selectedOption = selectEl.options[selectEl.selectedIndex];
        const label = selectedOption ? selectedOption.textContent.trim() : "";
        const cleanLabel = selectEl === whEl && label.includes(" — ") ? label.split(" — ").slice(1).join(" — ") : label;
        if (!locEl.value.trim() || locEl.value.trim() === lastAutoLocation) {
            locEl.value = cleanLabel;
            lastAutoLocation = cleanLabel;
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
    if (creditorTypeEl) creditorTypeEl.addEventListener("change", syncCreditorName);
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
    syncEndorsementVisibility();
    syncModalityUI();
    syncRegistrationUI();
    updateSummaryAndCalculations();
})();
