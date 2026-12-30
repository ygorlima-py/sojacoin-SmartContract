/**
 * SojaCoin theme preference controller (light | dark | system).
 *
 * The anti-FOUC inline script in ``base.html`` applies the initial class before
 * first paint; this script keeps ``localStorage``, ``prefers-color-scheme``,
 * and any ``[data-theme-option]`` buttons synchronized live.
 */
(function (global) {
    "use strict";

    const STORAGE_KEY = "sc-theme";
    const VALID_MODES = new Set(["light", "dark", "system"]);
    const mediaQuery = global.matchMedia
        ? global.matchMedia("(prefers-color-scheme: dark)")
        : null;

    function getMode() {
        try {
            const stored = global.localStorage.getItem(STORAGE_KEY);
            return VALID_MODES.has(stored) ? stored : "system";
        } catch (_err) {
            return "system";
        }
    }

    function isDarkForMode(mode) {
        if (mode === "dark") {
            return true;
        }
        if (mode === "light") {
            return false;
        }
        return Boolean(mediaQuery && mediaQuery.matches);
    }

    function syncButtons(mode) {
        document.querySelectorAll("[data-theme-option]").forEach(function (btn) {
            const value = btn.getAttribute("data-theme-option");
            btn.setAttribute("aria-pressed", value === mode ? "true" : "false");
        });
    }

    function applyMode(mode) {
        const resolvedMode = VALID_MODES.has(mode) ? mode : "system";
        const dark = isDarkForMode(resolvedMode);
        document.documentElement.classList.toggle("dark", dark);
        document.documentElement.dataset.themeMode = resolvedMode;
        syncButtons(resolvedMode);
        document.dispatchEvent(
            new CustomEvent("sojacoin:themechange", {
                detail: { mode: resolvedMode, isDark: dark },
            })
        );
    }

    function setMode(mode) {
        const resolvedMode = VALID_MODES.has(mode) ? mode : "system";
        try {
            global.localStorage.setItem(STORAGE_KEY, resolvedMode);
        } catch (_err) {}
        applyMode(resolvedMode);
    }

    if (mediaQuery) {
        const handleSystemChange = function () {
            if (getMode() === "system") {
                applyMode("system");
            }
        };
        if (typeof mediaQuery.addEventListener === "function") {
            mediaQuery.addEventListener("change", handleSystemChange);
        } else if (typeof mediaQuery.addListener === "function") {
            mediaQuery.addListener(handleSystemChange);
        }
    }

    document.addEventListener("DOMContentLoaded", function () {
        applyMode(getMode());
        document.addEventListener("click", function (event) {
            const btn = event.target.closest("[data-theme-option]");
            if (!btn) {
                return;
            }
            const nextMode = btn.getAttribute("data-theme-option");
            if (VALID_MODES.has(nextMode)) {
                setMode(nextMode);
            }
        });
    });

    global.SojaTheme = {
        get: getMode,
        set: setMode,
        apply: function () {
            applyMode(getMode());
        },
        isDark: function () {
            return document.documentElement.classList.contains("dark");
        },
    };
})(window);
