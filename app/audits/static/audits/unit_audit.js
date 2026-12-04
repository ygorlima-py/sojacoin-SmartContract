"use strict";

const auditHashStoragePrefix = "sojacoin-unit-audit-";

function auditReportPanel() {
  return document.querySelector("[data-audit-reports]");
}

function auditText(message) {
  return typeof window.gettext === "function" ? window.gettext(message) : message;
}

function auditCsrfToken() {
  const input = auditReportPanel()?.querySelector('input[name="csrfmiddlewaretoken"]');
  if (input?.value) return input.value;

  const cookie = document.cookie
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith("csrftoken="));
  return cookie ? decodeURIComponent(cookie.slice("csrftoken=".length)) : "";
}

async function postAuditForm(url, values = {}) {
  const response = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
      "X-CSRFToken": auditCsrfToken(),
      Accept: "application/json",
    },
    body: new URLSearchParams(values),
  });
  let payload = {};
  try {
    payload = await response.json();
  } catch (_error) {
    // The caller displays a translated fallback if the server did not return JSON.
  }
  if (!response.ok && response.status !== 202) {
    throw new Error(payload.error || auditText("Não foi possível enviar a auditoria."));
  }
  return payload;
}

function showAuditMessage(message, tone = "info") {
  const target = auditReportPanel()?.querySelector("[data-audit-report-message]");
  if (!target) return;
  target.textContent = message;
  target.classList.remove("hidden", "text-[#536057]", "text-[#1E6B3C]", "text-[#A52B20]");
  target.classList.add(tone === "error" ? "text-[#A52B20]" : "text-[#1E6B3C]");
}

function setAuditButtonBusy(button, busy) {
  button.disabled = busy;
  button.classList.toggle("opacity-60", busy);
  button.classList.toggle("cursor-not-allowed", busy);
}

function saveAuditHash(attemptId, hash) {
  try {
    window.sessionStorage.setItem(`${auditHashStoragePrefix}${attemptId}`, hash);
  } catch (_error) {
    // The report still stores the hash on the server when the RPC has seen it.
  }
}

function restoreAuditHashInputs() {
  auditReportPanel()?.querySelectorAll("[data-audit-hash-input]").forEach((input) => {
    const attemptId = input.closest("[data-audit-attempt]")?.dataset.auditAttempt;
    if (!attemptId || input.value) return;
    try {
      input.value = window.sessionStorage.getItem(`${auditHashStoragePrefix}${attemptId}`) || "";
    } catch (_error) {
      // The input remains available for manual recovery.
    }
  });
}

async function refreshAuditReports(message = "", tone = "info") {
  const panel = auditReportPanel();
  if (!panel) return;
  const url = new URL(panel.dataset.refreshUrl, window.location.href);
  url.searchParams.set("fragment", "audit-reports");
  const response = await fetch(url.toString(), {
    credentials: "same-origin",
    headers: { Accept: "text/html", "X-Requested-With": "XMLHttpRequest" },
  });
  if (!response.ok) throw new Error(auditText("O quadro não foi atualizado. Recarregue a página para conferir."));

  const fragment = document.createElement("div");
  fragment.innerHTML = await response.text();
  const replacement = fragment.querySelector("[data-audit-reports]");
  if (!replacement) throw new Error(auditText("O servidor não retornou o quadro de auditorias."));
  panel.replaceWith(replacement);
  restoreAuditHashInputs();
  if (message) showAuditMessage(message, tone);
}

async function confirmAuditTransaction(url, attemptsLeft = 12) {
  showAuditMessage(auditText("Consultando a confirmação da rede…"));
  try {
    const result = await postAuditForm(url);
    if (result.status === "pending" && attemptsLeft > 0) {
      window.setTimeout(() => confirmAuditTransaction(url, attemptsLeft - 1), 4000);
      return;
    }
    await refreshAuditReports(
      result.message,
      result.status === "failed" || result.status === "needs_review" ? "error" : "info",
    );
  } catch (error) {
    showAuditMessage(error.message, "error");
  }
}

async function registerAuditHash(url, attemptId, hash) {
  const normalizedHash = hash.trim();
  if (!normalizedHash) {
    showAuditMessage(auditText("Informe a hash da transação."), "error");
    return;
  }
  saveAuditHash(attemptId, normalizedHash);
  showAuditMessage(auditText("Conferindo essa mesma hash na rede…"));
  try {
    const result = await postAuditForm(url, { transaction_hash: normalizedHash });
    await refreshAuditReports(result.message || "");
    if (result.status === "submitted") {
      const confirmButton = auditReportPanel()?.querySelector(`[data-audit-confirm-url*="${attemptId}"]`);
      if (confirmButton) await confirmAuditTransaction(confirmButton.dataset.auditConfirmUrl);
    }
  } catch (error) {
    showAuditMessage(`${error.message} ${auditText("A tentativa foi preservada para conferência.")}`, "error");
  }
}

async function sendUnitAudit(button) {
  const panel = auditReportPanel();
  // The button carries the verified wallet that matches the unit's designation.
  const { auditWalletId: walletId, auditWalletAddress: expectedAddress } = button.dataset;
  if (!walletId || !expectedAddress) {
    showAuditMessage(auditText("Não foi possível enviar a auditoria."), "error");
    return;
  }
  if (!window.ethereum || typeof window.ethereum.request !== "function") {
    showAuditMessage(auditText("Abra esta página em um navegador com uma carteira EVM."), "error");
    return;
  }

  setAuditButtonBusy(button, true);
  let prepared = null;
  let walletPromptOpened = false;
  try {
    const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
    const walletAddress = Array.isArray(accounts)
      ? accounts.find((address) => address.toLowerCase() === expectedAddress.toLowerCase())
      : undefined;

    if (!walletAddress) {
      throw new Error(auditText("Conecte a carteira verificada e designada como auditora desta unidade."));
    }

    const chainHex = await window.ethereum.request({ method: "eth_chainId" });
    const chainId = Number.parseInt(chainHex, 16);
    const expectedChainId = Number(panel?.dataset.chainId);
    if (chainId !== expectedChainId) {
      throw new Error(auditText("Troque a carteira para a rede BNB Smart Chain Testnet."));
    }

    showAuditMessage(auditText("Conferindo o rascunho e preparando a transação…"));
    prepared = await postAuditForm(button.dataset.auditPrepareUrl, {
      report_id: button.dataset.auditReportId,
      user_wallet_id: walletId,
      wallet_address: walletAddress,
      wallet_chain_id: String(chainId),
    });
    if (prepared.status === "submitted" || prepared.status === "recover") {
      await refreshAuditReports(
        auditText("Já existe uma tentativa. Consulte a confirmação ou recupere a hash antes de iniciar outro envio."),
      );
      return;
    }
    if (prepared.auditor_address.toLowerCase() !== walletAddress.toLowerCase()) {
      throw new Error(auditText("A carteira conectada não corresponde à carteira auditora."));
    }

    await postAuditForm(prepared.started_url);
    walletPromptOpened = true;
    const transactionHash = await window.ethereum.request({
      method: "eth_sendTransaction",
      params: [{
        from: walletAddress,
        to: prepared.contract_address,
        data: prepared.transaction_data,
        value: "0x0",
      }],
    });
    if (!transactionHash) throw new Error(auditText("A carteira não retornou a hash da transação."));

    saveAuditHash(prepared.attempt_id, transactionHash);
    showAuditMessage(auditText("Transação enviada. Conferindo a confirmação…"));
    const result = await postAuditForm(prepared.register_url, { transaction_hash: transactionHash });
    await refreshAuditReports(result.message || "");
    if (result.status === "submitted") {
      const confirmButton = auditReportPanel()?.querySelector(`[data-audit-confirm-url*="${prepared.attempt_id}"]`);
      if (confirmButton) await confirmAuditTransaction(confirmButton.dataset.auditConfirmUrl);
    }
  } catch (error) {
    if (walletPromptOpened && error?.code === 4001 && prepared?.rejected_url) {
      try {
        const result = await postAuditForm(prepared.rejected_url);
        await refreshAuditReports(result.message, "error");
      } catch (rejectionError) {
        showAuditMessage(rejectionError.message, "error");
      }
    } else {
      showAuditMessage(error.message || auditText("Não foi possível enviar a auditoria."), "error");
    }
  } finally {
    setAuditButtonBusy(button, false);
  }
}

document.addEventListener("click", (event) => {
  const prepareButton = event.target.closest("[data-audit-prepare-url]");
  if (prepareButton) {
    event.preventDefault();
    sendUnitAudit(prepareButton);
    return;
  }

  const confirmButton = event.target.closest("[data-audit-confirm-url]");
  if (confirmButton) {
    event.preventDefault();
    confirmAuditTransaction(confirmButton.dataset.auditConfirmUrl);
    return;
  }

  const hashButton = event.target.closest("[data-audit-hash-url]");
  if (hashButton) {
    event.preventDefault();
    const attempt = hashButton.closest("[data-audit-attempt]");
    const storedHash = hashButton.dataset.auditHashValue
      || attempt?.querySelector("[data-audit-hash-input]")?.value
      || "";
    registerAuditHash(hashButton.dataset.auditHashUrl, attempt?.dataset.auditAttempt, storedHash);
  }
});
