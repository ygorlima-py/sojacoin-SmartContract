(function () {
    "use strict";

    const intFormatter = new Intl.NumberFormat("pt-BR");

    // 1. Filter allocation orders by selected Producer, auto-fill available bags, and preview kg equivalent
    //    Re-runs automatically after HTMX swaps #contract-allocations-card.
    function initAllocOrderForm() {
        const allocForm = document.getElementById("alloc-order-form");
        if (!allocForm || allocForm.dataset.allocBound === "1") return;
        allocForm.dataset.allocBound = "1";

        const producerFilterSelect = document.getElementById("id_alloc_producer_filter");
        const allocOrderSelect = allocForm.querySelector('[name="barter_order"]');
        const allocBagsInput = allocForm.querySelector('[name="allocated_bags"]');
        const allocKgOutput = document.getElementById("alloc-kg-output");
        const allocAvailabilityNote = document.getElementById("alloc-availability-note");

        let allocOrderCaps = {};
        const capsScript = document.getElementById("contract-alloc-order-caps");
        if (capsScript && capsScript.textContent) {
            try {
                allocOrderCaps = JSON.parse(capsScript.textContent) || {};
            } catch (_err) {
                allocOrderCaps = {};
            }
        }

        const allOrderOptions = allocOrderSelect
            ? Array.from(allocOrderSelect.options)
                  .filter(function (opt) { return Boolean(opt.value); })
                  .map(function (opt) {
                      const meta = allocOrderCaps[opt.value] || {};
                      return {
                          value: opt.value,
                          label: opt.textContent,
                          participantId: meta.participant_id || "",
                      };
                  })
            : [];

        const updateAllocKg = function () {
            if (!allocKgOutput) return;
            const bags = parseFloat((allocBagsInput && allocBagsInput.value) || "0") || 0;
            const kg = Math.round(bags * 60);
            allocKgOutput.textContent = intFormatter.format(kg) + " kg";
        };

        const syncSelectedOrderVolume = function () {
            if (!allocOrderSelect || !allocBagsInput) return;
            const cap = allocOrderCaps[allocOrderSelect.value];
            if (cap && cap.available_bags) {
                allocBagsInput.value = cap.available_bags;
                if (allocAvailabilityNote) allocAvailabilityNote.textContent = "";
            } else {
                allocBagsInput.value = "";
                if (allocAvailabilityNote) {
                    allocAvailabilityNote.textContent =
                        allocOrderSelect.value && cap && cap.available_kg === 0
                            ? "(Pedido sem saldo disponível para alocar)"
                            : "";
                }
            }
            updateAllocKg();
        };

        const syncOrdersByProducer = function (preserveInitialSelection) {
            if (!allocOrderSelect) return;
            const prevOrderValue = preserveInitialSelection ? allocOrderSelect.value : "";
            const producerId = producerFilterSelect ? producerFilterSelect.value : "";

            allocOrderSelect.innerHTML = "";
            if (producerFilterSelect && !producerId) {
                const placeholder = document.createElement("option");
                placeholder.value = "";
                placeholder.textContent = "Selecione o produtor primeiro...";
                allocOrderSelect.appendChild(placeholder);
                allocOrderSelect.disabled = true;
                if (!preserveInitialSelection && allocBagsInput) {
                    allocBagsInput.value = "";
                }
                if (allocAvailabilityNote) allocAvailabilityNote.textContent = "";
                updateAllocKg();
                return;
            }

            const matching = allOrderOptions.filter(function (opt) {
                return !producerId || opt.participantId === producerId;
            });

            const emptyOpt = document.createElement("option");
            emptyOpt.value = "";
            emptyOpt.textContent = matching.length
                ? "Selecione o pedido..."
                : "Nenhum pedido encontrado para este produtor";
            allocOrderSelect.appendChild(emptyOpt);

            matching.forEach(function (item) {
                const opt = document.createElement("option");
                opt.value = item.value;
                opt.textContent = item.label;
                allocOrderSelect.appendChild(opt);
            });

            allocOrderSelect.disabled = matching.length === 0;
            if (prevOrderValue && matching.some(function (m) { return m.value === prevOrderValue; })) {
                allocOrderSelect.value = prevOrderValue;
                if (!allocBagsInput || !allocBagsInput.value) {
                    syncSelectedOrderVolume();
                } else {
                    updateAllocKg();
                }
            } else {
                allocOrderSelect.value = "";
                syncSelectedOrderVolume();
            }
        };

        if (producerFilterSelect && allocOrderSelect) {
            if (allocOrderSelect.value && !producerFilterSelect.value) {
                const initialCap = allocOrderCaps[allocOrderSelect.value];
                if (initialCap && initialCap.participant_id) {
                    producerFilterSelect.value = initialCap.participant_id;
                }
            }
            producerFilterSelect.addEventListener("change", function () {
                syncOrdersByProducer(false);
            });
            syncOrdersByProducer(true);
        }

        if (allocOrderSelect && allocBagsInput) {
            allocOrderSelect.addEventListener("change", syncSelectedOrderVolume);
            allocBagsInput.addEventListener("input", updateAllocKg);

            if (!producerFilterSelect) {
                if (allocOrderSelect.value && !allocBagsInput.value) {
                    syncSelectedOrderVolume();
                }
                updateAllocKg();
            }
        }
    }

    initAllocOrderForm();
    document.body.addEventListener("htmx:afterSwap", function (event) {
        if (event.target && event.target.id === "contract-allocations-card") {
            initAllocOrderForm();
        }
    });

    // 2. Shared helpers for modal forms, drag-and-drop uploads, and bags-to-kg previews
    function initFormModal(opts) {
        const modal = document.getElementById(opts.modalId);
        const openBtn = document.getElementById(opts.openBtnId);
        if (!modal) return null;
        const form = modal.querySelector("form");

        function setOpen(open) {
            modal.classList.toggle("hidden", !open);
            modal.classList.toggle("flex", open);
            if (open && form) {
                const firstFocus = form.querySelector("select, input:not([type='hidden']):not([type='file'])");
                if (firstFocus) firstFocus.focus();
            }
        }

        if (openBtn) {
            openBtn.addEventListener("click", function () {
                setOpen(true);
            });
        }

        modal.querySelectorAll("[" + opts.closeAttr + "]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                setOpen(false);
            });
        });

        modal.addEventListener("click", function (e) {
            if (e.target === modal) {
                setOpen(false);
            }
        });

        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && !modal.classList.contains("hidden")) {
                setOpen(false);
            }
        });

        if (modal.getAttribute("data-open-on-load") === "1") {
            setOpen(true);
        }
        return form;
    }

    function bindDropzone(form, attr, nameFallback, prefix) {
        if (!form || !window.BarterUI || !window.BarterUI.initDropzone) return;
        const dropzone = document.getElementById(prefix + "-dropzone");
        const id = form.getAttribute(attr);
        const fileInput = (id && document.getElementById(id)) || form.querySelector('[name="' + nameFallback + '"]');
        if (!dropzone || !fileInput) return;
        window.BarterUI.initDropzone({
            fileInput: fileInput,
            dropzone: dropzone,
            preview: document.getElementById(prefix + "-file-preview"),
            fileNameEl: document.getElementById(prefix + "-file-name"),
            clearBtn: document.getElementById(prefix + "-file-clear"),
            dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
        });
    }

    function bindBagsKgPreview(form, bagsName, outputId) {
        if (!form) return;
        const bagsInput = form.querySelector('[name="' + bagsName + '"]');
        const kgOutput = document.getElementById(outputId);
        if (!bagsInput || !kgOutput) return;
        const update = function () {
            const bags = parseFloat(bagsInput.value || "0") || 0;
            const kg = Math.round(bags * 60);
            kgOutput.textContent = intFormatter.format(kg) + " kg";
        };
        bagsInput.addEventListener("input", update);
        update();
    }

    const deliveryForm = initFormModal({
        modalId: "delivery-modal",
        openBtnId: "open-delivery-modal-btn",
        closeAttr: "data-close-delivery-modal",
    });
    bindDropzone(deliveryForm, "data-romaneio-doc-id", "romaneio_document", "delivery-romaneio");
    bindDropzone(deliveryForm, "data-nfe-doc-id", "nfe_document", "delivery-nfe");
    bindBagsKgPreview(deliveryForm, "delivered_bags", "delivery-kg-output");

    const settlementForm = initFormModal({
        modalId: "settlement-modal",
        openBtnId: "open-settlement-modal-btn",
        closeAttr: "data-close-settlement-modal",
    });
    bindDropzone(settlementForm, "data-payment-proof-id", "payment_proof", "settlement-proof");
    bindBagsKgPreview(settlementForm, "settled_bags", "settlement-kg-output");
    if (settlementForm && window.BarterUI && window.BarterUI.bindCurrencyMask) {
        window.BarterUI.bindCurrencyMask(
            settlementForm,
            settlementForm.querySelector('[name="net_received_brl"]'),
            { currencyCode: "BRL", allowZero: false }
        );
    }

    // 3. HTMX detail/edit/delete modals for Entregas na Trading & Liquidações Financeiras
    function bindHtmxRowModal(opts) {
        document.addEventListener("click", function (e) {
            const row = e.target.closest("tr[" + opts.rowAttr + "]");
            if (row && !e.target.closest("a, button")) {
                const trigger = row.querySelector("[" + opts.triggerAttr + "]");
                if (trigger) trigger.click();
                return;
            }
            if (e.target.closest("[" + opts.closeAttr + "]")) {
                closeModal();
                return;
            }
            const modal = document.getElementById(opts.modalId);
            if (modal && e.target === modal) {
                closeModal();
            }
        });

        function closeModal() {
            const container = document.getElementById(opts.containerId);
            if (container) container.innerHTML = "";
        }

        document.body.addEventListener("htmx:afterSwap", function (event) {
            if (!event.target || event.target.id !== opts.containerId) return;
            const modal = document.getElementById(opts.modalId);
            if (!modal) return;
            const editForm = document.getElementById(opts.editFormId);
            if (editForm) {
                if (opts.onEditFormMount) opts.onEditFormMount(editForm);
                const firstFocus = editForm.querySelector("select, input:not([type='hidden']):not([type='file'])");
                if (firstFocus) firstFocus.focus();
                return;
            }
            const firstClose = modal.querySelector("[" + opts.closeAttr + "]");
            if (firstClose) firstClose.focus();
        });

        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && document.getElementById(opts.modalId)) {
                closeModal();
            }
        });
    }

    bindHtmxRowModal({
        rowAttr: "data-delivery-row",
        triggerAttr: "data-delivery-detail-trigger",
        closeAttr: "data-close-delivery-detail-modal",
        containerId: "delivery-detail-modal-container",
        modalId: "delivery-detail-modal",
        editFormId: "delivery-edit-form",
        onEditFormMount: function (editForm) {
            bindDropzone(editForm, "data-romaneio-doc-id", "romaneio_document", "delivery-edit-romaneio");
            bindDropzone(editForm, "data-nfe-doc-id", "nfe_document", "delivery-edit-nfe");
            bindBagsKgPreview(editForm, "delivered_bags", "delivery-edit-kg-output");
        },
    });

    bindHtmxRowModal({
        rowAttr: "data-settlement-row",
        triggerAttr: "data-settlement-detail-trigger",
        closeAttr: "data-close-settlement-detail-modal",
        containerId: "settlement-detail-modal-container",
        modalId: "settlement-detail-modal",
        editFormId: "settlement-edit-form",
        onEditFormMount: function (editForm) {
            bindDropzone(editForm, "data-payment-proof-id", "payment_proof", "settlement-edit-proof");
            bindBagsKgPreview(editForm, "settled_bags", "settlement-edit-kg-output");
            if (window.BarterUI && window.BarterUI.bindCurrencyMask) {
                window.BarterUI.bindCurrencyMask(
                    editForm,
                    editForm.querySelector('[name="net_received_brl"]'),
                    { currencyCode: "BRL", allowZero: false }
                );
            }
        },
    });

    initFormModal({
        modalId: "cancel-contract-modal",
        openBtnId: "open-cancel-contract-modal-btn",
        closeAttr: "data-close-cancel-contract-modal",
    });
})();
