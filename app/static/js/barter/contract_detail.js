(function () {
    "use strict";

    const deliveryForm = document.getElementById("delivery-form");
    if (!deliveryForm) return;

    const getField = function (attr, fallbackId) {
        const id = deliveryForm.getAttribute(attr) || fallbackId;
        return document.getElementById(id);
    };

    const orderSelect = getField("data-order-id", "id_barter_order");
    const farmSelect = getField("data-farm-id", "id_farm_property");
    const nfeModeSelect = getField("data-nfe-mode-id", "id_nfe_operation_mode");
    const secondaryWrapper = document.getElementById("secondary-nfe-fields");

    let orderFarmMap = {};
    const mapScript = document.getElementById("order-farm-map");
    if (mapScript && mapScript.textContent) {
        try {
            orderFarmMap = JSON.parse(mapScript.textContent) || {};
        } catch (_err) {
            orderFarmMap = {};
        }
    }

    function syncSecondaryNfeVisibility() {
        if (!nfeModeSelect || !secondaryWrapper) return;
        const isOrderSale = nfeModeSelect.value === "order_sale";
        secondaryWrapper.classList.toggle("hidden", !isOrderSale);
    }

    if (orderSelect && farmSelect) {
        orderSelect.addEventListener("change", function () {
            const mappedFarmId = orderFarmMap[orderSelect.value];
            if (mappedFarmId) {
                farmSelect.value = mappedFarmId;
            }
        });
    }

    if (nfeModeSelect) {
        nfeModeSelect.addEventListener("change", syncSecondaryNfeVisibility);
        syncSecondaryNfeVisibility();
    }
})();
