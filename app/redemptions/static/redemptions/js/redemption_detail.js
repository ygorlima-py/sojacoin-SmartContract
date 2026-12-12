/**
 * Clipboard copy feedback, settlement weight preview and operator MetaMask
 * authorization/completion flows on the redemption detail page.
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

  function initOperatorPanel(panel, options = {}) {
    if (!panel) {
      return null;
    }

    const actionKind = panel.dataset.actionKind || "";
    const expectedChainId = Number(panel.dataset.expectedChainId || "0");
    const csrfToken = panel.dataset.csrfToken || "";
    const prepareUrl = panel.dataset.prepareUrl || "";
    const startedTemplate = panel.dataset.startedTemplate || "";
    const rejectedTemplate = panel.dataset.rejectedTemplate || "";
    const hashTemplate = panel.dataset.hashTemplate || "";
    const confirmTemplate = panel.dataset.confirmTemplate || "";

    const submitButton = panel.querySelector("[data-operator-submit]");
    const feedbackBox = panel.querySelector("[data-operator-feedback]");
    const recoveryBox = panel.querySelector("[data-operator-recovery]");
    const manualHashInput =
      panel.querySelector("[data-operator-hash-input]") ||
      panel.querySelector("#operator-manual-tx-hash");
    const saveHashButton = panel.querySelector("[data-operator-save-hash]");
    const completeForm = document.getElementById("redemption-complete-form");

    let activeAttemptId = panel.dataset.attemptId ? Number(panel.dataset.attemptId) : null;
    let pollTimer = null;

    function endpointFor(template, attemptId) {
      return template.replace("/0/", `/${attemptId}/`);
    }

    function showFeedback(message, tone) {
      if (!feedbackBox) {
        return;
      }
      feedbackBox.classList.remove(
        "hidden",
        "border-[#E2E5DE]",
        "bg-[#F8FAF8]",
        "text-[#465349]",
        "border-[#EED2CE]",
        "bg-[#FFF5F4]",
        "text-[#A33C2E]",
        "border-[#CBD6CC]",
        "bg-[#F5F9F5]",
        "text-[#1E6B3C]"
      );
      if (tone === "error") {
        feedbackBox.classList.add("border-[#EED2CE]", "bg-[#FFF5F4]", "text-[#A33C2E]");
      } else if (tone === "success") {
        feedbackBox.classList.add("border-[#CBD6CC]", "bg-[#F5F9F5]", "text-[#1E6B3C]");
      } else {
        feedbackBox.classList.add("border-[#E2E5DE]", "bg-[#F8FAF8]", "text-[#465349]");
      }
      feedbackBox.textContent = message;
    }

    function setBusy(busy) {
      if (submitButton) {
        submitButton.disabled = busy;
      }
      if (saveHashButton) {
        saveHashButton.disabled = busy;
      }
    }

    async function postJson(url, payload) {
      const response = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
        },
        body: JSON.stringify(payload || {}),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(data.error || "Não foi possível processar a solicitação.");
      }
      return data;
    }

    async function postFormData(url, formData) {
      const response = await fetch(url, {
        method: "POST",
        headers: {
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
        },
        body: formData,
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(data.error || "Não foi possível preparar a conclusão.");
      }
      return data;
    }

    async function ensureMetaMaskAccount() {
      if (!window.ethereum || typeof window.ethereum.request !== "function") {
        throw new Error("MetaMask não detectada no navegador.");
      }
      const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
      if (!Array.isArray(accounts) || !accounts.length) {
        throw new Error("Nenhuma conta conectada na MetaMask.");
      }
      const hexChainId = await window.ethereum.request({ method: "eth_chainId" });
      const walletChainId = Number.parseInt(String(hexChainId), 16);
      if (expectedChainId && walletChainId !== expectedChainId) {
        try {
          await window.ethereum.request({
            method: "wallet_switchEthereumChain",
            params: [{ chainId: `0x${expectedChainId.toString(16)}` }],
          });
        } catch (_switchError) {
          throw new Error(`Selecione a rede correta (Chain ID ${expectedChainId}) na MetaMask.`);
        }
      }
      const updatedChainHex = await window.ethereum.request({ method: "eth_chainId" });
      return {
        walletAddress: accounts[0],
        walletChainId: Number.parseInt(String(updatedChainHex), 16),
      };
    }

    async function pollConfirmation(attemptId) {
      if (pollTimer) {
        window.clearTimeout(pollTimer);
      }
      try {
        const result = await postJson(endpointFor(confirmTemplate, attemptId), {});
        if (result.status === "confirmed") {
          showFeedback(result.message || "Operação confirmada na blockchain.", "success");
          window.setTimeout(() => window.location.reload(), 900);
          return;
        }
        if (result.status === "failed" || result.status === "review") {
          showFeedback(result.message || "A transação foi encerrada.", "error");
          setBusy(false);
          return;
        }
        showFeedback(result.message || "Aguardando confirmação na blockchain...", "info");
        pollTimer = window.setTimeout(() => pollConfirmation(attemptId), 3000);
      } catch (error) {
        showFeedback(error.message, "error");
        setBusy(false);
      }
    }

    async function submitWithMetaMask() {
      setBusy(true);
      try {
        showFeedback("Conectando carteira MetaMask...", "info");
        const { walletAddress, walletChainId } = await ensureMetaMaskAccount();

        showFeedback("Validando regras no contrato e preparando transação...", "info");
        let prepared;
        if (actionKind === "complete" && completeForm) {
          const formData = new FormData(completeForm);
          formData.set("wallet_address", walletAddress);
          formData.set("wallet_chain_id", String(walletChainId));
          prepared = await postFormData(prepareUrl, formData);
        } else {
          const extraBody = typeof options.extraPrepareBody === "function" ? options.extraPrepareBody() : {};
          prepared = await postJson(prepareUrl, {
            wallet_address: walletAddress,
            wallet_chain_id: walletChainId,
            ...extraBody,
          });
        }

        activeAttemptId = prepared.attempt_id;
        if (!prepared.send_allowed) {
          if (recoveryBox) {
            recoveryBox.classList.remove("hidden");
          }
          showFeedback(
            "Já existe uma tentativa iniciada. Cole a hash da transação ou aguarde a confirmação.",
            "info"
          );
          setBusy(false);
          return;
        }

        const started = await postJson(endpointFor(startedTemplate, activeAttemptId), {});
        if (!started.send_allowed) {
          if (recoveryBox) {
            recoveryBox.classList.remove("hidden");
          }
          showFeedback("O envio já foi iniciado anteriormente.", "info");
          setBusy(false);
          return;
        }

        showFeedback("Confirme a assinatura na janela da MetaMask...", "info");
        let txHash;
        try {
          txHash = await window.ethereum.request({
            method: "eth_sendTransaction",
            params: [
              {
                from: prepared.from,
                to: prepared.to,
                data: prepared.data,
              },
            ],
          });
        } catch (walletError) {
          await postJson(endpointFor(rejectedTemplate, activeAttemptId), {
            reason: walletError && walletError.message ? walletError.message : "",
          }).catch(() => {});
          throw new Error("Assinatura cancelada na carteira MetaMask.");
        }

        showFeedback("Registrando hash da transação e aguardando bloco...", "info");
        await postJson(endpointFor(hashTemplate, activeAttemptId), {
          transaction_hash: txHash,
        });
        await pollConfirmation(activeAttemptId);
      } catch (error) {
        showFeedback(error.message, "error");
        setBusy(false);
      }
    }

    if (submitButton && !options.deferSubmitClick) {
      submitButton.addEventListener("click", submitWithMetaMask);
    }

    if (saveHashButton && manualHashInput) {
      saveHashButton.addEventListener("click", async () => {
        if (!activeAttemptId) {
          showFeedback("Nenhuma tentativa preparada para vincular hash.", "error");
          return;
        }
        const txHash = (manualHashInput.value || "").trim();
        if (!txHash) {
          showFeedback("Informe a hash da transação enviada pela MetaMask.", "error");
          return;
        }
        setBusy(true);
        try {
          await postJson(endpointFor(hashTemplate, activeAttemptId), {
            transaction_hash: txHash,
          });
          await pollConfirmation(activeAttemptId);
        } catch (error) {
          showFeedback(error.message, "error");
          setBusy(false);
        }
      });
    }

    const initialStatus = panel.dataset.attemptStatus || "";
    if (activeAttemptId && initialStatus === "submitted") {
      setBusy(true);
      showFeedback("Transação enviada. Verificando confirmação na blockchain...", "info");
      pollConfirmation(activeAttemptId);
    } else if (activeAttemptId && initialStatus === "prepared" && recoveryBox) {
      recoveryBox.classList.remove("hidden");
    }

    return { submitWithMetaMask };
  }

  const panel = document.getElementById("redemption-operator-panel");
  if (panel) {
    initOperatorPanel(panel);
  }

  function initCancelModalPanel(cancelPanel, cancelModal) {
    if (!cancelPanel) return;
    const reasonInput = cancelModal ? cancelModal.querySelector("[data-cancel-reason-input]") : null;
    const reasonError = cancelModal ? cancelModal.querySelector("[data-cancel-reason-error]") : null;
    const cancelController = initOperatorPanel(cancelPanel, {
      deferSubmitClick: true,
      extraPrepareBody: () => ({
        cancel_reason: reasonInput ? reasonInput.value.trim() : "",
      }),
    });
    const openModalBtn = cancelPanel.querySelector("[data-cancel-open-modal]");
    const confirmSignBtn = cancelModal ? cancelModal.querySelector("[data-cancel-confirm-sign]") : null;
    const closeButtons = cancelModal ? cancelModal.querySelectorAll("[data-cancel-close-modal]") : [];

    function closeCancelModal() {
      if (!cancelModal) return;
      cancelModal.classList.add("hidden");
      cancelModal.classList.remove("flex");
      if (openModalBtn) openModalBtn.focus();
    }

    function openCancelModal() {
      if (!cancelModal) {
        cancelController?.submitWithMetaMask();
        return;
      }
      if (reasonError) reasonError.classList.add("hidden");
      cancelModal.classList.remove("hidden");
      cancelModal.classList.add("flex");
      if (reasonInput) {
        reasonInput.focus();
      } else if (confirmSignBtn) {
        confirmSignBtn.focus();
      }
    }

    if (openModalBtn) {
      openModalBtn.addEventListener("click", openCancelModal);
    }
    if (reasonInput) {
      reasonInput.addEventListener("input", () => {
        if (reasonError && reasonInput.value.trim()) {
          reasonError.classList.add("hidden");
        }
      });
    }
    closeButtons.forEach((btn) => btn.addEventListener("click", closeCancelModal));
    if (cancelModal) {
      cancelModal.addEventListener("click", (event) => {
        if (event.target === cancelModal) closeCancelModal();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !cancelModal.classList.contains("hidden")) {
          closeCancelModal();
        }
      });
    }
    if (confirmSignBtn) {
      confirmSignBtn.addEventListener("click", () => {
        const reason = reasonInput ? reasonInput.value.trim() : "";
        if (reasonInput && !reason) {
          if (reasonError) {
            reasonError.textContent = "Informe o motivo do cancelamento antes de assinar.";
            reasonError.classList.remove("hidden");
          }
          reasonInput.focus();
          return;
        }
        if (reasonError) reasonError.classList.add("hidden");
        closeCancelModal();
        cancelController?.submitWithMetaMask();
      });
    }
  }

  initCancelModalPanel(
    document.getElementById("redemption-cancel-panel"),
    document.getElementById("cancel-request-modal")
  );
  initCancelModalPanel(
    document.getElementById("redemption-cancel-authorized-panel"),
    document.getElementById("cancel-authorized-modal")
  );

  if (!panel) {
    return;
  }

  const actionKind = panel.dataset.actionKind || "";
  const csrfToken = panel.dataset.csrfToken || "";
  const completeForm = document.getElementById("redemption-complete-form");

  function formatSjc(minimalUnits, decimals) {
    const scale = 10 ** decimals;
    return (minimalUnits / scale).toFixed(2);
  }

  function bindCompletePreview() {
    if (actionKind !== "complete" || !completeForm) {
      return;
    }
    const weightInput = completeForm.querySelector("[name='delivered_weight_kg']");
    const burnNode = completeForm.querySelector("[data-preview-burn]");
    const returnNode = completeForm.querySelector("[data-preview-return]");
    const requestedSjc = Number(panel.dataset.requestedSjc || "0");
    const decimals = Number(panel.dataset.tokenDecimals || "6");
    const maxWeightKg = Number(panel.dataset.maxWeightKg || "0");

    if (!weightInput || !burnNode || !returnNode || !requestedSjc) {
      return;
    }

    const updatePreview = () => {
      const raw = Number(weightInput.value || "0");
      if (!Number.isFinite(raw) || raw < 1 || raw > maxWeightKg) {
        burnNode.textContent = "—";
        returnNode.textContent = "—";
        return;
      }
      const kg = Math.trunc(raw);
      const massMg = kg * 1_000_000;
      const burnedUnits = Math.min(requestedSjc, Math.ceil(massMg / 60));
      const returnedUnits = Math.max(0, requestedSjc - burnedUnits);
      burnNode.textContent = `${formatSjc(burnedUnits, decimals)} SJC`;
      returnNode.textContent = `${formatSjc(returnedUnits, decimals)} SJC`;
    };

    weightInput.addEventListener("input", updatePreview);
    updatePreview();
  }

  function bindCompleteOcr() {
    if (actionKind !== "complete" || !completeForm) {
      return;
    }
    const ocrUrl = completeForm.dataset.ocrUrl || "";
    if (!ocrUrl || !csrfToken) {
      return;
    }

    function setupDocumentOcr(documentType, fileField, fieldNames) {
      const fileInput = completeForm.elements.namedItem(fileField);
      const feedback = completeForm.querySelector(`[data-redemption-ocr="${documentType}"]`);
      if (!fileInput || !feedback) {
        return;
      }

      const fields = fieldNames.map((name) => completeForm.elements.namedItem(name)).filter(Boolean);
      let activeRequest;

      fileInput.addEventListener("change", async () => {
        activeRequest?.abort();
        feedback.textContent = "";
        const file = fileInput.files && fileInput.files[0];
        if (!file) {
          return;
        }

        const controller = new AbortController();
        activeRequest = controller;
        const originalValues = new Map(fields.map((field) => [field, field.value]));
        const body = new FormData();
        body.append("pdf", file);
        body.append("document_type", documentType);
        feedback.textContent = feedback.dataset.reading || "";

        try {
          const response = await fetch(ocrUrl, {
            method: "POST",
            headers: {
              Accept: "application/json",
              "X-CSRFToken": csrfToken,
            },
            body,
            signal: controller.signal,
          });
          const data = await response.json().catch(() => ({}));
          if (controller.signal.aborted) {
            return;
          }
          if (!response.ok) {
            feedback.textContent = data?.error || feedback.dataset.error || "";
            return;
          }

          let changed = false;
          for (const [field, originalValue] of originalValues) {
            if (field.value !== originalValue) {
              continue;
            }
            const rawValue = data[field.name];
            if (rawValue === null || rawValue === undefined || rawValue === "") {
              continue;
            }
            const formatted = String(rawValue);
            if (formatted === originalValue) {
              continue;
            }
            field.value = formatted;
            field.dispatchEvent(new Event("input", { bubbles: true }));
            changed = true;
          }
          feedback.textContent = changed
            ? feedback.dataset.complete || ""
            : feedback.dataset.unchanged || "";
        } catch {
          if (!controller.signal.aborted) {
            feedback.textContent = feedback.dataset.error || "";
          }
        } finally {
          if (activeRequest === controller) {
            activeRequest = undefined;
          }
        }
      });
    }

    setupDocumentOcr("redemption_return_invoice", "return_tax_invoice_pdf", [
      "return_tax_invoice_key",
      "delivered_weight_kg",
    ]);
    setupDocumentOcr("redemption_weighing_ticket", "outbound_weighing_ticket_pdf", [
      "delivered_weight_kg",
    ]);
  }

  bindCompletePreview();
  bindCompleteOcr();
})();
