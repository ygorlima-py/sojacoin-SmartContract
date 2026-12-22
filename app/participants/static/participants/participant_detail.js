"use strict";

(() => {
    document.querySelectorAll("[data-copy-value]").forEach((button) => {
        button.addEventListener("click", async () => {
            const value = button.dataset.copyValue;
            if (!value || !navigator.clipboard?.writeText) return;
            try {
                await navigator.clipboard.writeText(value);
                const label = button.querySelector("span");
                const icon = button.querySelector("i");
                const originalLabel = label ? label.textContent : button.textContent;
                if (label) label.textContent = gettext("Copiado");
                if (icon) icon.className = "fa-solid fa-check text-[10px] text-[#1E6B3C]";
                window.setTimeout(() => {
                    if (label) label.textContent = originalLabel;
                    if (icon) icon.className = "fa-regular fa-copy text-[10px]";
                }, 1800);
            } catch {
                // Ignore clipboard permission denials in restricted contexts.
            }
        });
    });
})();
