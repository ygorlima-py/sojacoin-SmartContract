(function () {
    "use strict";

    const formEl = document.getElementById("order-form");
    if (!formEl) return;

    const getField = function (attr, fallbackId) {
        const id = formEl.getAttribute(attr) || fallbackId;
        return document.getElementById(id);
    };

    const participantSelect = getField("data-participant-id", "id_participant");
    const farmSelect = getField("data-farm-id", "id_farm_property");

    let farmParticipantMap = {};
    const mapScript = document.getElementById("order-farm-participant-map");
    if (mapScript && mapScript.textContent) {
        try {
            farmParticipantMap = JSON.parse(mapScript.textContent) || {};
        } catch (_err) {
            farmParticipantMap = {};
        }
    }

    const allFarmOptions = farmSelect
        ? Array.from(farmSelect.options).map(function (opt) {
            return {
                value: opt.value,
                text: opt.text,
                participantId: opt.value ? (farmParticipantMap[opt.value] || "") : "",
            };
        })
        : [];

    function filterOrderFarms(autoSelectSingle) {
        if (!farmSelect || !participantSelect) return;
        const selectedParticipantId = participantSelect.value || "";
        const previousFarmValue = farmSelect.value;

        farmSelect.innerHTML = "";
        const matchingValues = [];

        allFarmOptions.forEach(function (optData) {
            const isBlank = !optData.value;
            const matches = Boolean(selectedParticipantId) && optData.participantId === selectedParticipantId;
            if (isBlank || matches) {
                const option = document.createElement("option");
                option.value = optData.value;
                option.text = isBlank && !selectedParticipantId
                    ? "Selecione o produtor primeiro..."
                    : optData.text;
                farmSelect.appendChild(option);
                if (!isBlank) {
                    matchingValues.push(optData.value);
                }
            }
        });

        farmSelect.disabled = !selectedParticipantId;

        if (previousFarmValue && matchingValues.includes(previousFarmValue)) {
            farmSelect.value = previousFarmValue;
        } else if (autoSelectSingle && selectedParticipantId && matchingValues.length === 1) {
            farmSelect.value = matchingValues[0];
        } else {
            farmSelect.value = "";
        }
    }

    if (participantSelect && farmSelect) {
        participantSelect.addEventListener("change", function () {
            filterOrderFarms(true);
        });
        filterOrderFarms(false);
    }

    const modeSelect = getField("data-delivery-mode-id", "id_delivery_mode");
    const unitWrapper = document.getElementById("delivery-unit-wrapper");
    const unitSelect = getField("data-delivery-unit-id", "id_delivery_unit");

    function syncDeliveryUnitVisibility() {
        if (!modeSelect || !unitWrapper) return;
        const isOwnUnit = modeSelect.value === "own_unit";
        unitWrapper.classList.toggle("hidden", !isOwnUnit);
        if (!isOwnUnit && unitSelect) {
            unitSelect.value = "";
        }
    }

    if (modeSelect) {
        modeSelect.addEventListener("change", syncDeliveryUnitVisibility);
        syncDeliveryUnitVisibility();
    }

    const currencySelect = getField("data-currency-id", "id_currency");
    const bagsInput = getField("data-bags-id", "id_locked_bags");
    const priceInput = getField("data-price-bag-id", "id_locked_price_per_bag");
    const kgOutput = document.getElementById("calc-kg-output");
    const brlOutput = document.getElementById("calc-brl-output");
    const intFormatter = new Intl.NumberFormat("pt-BR");

    function updateCalculations() {
        const bags = parseFloat((bagsInput && bagsInput.value) || "0") || 0;
        const price = parseFloat((priceInput && priceInput.value) || "0") || 0;
        const currencyCode = (currencySelect && currencySelect.value) || "BRL";
        const kg = Math.round(bags * 60);
        const totalValue = bags * price;
        if (kgOutput) kgOutput.textContent = intFormatter.format(kg) + " kg";
        if (brlOutput) brlOutput.textContent = window.BarterUI.formatMoney(totalValue, currencyCode);
    }

    if (currencySelect) currencySelect.addEventListener("change", updateCalculations);
    if (bagsInput) bagsInput.addEventListener("input", updateCalculations);
    if (priceInput) priceInput.addEventListener("input", updateCalculations);
    updateCalculations();

    const descInput = getField("data-description-id", "id_package_description");
    const descCounter = document.getElementById("package-description-counter");

    function updateDescriptionCounter() {
        if (!descInput || !descCounter) return;
        const maxLen = parseInt(descInput.getAttribute("maxlength") || "500", 10) || 500;
        const len = descInput.value.length;
        descCounter.textContent = len + " / " + maxLen;
        descCounter.classList.toggle("text-red-600", len >= maxLen);
        descCounter.classList.toggle("text-[#8A948B]", len < maxLen);
    }

    if (descInput) {
        descInput.addEventListener("input", updateDescriptionCounter);
        updateDescriptionCounter();
    }

    window.BarterUI.initDropzone({
        fileInput: getField("data-document-id", "id_order_document"),
        dropzone: document.getElementById("order-dropzone"),
        preview: document.getElementById("order-file-preview"),
        fileNameEl: document.getElementById("order-file-name"),
        clearBtn: document.getElementById("order-file-clear"),
        dragClasses: ["border-line-strong", "bg-elevated"],
    });
})();
