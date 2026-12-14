// Detecta o fim de resposta do Claude/ChatGPT e avisa o agente Buddy.
//
// Máquina de estados por tick de 500ms:
//   - "ocupado": botão de stop presente OU botão de send desabilitado
//   - durante ocupação, observa crescimento do texto da conversa (resposta nova)
//   - ao sair de ocupado após >= 4s com crescimento, dispara alerta "done"
//
// Só avisa se a aba não estiver em foco (você mandou a pergunta e foi fazer outra
// coisa) - de frente pro chat o próprio browser já mostra o resultado.

const NOTIFY_ONLY_WHEN_TAB_HIDDEN = true;
const MIN_BUSY_MS = 4000;
const GROWTH_CHARS = 50;
const DEDUPE_MS = 10000;
const TICK_MS = 500;
const extApi = globalThis.browser || globalThis.chrome;

const SITES = {
  "claude.ai": "claude",
  "chat.openai.com": "chatgpt",
  "chatgpt.com": "chatgpt",
};

// seletores que indicam geração em andamento (um acerto basta)
const BUSY_SELECTORS = [
  '[aria-label*="stop" i][role="button"]',
  'button[data-testid="stop-button"]',
  'button[data-testid="stop"]',
  ".result-streaming",
].join(",");

// botão de envio: enquanto gera, ou desaparece (vira stop) ou fica desabilitado
const SEND_SELECTORS = [
  'button[data-testid="send-button"]',
  'button[aria-label="Send message"]',
  'button[aria-label*="send" i][type="submit"]',
].join(",");

const tool = SITES[location.hostname];
if (tool) {
  let busySince = 0;
  let lastLen = convoLength();
  let seenGrowth = false;
  let lastFired = 0;

  setInterval(tick, TICK_MS);

  function convoLength() {
    const main =
      document.querySelector("main") ||
      document.querySelector("#thread") ||
      document.body;
    return (main.textContent || "").length;
  }

  function isBusy() {
    if (document.querySelector(BUSY_SELECTORS)) return true;
    const send = document.querySelector(SEND_SELECTORS);
    return !!send && (send.disabled || send.getAttribute("aria-disabled") === "true");
  }

  function tick() {
    const now = Date.now();
    const busy = isBusy();
    const len = convoLength();
    if (len > lastLen + GROWTH_CHARS) seenGrowth = true;
    if (busy) {
      if (!busySince) busySince = now;
    } else {
      if (busySince && now - busySince >= MIN_BUSY_MS && seenGrowth) maybeFire(now);
      busySince = 0;
      seenGrowth = false;
    }
    lastLen = len;
  }

  function maybeFire(now) {
    if (NOTIFY_ONLY_WHEN_TAB_HIDDEN && !document.hidden) return;
    if (now - lastFired < DEDUPE_MS) return;
    lastFired = now;
    extApi.runtime.sendMessage({ type: "buddy-alert", kind: "done", tool });
  }
}
