(function () {
    "use strict";

    const modal = document.getElementById("cancel-order-modal");
    const openBtn = document.getElementById("open-cancel-order-modal-btn");
    if (!modal || !openBtn) return;

    function openModal() {
        modal.classList.remove("hidden");
        modal.classList.add("flex");
    }

    function closeModal() {
        modal.classList.add("hidden");
        modal.classList.remove("flex");
    }

    openBtn.addEventListener("click", openModal);

    modal.querySelectorAll("[data-close-cancel-order-modal]").forEach(function (btn) {
        btn.addEventListener("click", closeModal);
    });

    modal.addEventListener("click", function (event) {
        if (event.target === modal) {
            closeModal();
        }
    });

    document.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && !modal.classList.contains("hidden")) {
            closeModal();
        }
    });
})();
