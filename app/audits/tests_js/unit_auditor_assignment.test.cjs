const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { createContext, runInContext } = require("node:vm");

const script = readFileSync(
  join(__dirname, "../static/audits/unit_auditor_assignment.js"),
  "utf8",
);
const owner = "0x" + "11".repeat(20);
const candidate = "2:3";

function button(disabled = false) {
  return {
    disabled,
    dataset: {},
    classList: { toggle() {} },
    setAttribute() {},
  };
}

function setup({ post, sendTransaction, hasReplacement = false }) {
  const action = button();
  const selector = { value: candidate };
  const replacementAction = button(true);
  const replacementSelector = { value: "" };
  const confirmButton = button(true);
  const message = { textContent: "", classList: { add() {}, remove() {} } };

  const controls = {
    "[data-assignment-action]": action,
    "[data-auditor-candidate]": selector,
    "[data-assignment-confirm-url]": confirmButton,
    "[data-assignment-message]": message,
  };
  const replacement = {
    querySelector(key) {
      if (key === "[data-assignment-action]") return replacementAction;
      if (key === "[data-auditor-candidate]") return replacementSelector;
      return controls[key] ?? null;
    },
    querySelectorAll: () => [],
  };
  const panel = {
    dataset: { chainId: "97", prepareUrl: "/prepare", refreshUrl: "/audit" },
    querySelector: (key) => controls[key] ?? null,
    querySelectorAll: () => [],
    replaceWith(next) { currentPanel = next; },
  };
  let currentPanel = panel;
  let refreshes = 0;

  const context = createContext({
    URL,
    document: {
      addEventListener() {},
      querySelector: () => currentPanel,
      createElement: () => ({ querySelector: () => hasReplacement ? replacement : null }),
    },
    window: {
      location: { href: "http://localhost/audit" },
      ethereum: {
        async request({ method }) {
          if (method === "eth_requestAccounts") return [owner];
          if (method === "eth_chainId") return "0x61";
          return sendTransaction();
        },
      },
    },
    async fetch() {
      refreshes++;
      return { ok: true, text: async () => "" };
    },
    post,
  });
  runInContext(script, context);
  runInContext("postAssignmentForm = post;", context);

  return {
    action, selector, replacementAction, replacementSelector, confirmButton, message,
    refreshCount: () => refreshes,
    send: () => context.sendAuditorAssignment(action),
    confirm: () => context.confirmAssignment("/confirm"),
    registerHash: (input, submit) => context.registerAssignmentHash(input, submit),
  };
}

test("wrong owner keeps the selected auditor and releases the same button", async () => {
  let requestCount = 0;
  const ui = setup({
    post: async (url) => {
      assert.equal(url, "/prepare");
      requestCount++;
      throw new Error("Conecte a carteira dona do contrato.");
    },
    hasReplacement: true,
  });

  await ui.send();
  assert.equal(ui.refreshCount(), 0);
  assert.equal(ui.selector.value, candidate);
  assert.equal(ui.action.disabled, false);
  assert.equal(ui.message.textContent, "Conecte a carteira dona do contrato.");

  await ui.send();
  assert.equal(requestCount, 2);
});

test("wallet refusal restores the candidate when the server closes the attempt", async () => {
  const calls = [];
  const ui = setup({
    post: async (url) => {
      calls.push(url);
      if (url === "/prepare") {
        return { status: "ready", owner_address: owner, started_url: "/started", rejected_url: "/rejected" };
      }
      return { message: "A carteira recusou a designação. Você pode tentar novamente." };
    },
    sendTransaction: async () => {
      throw Object.assign(new Error("Request declined."), { code: 4001 });
    },
    hasReplacement: true,
  });

  await ui.send();

  assert.deepEqual(calls, ["/prepare", "/started", "/rejected"]);
  assert.equal(ui.refreshCount(), 1);
  assert.equal(ui.replacementSelector.value, candidate);
  assert.equal(ui.replacementAction.disabled, false);
});

test("a failed confirmation or hash check leaves its action available", async () => {
  const ui = setup({ post: async () => { throw new Error("RPC indisponível."); } });
  const submit = button();
  const hash = "0x" + "bb".repeat(32);
  const input = { value: hash, closest: () => ({ dataset: { assignmentAttempt: "4" } }) };

  await ui.confirm();
  assert.equal(ui.confirmButton.disabled, false);
  assert.equal(ui.message.textContent, "RPC indisponível.");

  await ui.registerHash(input, submit);
  assert.equal(submit.disabled, false);
  assert.equal(input.value, hash);
  assert.match(ui.message.textContent, /RPC indisponível/);
});
