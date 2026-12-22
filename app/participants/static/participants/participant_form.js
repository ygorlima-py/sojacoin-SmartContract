"use strict";

(() => {
    const personTypeSelect = document.querySelector("#id_person_type");
    const documentInput = document.querySelector("#id_document");
    const documentLabel = document.querySelector('label[for="id_document"]');
    const nameLabel = document.querySelector('label[for="id_name"]');
    const postalCodeInput = document.querySelector("#id_postal_code");
    const phoneInput = document.querySelector("#id_phone");

    function formatCpf(raw) {
        const digits = raw.replace(/\D/g, "").slice(0, 11);
        return digits
            .replace(/^(\d{3})(\d)/, "$1.$2")
            .replace(/^(\d{3})\.(\d{3})(\d)/, "$1.$2.$3")
            .replace(/\.(\d{3})(\d{1,2})$/, ".$1-$2");
    }

    function formatCnpj(raw) {
        const chars = raw.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 14);
        return chars
            .replace(/^([A-Z0-9]{2})([A-Z0-9])/, "$1.$2")
            .replace(/^([A-Z0-9]{2})\.([A-Z0-9]{3})([A-Z0-9])/, "$1.$2.$3")
            .replace(/\.([A-Z0-9]{3})([A-Z0-9])/, ".$1/$2")
            .replace(/([A-Z0-9]{4})(\d{1,2})$/, "$1-$2");
    }

    function formatPostalCode(raw) {
        const digits = raw.replace(/\D/g, "").slice(0, 8);
        return digits.replace(/^(\d{5})(\d)/, "$1-$2");
    }

    function formatPhone(raw) {
        const digits = raw.replace(/\D/g, "").slice(0, 11);
        if (digits.length <= 2) return digits;
        if (digits.length <= 6) return `(${digits.slice(0, 2)}) ${digits.slice(2)}`;
        if (digits.length <= 10) {
            return `(${digits.slice(0, 2)}) ${digits.slice(2, 6)}-${digits.slice(6)}`;
        }
        return `(${digits.slice(0, 2)}) ${digits.slice(2, 7)}-${digits.slice(7)}`;
    }

    function syncPersonTypeUi(reformatDocument = false) {
        const isCompany = personTypeSelect?.value === "PJ";
        if (documentLabel) {
            documentLabel.textContent = isCompany ? gettext("CNPJ") : gettext("CPF");
        }
        if (nameLabel) {
            nameLabel.textContent = isCompany ? gettext("Razão social") : gettext("Nome completo");
        }
        if (documentInput) {
            documentInput.placeholder = isCompany ? "00.000.000/0000-00" : "000.000.000-00";
            documentInput.setAttribute("inputmode", isCompany ? "text" : "numeric");
            if (reformatDocument) {
                documentInput.value = isCompany
                    ? formatCnpj(documentInput.value)
                    : formatCpf(documentInput.value);
            }
        }
    }

    if (personTypeSelect) {
        personTypeSelect.addEventListener("change", () => syncPersonTypeUi(true));
        syncPersonTypeUi(true);
    }

    if (documentInput) {
        documentInput.addEventListener("input", () => {
            const isCompany = personTypeSelect?.value === "PJ";
            documentInput.value = isCompany
                ? formatCnpj(documentInput.value)
                : formatCpf(documentInput.value);
        });
    }

    if (postalCodeInput) {
        postalCodeInput.value = formatPostalCode(postalCodeInput.value);
        postalCodeInput.addEventListener("input", () => {
            postalCodeInput.value = formatPostalCode(postalCodeInput.value);
        });
    }

    if (phoneInput) {
        phoneInput.value = formatPhone(phoneInput.value);
        phoneInput.addEventListener("input", () => {
            phoneInput.value = formatPhone(phoneInput.value);
        });
    }

    const errorSummary = document.querySelector("#participant-error-summary");
    if (errorSummary) {
        errorSummary.focus();
    }
})();
