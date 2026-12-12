"use strict";

/** Keep the operator-facing proposal flow small and preserve uncertain hashes. */
(() => {
    const proposalForm = document.querySelector("#participant-proposal-form");
    const messageBox = document.querySelector("#participant-action-message");
    const linkForm = document.querySelector("#participant-link-form");
    const linkResult = document.querySelector("#participant-link-result");

    function csrfToken() {
        return document.querySelector("[name=csrfmiddlewaretoken]")?.value || "";
    }

    function showMessage(message, kind = "info") {
        if (!messageBox) return;
        const colors = {
            info: "border-[#E2E5DE] bg-[#FAFBF9] text-[#344238]",
            success: "border-[#CBE0CE] bg-[#F2F8F4] text-[#1E6B3C]",
            error: "border-[#EED2CE] bg-[#FDF2F0] text-[#A33C2E]",
        };
        messageBox.className = `rounded-[10px] border px-4 py-3 text-[12.5px] leading-5 ${colors[kind] || colors.info}`;
        messageBox.textContent = gettext(message);
        messageBox.classList.remove("hidden");
    }

    async function postJson(url, data = {}) {
        const response = await fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken(),
                "X-Requested-With": "XMLHttpRequest",
            },
            body: JSON.stringify(data),
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.error || gettext("A solicitação não pôde ser concluída."));
        return result;
    }

    function attemptUrl(template, attemptId) {
        return template.replace("/0/", `/${attemptId}/`);
    }

    function addHashRecovery(container, url, hash) {
        const form = document.createElement("form");
        form.className = "mt-3 flex flex-wrap gap-2";
        const input = document.createElement("input");
        input.name = "transaction_hash";
        input.className = "min-w-[230px] flex-1 rounded-[7px] border border-[#D7DDD4] px-3 py-2 font-mono text-[10px]";
        input.setAttribute("aria-label", gettext("Hash da transação"));
        input.required = true;
        const submit = document.createElement("button");
        submit.className = "min-h-[36px] rounded-[7px] bg-[#1E6B3C] px-3 text-[11px] font-semibold text-white";
        submit.textContent = gettext("Tentar registrar esta hash");
        form.append(input, submit);
        form.elements.transaction_hash.value = hash;
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            try {
                await postJson(url, { transaction_hash: form.elements.transaction_hash.value.trim() });
                window.location.reload();
            } catch (error) {
                showMessage(error.message, "error");
            }
        });
        container.appendChild(form);
    }

    async function connectWallet(expectedChainId, expectedAddress = "") {
        if (!window.ethereum) throw new Error(gettext("Não encontrei uma carteira Web3 neste navegador."));
        const accounts = await window.ethereum.request({ method: "eth_requestAccounts" });
        const address = String(accounts?.[0] || "").toLowerCase();
        if (!address) throw new Error(gettext("Nenhuma carteira foi conectada."));
        if (expectedAddress && address !== expectedAddress.toLowerCase()) {
            throw new Error(gettext("Conecte a carteira dona da SojaCoin usada nesta tentativa."));
        }
        const chainId = Number.parseInt(await window.ethereum.request({ method: "eth_chainId" }), 16);
        if (chainId !== Number(expectedChainId)) {
            throw new Error(interpolate(
                gettext("A carteira está na rede %(chainId)s. Selecione a rede %(expected)s."),
                { chainId, expected: expectedChainId },
                true,
            ));
        }
        return { address, chainId };
    }

    async function sendPreparedTransaction(prepared, endpoints, container) {
        const started = await postJson(endpoints.started, {});
        if (!started.send_allowed) {
            showMessage(gettext("Esta solicitação da carteira já foi aberta. Se o navegador perdeu a resposta, informe a hash na mesma tentativa."), "info");
            window.location.reload();
            return;
        }
        let transactionHash = "";
        try {
            transactionHash = await window.ethereum.request({
                method: "eth_sendTransaction",
                params: [{
                    from: prepared.from,
                    to: prepared.to,
                    data: prepared.data,
                    value: "0x0",
                }],
            });
        } catch (error) {
            if (error?.code === 4001) {
                await postJson(endpoints.rejected, {});
                showMessage(gettext("A solicitação foi recusada na carteira. Você pode tentar novamente."), "info");
            } else {
                showMessage(gettext("Não recebi uma resposta definitiva da carteira. Não envie outra transação; se ela mostrou uma hash, informe a mesma hash abaixo."), "error");
                window.location.reload();
            }
            return;
        }

        try {
            await postJson(endpoints.hash, { transaction_hash: transactionHash });
            showMessage(gettext("Hash registrada. A rede ainda precisa confirmar a transação."), "success");
            window.location.reload();
        } catch (error) {
            showMessage(`${error.message} ${gettext("A hash retornada foi preservada aqui para você tentar registrá-la na mesma tentativa.")}`, "error");
            addHashRecovery(container, endpoints.hash, transactionHash);
        }
    }

    proposalForm?.addEventListener("submit", async (event) => {
        event.preventDefault();
        const button = proposalForm.querySelector("button[type=submit]");
        const networkSelect = proposalForm.querySelector("select[name=network_id]");
        const selected = networkSelect?.selectedOptions?.[0];
        if (!selected) return showMessage(gettext("Escolha uma rede que tenha SojaCoin ativa."), "error");
        if (button) button.disabled = true;
        try {
            const wallet = await connectWallet(Number(selected.dataset.chainId));
            const prepared = await postJson(proposalForm.dataset.prepareUrl, {
                network_id: networkSelect.value,
                owner_address: wallet.address,
                wallet_chain_id: wallet.chainId,
            });
            if (!prepared.send_allowed) {
                showMessage(gettext("Já existe uma tentativa aberta. Atualize a página e use a ação dessa tentativa para continuar ou informar a hash."), "info");
                window.location.reload();
                return;
            }
            const endpoints = {
                started: attemptUrl(proposalForm.dataset.startTemplate, prepared.attempt_id),
                hash: attemptUrl(proposalForm.dataset.hashTemplate, prepared.attempt_id),
                rejected: attemptUrl(proposalForm.dataset.rejectedTemplate, prepared.attempt_id),
            };
            await sendPreparedTransaction(prepared, endpoints, proposalForm);
        } catch (error) {
            showMessage(error.message, "error");
        } finally {
            if (button) button.disabled = false;
        }
    });

    document.querySelectorAll(".participant-resume-proposal").forEach((button) => {
        button.addEventListener("click", async () => {
            button.disabled = true;
            try {
                const wallet = await connectWallet(Number(button.dataset.chainId), button.dataset.sender);
                const prepared = {
                    from: wallet.address,
                    to: button.dataset.to,
                    data: button.dataset.data,
                };
                await sendPreparedTransaction(
                    prepared,
                    {
                        started: button.dataset.startUrl,
                        hash: button.dataset.hashUrl,
                        rejected: button.dataset.rejectedUrl,
                    },
                    button.parentElement,
                );
            } catch (error) {
                showMessage(error.message, "error");
            } finally {
                button.disabled = false;
            }
        });
    });

    document.querySelectorAll(".participant-hash-form").forEach((form) => {
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            try {
                await postJson(form.dataset.url, { transaction_hash: form.elements.transaction_hash.value.trim() });
                window.location.reload();
            } catch (error) {
                showMessage(error.message, "error");
            }
        });
    });

    document.querySelectorAll(".participant-confirm-form").forEach((form) => {
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            const button = form.querySelector("button");
            if (button) button.disabled = true;
            try {
                const result = await postJson(form.dataset.url, {});
                showMessage(result.message, result.status === "proposal_confirmed" ? "success" : "info");
                window.setTimeout(() => window.location.reload(), 1200);
            } catch (error) {
                showMessage(error.message, "error");
                if (button) button.disabled = false;
            }
        });
    });

    linkForm?.addEventListener("submit", async (event) => {
        event.preventDefault();
        const button = linkForm.querySelector("button");
        const emailInput = linkForm.elements.email;
        if (button) button.disabled = true;
        try {
            const result = await postJson(linkForm.dataset.sendUrl, {
                email: emailInput.value.trim(),
            });
            linkResult.replaceChildren();
            const label = document.createElement("p");
            label.className = "inline-flex items-center gap-1.5 font-semibold text-[#1E6B3C]";
            const okIcon = document.createElement("i");
            okIcon.className = "fa-solid fa-circle-check text-[12px]";
            okIcon.setAttribute("aria-hidden", "true");
            label.append(okIcon, document.createTextNode(` ${result.message}`));
            linkResult.append(label);
            if (result.email) {
                const recipient = document.createElement("p");
                recipient.className = "mt-1 break-all text-[12px] font-medium text-[#17211A]";
                recipient.textContent = result.email;
                linkResult.append(recipient);
            }
            linkResult.classList.remove("hidden");
            document.querySelector("#participant-active-link")?.classList.add("hidden");
            const buttonIcon = button.querySelector("i");
            if (buttonIcon) {
                button.replaceChildren(buttonIcon);
                const resendLabel = gettext("Reenviar link de aceite por e-mail");
                button.append(document.createTextNode(` ${resendLabel}`));
            } else {
                button.textContent = gettext("Reenviar link de aceite por e-mail");
            }
        } catch (error) {
            showMessage(error.message, "error");
        } finally {
            if (button) button.disabled = false;
        }
    });

    document.querySelectorAll("[data-copy-value]").forEach((button) => {
        button.addEventListener("click", async () => {
            const value = button.dataset.copyValue;
            if (!value || !navigator.clipboard?.writeText) return;
            try {
                await navigator.clipboard.writeText(value);
                const label = button.querySelector("span");
                const icon = button.querySelector("i");
                const originalLabel = label ? label.textContent : button.textContent;
                if (label) label.textContent = gettext("Copiado");
                if (icon) icon.className = "fa-solid fa-check text-[10px] text-[#1E6B3C]";
                window.setTimeout(() => {
                    if (label) label.textContent = originalLabel;
                    if (icon) icon.className = "fa-regular fa-copy text-[10px]";
                }, 1800);
            } catch {
                // Ignore clipboard permission denials in restricted contexts.
            }
        });
    });
})();
