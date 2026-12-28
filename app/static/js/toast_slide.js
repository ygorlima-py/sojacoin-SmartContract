/** Auto-dismiss sliding toast notifications by sliding them out to the right. */
document.querySelectorAll("[data-slide-dismiss]").forEach((toast) => {
  let dismissed = false;

  const dismissToast = () => {
    if (dismissed) {
      return;
    }
    dismissed = true;
    toast.classList.remove("translate-x-0", "opacity-100");
    toast.classList.add("translate-x-[120%]", "opacity-0");
    window.setTimeout(() => toast.remove(), 500);
  };

  const closeBtn = toast.querySelector("[data-slide-dismiss-close]");
  if (closeBtn) {
    closeBtn.addEventListener("click", dismissToast);
  }

  window.setTimeout(dismissToast, 4500);
});
