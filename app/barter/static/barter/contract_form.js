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
    const fixedPtaxRuleSelect = getField("data-fixed-ptax-rule-id", "id_ptax_rule");
    const fixedPtaxWrapper = document.getElementById("fixed-ptax-wrapper");
    const fixedPtaxOtherWrapper = document.getElementById("fixed-ptax-other-wrapper");

    const volumeUnitSelect = getField("data-volume-unit-id", "id_volume_unit");
    const totalInput = getField("data-total-kg-id", "id_total_contract_kg");
    const assignedInput = getField("data-assigned-kg-id", "id_assigned_to_revenda_kg");
    const totalVolumeLabel = document.getElementById("total-volume-label");
    const assignedVolumeLabel = document.getElementById("assigned-volume-label");

    const currencySelect = getField("data-currency-id", "id_currency");
    const priceInput = getField("data-price-bag-id", "id_price_per_bag");
    const bagsOutput = document.getElementById("contract-calc-bags");
    const valueOutput = document.getElementById("contract-calc-value");

    const tradingCompanySelect = getField("data-trading-company-id", "id_trading_company");
    const warehouseSelect = getField("data-warehouse-id", "id_warehouse");
    const tradingNameInput = getField("data-trading-name-id", "id_trading_name");
    const tradingCnpjInput = getField("data-trading-cnpj-id", "id_trading_cnpj");
    const deliveryLocationInput = getField("data-delivery-location-id", "id_delivery_location");
    const selectedCnpjDisplay = document.getElementById("selected-trading-cnpj-display");
    const toggleManualTradingBtn = document.getElementById("toggle-manual-trading-btn");
    const manualTradingWrapper = document.getElementById("manual-trading-wrapper");
    const toggleManualLocationBtn = document.getElementById("toggle-manual-location-btn");
    const manualLocationWrapper = document.getElementById("manual-location-wrapper");

    const tradingCatalogItems = document.getElementById("trading-catalog-items");
    const warehouseCatalogItems = document.getElementById("warehouse-catalog-items");
    const openQuickTradingBtn = document.getElementById("open-quick-trading-btn");
    const openQuickWarehouseBtn = document.getElementById("open-quick-warehouse-btn");
    const quickTradingModal = document.getElementById("quick-trading-modal");
    const quickWarehouseModal = document.getElementById("quick-warehouse-modal");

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
        if (holderSelect && holderSelect.value === "revenda") return;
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

    function syncFixedPtaxFields() {
        const isUsd = Boolean(currencySelect && currencySelect.value === "USD");
        if (fixedPtaxWrapper) {
            fixedPtaxWrapper.classList.toggle("hidden", !isUsd);
        }
        if (fixedPtaxOtherWrapper) {
            const isOther = isUsd && Boolean(fixedPtaxRuleSelect && fixedPtaxRuleSelect.value === "other");
            fixedPtaxOtherWrapper.classList.toggle("hidden", !isOther);
        }
    }

    function syncPricingFields() {
        if (!pricingSelect || !formulaWrapper) return;
        const isFormula = pricingSelect.value === "formula";
        formulaWrapper.classList.toggle("hidden", !isFormula);
        if (fixedPriceWrapper) {
            fixedPriceWrapper.classList.toggle("hidden", isFormula);
        }
        syncFixedPtaxFields();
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

        const price = window.BarterUI.parseCurrencyInput
            ? window.BarterUI.parseCurrencyInput(priceInput && priceInput.value)
            : (parseFloat((priceInput && priceInput.value) || "0") || 0);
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
    if (fixedPtaxRuleSelect) fixedPtaxRuleSelect.addEventListener("change", syncFixedPtaxFields);
    syncCbotSubFields();
    syncFixedPtaxFields();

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

    if (priceInput) {
        priceInput.type = "text";
        priceInput.setAttribute("inputmode", "numeric");
        const applyPriceMask = function () {
            const code = (currencySelect && currencySelect.value) || "BRL";
            if (priceInput.value && window.BarterUI.formatCurrencyInput) {
                priceInput.value = window.BarterUI.formatCurrencyInput(priceInput.value, code);
            }
        };
        if (priceInput.value) {
            const initialNum = parseFloat(priceInput.value.replace(",", "."));
            if (!isNaN(initialNum) && window.BarterUI.formatCurrencyInput) {
                priceInput.value = window.BarterUI.formatCurrencyInput(
                    String(Math.round(initialNum * 100)),
                    (currencySelect && currencySelect.value) || "BRL"
                );
            }
        }
        priceInput.addEventListener("input", function () {
            applyPriceMask();
            updateContractCalc();
        });
        if (currencySelect) {
            currencySelect.addEventListener("change", function () {
                applyPriceMask();
                syncFixedPtaxFields();
                updateContractCalc();
            });
        }
        formEl.addEventListener("submit", function () {
            if (priceInput.value && window.BarterUI.parseCurrencyInput) {
                const numericVal = window.BarterUI.parseCurrencyInput(priceInput.value);
                priceInput.value = numericVal > 0 ? numericVal.toFixed(2) : "";
            }
        });
    } else if (currencySelect) {
        currencySelect.addEventListener("change", function () {
            syncFixedPtaxFields();
            updateContractCalc();
        });
    }
    if (totalInput) totalInput.addEventListener("input", updateContractCalc);
    if (assignedInput) assignedInput.addEventListener("input", updateContractCalc);
    updateContractCalc();

    window.BarterUI.initDropzone({
        fileInput: getField("data-ccv-document-id", "id_ccv_document"),
        dropzone: document.getElementById("ccv-dropzone"),
        preview: document.getElementById("ccv-file-preview"),
        fileNameEl: document.getElementById("ccv-file-name"),
        clearBtn: document.getElementById("ccv-file-clear"),
        dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
    });

    window.BarterUI.initDropzone({
        fileInput: getField("data-document-id", "id_assignment_document"),
        dropzone: document.getElementById("contract-dropzone"),
        preview: document.getElementById("contract-file-preview"),
        fileNameEl: document.getElementById("contract-file-name"),
        clearBtn: document.getElementById("contract-file-clear"),
        dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
    });

    function getTradingMeta(tradingId) {
        if (!tradingCatalogItems || !tradingId) return null;
        const el = tradingCatalogItems.querySelector('[data-trading-item][data-id="' + tradingId + '"]');
        if (!el) return null;
        return {
            id: el.getAttribute("data-id") || "",
            name: el.getAttribute("data-name") || "",
            cnpj: el.getAttribute("data-cnpj") || "",
        };
    }

    function getWarehousesForTrading(tradingId) {
        if (!warehouseCatalogItems || !tradingId) return [];
        return Array.from(
            warehouseCatalogItems.querySelectorAll('[data-warehouse-item][data-trading-id="' + tradingId + '"]')
        ).map(function (el) {
            return {
                id: el.getAttribute("data-id") || "",
                label: el.getAttribute("data-label") || "",
            };
        });
    }

    function syncWarehouseDeliveryLocation() {
        if (!warehouseSelect || !deliveryLocationInput) return;
        const selectedOpt = warehouseSelect.options[warehouseSelect.selectedIndex];
        if (warehouseSelect.value && selectedOpt) {
            deliveryLocationInput.value = selectedOpt.textContent || "";
        }
    }

    function filterWarehousesByTrading(autoSelectSingle) {
        if (!warehouseSelect) return;
        const tradingId = tradingCompanySelect ? (tradingCompanySelect.value || "") : "";
        const previousVal = warehouseSelect.value || "";
        warehouseSelect.innerHTML = "";

        if (openQuickWarehouseBtn) {
            openQuickWarehouseBtn.disabled = !tradingId;
        }

        if (!tradingId) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "Selecione a trading primeiro...";
            warehouseSelect.appendChild(opt);
            warehouseSelect.disabled = true;
            return;
        }

        const matching = getWarehousesForTrading(tradingId);
        const blank = document.createElement("option");
        blank.value = "";
        blank.textContent = matching.length ? "Selecione o armazém..." : "Nenhum armazém cadastrado para esta trading";
        warehouseSelect.appendChild(blank);

        matching.forEach(function (wh) {
            const opt = document.createElement("option");
            opt.value = wh.id;
            opt.textContent = wh.label;
            warehouseSelect.appendChild(opt);
        });

        warehouseSelect.disabled = matching.length === 0;
        if (matching.some(function (wh) { return wh.id === previousVal; })) {
            warehouseSelect.value = previousVal;
        } else if (autoSelectSingle && matching.length === 1) {
            warehouseSelect.value = matching[0].id;
            syncWarehouseDeliveryLocation();
        }
    }

    function syncTradingSelection(autoSelectSingleWarehouse) {
        if (!tradingCompanySelect) return;
        const tradingId = tradingCompanySelect.value || "";
        const meta = getTradingMeta(tradingId);
        if (meta) {
            if (selectedCnpjDisplay) {
                selectedCnpjDisplay.textContent = meta.cnpj;
                selectedCnpjDisplay.classList.remove("text-[#5C685E]");
                selectedCnpjDisplay.classList.add("text-[#17211A]", "font-semibold");
            }
            if (tradingNameInput) tradingNameInput.value = meta.name;
            if (tradingCnpjInput) tradingCnpjInput.value = meta.cnpj;
        } else if (selectedCnpjDisplay) {
            selectedCnpjDisplay.textContent = "Selecione uma trading...";
            selectedCnpjDisplay.classList.add("text-[#5C685E]");
            selectedCnpjDisplay.classList.remove("text-[#17211A]", "font-semibold");
        }
        filterWarehousesByTrading(autoSelectSingleWarehouse);
    }

    if (tradingCompanySelect) {
        tradingCompanySelect.addEventListener("change", function () {
            syncTradingSelection(true);
        });
        syncTradingSelection(false);
    }

    if (warehouseSelect) {
        warehouseSelect.addEventListener("change", syncWarehouseDeliveryLocation);
    }

    if (toggleManualTradingBtn && manualTradingWrapper) {
        toggleManualTradingBtn.addEventListener("click", function () {
            const isHidden = manualTradingWrapper.classList.contains("hidden");
            manualTradingWrapper.classList.toggle("hidden", !isHidden);
            manualTradingWrapper.classList.toggle("grid", isHidden);
        });
    }

    if (toggleManualLocationBtn && manualLocationWrapper) {
        toggleManualLocationBtn.addEventListener("click", function () {
            manualLocationWrapper.classList.toggle("hidden");
        });
    }

    function toggleModal(modalEl, open) {
        if (!modalEl) return;
        modalEl.classList.toggle("hidden", !open);
        modalEl.classList.toggle("flex", open);
    }

    document.querySelectorAll("[data-close-modal]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            const target = document.getElementById(btn.getAttribute("data-close-modal"));
            toggleModal(target, false);
        });
    });

    function formatErrors(errors) {
        if (!errors || typeof errors !== "object") return "Não foi possível salvar.";
        return Object.keys(errors).map(function (key) {
            const val = errors[key];
            return Array.isArray(val) ? val.join(" ") : String(val);
        }).join(" ");
    }

    const csrfInput = formEl.querySelector("input[name='csrfmiddlewaretoken']");
    const csrfToken = csrfInput ? csrfInput.value : "";

    if (openQuickTradingBtn && quickTradingModal) {
        const errBox = document.getElementById("quick-trading-error");
        const nameInput = document.getElementById("quick-trading-name");
        const cnpjInput = document.getElementById("quick-trading-cnpj");
        const saveBtn = document.getElementById("save-quick-trading-btn");

        openQuickTradingBtn.addEventListener("click", function () {
            if (errBox) errBox.classList.add("hidden");
            if (nameInput) nameInput.value = "";
            if (cnpjInput) cnpjInput.value = "";
            toggleModal(quickTradingModal, true);
            if (nameInput) nameInput.focus();
        });

        if (saveBtn) {
            saveBtn.addEventListener("click", async function () {
                const url = formEl.getAttribute("data-trading-quick-create-url");
                if (!url) return;
                const body = new URLSearchParams();
                body.set("name", (nameInput && nameInput.value) || "");
                body.set("cnpj", (cnpjInput && cnpjInput.value) || "");
                saveBtn.disabled = true;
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
                        if (errBox) {
                            errBox.textContent = formatErrors(data.errors);
                            errBox.classList.remove("hidden");
                        }
                        return;
                    }
                    const tc = data.trading;
                    if (tradingCatalogItems) {
                        const span = document.createElement("span");
                        span.setAttribute("data-trading-item", "");
                        span.setAttribute("data-id", String(tc.id));
                        span.setAttribute("data-name", tc.name);
                        span.setAttribute("data-cnpj", tc.formatted_cnpj);
                        tradingCatalogItems.appendChild(span);
                    }
                    if (tradingCompanySelect) {
                        const opt = document.createElement("option");
                        opt.value = String(tc.id);
                        opt.textContent = tc.label;
                        tradingCompanySelect.appendChild(opt);
                        tradingCompanySelect.value = String(tc.id);
                        syncTradingSelection(true);
                    }
                    toggleModal(quickTradingModal, false);
                } catch (_err) {
                    if (errBox) {
                        errBox.textContent = "Erro de conexão ao cadastrar trading.";
                        errBox.classList.remove("hidden");
                    }
                } finally {
                    saveBtn.disabled = false;
                }
            });
        }
    }

    if (openQuickWarehouseBtn && quickWarehouseModal) {
        const errBox = document.getElementById("quick-warehouse-error");
        const tradingLabel = document.getElementById("quick-warehouse-trading-label");
        const nameInput = document.getElementById("quick-warehouse-name");
        const cityInput = document.getElementById("quick-warehouse-city");
        const stateInput = document.getElementById("quick-warehouse-state");
        const cdaInput = document.getElementById("quick-warehouse-cda");
        const saveBtn = document.getElementById("save-quick-warehouse-btn");

        openQuickWarehouseBtn.addEventListener("click", function () {
            const tradingId = tradingCompanySelect ? tradingCompanySelect.value : "";
            const meta = getTradingMeta(tradingId);
            if (!meta) return;
            if (errBox) errBox.classList.add("hidden");
            if (tradingLabel) tradingLabel.textContent = "Trading: " + meta.name;
            if (nameInput) nameInput.value = "";
            if (cityInput) cityInput.value = "";
            if (stateInput) stateInput.value = "";
            if (cdaInput) cdaInput.value = "";
            toggleModal(quickWarehouseModal, true);
            if (nameInput) nameInput.focus();
        });

        if (saveBtn) {
            saveBtn.addEventListener("click", async function () {
                const url = formEl.getAttribute("data-warehouse-quick-create-url");
                const tradingId = tradingCompanySelect ? tradingCompanySelect.value : "";
                if (!url || !tradingId) return;
                const body = new URLSearchParams();
                body.set("trading_company_id", tradingId);
                body.set("name", (nameInput && nameInput.value) || "");
                body.set("city", (cityInput && cityInput.value) || "");
                body.set("state", (stateInput && stateInput.value) || "");
                body.set("cda_code", (cdaInput && cdaInput.value) || "");
                saveBtn.disabled = true;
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
                        if (errBox) {
                            errBox.textContent = formatErrors(data.errors);
                            errBox.classList.remove("hidden");
                        }
                        return;
                    }
                    const wh = data.warehouse;
                    if (warehouseCatalogItems) {
                        const span = document.createElement("span");
                        span.setAttribute("data-warehouse-item", "");
                        span.setAttribute("data-id", String(wh.id));
                        span.setAttribute("data-trading-id", String(wh.trading_id));
                        span.setAttribute("data-label", wh.display_location);
                        warehouseCatalogItems.appendChild(span);
                    }
                    filterWarehousesByTrading(false);
                    if (warehouseSelect) {
                        warehouseSelect.value = String(wh.id);
                        syncWarehouseDeliveryLocation();
                    }
                    toggleModal(quickWarehouseModal, false);
                } catch (_err) {
                    if (errBox) {
                        errBox.textContent = "Erro de conexão ao cadastrar armazém.";
                        errBox.classList.remove("hidden");
                    }
                } finally {
                    saveBtn.disabled = false;
                }
            });
        }
    }
})();
