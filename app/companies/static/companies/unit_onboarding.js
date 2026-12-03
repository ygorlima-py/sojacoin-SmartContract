/**
 * Manage focus and navigation for the HTMX unit-registration prompt.
 *
 * The server decides whether the prompt is available and records its dismissal.
 * This file handles only browser behavior after HTMX swaps the prompt.
 */
(() => {
  const modalId = "unit-blockchain-onboarding";
  const slotId = "unit-blockchain-onboarding-slot";
  const registrationId = "unit-blockchain-registration";
  const mainElement = document.querySelector("main");

  /** Lock the page scroll while the modal is open. */
  function lockPageScroll() {
    if (!mainElement || mainElement.dataset.onboardingPreviousOverflow !== undefined) {
      return;
    }

    mainElement.dataset.onboardingPreviousOverflow = mainElement.style.overflow;
    mainElement.style.overflow = "hidden";
  }

  /** Restore the page scroll after the modal has been removed. */
  function restorePageScroll() {
    if (!mainElement || mainElement.dataset.onboardingPreviousOverflow === undefined) {
      return;
    }

    mainElement.style.overflow = mainElement.dataset.onboardingPreviousOverflow;
    delete mainElement.dataset.onboardingPreviousOverflow;
  }

  /** Focus the registration controls after the user chooses to continue. */
  function continueToRegistration() {
    const registration = document.getElementById(registrationId);
    if (!registration) {
      return;
    }

    registration.scrollIntoView({ behavior: "smooth", block: "center" });
    const firstControl = registration.querySelector(
      "[data-unit-prepare], select, input:not([type='hidden'])",
    );
    (firstControl || registration).focus({ preventScroll: true });
  }

  document.body.addEventListener("htmx:afterSwap", (event) => {
    const targetId = event.detail.target?.id;

    if (targetId === slotId && document.getElementById(modalId)) {
      lockPageScroll();
      document.querySelector("[data-unit-onboarding-proceed]")?.focus();
    }

    if (targetId === modalId && !document.getElementById(modalId)) {
      restorePageScroll();
    }
  });

  document.body.addEventListener("unitBlockchainOnboardingContinue", () => {
    continueToRegistration();
  });

  document.addEventListener("keydown", (event) => {
    const modal = document.getElementById(modalId);
    if (!modal) {
      return;
    }

    if (event.key === "Escape") {
      event.preventDefault();
      modal.querySelector("[data-unit-onboarding-close]")?.click();
      return;
    }

    if (event.key !== "Tab") {
      return;
    }

    const focusableElements = Array.from(
      modal.querySelectorAll("button:not(:disabled), a[href], input:not(:disabled)"),
    );
    if (focusableElements.length === 0) {
      return;
    }

    const firstElement = focusableElements[0];
    const lastElement = focusableElements[focusableElements.length - 1];

    if (event.shiftKey && document.activeElement === firstElement) {
      event.preventDefault();
      lastElement.focus();
    } else if (!event.shiftKey && document.activeElement === lastElement) {
      event.preventDefault();
      firstElement.focus();
    }
  });
})();
