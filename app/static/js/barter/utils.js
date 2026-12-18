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
                    renderFilePreview();
                }
            });
            fileInput.addEventListener("change", renderFilePreview);
        }

        if (clearBtn && fileInput) {
            clearBtn.addEventListener("click", function (e) {
                e.stopPropagation();
                fileInput.value = "";
                renderFilePreview();
            });
        }
    }

    global.BarterUI = {
        formatMoney: formatMoney,
        initDropzone: initDropzone,
    };
})(window);
