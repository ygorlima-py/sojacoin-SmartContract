(function () {
    "use strict";

    const alertEl = document.querySelector('[role="alert"][tabindex="-1"]');
    if (alertEl) {
        alertEl.focus({ preventScroll: false });
    }

    const attachmentForm = document.getElementById("cpr-attachment-form");
    if (attachmentForm && window.BarterUI) {
        const docInputId = attachmentForm.getAttribute("data-doc-input-id") || "id_document";
        window.BarterUI.initDropzone({
            fileInput: document.getElementById(docInputId),
            dropzone: document.getElementById("cpr-doc-dropzone"),
            preview: document.getElementById("cpr-doc-file-preview"),
            fileNameEl: document.getElementById("cpr-doc-file-name"),
            clearBtn: document.getElementById("cpr-doc-file-clear"),
            dragClasses: ["border-[#1E6B3C]", "bg-[#F9FAF7]"],
        });
    }

    const modal = document.getElementById("cancel-cpr-modal");
    const openBtn = document.getElementById("open-cancel-cpr-modal-btn");
    if (!modal || !openBtn) return;

    function setOpen(open) {
        modal.classList.toggle("hidden", !open);
        modal.classList.toggle("flex", open);
    }

    openBtn.addEventListener("click", function () {
        setOpen(true);
    });

    modal.querySelectorAll("[data-close-cancel-cpr-modal]").forEach(function (btn) {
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
})();
