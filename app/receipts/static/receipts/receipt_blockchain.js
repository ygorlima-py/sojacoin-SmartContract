"use strict";

/**
 * Drive the receipt workflow with the user's injected wallet provider.
 *
 * The browser receives only server-encoded calldata. Django persists an
 * immutable attempt before the wallet prompt and validates every returned hash
 * against the selected network, receiving wallet, contract, and saved payload.
 */
(() => {
  const root = document.getElementById("receipt-blockchain");
  if (!root) return;

  const message = document.getElementById("receipt-blockchain-message");
  const networkSelect = document.getElementById(root.dataset.networkSelect || "");
  const csrfToken = root.querySelector("[name=csrfmiddlewaretoken]")?.value || "";
  const provider = window.ethereum;
  let preparedCall = null;

  function showMessage(text, tone = "info") {
    if (!message) return;
    const tones = {
      info: "border-[#DCE4DC] bg-[#F7F9F6] text-[#46564A]",
      success: "border-[#CFE2D3] bg-[#F4F8F4] text-[#1E6B3C]",
      warning: "border-[#F0D6A4] bg-[#FFF9EA] text-[#76530E]",
      error: "border-[#E8C5C0] bg-[#FFF6F4] text-[#A33C2E]",
    };
    message.className = `rounded-[7px] border px-3 py-2 text-[12px] ${tones[tone] || tones.info}`;
    message.textContent = gettext(text);
  }

  function attemptUrl(attemptId, action) {
    return `${root.dataset.attemptUrlPrefix}${attemptId}/${action}/`;
  }

  async function post(url, values = {}) {
    const body = new URLSearchParams();
    for (const [key, value] of Object.entries(values)) body.set(key, String(value));
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "X-CSRFToken": csrfToken,
        Accept: "application/json",
      },
      body,
    });
    let result;
    try {
      result = await response.json();
    } catch (_error) {
      throw new Error(
        response.status === 403
          ? gettext("Seu usuário não tem autorização para operar este recebimento.")
          : gettext("O servidor não retornou uma resposta válida. Atualize a página e tente novamente."),
      );
    }
    if (!response.ok) throw new Error(result.error || gettext("Não foi possível concluir esta ação."));
    return result;
  }

  function selectedNetwork() {
    if (networkSelect) {
      const option = networkSelect.selectedOptions[0];

      if (!option || !networkSelect.value) throw new Error(gettext("Selecione uma rede disponível."));

      return { id: networkSelect.value, chainId: Number(option.dataset.chainId) };
    }

    const id = root.dataset.pinnedNetworkId;
    const chainId = root.dataset.pinnedChainId;

    if (!id || !chainId) throw new Error(gettext("A operação não tem uma rede selecionada."));

    return { id, chainId: Number(chainId) };
  }

  async function connectReceivingWallet(expectedChainId) {
    if (!provider || typeof provider.request !== "function") {
      throw new Error(gettext("Abra esta página em um navegador com uma carteira EVM, como a MetaMask."));
    }

    const accounts = await provider.request({ method: "eth_requestAccounts" });
    const sender = Array.isArray(accounts) ? accounts[0] : "";

    if (!sender) throw new Error(gettext("A carteira não retornou uma conta conectada."));

    const chainIdHex = await provider.request({ method: "eth_chainId" });
    const actualChainId = Number.parseInt(chainIdHex, 16);

    if (actualChainId !== expectedChainId) {
      throw new Error(interpolate(
        gettext("A MetaMask está na rede %(chainId)s. Troque para a rede do processo (ID %(expected)s)."),
        { chainId: actualChainId, expected: expectedChainId },
        true,
      ));
    }
    return sender.toLowerCase();
  }

  function createRecoveryForm(attemptId, value = "") {
    let form = root.querySelector(`[data-receipt-hash-form="${attemptId}"]`);

    if (form) {
      const input = form.querySelector("[name=transaction_hash]");
      if (input && value) input.value = value;
      return form;
    }

    const currentCard = root.querySelector("[data-receipt-action-area]");

    if (!currentCard) return null;

    form = document.createElement("form");
    form.dataset.receiptHashForm = String(attemptId);
    form.className = "mt-2 flex w-full flex-col gap-2 sm:w-[300px]";

    const label = document.createElement("label");

    label.className = "text-[10px] font-medium text-[#657268]";
    label.htmlFor = `receipt-hash-${attemptId}`;
    label.textContent = gettext("Hash retornada pela carteira");

    const input = document.createElement("input");

    input.id = label.htmlFor;
    input.name = "transaction_hash";
    input.inputMode = "text";
    input.autocomplete = "off";
    input.placeholder = "0x…";
    input.required = true;
    input.value = value;
    input.className = "h-[40px] w-full rounded-[7px] border border-[#D7DDD4] px-3 font-mono text-[10px] outline-none focus:border-[#1E6B3C]";

    const submit = document.createElement("button");

    submit.type = "submit";
    submit.className = "inline-flex min-h-[40px] items-center justify-center gap-2 rounded-[7px] border border-[#C7D9CB] bg-white px-4 text-[11px] font-semibold text-[#1E6B3C] hover:bg-[#F4F8F4]";
    submit.textContent = gettext("Conferir hash");

    form.append(label, input, submit);

    currentCard.append(form);

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      registerHash(form);
    });
    return form;
  }

  function cachedHash(attemptId) {
    try {
      return window.sessionStorage.getItem(`sojacoin:receipt-attempt:${attemptId}`) || "";
    } catch (_error) {
      return "";
    }
  }

  /**
   * Connects the receiving wallet and asks the server to prepare the receipt
   * transaction. The transaction is not broadcast until the user chooses the
   * separate send action.
   *
   * @param {HTMLButtonElement} button Preparation button that initiated the flow.
   * @returns {Promise<void>}
   */
  async function prepareReceiptTransaction(button) {
    button.disabled = true;
    try {
      // Selected blockchain network and its expected chain ID.
      const network = selectedNetwork();

      // Wallet address authorized to submit this receipt transaction.
      const sender = await connectReceivingWallet(network.chainId);

      // Server-validated transaction data and persisted attempt details.
      const prepared = await post(root.dataset.prepareUrl, {
        network_id: network.id,
        sender_address: sender,
      });

      if (prepared.status === "submitted") {
        showMessage(gettext("Esta transação já foi enviada. Consulte a confirmação existente."), "warning");
        window.location.reload();
        return;
      }
      if (prepared.status === "recover") {
        button.hidden = true;
        createRecoveryForm(prepared.attempt_id, cachedHash(prepared.attempt_id));
        showMessage(gettext("O envio ficou incerto. Informe a hash retornada pela carteira para recuperar esta tentativa; ela não será enviada novamente."), "warning");
        return;
      }
      if (Number(prepared.chain_id) !== network.chainId) {
        throw new Error(gettext("A rede mudou entre a preparação e a abertura da carteira. Atualize a página."));
      }

      // Keep the prepared request in memory for the separate wallet-send step.
      preparedCall = {
        attemptId: prepared.attempt_id,
        chainId: Number(prepared.chain_id),
        sender,
        transaction: prepared,
      };

      // Reveal the send/cancel choices after a successful preparation.
      const panel = root.querySelector("[data-receipt-prepared-panel]");
      if (!panel) throw new Error(gettext("Não foi possível mostrar as opções de envio. Atualize a página."));
      panel.hidden = false;
      button.hidden = true;

      // Hide the old-attempt cancellation control; the new panel owns this attempt.
      const existingCancelButton = root.querySelector("[data-receipt-cancel-existing]");
      
      if (existingCancelButton) existingCancelButton.hidden = true;
      if (networkSelect) networkSelect.disabled = true;
      showMessage(gettext("A transação está preparada, mas ainda não foi enviada à blockchain."), "warning");

    // Show wallet, network, or server validation errors in the page status area.
    } catch (error) {
      showMessage(error.message || gettext("Não foi possível preparar o registro."), "error");
    } finally {
      // Re-enable the button if it remains visible after the attempt.
      button.disabled = false;
    }
  }

  async function verifyPreparedWallet() {
    if (!provider || typeof provider.request !== "function") {
      throw new Error(gettext("Abra esta página em um navegador com uma carteira EVM, como a MetaMask."));
    }

    const accounts = await provider.request({ method: "eth_accounts" });
    const sender = Array.isArray(accounts) ? accounts[0] : "";

    if (!sender || sender.toLowerCase() !== preparedCall.sender) {
      throw new Error(gettext("A carteira conectada mudou. Conecte novamente a carteira usada na preparação."));
    }

    const chainIdHex = await provider.request({ method: "eth_chainId" });
    const actualChainId = Number.parseInt(chainIdHex, 16);

    if (actualChainId !== preparedCall.chainId) {
      throw new Error(interpolate(
        gettext("A MetaMask está na rede %(chainId)s. Troque para a rede do processo (ID %(expected)s)."),
        { chainId: actualChainId, expected: preparedCall.chainId },
        true,
      ));
    }
  }

  async function sendPreparedReceiptTransaction(button) {
    if (!preparedCall) return;

    const cancelButton = root.querySelector("button[data-receipt-cancel]");
    button.disabled = true;

    if (cancelButton) cancelButton.disabled = true;
    let submissionStarted = false;

    try {
      await verifyPreparedWallet();
      await post(attemptUrl(preparedCall.attemptId, "started"), {
        sender_address: preparedCall.sender,
      });

      submissionStarted = true;
      const preparedPanel = root.querySelector("[data-receipt-prepared-panel]");

      if (preparedPanel) preparedPanel.hidden = true;

      let transactionHash;

      try {
        transactionHash = await provider.request({
          method: "eth_sendTransaction",
          params: [
            {
              from: preparedCall.sender,
              to: preparedCall.transaction.contract_address,
              data: preparedCall.transaction.transaction_data,
              value: "0x0",
            },
          ],
        });

      } catch (error) {
        if (error && Number(error.code) === 4001) {
          await post(attemptUrl(preparedCall.attemptId, "rejected"));

          showMessage(gettext("A carteira recusou a solicitação. Você pode tentar o registro novamente."), "warning");
          window.location.reload();

          return;
        }

        button.hidden = true;

        createRecoveryForm(preparedCall.attemptId, cachedHash(preparedCall.attemptId));

        showMessage(gettext("A carteira não informou se transmitiu a transação. Não envie outra: recupere esta tentativa usando a hash, se ela aparecer na carteira."), "warning");
        return;
      }

      try {
        window.sessionStorage.setItem(`sojacoin:receipt-attempt:${preparedCall.attemptId}`, transactionHash);
      } catch (_error) {
        // The hash remains visible to the operator and can be copied manually.
      }
      const registered = await post(attemptUrl(preparedCall.attemptId, "hash"), {
        transaction_hash: transactionHash,
      });
      
      if (registered.status === "pending") {
        button.hidden = true;
        const form = createRecoveryForm(preparedCall.attemptId, transactionHash);
        form?.scrollIntoView({ behavior: "smooth", block: "center" });
        showMessage(registered.message || gettext("O RPC ainda não encontrou a hash. A tentativa foi preservada para nova conferência."), "warning");
        return;
      }

      try {
        window.sessionStorage.removeItem(`sojacoin:receipt-attempt:${preparedCall.attemptId}`);
      } catch (_error) {
        // Session storage is optional; the database record is authoritative.
      }

      preparedCall = null;
      showMessage(gettext("Hash conferida. A rede ainda precisa confirmar a transação."), "success");
      window.location.reload();

    } catch (error) {
      if (submissionStarted) {
        button.hidden = true;
        const attemptId = preparedCall.attemptId;
        createRecoveryForm(attemptId, cachedHash(attemptId));
        showMessage(gettext("O servidor não confirmou a etapa de envio. Não envie outra: atualize a página e confira o estado da tentativa."), "warning");
        return;
      }
      
      showMessage(error.message || gettext("Não foi possível preparar o registro."), "error");
    } finally {
      button.disabled = false;
      if (cancelButton) cancelButton.disabled = false;
    }
  }

  async function cancelPreparedReceiptTransaction(button) {
    const attemptId = preparedCall?.attemptId || button.dataset.receiptCancelExisting;
    if (!attemptId) return;
    const broadcastButton = root.querySelector("button[data-receipt-broadcast]");
    button.disabled = true;
    if (broadcastButton) broadcastButton.disabled = true;
    try {
      await post(attemptUrl(attemptId, "cancel"));
      preparedCall = null;
      const panel = root.querySelector("[data-receipt-prepared-panel]");
      if (panel) panel.hidden = true;
      showMessage(gettext("Envio cancelado antes de abrir a carteira."), "warning");
      window.location.reload();
    } catch (error) {
      showMessage(error.message || gettext("Não foi possível cancelar o envio."), "error");
    } finally {
      button.disabled = false;
      if (broadcastButton) broadcastButton.disabled = false;
    }
  }

  async function registerHash(form) {
    const attemptId = form.dataset.receiptHashForm;
    const input = form.querySelector("[name=transaction_hash]");
    const button = form.querySelector("button[type=submit]");
    if (!input || !button) return;
    button.disabled = true;
    try {
      const result = await post(attemptUrl(attemptId, "hash"), {
        transaction_hash: input.value.trim(),
      });
      if (result.status === "pending") {
        showMessage(result.message || gettext("O RPC ainda não encontrou esta hash. Tente novamente com a mesma hash."), "warning");
        return;
      }
      try {
        window.sessionStorage.removeItem(`sojacoin:receipt-attempt:${attemptId}`);
      } catch (_error) {
        // Session storage is optional; the database record is authoritative.
      }
      showMessage(gettext("Hash conferida. A rede ainda precisa confirmar a transação."), "success");
      window.location.reload();
    } catch (error) {
      showMessage(error.message || "Não foi possível conferir esta hash.", "error");
    } finally {
      button.disabled = false;
    }
  }

  async function checkConfirmation(button) {
    const attemptId = button.dataset.receiptConfirm;
    button.disabled = true;
    try {
      const result = await post(attemptUrl(attemptId, "confirm"));
      if (result.status === "pending") {
        showMessage(gettext("A rede ainda não confirmou o recebimento. Consulte novamente depois."), "warning");
        return;
      }
      if (result.status === "failed") {
        showMessage(gettext("A transação foi revertida. Você pode tentar o registro novamente."), "error");
        window.location.reload();
        return;
      }
      if (result.status === "needs_review") {
        showMessage(
          gettext("A transação exige conferência: os dados confirmados diferem do esperado. O recebimento foi bloqueado."),
          "error",
        );
        window.location.reload();
        return;
      }
      showMessage(
        result.deposit_id
          ? interpolate(
          gettext("Recebimento confirmado. ID na rede: %(depositId)s."),
              { depositId: result.deposit_id },
              true,
            )
          : gettext("Recebimento confirmado na blockchain."),
        "success",
      );
      window.location.reload();
    } catch (error) {
      showMessage(error.message || gettext("Não foi possível consultar a confirmação."), "error");
    } finally {
      button.disabled = false;
    }
  }

  root.querySelectorAll("button[data-receipt-send]").forEach((button) => {
    button.addEventListener("click", () => prepareReceiptTransaction(button));
  });

  root.querySelectorAll("button[data-receipt-broadcast]").forEach((button) => {
    button.addEventListener("click", () => sendPreparedReceiptTransaction(button));
  });

  root.querySelectorAll("button[data-receipt-cancel]").forEach((button) => {
    button.addEventListener("click", () => cancelPreparedReceiptTransaction(button));
  });

  root.querySelectorAll("button[data-receipt-cancel-existing]").forEach((button) => {
    button.addEventListener("click", () => cancelPreparedReceiptTransaction(button));
  });

  root.querySelectorAll("button[data-receipt-confirm]").forEach((button) => {
    button.addEventListener("click", () => checkConfirmation(button));
  });

  root.querySelectorAll("form[data-receipt-hash-form]").forEach((form) => {
    const attemptId = form.dataset.receiptHashForm;
    const hashInput = form.querySelector("[name=transaction_hash]");

    if (hashInput && !hashInput.value) hashInput.value = cachedHash(attemptId);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      registerHash(form);
    });
  });
})();
