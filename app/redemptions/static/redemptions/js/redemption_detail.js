/**
 * Clipboard copy feedback for wallet addresses and participant bearer links
 * on the redemption detail page.
 */
(function () {
  function setCopiedState(button) {
    const label = button.querySelector("[data-copy-label]");
    const icon = button.querySelector("i");
    if (!label) {
      return;
    }

    const defaultText = button.dataset.defaultLabel || label.textContent;
    const copiedText = button.dataset.copiedLabel || "Copiado";
    button.dataset.defaultLabel = defaultText;

    label.textContent = copiedText;
    if (icon) {
      icon.classList.remove("fa-copy", "fa-regular");
      icon.classList.add("fa-check", "fa-solid", "text-[#1E6B3C]");
    }

    window.setTimeout(() => {
      label.textContent = defaultText;
      if (icon) {
        icon.classList.remove("fa-check", "fa-solid", "text-[#1E6B3C]");
        icon.classList.add("fa-copy", "fa-regular");
      }
    }, 2000);
  }

  document.addEventListener("click", async (event) => {
    const copyButton = event.target.closest("[data-copy-value]");
    if (!copyButton) {
      return;
    }

    const value = copyButton.dataset.copyValue || "";
    if (!value) {
      return;
    }

    try {
      await navigator.clipboard.writeText(value);
      setCopiedState(copyButton);
        } catch (_error) {
      const targetId = copyButton.dataset.copyTarget;
      const input = targetId ? document.getElementById(targetId) : null;
      if (input && typeof input.select === "function") {
        input.focus();
        input.select();
        document.execCommand("copy");
        setCopiedState(copyButton);
      }
    }
  });
})();
