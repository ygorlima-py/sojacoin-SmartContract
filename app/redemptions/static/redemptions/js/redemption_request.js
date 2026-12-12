"use strict";

/** Connect MetaMask, send server-prepared requestRedemption calldata and poll confirmation. */
(() => {
  const root = document.querySelector("#redemption-request-flow");
  if (!root) return;

  const messageBox = document.querySelector("#redemption-request-message");
  const recoveryBox = document.querySelector("#redemption-request-recovery");
  const expectedWallet = (root.dataset.wallet || "").toLowerCase();
  const expectedChain = Number(root.dataset.chainId);

  function csrfToken() {
    return document.querySelector("[name=csrfmiddlewaretoken]")?.value || "";
  }

  function showMessage(text, kind = "info") {
    if (!messageBox) return;
    const tones = {
      info: "border-[#E2E5DE] bg-white text-[#344238]",
      success: "border-[#C9DFD0] bg-white text-[#1E6B3C]",
      error: "border-[#E9C5C1] bg-white text-[#A33C2E]",
    };
    messageBox.className = `mt-3 rounded-[8px] border px-3.5 py-2.5 text-[12px] ${tones[kind] || tones.info}`;
    messageBox.textContent = gettext(text);
    messageBox.classList.remove("hidden");
  }

  async function postJson(url, payload = {}) {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": csrfToken(),
        "X-Requested-With": "XMLHttpRequest",
      },
      body: JSON.stringify(payload),
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(result.error || gettext("Não foi possível concluir esta etapa."));
    }
    return result;
  }

  function attemptUrl(template, attemptId) {
    return template.replace("/0/", `/${attemptId}/`);
  }

  async function connectExpectedWallet() {
    if (!window.ethereum) {
      throw new Error(gettext("Abra este link em um navegador com MetaMask ou outra carteira EVM."));
    }
    const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
    const wallet = String(accounts?.[0] || "").toLowerCase();
    if (!wallet) {
      throw new Error(gettext("Nenhuma carteira foi conectada."));
    }
    if (wallet !== expectedWallet) {
      throw new Error(gettext("A carteira conectada não corresponde ao detentor deste resgate."));
    }

    const chainId = Number.parseInt(
      await window.ethereum.request({ method: "eth_chainId" }),
      16
    );
    if (chainId !== expectedChain) {
      throw new Error(
        interpolate(
          gettext("A carteira está na rede %(chainId)s. Troque para a rede do resgate (ID %(expected)s)."),
          { chainId, expected: expectedChain },
          true
        )
      );
    }
    return { wallet, chainId };
  }

  function renderHashRecovery(url, hash) {
    if (!recoveryBox) return;
    recoveryBox.replaceChildren();

    const form = document.createElement("form");
    
    form.className = "flex flex-wrap gap-2";
    
    const input = document.createElement("input");
    
    input.name = "transaction_hash";
    input.className = "min-w-[210px] flex-1 rounded-[7px] border border-[#D7DDD4] bg-white px-3 py-2 font-mono text-[11px] text-[#17211A]";
    input.setAttribute("aria-label", gettext("Hash da transação"));
    input.required = true;
    input.value = hash;
    
    const submit = document.createElement("button");
    
    submit.type = "submit";
    submit.className = "min-h-[40px] cursor-pointer rounded-[7px] bg-[#1E6B3C] px-4 text-[12px] font-semibold text-white";
    submit.textContent = gettext("Tentar registrar esta hash");
    form.append(input, submit);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await postJson(url, { transaction_hash: input.value.trim() });
        window.location.reload();
      } catch (error) {
        showMessage(error.message, "error");
      }
    });
    recoveryBox.appendChild(form);
  }

  async function sendPrepared(preparedTx, attemptId) {
    const startedUrl = attemptUrl(root.dataset.startTemplate, attemptId);
    const hashUrl = attemptUrl(root.dataset.hashTemplate, attemptId);
    const rejectedUrl = attemptUrl(root.dataset.rejectedTemplate, attemptId);

    const started = await postJson(startedUrl, {});
    if (!started.send_allowed) {
      showMessage(
        gettext("Esta tentativa já abriu a carteira. Informe a hash exibida ou aguarde a confirmação."),
        "error"
      );
      window.location.reload();
      return;
    }

    let txHash = "";
    try {
      txHash = await window.ethereum.request({
        method: "eth_sendTransaction",
        params: [
          {
            from: preparedTx.from,
            to: preparedTx.to,
            data: preparedTx.data,
            value: "0x0",
          },
        ],
      });
    } catch (error) {
      if (error?.code === 4001) {
        await postJson(rejectedUrl, { reason: error?.message || "" });
        showMessage(gettext("Você recusou o envio na carteira. Você pode tentar novamente quando desejar."), "info");
      } else {
        showMessage(
          gettext("A carteira não retornou uma confirmação clara. Se uma hash foi exibida, informe-a abaixo."),
          "error"
        );
        window.location.reload();
      }
      return;
    }

    try {
      await postJson(hashUrl, { transaction_hash: txHash });
      showMessage(gettext("Hash registrada. Consultando confirmação na blockchain..."), "success");
      window.location.reload();
    } catch (error) {
      showMessage(`${error.message} ${gettext("A hash retornada ficou disponível abaixo para tentar registrar novamente.")}`, "error");
      renderHashRecovery(hashUrl, txHash);
    }
  }

  document.querySelector("#submit-redemption-request")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    
    try {
      const account = await connectExpectedWallet();
      const prepared = await postJson(root.dataset.prepareUrl, {
        wallet_address: account.wallet,
        wallet_chain_id: account.chainId,
      });

      if (!prepared.send_allowed) {
        window.location.reload();
        return;
      }

      await sendPrepared(
        { from: prepared.from, to: prepared.to, data: prepared.data },
        prepared.attempt_id
      );

    } catch (error) {
      showMessage(error.message, "error");
    
    } finally {
      button.disabled = false;
    }
  });

  document.querySelector("#resume-redemption-request")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const account = await connectExpectedWallet();
      await sendPrepared(
        {
          from: account.wallet,
          to: button.dataset.to,
          data: button.dataset.data,
        },
        Number(button.dataset.attemptId)
      );
    } catch (error) {
      showMessage(error.message, "error");
    } finally {
      button.disabled = false;
    }
  });

  document.querySelectorAll(".redemption-hash-form").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await postJson(form.dataset.url, {
          transaction_hash: form.elements.transaction_hash.value.trim(),
        });
        window.location.reload();
      } catch (error) {
        showMessage(error.message, "error");
      }
    });
  });

  document.querySelectorAll(".redemption-confirm-form").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = form.querySelector("button");
      if (button) button.disabled = true;
      try {
        const result = await postJson(form.dataset.url, {});
        showMessage(result.message, result.status === "confirmed" ? "success" : "info");
        window.setTimeout(() => window.location.reload(), 1200);
      } catch (error) {
        showMessage(error.message, "error");
        if (button) button.disabled = false;
      }
    });
  });

  document.querySelectorAll("[data-copy-value]").forEach((button) => {
    button.addEventListener("click", async () => {
      const value = button.dataset.copyValue || "";
      if (!value || !navigator.clipboard?.writeText) return;
      try {
        await navigator.clipboard.writeText(value);
        const label = button.querySelector("span");
        if (label) {
          const original = label.textContent;
          label.textContent = gettext("Copiado");
          window.setTimeout(() => {
            label.textContent = original;
          }, 1800);
        }
      } catch {
        // Ignore denied clipboard permissions in restricted contexts.
      }
    });
  });
})();
