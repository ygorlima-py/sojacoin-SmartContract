(function () {
    "use strict";

    function syncPermissionForm(form) {
        const scopeInputs = Array.from(form.querySelectorAll('input[name="visibility_scope"]'));
        const selectedScope = (scopeInputs.find((el) => el.checked) || {}).value || "selected_units";
        const adminWrapper = form.querySelector("[data-admin-option]");
        const adminInput = form.querySelector('input[name="is_admin"]');
        const unitsWrapper = form.querySelector("[data-units-picker]");
        const actionInputs = Array.from(form.querySelectorAll("[data-action-checkbox] input[type='checkbox']"));
        const adminHint = form.querySelector("[data-admin-actions-hint]");

        const isAllUnits = selectedScope === "all_units";
        if (adminWrapper) {
            adminWrapper.classList.toggle("hidden", !isAllUnits);
        }
        if (adminInput && !isAllUnits && !adminInput.disabled) {
            adminInput.checked = false;
        }

        const isAdmin = Boolean(adminInput && adminInput.checked);
        if (unitsWrapper) {
            unitsWrapper.classList.toggle("hidden", isAllUnits);
        }

        actionInputs.forEach((input) => {
            const label = input.closest("[data-action-checkbox]");
            if (isAdmin) {
                input.checked = true;
                input.setAttribute("tabindex", "-1");
                if (label) {
                    label.classList.add("pointer-events-none", "opacity-75");
                }
            } else {
                input.removeAttribute("tabindex");
                if (label) {
                    label.classList.remove("pointer-events-none", "opacity-75");
                }
            }
        });

        if (adminHint) {
            adminHint.classList.toggle("hidden", !isAdmin);
        }
    }

    document.addEventListener("DOMContentLoaded", function () {
        document.querySelectorAll("[data-member-permissions-form]").forEach((form) => {
            syncPermissionForm(form);
            form.addEventListener("change", function () {
                syncPermissionForm(form);
            });
        });
    });
})();
