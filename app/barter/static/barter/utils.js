(function (global) {
    "use strict";

    /**
     * Format a numeric value as BRL or USD currency using pt-BR locale.
     */
    function formatMoney(amount, currencyCode) {
        const code = currencyCode === "USD" ? "USD" : "BRL";
        return new Intl.NumberFormat("pt-BR", {
            style: "currency",
            currency: code,
        }).format(amount);
    }

    /**
     * Initialize a drag-and-drop file upload zone with preview and clear button.
     */
    function initDropzone(opts) {
        const fileInput = opts.fileInput;
        const dropzone = opts.dropzone;
        const preview = opts.preview;
        const fileNameEl = opts.fileNameEl;
        const clearBtn = opts.clearBtn;
        const dragClasses = opts.dragClasses || ["border-[#1E6B3C]", "bg-[#F9FAF7]"];

        function renderFilePreview() {
            if (!fileInput || !preview || !fileNameEl) return;
            const file = fileInput.files && fileInput.files[0];
            if (file) {
                const kb = Math.max(1, Math.round(file.size / 1024));
                fileNameEl.textContent = file.name + " (" + kb + " KB)";
                preview.classList.remove("hidden");
                preview.classList.add("inline-flex");
            } else {
                fileNameEl.textContent = "";
                preview.classList.add("hidden");
                preview.classList.remove("inline-flex");
            }
        }

        if (dropzone && fileInput) {
            dropzone.addEventListener("click", function (e) {
                if (clearBtn && (e.target === clearBtn || clearBtn.contains(e.target))) return;
                fileInput.click();
            });
            dropzone.addEventListener("keydown", function (e) {
                if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    fileInput.click();
                }
            });
            dropzone.addEventListener("dragover", function (e) {
                e.preventDefault();
                dragClasses.forEach(function (cls) { dropzone.classList.add(cls); });
            });
            dropzone.addEventListener("dragleave", function () {
                dragClasses.forEach(function (cls) { dropzone.classList.remove(cls); });
            });
            dropzone.addEventListener("drop", function (e) {
                e.preventDefault();
                dragClasses.forEach(function (cls) { dropzone.classList.remove(cls); });
                if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
                    fileInput.files = e.dataTransfer.files;
                    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
                }
            });
            fileInput.addEventListener("change", renderFilePreview);
        }

        if (clearBtn && fileInput) {
            clearBtn.addEventListener("click", function (e) {
                e.stopPropagation();
                fileInput.value = "";
                fileInput.dispatchEvent(new Event("change", { bubbles: true }));
            });
        }
    }

    /**
     * Format a string as Brazilian CNPJ (00.000.000/0000-00).
     */
    function formatCnpjMask(value) {
        const digits = String(value || "").replace(/\D/g, "").slice(0, 14);
        if (digits.length <= 2) return digits;
        if (digits.length <= 5) return digits.slice(0, 2) + "." + digits.slice(2);
        if (digits.length <= 8) return digits.slice(0, 2) + "." + digits.slice(2, 5) + "." + digits.slice(5);
        if (digits.length <= 12) {
            return digits.slice(0, 2) + "." + digits.slice(2, 5) + "." + digits.slice(5, 8) + "/" + digits.slice(8);
        }
        return (
            digits.slice(0, 2) + "." + digits.slice(2, 5) + "." + digits.slice(5, 8) +
            "/" + digits.slice(8, 12) + "-" + digits.slice(12, 14)
        );
    }

    function initCnpjMasks() {
        const selector = "#id_cnpj, #id_branch_cnpj, #id_trading_cnpj, #quick-trading-cnpj, input[data-cnpj-mask]";
        document.querySelectorAll(selector).forEach(function (input) {
            if (input.dataset.cnpjMaskBound === "1") return;
            input.dataset.cnpjMaskBound = "1";
            if (input.value) {
                input.value = formatCnpjMask(input.value);
            }
            input.addEventListener("input", function () {
                input.value = formatCnpjMask(input.value);
            });
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initCnpjMasks);
    } else {
        initCnpjMasks();
    }

    /**
     * Format a string as BRL or USD currency mask (e.g. R$ 120,00 / US$ 24,50) from typed digits.
     */
    function formatCurrencyInput(value, currencyCode) {
        const digits = String(value || "").replace(/\D/g, "");
        if (!digits) return "";
        const num = parseInt(digits, 10) / 100;
        const prefix = currencyCode === "USD" ? "US$ " : "R$ ";
        return prefix + new Intl.NumberFormat("pt-BR", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        }).format(num);
    }

    function parseCurrencyInput(value) {
        const raw = String(value || "").replace(/[^\d,.-]/g, "").trim();
        if (!raw) return 0;
        if (raw.includes(",")) {
            return parseFloat(raw.replace(/\./g, "").replace(",", ".")) || 0;
        }
        return parseFloat(raw) || 0;
    }

    function bindCurrencyMask(form, input, opts) {
        if (!form || !input || input.dataset.currencyMaskBound === "1") return;
        input.dataset.currencyMaskBound = "1";
        const options = opts || {};
        const currencyCode = options.currencyCode || "BRL";
        const allowZero = Boolean(options.allowZero);

        input.type = "text";
        input.setAttribute("inputmode", "numeric");

        if (input.value) {
            const initialNum = parseFloat(String(input.value).replace(",", "."));
            if (!isNaN(initialNum)) {
                input.value = formatCurrencyInput(
                    String(Math.round(initialNum * 100)),
                    currencyCode
                );
            }
        }

        input.addEventListener("input", function () {
            input.value = formatCurrencyInput(input.value, currencyCode);
        });

        form.addEventListener("submit", function () {
            if (input.value) {
                const numericVal = parseCurrencyInput(input.value);
                if (numericVal > 0 || allowZero) {
                    input.value = numericVal.toFixed(2);
                } else {
                    input.value = "";
                }
            } else if (allowZero) {
                input.value = "0.00";
            }
        });
    }

    global.BarterUI = {
        formatMoney: formatMoney,
        initDropzone: initDropzone,
        formatCnpjMask: formatCnpjMask,
        initCnpjMasks: initCnpjMasks,
        formatCurrencyInput: formatCurrencyInput,
        parseCurrencyInput: parseCurrencyInput,
        bindCurrencyMask: bindCurrencyMask,
    };
})(window);
