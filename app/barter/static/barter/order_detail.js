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

        const docInput = invoiceForm && (
            document.getElementById(invoiceForm.getAttribute("data-doc-id") || "") ||
            invoiceForm.querySelector('[name="document"]')
        );
        const ocrUrl = invoiceForm && invoiceForm.getAttribute("data-invoice-ocr-url");
        const csrfToken = invoiceForm && invoiceForm.querySelector("input[name='csrfmiddlewaretoken']")?.value;
        const ocrStatusEl = document.getElementById("invoice-ocr-status");
        const ocrFieldNames = ["invoice_number", "issued_at", "invoice_value", "access_key"];

        function formatExtractedValue(name, rawValue) {
            if (rawValue === null || rawValue === undefined || rawValue === "") return null;
            if (name === "access_key") {
                const digits = String(rawValue).replace(/\D/g, "");
                return /^[0-9]{44}$/.test(digits) ? digits : null;
            }
            if (name === "issued_at") {
                const match = String(rawValue).match(/^\d{4}-\d{2}-\d{2}/);
                return match ? match[0] : null;
            }
            if (name === "invoice_value") {
                const num = Number(rawValue);
                return Number.isFinite(num) && num > 0 ? num.toFixed(2) : null;
            }
            return String(rawValue).trim() || null;
        }

        function setOcrStatus(text, isError) {
            if (!ocrStatusEl) return;
            ocrStatusEl.textContent = text || "";
            ocrStatusEl.classList.toggle("hidden", !text);
            ocrStatusEl.classList.toggle("text-red-600", Boolean(isError));
            ocrStatusEl.classList.toggle("text-[#5C685E]", !isError);
        }

        if (docInput && ocrUrl && csrfToken) {
            let activeController = null;
            docInput.addEventListener("change", async function () {
                if (activeController) {
                    activeController.abort();
                    activeController = null;
                }
                const file = docInput.files && docInput.files[0];
                if (!file) {
                    setOcrStatus("", false);
                    return;
                }

                const controller = new AbortController();
                activeController = controller;
                const fields = ocrFieldNames
                    .map(function (name) { return invoiceForm.querySelector('[name="' + name + '"]'); })
                    .filter(Boolean);
                const originalValues = new Map(fields.map(function (f) { return [f, f.value]; }));

                setOcrStatus(ocrStatusEl ? ocrStatusEl.getAttribute("data-reading") : "", false);
                const body = new FormData();
                body.append("document", file);

                try {
                    const resp = await fetch(ocrUrl, {
                        method: "POST",
                        headers: {
                            Accept: "application/json",
                            "X-CSRFToken": csrfToken,
                        },
                        body: body,
                        signal: controller.signal,
                    });
                    const data = await resp.json();
                    if (controller.signal.aborted) return;

                    if (!resp.ok) {
                        setOcrStatus(
                            (data && data.error) || (ocrStatusEl && ocrStatusEl.getAttribute("data-error")),
                            true
                        );
                        return;
                    }

                    let changed = false;
                    fields.forEach(function (field) {
                        if (field.value !== originalValues.get(field)) return;
                        const formatted = formatExtractedValue(field.name, data[field.name]);
                        if (formatted === null || formatted === field.value) return;
                        field.value = formatted;
                        field.dispatchEvent(new Event("input", { bubbles: true }));
                        changed = true;
                    });
                    const msgKey = changed ? "data-complete" : "data-unchanged";
                    setOcrStatus(ocrStatusEl ? ocrStatusEl.getAttribute(msgKey) : "", false);
                } catch (_err) {
                    if (!controller.signal.aborted) {
                        setOcrStatus(ocrStatusEl ? ocrStatusEl.getAttribute("data-error") : "", true);
                    }
                } finally {
                    if (activeController === controller) activeController = null;
                }
            });
        }
    }
})();
