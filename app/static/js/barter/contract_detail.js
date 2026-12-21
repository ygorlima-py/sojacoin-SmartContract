(function () {
    "use strict";

    const intFormatter = new Intl.NumberFormat("pt-BR");

    // 1. Auto-fill allocation bags from selected BarterOrder and preview kg equivalent
    //    Re-runs automatically after HTMX swaps #contract-allocations-card.
    function initAllocOrderForm() {
        const allocForm = document.getElementById("alloc-order-form");
        if (!allocForm || allocForm.dataset.allocBound === "1") return;
        allocForm.dataset.allocBound = "1";

        const allocOrderSelect = allocForm.querySelector('[name="barter_order"]');
        const allocBagsInput = allocForm.querySelector('[name="allocated_bags"]');
        const allocKgOutput = document.getElementById("alloc-kg-output");

        let allocOrderCaps = {};
        const capsScript = document.getElementById("contract-alloc-order-caps");
        if (capsScript && capsScript.textContent) {
            try {
                allocOrderCaps = JSON.parse(capsScript.textContent) || {};
            } catch (_err) {
                allocOrderCaps = {};
            }
        }

        const updateAllocKg = function () {
            if (!allocKgOutput) return;
            const bags = parseFloat((allocBagsInput && allocBagsInput.value) || "0") || 0;
            const kg = Math.round(bags * 60);
            allocKgOutput.textContent = intFormatter.format(kg) + " kg";
        };

        if (allocOrderSelect && allocBagsInput) {
            allocOrderSelect.addEventListener("change", function () {
                const cap = allocOrderCaps[allocOrderSelect.value];
                if (cap && cap.available_bags) {
                    allocBagsInput.value = cap.available_bags;
                } else if (!allocOrderSelect.value) {
                    allocBagsInput.value = "";
                }
                updateAllocKg();
            });
            allocBagsInput.addEventListener("input", updateAllocKg);

            if (allocOrderSelect.value && !allocBagsInput.value) {
                const cap = allocOrderCaps[allocOrderSelect.value];
                if (cap && cap.available_bags) {
                    allocBagsInput.value = cap.available_bags;
                }
            }
            updateAllocKg();
        }
    }

    initAllocOrderForm();
    document.body.addEventListener("htmx:afterSwap", function (event) {
        if (event.target && event.target.id === "contract-allocations-card") {
            initAllocOrderForm();
        }
    });

    // 2. Delivery modal, bags-to-kg preview, and drag-and-drop uploads
    const deliveryModal = document.getElementById("delivery-modal");
    const openDeliveryBtn = document.getElementById("open-delivery-modal-btn");
    const deliveryForm = document.getElementById("delivery-form");

    function setDeliveryModalOpen(open) {
        if (!deliveryModal) return;
        deliveryModal.classList.toggle("hidden", !open);
        deliveryModal.classList.toggle("flex", open);
        if (open && deliveryForm) {
            const firstFocus = deliveryForm.querySelector("select, input:not([type='hidden']):not([type='file'])");
            if (firstFocus) firstFocus.focus();
        }
    }

    if (openDeliveryBtn) {
        openDeliveryBtn.addEventListener("click", function () {
            setDeliveryModalOpen(true);
        });
    }

    if (deliveryModal) {
        deliveryModal.querySelectorAll("[data-close-delivery-modal]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                setDeliveryModalOpen(false);
            });
        });

        deliveryModal.addEventListener("click", function (e) {
            if (e.target === deliveryModal) {
                setDeliveryModalOpen(false);
            }
        });

        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && !deliveryModal.classList.contains("hidden")) {
                setDeliveryModalOpen(false);
            }
        });

        if (deliveryModal.getAttribute("data-open-on-load") === "1") {
            setDeliveryModalOpen(true);
        }
    }

    if (!deliveryForm) return;

    const getDeliveryField = function (attr, nameFallback) {
        const id = deliveryForm.getAttribute(attr);
        return (id && document.getElementById(id)) || deliveryForm.querySelector('[name="' + nameFallback + '"]');
    };

    const bindDeliveryDropzone = function (attr, nameFallback, prefix) {
        if (!window.BarterUI || !window.BarterUI.initDropzone) return;
        const dropzone = document.getElementById(prefix + "-dropzone");
        const fileInput = getDeliveryField(attr, nameFallback);
        if (!dropzone || !fileInput) return;
        window.BarterUI.initDropzone({
            fileInput: fileInput,
            dropzone: dropzone,
            preview: document.getElementById(prefix + "-file-preview"),
            fileNameEl: document.getElementById(prefix + "-file-name"),
            clearBtn: document.getElementById(prefix + "-file-clear"),
            dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
        });
    };

    bindDeliveryDropzone("data-romaneio-doc-id", "romaneio_document", "delivery-romaneio");
    bindDeliveryDropzone("data-nfe-doc-id", "nfe_document", "delivery-nfe");

    const deliveredBagsInput = deliveryForm.querySelector('[name="delivered_bags"]');
    const deliveryKgOutput = document.getElementById("delivery-kg-output");
    const updateDeliveryKg = function () {
        if (!deliveryKgOutput) return;
        const bags = parseFloat((deliveredBagsInput && deliveredBagsInput.value) || "0") || 0;
        const kg = Math.round(bags * 60);
        deliveryKgOutput.textContent = intFormatter.format(kg) + " kg";
    };
    if (deliveredBagsInput) {
        deliveredBagsInput.addEventListener("input", updateDeliveryKg);
        updateDeliveryKg();
    }
})();
