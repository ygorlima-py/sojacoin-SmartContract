(() => {
    "use strict";

    const form = document.getElementById("receipt-entry-form");
    if (!form) return;

    // On a fresh form, skip the unit choice when the operator has only one option.
    const unit = form.elements.namedItem("unit");
    if (form.hasAttribute("data-select-only-unit") && !unit.value) {
        const choices = Array.from(unit.options).filter((option) => option.value && !option.disabled);
        if (choices.length === 1) unit.value = choices[0].value;
    }

    const preview = document.getElementById("net-weight-preview");
    const weights = preview.getAttribute("for").split(/\s+/).map((id) => document.getElementById(id));
    const formatter = new Intl.NumberFormat(document.documentElement.lang || "pt-BR");

    // Percentages describe the grain. Only the deductions in kilograms affect this preview.
    function updateNetWeight() {
        const values = weights.map((field) => {
            if (!field.validity.valid) return NaN;
            if (!field.value) return 0;
            return field.valueAsNumber;
        });
        const [gross, tare, ...deductions] = values;
        const hasBothWeights = weights[0].value !== "" && weights[1].value !== "";

        if (!hasBothWeights || !values.every(Number.isSafeInteger)) {
            preview.value = "—";
            preview.removeAttribute("data-invalid");
            return;
        }

        const net = deductions.reduce((total, deduction) => total - deduction, gross - tare);
        preview.value = net > 0 ? `${formatter.format(net)} kg` : preview.dataset.invalidMessage;
        preview.toggleAttribute("data-invalid", net <= 0);
    }

    for (const field of weights) field.addEventListener("input", updateNetWeight);
    updateNetWeight();

    for (const picker of form.querySelectorAll("[data-receipt-file]")) {
        setupPdfPicker(picker);
    }

    const errors = form.querySelector("[data-receipt-errors]");
    if (errors) errors.focus();

    function setupPdfPicker(picker) {
        const zone = picker.querySelector("[data-receipt-drop-zone]");
        const input = zone.querySelector("input");
        const face = zone.querySelector(".receipt-entry__file-face");
        const filename = zone.querySelector("[data-receipt-filename]");
        const feedback = picker.querySelector("[data-receipt-file-error]");
        const emptyLabel = filename.textContent;

        function showSelection(error = "") {
            const file = input.files[0];
            filename.textContent = file ? file.name : emptyLabel;
            input.title = file ? file.name : "";
            feedback.textContent = error;
            zone.toggleAttribute("data-has-file", Boolean(file));
            picker.toggleAttribute("data-file-error", Boolean(error));
        }

        input.addEventListener("change", () => {
            const file = input.files[0];
            if (file && !file.name.toLowerCase().endsWith(".pdf")) {
                input.value = "";
                showSelection(picker.dataset.invalidFile);
                return;
            }
            showSelection();
        });

        zone.addEventListener("dragover", (event) => {
            if (!event.dataTransfer.types.includes("Files")) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = "copy";
            zone.setAttribute("data-dragging", "");
        });

        zone.addEventListener("dragleave", () => zone.removeAttribute("data-dragging"));

        zone.addEventListener("drop", (event) => {
            event.preventDefault();
            zone.removeAttribute("data-dragging");
            const files = event.dataTransfer.files;
            if (!files.length) return;
            if (files.length > 1) {
                showSelection(picker.dataset.multipleFiles);
                return;
            }
            if (!files[0].name.toLowerCase().endsWith(".pdf")) {
                showSelection(picker.dataset.invalidFile);
                return;
            }

            // Use the native input so the same file is included in the existing form POST.
            input.files = files;
            input.dispatchEvent(new Event("change", { bubbles: true }));
        });

        showSelection();
        face.hidden = false;
        zone.setAttribute("data-enhanced", "");
    }
})();
