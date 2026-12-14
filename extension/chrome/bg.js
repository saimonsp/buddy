// Encaminha os alertas do content script para o agente Buddy (http://127.0.0.1:8000/alert).
const api = globalThis.browser || globalThis.chrome;
const AGENT_KEYS = ["http://127.0.0.1:8000/ping", "http://localhost:8000/ping"];
const AGENT_ALERT = "http://127.0.0.1:8000/alert";
// Se o agente tiver token (agent/.buddy_token), cole aqui o mesmo valor.
// Vazio = sem token (aceito enquanto o agente estiver sem token configurado).
const BUDDY_TOKEN = "";

async function pickAgent() {
  for (const url of AGENT_KEYS) {
    try {
      const r = await fetch(url, { method: "GET", signal: AbortSignal.timeout(2000) });
      if (r.ok || r.status === 404) return url.replace("/ping", "/alert");
    } catch (_) {}
  }
  return null;
}

api.runtime.onMessage.addListener((msg) => {
  if (!msg || msg.type !== "buddy-alert") return;
  (async () => {
    const url = await pickAgent();
    if (!url) return; // agente fora do ar; nem tenta enquanto nao existir
    try {
      const headers = { "Content-Type": "application/json" };
      if (BUDDY_TOKEN) headers.Authorization = "Bearer " + BUDDY_TOKEN;
      await fetch(url, {
        method: "POST",
        headers,
        body: JSON.stringify({ k: msg.kind || "done", tool: msg.tool || "claude", src: "web" }),
        signal: AbortSignal.timeout(2000),
      });
    } catch (_) {}
  })();
});
