/** Update each resend button using the saved email timestamp. */
document.querySelectorAll("[data-invitation-resend]").forEach((form) => {
  const button = form.querySelector("button[type=submit]");
  const sentAt = Number(form.dataset.sentAt);
  if (!button || !sentAt) return;

  const availableAt = sentAt * 1000 + 60_000;
  let timer;

  function updateCountdown() {
    const seconds = Math.max(0, Math.ceil((availableAt - Date.now()) / 1000));
    button.disabled = seconds > 0;
    button.textContent = seconds > 0
      ? form.dataset.waitLabel.replace("{seconds}", String(seconds))
      : form.dataset.readyLabel;
    if (seconds === 0) clearInterval(timer);
  }

  updateCountdown();
  if (button.disabled) timer = setInterval(updateCountdown, 1000);
  form.addEventListener("submit", () => { button.disabled = true; });
});
