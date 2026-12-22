"use strict";

(() => {
    const personTypeSelect = document.querySelector("#id_person_type");
    const documentInput = document.querySelector("#id_document");
    const documentLabel = document.querySelector('label[for="id_document"]');
    const nameLabel = document.querySelector('label[for="id_name"]');
    const postalCodeInput = document.querySelector("#id_postal_code");
    const postalStatusEl = document.querySelector("#participant-postal-status");
    const streetInput = document.querySelector("#id_street_address");
    const neighborhoodInput = document.querySelector("#id_neighborhood");
    const cityInput = document.querySelector("#id_city");
    const stateSelect = document.querySelector("#id_state_uf");
    const phoneInput = document.querySelector("#id_phone");

    function setRequiredLabel(labelEl, text) {
        if (!labelEl) return;
        const star = document.createElement("span");
        star.className = "text-red-600";
        star.textContent = "*";
        labelEl.replaceChildren(document.createTextNode(`${text} `), star);
    }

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
        setRequiredLabel(documentLabel, isCompany ? gettext("CNPJ") : gettext("CPF"));
        setRequiredLabel(nameLabel, isCompany ? gettext("Razão social") : gettext("Nome completo"));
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

    // Track manual edits so CEP auto-fill never overwrites user-entered rural addresses.
    [streetInput, neighborhoodInput, cityInput, stateSelect].forEach((field) => {
        if (!field) return;
        const clearAutoFlag = () => {
            delete field.dataset.autofilled;
        };
        field.addEventListener("input", clearAutoFlag);
        field.addEventListener("change", clearAutoFlag);
    });

    function setPostalStatus(text) {
        if (!postalStatusEl) return;
        if (!text) {
            postalStatusEl.textContent = "";
            postalStatusEl.classList.add("hidden");
            return;
        }
        postalStatusEl.textContent = text;
        postalStatusEl.classList.remove("hidden");
    }

    function fillIfReturned(field, rawValue) {
        const value = String(rawValue || "").trim();
        if (!field || !value) return false;
        if (field.value.trim() && field.dataset.autofilled !== "1") {
            return false;
        }
        if (field.tagName === "SELECT") {
            const upper = value.toUpperCase();
            const hasOption = Array.from(field.options).some((opt) => opt.value === upper);
            if (!hasOption) return false;
            field.value = upper;
        } else {
            field.value = value;
        }
        field.dataset.autofilled = "1";
        return true;
    }

    async function fetchFromBrasilApi(postalCode, signal) {
        const response = await fetch(`https://brasilapi.com.br/api/cep/v2/${postalCode}`, {
            headers: { Accept: "application/json" },
            credentials: "omit",
            referrerPolicy: "strict-origin-when-cross-origin",
            signal,
        });
        if (response.status === 400 || response.status === 404) return null;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        return {
            street: data.street || "",
            neighborhood: data.neighborhood || "",
            city: data.city || "",
            state: data.state || "",
        };
    }

    async function fetchFromViaCep(postalCode, signal) {
        const response = await fetch(`https://viacep.com.br/ws/${postalCode}/json/`, {
            headers: { Accept: "application/json" },
            credentials: "omit",
            referrerPolicy: "strict-origin-when-cross-origin",
            signal,
        });
        if (!response.ok) return null;
        const data = await response.json();
        if (data.erro) return null;
        return {
            street: data.logradouro || "",
            neighborhood: data.bairro || "",
            city: data.localidade || "",
            state: data.uf || "",
        };
    }

    let postalLookupTimer = null;
    let postalLookupController = null;
    let lastRequestedPostalCode = "";

    async function lookupPostalCode(postalCode) {
        if (postalCode.length !== 8 || postalCode === lastRequestedPostalCode) return;

        postalLookupController?.abort();
        const controller = new AbortController();
        postalLookupController = controller;
        lastRequestedPostalCode = postalCode;
        setPostalStatus(gettext("Buscando CEP…"));

        try {
            let address = null;
            try {
                address = await fetchFromBrasilApi(postalCode, controller.signal);
            } catch (primaryError) {
                if (primaryError.name === "AbortError") return;
                address = await fetchFromViaCep(postalCode, controller.signal);
            }

            const currentDigits = (postalCodeInput?.value || "").replace(/\D/g, "");
            if (controller.signal.aborted || currentDigits !== postalCode) return;

            if (!address) {
                setPostalStatus(gettext("CEP não encontrado — preencha manualmente."));
                return;
            }

            const hasAny = [address.street, address.neighborhood, address.city, address.state]
                .some((val) => String(val || "").trim());
            if (!hasAny) {
                setPostalStatus(gettext("CEP sem dados de endereço — preencha manualmente."));
                return;
            }

            fillIfReturned(streetInput, address.street);
            fillIfReturned(neighborhoodInput, address.neighborhood);
            fillIfReturned(cityInput, address.city);
            fillIfReturned(stateSelect, address.state);

            const missingStreetOrNeighborhood =
                !String(address.street || "").trim() || !String(address.neighborhood || "").trim();
            if (missingStreetOrNeighborhood) {
                setPostalStatus(gettext("Localidade preenchida; informe endereço/bairro se necessário."));
            } else {
                setPostalStatus("");
            }
        } catch (error) {
            if (error.name === "AbortError") return;
            setPostalStatus(gettext("Não foi possível consultar o CEP — preencha manualmente."));
        }
    }

    if (postalCodeInput) {
        postalCodeInput.value = formatPostalCode(postalCodeInput.value);
        postalCodeInput.addEventListener("input", () => {
            postalCodeInput.value = formatPostalCode(postalCodeInput.value);
            const digits = postalCodeInput.value.replace(/\D/g, "");
            window.clearTimeout(postalLookupTimer);
            if (digits.length < 8) {
                lastRequestedPostalCode = "";
                postalLookupController?.abort();
                setPostalStatus("");
                return;
            }
            postalLookupTimer = window.setTimeout(() => lookupPostalCode(digits), 300);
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
