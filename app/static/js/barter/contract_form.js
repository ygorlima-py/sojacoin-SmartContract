(function () {
    "use strict";

    const formEl = document.getElementById("contract-form");
    if (!formEl) return;

    const getField = function (attr, fallbackId) {
        const id = formEl.getAttribute(attr) || fallbackId;
        return document.getElementById(id);
    };

    const holderSelect = getField("data-holder-id", "id_contract_holder");
    const participantSelect = getField("data-participant-id", "id_participant");
    const producerOriginBox = document.getElementById("producer-origin-box");
    const revendaOriginBox = document.getElementById("revenda-origin-box");
    const producerFarmsPills = document.getElementById("producer-farms-pills");
    const producerFarmsEmpty = document.getElementById("producer-farms-empty");

    const revendaProducerSelect = document.getElementById("revenda-farm-producer");
    const revendaFarmSelect = document.getElementById("revenda-farm-select");
    const addOriginFarmBtn = document.getElementById("add-origin-farm-btn");
    const selectedFarmsTags = document.getElementById("selected-farms-tags");
    const selectedFarmsEmpty = document.getElementById("selected-farms-empty");

    const assignmentSection = document.getElementById("assignment-section");
    const assignmentDocSection = document.getElementById("assignment-doc-section");
    const assignedVolumeWrapper = document.getElementById("assigned-volume-wrapper");
    const volumeSummaryLabel = document.getElementById("contract-summary-label");

    const pricingSelect = getField("data-pricing-type-id", "id_pricing_type");
    const formulaWrapper = document.getElementById("formula-fields-wrapper");
    const fixedPriceWrapper = document.getElementById("fixed-price-wrapper");
    const tplSelect = getField("data-formula-template-id", "id_pricing_formula_template");

    const tplBlocks = {
        cbot_premium: { el: document.getElementById("tpl-cbot_premium"), grid: false },
        market_index: { el: document.getElementById("tpl-market_index"), grid: true },
        trading_desk: { el: document.getElementById("tpl-trading_desk"), grid: true },
        other: { el: document.getElementById("tpl-other"), grid: false },
    };

    const portSelect = getField("data-port-id", "id_formula_port");
    const portOtherWrapper = document.getElementById("port-other-wrapper");
    const freightUnitSelect = getField("data-freight-unit-id", "id_formula_freight_unit");
    const freightValueWrapper = document.getElementById("freight-value-wrapper");
    const ptaxRuleSelect = getField("data-ptax-rule-id", "id_formula_ptax_rule");
    const ptaxOtherWrapper = document.getElementById("ptax-other-wrapper");

    const volumeUnitSelect = getField("data-volume-unit-id", "id_volume_unit");
    const totalInput = getField("data-total-kg-id", "id_total_contract_kg");
    const assignedInput = getField("data-assigned-kg-id", "id_assigned_to_revenda_kg");
    const totalVolumeLabel = document.getElementById("total-volume-label");
    const assignedVolumeLabel = document.getElementById("assigned-volume-label");

    const currencySelect = getField("data-currency-id", "id_currency");
    const priceInput = getField("data-price-bag-id", "id_price_per_bag");
    const bagsOutput = document.getElementById("contract-calc-bags");
    const valueOutput = document.getElementById("contract-calc-value");

    const intFormatter = new Intl.NumberFormat("pt-BR");
    const decFormatter = new Intl.NumberFormat("pt-BR", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });

    const farmCheckboxes = Array.from(
        formEl.querySelectorAll("input[data-farm-checkbox]")
    );

    let currentVolumeUnit = (volumeUnitSelect && volumeUnitSelect.value) || "sc";

    function renderProducerFarms(autoSelectSingle) {
        if (!producerFarmsPills || !participantSelect) return;
        const selectedParticipantId = participantSelect.value || "";
        producerFarmsPills.innerHTML = "";

        const matching = farmCheckboxes.filter(function (cb) {
            return selectedParticipantId && cb.getAttribute("data-participant-id") === selectedParticipantId;
        });

        // Uncheck farms from other producers when in producer mode
        farmCheckboxes.forEach(function (cb) {
            if (!selectedParticipantId || cb.getAttribute("data-participant-id") !== selectedParticipantId) {
                cb.checked = false;
            }
        });

        if (autoSelectSingle && matching.length === 1) {
            matching[0].checked = true;
        }

        matching.forEach(function (cb) {
            const pill = document.createElement("label");
            pill.className = "inline-flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-1.5 text-xs font-medium transition";

            const syncStyle = function () {
                if (cb.checked) {
                    pill.classList.add("border-[#1E6B3C]", "bg-[#E9F2EC]", "text-[#17211A]");
                    pill.classList.remove("border-[#D4DDD6]", "bg-white", "text-[#5C685E]");
                } else {
                    pill.classList.remove("border-[#1E6B3C]", "bg-[#E9F2EC]", "text-[#17211A]");
                    pill.classList.add("border-[#D4DDD6]", "bg-white", "text-[#5C685E]");
                }
            };

            const box = document.createElement("input");
            box.type = "checkbox";
            box.checked = cb.checked;
            box.className = "rounded border-[#D4DDD6] text-[#1E6B3C] focus:ring-[#1E6B3C]";
            box.addEventListener("change", function () {
                cb.checked = box.checked;
                syncStyle();
            });

            const textSpan = document.createElement("span");
            textSpan.textContent = cb.getAttribute("data-farm-name") || "";

            pill.appendChild(box);
            pill.appendChild(textSpan);
            syncStyle();
            producerFarmsPills.appendChild(pill);
        });

        if (producerFarmsEmpty) {
            producerFarmsEmpty.textContent = selectedParticipantId
                ? "Este produtor ainda não possui propriedade cadastrada."
                : "Selecione o produtor acima para listar as propriedades.";
            producerFarmsEmpty.classList.toggle("hidden", matching.length > 0);
        }
    }

    function filterRevendaFarms() {
        if (!revendaProducerSelect || !revendaFarmSelect) return;
        const pid = revendaProducerSelect.value || "";
        revendaFarmSelect.innerHTML = "";

        if (!pid) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "Selecione o produtor primeiro...";
            revendaFarmSelect.appendChild(opt);
            revendaFarmSelect.disabled = true;
            return;
        }

        const matching = farmCheckboxes.filter(function (cb) {
            return cb.getAttribute("data-participant-id") === pid;
        });

        const blank = document.createElement("option");
        blank.value = "";
        blank.textContent = matching.length ? "Selecione a propriedade..." : "Sem propriedades cadastradas";
        revendaFarmSelect.appendChild(blank);

        matching.forEach(function (cb) {
            const opt = document.createElement("option");
            opt.value = cb.value;
            opt.textContent = cb.getAttribute("data-farm-name") || "";
            revendaFarmSelect.appendChild(opt);
        });

        revendaFarmSelect.disabled = matching.length === 0;
        if (matching.length === 1) {
            revendaFarmSelect.value = matching[0].value;
        }
    }

    function renderSelectedFarmTags() {
        if (!selectedFarmsTags) return;
        selectedFarmsTags.innerHTML = "";
        const checked = farmCheckboxes.filter(function (cb) { return cb.checked; });

        checked.forEach(function (cb) {
            const tag = document.createElement("span");
            tag.className = "inline-flex items-center gap-1.5 rounded-lg border border-[#CFE3D6] bg-[#E9F2EC] px-2.5 py-1 text-xs font-medium text-[#17211A]";

            const farmName = cb.getAttribute("data-farm-name") || "";
            const prodName = cb.getAttribute("data-participant-name") || "";
            const labelSpan = document.createElement("span");
            labelSpan.textContent = prodName ? farmName + " · " + prodName : farmName;

            const removeBtn = document.createElement("button");
            removeBtn.type = "button";
            removeBtn.className = "cursor-pointer text-[#3B473E] hover:text-red-700";
            removeBtn.setAttribute("aria-label", "Remover propriedade");
            removeBtn.innerHTML = "&times;";
            removeBtn.addEventListener("click", function () {
                cb.checked = false;
                renderSelectedFarmTags();
            });

            tag.appendChild(labelSpan);
            tag.appendChild(removeBtn);
            selectedFarmsTags.appendChild(tag);
        });

        if (selectedFarmsEmpty) {
            selectedFarmsEmpty.classList.toggle("hidden", checked.length > 0);
        }
    }

    function syncHolderFields() {
        const isRevenda = holderSelect && holderSelect.value === "revenda";
        if (producerOriginBox) producerOriginBox.classList.toggle("hidden", isRevenda);
        if (revendaOriginBox) revendaOriginBox.classList.toggle("hidden", !isRevenda);
        if (assignmentSection) assignmentSection.classList.toggle("hidden", isRevenda);
        if (assignmentDocSection) assignmentDocSection.classList.toggle("hidden", isRevenda);
        if (assignedVolumeWrapper) assignedVolumeWrapper.classList.toggle("hidden", isRevenda);
        if (volumeSummaryLabel) {
            volumeSummaryLabel.textContent = isRevenda
                ? "Valor total do contrato"
                : "Valor cedido à revenda";
        }

        if (isRevenda) {
            filterRevendaFarms();
            renderSelectedFarmTags();
        } else {
            renderProducerFarms(false);
        }
    }

    function syncPricingFields() {
        if (!pricingSelect || !formulaWrapper) return;
        const isFormula = pricingSelect.value === "formula";
        formulaWrapper.classList.toggle("hidden", !isFormula);
        if (fixedPriceWrapper) {
            fixedPriceWrapper.classList.toggle("hidden", isFormula);
        }
    }

    function syncCbotSubFields() {
        if (portSelect && portOtherWrapper) {
            portOtherWrapper.classList.toggle("hidden", portSelect.value !== "Outro");
        }
        if (freightUnitSelect && freightValueWrapper) {
            const hideVal = (
                freightUnitSelect.value === "Tabela na data da fixação" ||
                freightUnitSelect.value === "Não se aplica (CIF)"
            );
            freightValueWrapper.classList.toggle("hidden", hideVal);
        }
        if (ptaxRuleSelect && ptaxOtherWrapper) {
            ptaxOtherWrapper.classList.toggle("hidden", ptaxRuleSelect.value !== "other");
        }
    }

    function syncTemplateFields() {
        const selected = tplSelect ? tplSelect.value : "";
        Object.keys(tplBlocks).forEach(function (key) {
            const item = tplBlocks[key];
            if (!item.el) return;
            const active = key === selected;
            item.el.classList.toggle("hidden", !active);
            if (item.grid) {
                item.el.classList.toggle("grid", active);
            }
        });
    }

    function syncVolumeUnitLabels(unit) {
        const suffix = unit === "sc" ? "(sc)" : "(kg)";
        if (totalVolumeLabel) totalVolumeLabel.textContent = "Volume total do contrato " + suffix;
        if (assignedVolumeLabel) assignedVolumeLabel.textContent = "Volume cedido à revenda " + suffix;
    }

    function convertInputUnit(inputEl, fromUnit, toUnit) {
        if (!inputEl || !inputEl.value) return;
        const raw = parseFloat(inputEl.value);
        if (isNaN(raw) || raw <= 0) return;
        if (fromUnit === "sc" && toUnit === "kg") {
            inputEl.value = String(Math.round(raw * 60));
        } else if (fromUnit === "kg" && toUnit === "sc") {
            inputEl.value = (raw / 60).toFixed(2);
        }
    }

    function updateContractCalc() {
        const unit = (volumeUnitSelect && volumeUnitSelect.value) || "sc";
        const isRevenda = holderSelect && holderSelect.value === "revenda";
        const volumeSource = isRevenda ? totalInput : assignedInput;
        const volumeVal = parseFloat((volumeSource && volumeSource.value) || "0") || 0;
        const bags = unit === "sc" ? volumeVal : volumeVal / 60;
        const kg = unit === "sc" ? Math.round(volumeVal * 60) : Math.round(volumeVal);

        if (bagsOutput) {
            bagsOutput.textContent = unit === "sc"
                ? decFormatter.format(bags) + " sc (" + intFormatter.format(kg) + " kg)"
                : decFormatter.format(bags) + " sc (÷ 60)";
        }

        if (!valueOutput) return;
        const isFormula = pricingSelect && pricingSelect.value === "formula";
        if (isFormula) {
            valueOutput.textContent = "A fixar";
            return;
        }

        const price = parseFloat((priceInput && priceInput.value) || "0") || 0;
        const currencyCode = (currencySelect && currencySelect.value) || "BRL";
        valueOutput.textContent = window.BarterUI.formatMoney(bags * price, currencyCode);
    }

    if (holderSelect) {
        holderSelect.addEventListener("change", function () {
            syncHolderFields();
            updateContractCalc();
        });
        syncHolderFields();
    }

    if (participantSelect) {
        participantSelect.addEventListener("change", function () {
            renderProducerFarms(true);
        });
        renderProducerFarms(false);
    }

    if (revendaProducerSelect) {
        revendaProducerSelect.addEventListener("change", filterRevendaFarms);
        filterRevendaFarms();
    }

    if (addOriginFarmBtn && revendaFarmSelect) {
        addOriginFarmBtn.addEventListener("click", function () {
            const farmId = revendaFarmSelect.value;
            if (!farmId) return;
            const target = farmCheckboxes.find(function (cb) { return cb.value === farmId; });
            if (target) {
                target.checked = true;
                renderSelectedFarmTags();
            }
        });
    }

    if (volumeUnitSelect) {
        syncVolumeUnitLabels(currentVolumeUnit);
        volumeUnitSelect.addEventListener("change", function () {
            const nextUnit = volumeUnitSelect.value || "sc";
            if (nextUnit !== currentVolumeUnit) {
                convertInputUnit(totalInput, currentVolumeUnit, nextUnit);
                convertInputUnit(assignedInput, currentVolumeUnit, nextUnit);
                currentVolumeUnit = nextUnit;
            }
            syncVolumeUnitLabels(nextUnit);
            updateContractCalc();
        });
    }

    if (portSelect) portSelect.addEventListener("change", syncCbotSubFields);
    if (freightUnitSelect) freightUnitSelect.addEventListener("change", syncCbotSubFields);
    if (ptaxRuleSelect) ptaxRuleSelect.addEventListener("change", syncCbotSubFields);
    syncCbotSubFields();

    if (pricingSelect) {
        pricingSelect.addEventListener("change", function () {
            syncPricingFields();
            syncTemplateFields();
            updateContractCalc();
        });
        syncPricingFields();
    }
    if (tplSelect) {
        tplSelect.addEventListener("change", syncTemplateFields);
        syncTemplateFields();
    }

    if (currencySelect) currencySelect.addEventListener("change", updateContractCalc);
    if (totalInput) totalInput.addEventListener("input", updateContractCalc);
    if (assignedInput) assignedInput.addEventListener("input", updateContractCalc);
    if (priceInput) priceInput.addEventListener("input", updateContractCalc);
    updateContractCalc();

    window.BarterUI.initDropzone({
        fileInput: getField("data-document-id", "id_assignment_document"),
        dropzone: document.getElementById("contract-dropzone"),
        preview: document.getElementById("contract-file-preview"),
        fileNameEl: document.getElementById("contract-file-name"),
        clearBtn: document.getElementById("contract-file-clear"),
        dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
    });
})();
