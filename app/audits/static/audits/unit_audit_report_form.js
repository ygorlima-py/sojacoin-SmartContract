"use strict";

(() => {
    const picker = document.querySelector("[data-audit-pdf-picker]");
    if (!picker) return;

    const input = picker.querySelector("[data-audit-pdf-input]");
    const dropZone = picker.querySelector("[data-audit-pdf-drop]");
    const fileName = picker.querySelector("[data-audit-pdf-name]");
    const clearButton = picker.querySelector("[data-audit-pdf-clear]");
    const error = picker.querySelector("[data-audit-pdf-error]");
    const status = picker.querySelector("[data-audit-pdf-status]");
    const dropHint = fileName.textContent.trim();

    // Keep the native input as the keyboard target and the source of the posted file.
    function showSelection() {
        const file = input.files[0];
        fileName.textContent = file ? file.name : dropHint;
        status.textContent = file ? file.name : "";
        error.textContent = "";
        clearButton.hidden = !file;
    }

    input.addEventListener("change", showSelection);
    clearButton.addEventListener("click", () => {
        input.value = "";
        showSelection();
        input.focus();
    });

    dropZone.addEventListener("dragover", (event) => {
        if (!event.dataTransfer.types.includes("Files")) return;

        event.preventDefault();
        event.dataTransfer.dropEffect = "copy";
        dropZone.dataset.dragging = "true";
    });

    dropZone.addEventListener("dragleave", () => {
        delete dropZone.dataset.dragging;
    });

    dropZone.addEventListener("drop", (event) => {
        event.preventDefault();
        delete dropZone.dataset.dragging;

        const files = event.dataTransfer.files;
        if (files.length === 0) return;

        if (files.length > 1) {
            error.textContent = picker.dataset.dropError;
            return;
        }

        input.files = files;
        showSelection();
    });

    input.classList.add("sr-only");
    dropZone.hidden = false;
    showSelection();
})();
