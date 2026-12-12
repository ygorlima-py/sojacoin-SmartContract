/**
 * Live SJC-to-mass and minimal-unit conversion preview for the redemption creation form.
 */
(function () {
  function initConversionPreview() {
    const summaryCard = document.getElementById("redemption-conversion-summary");
    if (!summaryCard) {
      return;
    }

    const amountInputId = summaryCard.dataset.amountInputId || "id_amount_sjc";
    const amountInput = document.getElementById(amountInputId);
    const previewSjc = document.getElementById("preview-sjc");
    const previewKg = document.getElementById("preview-kg");
    const previewMinimal = document.getElementById("preview-minimal");
    if (!amountInput || !previewSjc || !previewKg || !previewMinimal) {
      return;
    }

    const decimalFormatter = new Intl.NumberFormat("pt-BR", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const integerFormatter = new Intl.NumberFormat("pt-BR");

    function updatePreview() {
      const raw = (amountInput.value || "").replace(",", ".").trim();
      const value = Number.parseFloat(raw);
      if (!Number.isFinite(value) || value <= 0) {
        previewSjc.textContent = "0,00 SJC";
        previewKg.textContent = "0,00 kg";
        previewMinimal.textContent = "0";
        return;
      }
      const rounded = Math.round(value * 100) / 100;
      const kg = rounded * 60;
      const minimal = Math.round(rounded * 1_000_000);
      previewSjc.textContent = `${decimalFormatter.format(rounded)} SJC`;
      previewKg.textContent = `${decimalFormatter.format(kg)} kg`;
      previewMinimal.textContent = integerFormatter.format(minimal);
    }

    amountInput.addEventListener("input", updatePreview);
    updatePreview();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initConversionPreview);
  } else {
    initConversionPreview();
  }
})();
