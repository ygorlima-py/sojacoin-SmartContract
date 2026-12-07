(() => {
    "use strict";

    const form = document.getElementById("receipt-entry-form");
    if (!form) return;

    const ocrUrl = form.dataset.receiptOcrUrl;
    const csrfToken = form.elements.namedItem("csrfmiddlewaretoken")?.value;
    if (!ocrUrl || !csrfToken) return;

    setupDocumentOcr("weighing_ticket", "weighing_ticket_pdf", [
        "gross_weight_kg",
        "tare_weight_kg",
        "weighed_at",
        "moisture_percent",
        "moisture_deduction_kg",
        "impurities_percent",
        "impurities_deduction_kg",
        "damaged_grain_percent",
        "damaged_grain_deduction_kg",
        "other_deductions_kg",
    ]);
    setupDocumentOcr("tax_invoice", "invoice_pdf", ["invoice_access_key"]);

    function setupDocumentOcr(documentType, fileField, fieldNames) {
        const fileInput = form.elements.namedItem(fileField);
        const feedback = form.querySelector(`[data-receipt-ocr="${documentType}"]`);
        if (!fileInput || !feedback) return;

        const fields = fieldNames.map((name) => form.elements.namedItem(name)).filter(Boolean);
        let activeRequest;

        fileInput.addEventListener("change", async () => {
            activeRequest?.abort();
            feedback.textContent = "";
            const file = fileInput.files[0];
            if (!file) return;

            const controller = new AbortController();
            activeRequest = controller;
            const originalValues = new Map(fields.map((field) => [field, field.value]));
            const body = new FormData();
            body.append("pdf", file);
            body.append("document_type", documentType);
            feedback.textContent = feedback.dataset.reading;

            try {
                const response = await fetch(ocrUrl, {
                    method: "POST",
                    headers: { Accept: "application/json", "X-CSRFToken": csrfToken },
                    body,
                    signal: controller.signal,
                });
                const data = await response.json();
                if (controller.signal.aborted) return;

                if (!response.ok) {
                    feedback.textContent = data?.error || feedback.dataset.error;
                    return;
                }

                let changed = false;
                for (const [field, originalValue] of originalValues) {
                    // Keep edits made while the request was running.
                    if (field.value !== originalValue) continue;
                    const value = formatFieldValue(field, data[field.name]);
                    if (value === null || value === originalValue) continue;

                    field.value = value;
                    field.dispatchEvent(new Event("input", { bubbles: true }));
                    changed = true;
                }
                feedback.textContent = changed ? feedback.dataset.complete : feedback.dataset.unchanged;
            } catch {
                if (!controller.signal.aborted) feedback.textContent = feedback.dataset.error;
            } finally {
                if (activeRequest === controller) activeRequest = undefined;
            }
        });
    }

    function formatFieldValue(field, value) {
        if (field.name === "invoice_access_key") {
            return typeof value === "string" && /^[0-9]{44}$/.test(value) ? value : null;
        }
        if (field.name === "weighed_at") {
            // Match datetime-local while keeping the time printed on the document.
            if (typeof value !== "string") return null;
            return value.match(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/)?.[0] ?? null;
        }
        if (!Number.isFinite(value)) return null;
        if (field.step === "0.01") return value.toFixed(2);
        return Number.isSafeInteger(value) ? String(value) : null;
    }
})();
