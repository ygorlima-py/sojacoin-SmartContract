(function () {
    "use strict";

    function bindModal(opts) {
        const modal = document.getElementById(opts.modalId);
        const openBtn = document.getElementById(opts.openBtnId);
        if (!modal) return null;

        function setOpen(open) {
            modal.classList.toggle("hidden", !open);
            modal.classList.toggle("flex", open);
            if (open) {
                const firstFocus = modal.querySelector("select, input:not([type='hidden']):not([type='file'])");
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

        modal.addEventListener("click", function (event) {
            if (event.target === modal) {
                setOpen(false);
            }
        });

        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && !modal.classList.contains("hidden")) {
                setOpen(false);
            }
        });

        if (modal.getAttribute("data-open-on-load") === "1") {
            setOpen(true);
        }
        return modal;
    }

    function bindInvoiceDropzone(form, attr, nameFallback, prefix) {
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

    bindModal({
        modalId: "cancel-order-modal",
        openBtnId: "open-cancel-order-modal-btn",
        closeAttr: "data-close-cancel-order-modal",
    });

    const invoiceModal = bindModal({
        modalId: "invoice-modal",
        openBtnId: "open-invoice-modal-btn",
        closeAttr: "data-close-invoice-modal",
    });
    if (invoiceModal) {
        const invoiceForm = document.getElementById("invoice-form");
        bindInvoiceDropzone(invoiceForm, "data-doc-id", "document", "invoice-doc");
        const accessKeyInput = invoiceForm && invoiceForm.querySelector('[name="access_key"]');
        if (accessKeyInput) {
            accessKeyInput.addEventListener("input", function () {
                accessKeyInput.value = accessKeyInput.value.replace(/\D/g, "").slice(0, 44);
            });
        }
    }
})();
