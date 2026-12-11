/**
 * Keep the redemption filter form synchronized when filters are cleared via HTMX
 * or restored via browser history navigation.
 */
(function () {
  function resetFilterInputs() {
    const searchInput = document.getElementById("redemption-search");
    const unitSelect = document.getElementById("redemption-unit-filter");
    const statusSelect = document.getElementById("redemption-status-filter");

    if (searchInput) {
      searchInput.value = "";
    }
    if (unitSelect) {
      unitSelect.value = "";
    }
    if (statusSelect) {
      statusSelect.value = "all";
    }
  }

  function syncInputsFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const searchInput = document.getElementById("redemption-search");
    const unitSelect = document.getElementById("redemption-unit-filter");
    const statusSelect = document.getElementById("redemption-status-filter");

    if (searchInput) {
      searchInput.value = params.get("q") || "";
    }
    if (unitSelect) {
      unitSelect.value = params.get("unit") || "";
    }
    if (statusSelect) {
      statusSelect.value = params.get("status") || "all";
    }
  }

  document.addEventListener("click", (event) => {
    const clearTrigger = event.target.closest("[data-clear-redemption-filters]");
    if (clearTrigger) {
      resetFilterInputs();
    }
  });

  document.body.addEventListener("htmx:historyRestore", syncInputsFromUrl);
})();
