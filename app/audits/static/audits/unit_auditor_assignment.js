"use strict";

const assignmentHashPrefix = "sojacoin-unit-auditor-assignment-";

function assignmentPanel() {
  return document.querySelector("[data-unit-auditor-assignment]");
}

function assignmentText(message) {
  return typeof window.gettext === "function" ? window.gettext(message) : message;
}

function assignmentCsrfToken() {
  const input = assignmentPanel()?.querySelector('input[name="csrfmiddlewaretoken"]');
  if (input?.value) return input.value;

  const cookie = document.cookie
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith("csrftoken="));
  return cookie ? decodeURIComponent(cookie.slice("csrftoken=".length)) : "";
}

async function postAssignmentForm(url, values = {}) {
  const response = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
      "X-CSRFToken": assignmentCsrfToken(),
      Accept: "application/json",
    },
    body: new URLSearchParams(values),
  });

  let payload = {};
  try {
    payload = await response.json();
  } catch (_error) {
    // The caller uses a short fallback message if the response is not JSON.
  }
  if (!response.ok && response.status !== 202) {
    throw new Error(payload.error || assignmentText("Não foi possível concluir a designação."));
  }
  return payload;
}

function showAssignmentMessage(message, tone = "info") {
  const target = assignmentPanel()?.querySelector("[data-assignment-message]");
  if (!target) return;

  target.textContent = message;
  target.classList.remove("hidden", "text-[#536057]", "text-[#1E6B3C]", "text-[#A52B20]");
  target.classList.add(tone === "error" ? "text-[#A52B20]" : "text-[#1E6B3C]");
}

function setAssignmentBusy(button, busy) {
  button.disabled = busy;
  button.setAttribute("aria-busy", String(busy));
  button.classList.toggle("opacity-60", busy);
  button.classList.toggle("cursor-not-allowed", busy);
}

function saveAssignmentHash(attemptId, hash) {
  try {
    window.sessionStorage.setItem(`${assignmentHashPrefix}${attemptId}`, hash);
  } catch (_error) {
    // The saved server-side hash field remains available for recovery.
  }
}

function restoreAssignmentHashInputs() {
  assignmentPanel()?.querySelectorAll("[data-assignment-hash-input]").forEach((input) => {
    const attemptId = input.closest("[data-assignment-attempt]")?.dataset.assignmentAttempt;
    if (!attemptId || input.value) return;
    try {
      input.value = window.sessionStorage.getItem(`${assignmentHashPrefix}${attemptId}`) || "";
    } catch (_error) {
      // Manual entry remains available when session storage is disabled.
    }
  });
}

async function refreshAssignmentPanel(message = "", tone = "info", retryTarget = "") {
  const panel = assignmentPanel();
  if (!panel) return;

  const url = new URL(panel.dataset.refreshUrl, window.location.href);
  url.searchParams.set("fragment", "auditor-assignment");
  const response = await fetch(url.toString(), {
    credentials: "same-origin",
    headers: { Accept: "text/html", "X-Requested-With": "XMLHttpRequest" },
  });
  if (!response.ok) {
    throw new Error(assignmentText("O quadro não foi atualizado. Recarregue a página para conferir."));
  }

  const fragment = document.createElement("div");
  fragment.innerHTML = await response.text();
  const replacement = fragment.querySelector("[data-unit-auditor-assignment]");
  if (!replacement) {
    throw new Error(assignmentText("O servidor não retornou o quadro de designação."));
  }

  // Restore the candidate after a refusal if the refreshed panel still offers it.
  const selector = replacement.querySelector("[data-auditor-candidate]");
  const button = replacement.querySelector("[data-assignment-action]");
  if (retryTarget && selector && button) {
    selector.value = retryTarget;
    button.disabled = !selector.value;
  }

  panel.replaceWith(replacement);
  restoreAssignmentHashInputs();
  if (message) showAssignmentMessage(message, tone);
}

function assignmentHashKey(input) {
  return input.closest("[data-assignment-attempt]")?.dataset.assignmentAttempt || "";
}

async function confirmAssignment(confirmUrl, attemptsLeft = 15) {
  const panel = assignmentPanel();
  if (!panel) return;
  showAssignmentMessage(assignmentText("Consultando a confirmação da rede…"));

  try {
    const result = await postAssignmentForm(confirmUrl);
    if (result.status === "pending" && attemptsLeft > 0) {
      window.setTimeout(() => confirmAssignment(confirmUrl, attemptsLeft - 1), 4000);
      return;
    }
    await refreshAssignmentPanel(result.message, result.status === "needs_review" || result.status === "failed" ? "error" : "info");
  } catch (error) {
    const button = panel.querySelector("[data-assignment-confirm-url]");
    if (button) setAssignmentBusy(button, false);
    showAssignmentMessage(error.message, "error");
  }
}

async function registerAssignmentHash(input, button) {
  const hash = input.value.trim();
  const attemptId = assignmentHashKey(input);
  if (!hash) {
    showAssignmentMessage(assignmentText("Informe a hash da atividade da carteira."), "error");
    return;
  }

  saveAssignmentHash(attemptId, hash);
  setAssignmentBusy(button, true);
  showAssignmentMessage(assignmentText("Conferindo a mesma hash na rede…"));
  try {
    const result = await postAssignmentForm(button.dataset.url, {
      transaction_hash: hash,
    });
    await refreshAssignmentPanel(result.message);
    if (result.status === "submitted") {
      const confirmButton = assignmentPanel()?.querySelector("[data-assignment-confirm-url]");
      if (confirmButton) await confirmAssignment(confirmButton.dataset.assignmentConfirmUrl);
    }
  } catch (error) {
    showAssignmentMessage(`${error.message} ${assignmentText("A tentativa foi mantida para conferência.")}`, "error");
  } finally {
    setAssignmentBusy(button, false);
  }
}

async function sendAuditorAssignment(button) {
  const panel = assignmentPanel();
  const selector = panel?.querySelector("[data-auditor-candidate]");
  const target = button.dataset.target || selector?.value || "";
  if (!target) {
    showAssignmentMessage(assignmentText("Selecione uma pessoa e uma carteira verificadas."), "error");
    return;
  }
  if (!window.ethereum || typeof window.ethereum.request !== "function") {
    showAssignmentMessage(assignmentText("Abra esta página em um navegador com uma carteira EVM."), "error");
    return;
  }

  setAssignmentBusy(button, true);
  let startRequested = false;
  try {
    const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
    const ownerAddress = Array.isArray(accounts) ? accounts[0] : "";
    if (!ownerAddress) throw new Error(assignmentText("Conecte a carteira dona do contrato."));

    const chainHex = await window.ethereum.request({ method: "eth_chainId" });
    const chainId = Number.parseInt(chainHex, 16);
    const expectedChainId = Number(panel.dataset.chainId);
    if (chainId !== expectedChainId) {
      throw new Error(assignmentText("Troque a carteira para a rede BNB Smart Chain Testnet."));
    }

    showAssignmentMessage(assignmentText("Conferindo o auditor e preparando a transação…"));
    const prepared = await postAssignmentForm(panel.dataset.prepareUrl, {
      target,
      owner_address: ownerAddress,
      wallet_chain_id: String(chainId),
    });
    if (prepared.status === "already_assigned") {
      await refreshAssignmentPanel(prepared.message);
      return;
    }
    if (prepared.status === "submitted" || prepared.status === "recover") {
      await refreshAssignmentPanel(assignmentText("Já existe uma tentativa aberta. Confira a hash ou a confirmação antes de continuar."));
      return;
    }
    if (prepared.owner_address.toLowerCase() !== ownerAddress.toLowerCase()) {
      throw new Error(assignmentText("Conecte a carteira dona do contrato."));
    }

    startRequested = true;
    await postAssignmentForm(prepared.started_url);
    showAssignmentMessage(assignmentText("Confirme a designação na carteira dona."));

    let transactionHash;
    try {
      transactionHash = await window.ethereum.request({
        method: "eth_sendTransaction",
        params: [{
          from: ownerAddress,
          to: prepared.contract_address,
          data: prepared.transaction_data,
          value: "0x0",
        }],
      });
    } catch (error) {
      if (error?.code === 4001) {
        const result = await postAssignmentForm(prepared.rejected_url);
        await refreshAssignmentPanel(result.message, "error", target);
        return;
      }
      await refreshAssignmentPanel(assignmentText("Não foi possível saber se a solicitação foi enviada. Confira a atividade da carteira e recupere esta tentativa pela hash."), "error");
      return;
    }

    saveAssignmentHash(prepared.attempt_id, transactionHash);
    const registered = await postAssignmentForm(prepared.register_url, {
      transaction_hash: transactionHash,
    });
    await refreshAssignmentPanel(registered.message);
    if (registered.status === "submitted") {
      await confirmAssignment(prepared.confirm_url);
    }
  } catch (error) {
    if (!startRequested) {
      showAssignmentMessage(error.message, "error");
      return;
    }

    // The start request may have reached Django even if its response was lost.
    try {
      await refreshAssignmentPanel(error.message, "error", target);
    } catch (_refreshError) {
      showAssignmentMessage(error.message, "error");
    }
  } finally {
    setAssignmentBusy(button, false);
    if (selector) button.disabled = !selector.value;
  }
}

document.addEventListener("change", (event) => {
  if (!(event.target instanceof HTMLSelectElement)) return;
  if (!event.target.matches("[data-auditor-candidate]")) return;
  const button = assignmentPanel()?.querySelector("[data-assignment-action]");
  if (button && button.getAttribute("aria-busy") !== "true") {
    button.disabled = !event.target.value;
  }
});

document.addEventListener("click", (event) => {
  if (!(event.target instanceof Element)) return;

  const assignButton = event.target.closest("[data-assignment-action]");
  if (assignButton?.closest("[data-unit-auditor-assignment]")) {
    sendAuditorAssignment(assignButton);
    return;
  }

  const hashButton = event.target.closest("[data-assignment-hash-submit]");
  if (hashButton?.closest("[data-unit-auditor-assignment]")) {
    const input = hashButton.closest("[data-assignment-attempt]")?.querySelector("[data-assignment-hash-input]");
    if (input) registerAssignmentHash(input, hashButton);
    return;
  }

  const confirmButton = event.target.closest("[data-assignment-confirm-url]");
  if (confirmButton?.closest("[data-unit-auditor-assignment]")) {
    setAssignmentBusy(confirmButton, true);
    confirmAssignment(confirmButton.dataset.assignmentConfirmUrl);
  }
});

restoreAssignmentHashInputs();
