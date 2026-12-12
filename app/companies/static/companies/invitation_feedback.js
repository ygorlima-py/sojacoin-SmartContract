/** Dismiss the invitation success notice after the user has time to read it. */
document.querySelectorAll("[data-auto-dismiss]").forEach((notice) => {
  window.setTimeout(() => {
    notice.classList.add("opacity-0");
    window.setTimeout(() => notice.remove(), 300);
  }, 5000);
});
