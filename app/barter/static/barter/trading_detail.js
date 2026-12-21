(function () {
    "use strict";

    const modal = document.getElementById("warehouse-modal");
    if (!modal) return;

    const openBtn = document.getElementById("open-warehouse-modal-btn");
    const editBtns = document.querySelectorAll("[data-edit-warehouse]");
    const closeBtns = modal.querySelectorAll("[data-close-warehouse-modal]");
    const form = modal.querySelector("form");
    const titleEl = document.getElementById("warehouse-modal-title");
    const submitEl = document.getElementById("warehouse-modal-submit");
    const actionInput = document.getElementById("warehouse-modal-action");
    const idInput = document.getElementById("warehouse-modal-id");

    const fieldMap = {
        name: document.getElementById("id_name"),
        city: document.getElementById("id_city"),
        state: document.getElementById("id_state"),
        address: document.getElementById("id_address"),
        branchCnpj: document.getElementById("id_branch_cnpj"),
        cdaCode: document.getElementById("id_cda_code"),
        stateRegistration: document.getElementById("id_state_registration"),
        latitude: document.getElementById("id_latitude"),
        longitude: document.getElementById("id_longitude"),
        contactName: document.getElementById("id_contact_name"),
        contactPhone: document.getElementById("id_contact_phone"),
        contactEmail: document.getElementById("id_contact_email"),
    };

    function setModalOpen(open) {
        modal.classList.toggle("hidden", !open);
        modal.classList.toggle("flex", open);
    }

    function openCreateMode() {
        if (form) form.reset();
        if (actionInput) actionInput.value = "create_warehouse";
        if (idInput) idInput.value = "";
        if (titleEl) titleEl.textContent = "Cadastrar novo armazém";
        if (submitEl) submitEl.textContent = "Adicionar armazém";
        setModalOpen(true);
        if (fieldMap.name) fieldMap.name.focus();
    }

    function openEditMode(btn) {
        if (actionInput) actionInput.value = "update_warehouse";
        if (idInput) idInput.value = btn.getAttribute("data-id") || "";
        if (titleEl) titleEl.textContent = "Editar armazém";
        if (submitEl) submitEl.textContent = "Salvar alterações";

        if (fieldMap.name) fieldMap.name.value = btn.getAttribute("data-name") || "";
        if (fieldMap.city) fieldMap.city.value = btn.getAttribute("data-city") || "";
        if (fieldMap.state) fieldMap.state.value = btn.getAttribute("data-state") || "";
        if (fieldMap.address) fieldMap.address.value = btn.getAttribute("data-address") || "";
        if (fieldMap.branchCnpj) {
            const rawCnpj = btn.getAttribute("data-branch-cnpj") || "";
            fieldMap.branchCnpj.value = window.BarterUI && window.BarterUI.formatCnpjMask
                ? window.BarterUI.formatCnpjMask(rawCnpj)
                : rawCnpj;
        }
        if (fieldMap.cdaCode) fieldMap.cdaCode.value = btn.getAttribute("data-cda-code") || "";
        if (fieldMap.stateRegistration) {
            fieldMap.stateRegistration.value = btn.getAttribute("data-state-registration") || "";
        }
        if (fieldMap.latitude) {
            fieldMap.latitude.value = (btn.getAttribute("data-latitude") || "").replace(",", ".");
        }
        if (fieldMap.longitude) {
            fieldMap.longitude.value = (btn.getAttribute("data-longitude") || "").replace(",", ".");
        }
        if (fieldMap.contactName) fieldMap.contactName.value = btn.getAttribute("data-contact-name") || "";
        if (fieldMap.contactPhone) fieldMap.contactPhone.value = btn.getAttribute("data-contact-phone") || "";
        if (fieldMap.contactEmail) fieldMap.contactEmail.value = btn.getAttribute("data-contact-email") || "";

        setModalOpen(true);
        if (fieldMap.name) fieldMap.name.focus();
    }

    if (openBtn) {
        openBtn.addEventListener("click", openCreateMode);
    }

    editBtns.forEach(function (btn) {
        btn.addEventListener("click", function () {
            openEditMode(btn);
        });
    });

    closeBtns.forEach(function (btn) {
        btn.addEventListener("click", function () {
            setModalOpen(false);
        });
    });

    modal.addEventListener("click", function (e) {
        if (e.target === modal) {
            setModalOpen(false);
        }
    });

    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && !modal.classList.contains("hidden")) {
            setModalOpen(false);
        }
    });

    if (modal.getAttribute("data-open-on-load") === "1") {
        setModalOpen(true);
    }
})();
