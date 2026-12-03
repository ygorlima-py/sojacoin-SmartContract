/** Connect and verify the invited member's wallet from the dashboard prompt. */
(() => {
  document.body.addEventListener("click", async (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;

    const button = target.closest("[data-wallet-onboarding-connect]");
    const panel = button?.closest("[data-wallet-onboarding]");
    if (!button || !panel) return;

    const message = panel.querySelector("[data-wallet-onboarding-message]");
    const completionForm = panel.querySelector("[data-wallet-onboarding-complete]");
    const csrfInput = completionForm?.querySelector('input[name="csrfmiddlewaretoken"]');
    const provider = window.ethereum;
    const requestedChainId = Number(panel.dataset.chainId);

    const showMessage = (text, isError = false) => {
      if (!message) return;
      message.textContent = text;
      message.classList.toggle("text-[#A33C2E]", isError);
      message.classList.toggle("text-[#1E6B3C]", !isError);
    };

    const postJson = async (url, payload) => {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfInput.value,
        },
        body: JSON.stringify(payload),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(result.error || panel.dataset.errorFallback);
      }
      return result;
    };

    const encodeMessage = (value) => {
      const bytes = new TextEncoder().encode(value);
      return `0x${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
    };

    if (!provider || typeof provider.request !== "function") {
      showMessage(panel.dataset.errorNoProvider, true);
      return;
    }
    if (!csrfInput || !completionForm || !requestedChainId) {
      showMessage(panel.dataset.errorFallback, true);
      return;
    }

    button.disabled = true;
    try {
      showMessage(panel.dataset.messageConnect);
      const accounts = await provider.request({ method: "eth_requestAccounts" });
      const address = Array.isArray(accounts) ? accounts[0] : "";
      if (!address) throw new Error(panel.dataset.errorNoAccount);

      const chainHex = await provider.request({ method: "eth_chainId" });
      const currentChainId = Number.parseInt(chainHex, 16);
      if (currentChainId !== requestedChainId) {
        throw new Error(panel.dataset.errorNetwork);
      }

      showMessage(panel.dataset.messagePrepare);
      const challenge = await postJson(panel.dataset.challengeUrl, {
        address,
        chain_id: requestedChainId,
      });

      showMessage(panel.dataset.messageSign);
      const signature = await provider.request({
        method: "personal_sign",
        params: [encodeMessage(challenge.message), challenge.address],
      });

      showMessage(panel.dataset.messageVerify);
      await postJson(panel.dataset.verifyUrl, {
        challenge_id: challenge.challenge_id,
        signature,
      });

      completionForm.querySelector('input[name="challenge_id"]').value =
        challenge.challenge_id;
      completionForm.requestSubmit();
    } catch (error) {
      const text = error?.code === 4001
        ? panel.dataset.errorRefused
        : (error?.message || panel.dataset.errorFallback);
      showMessage(text, true);
    } finally {
      button.disabled = false;
    }
  });
})();
