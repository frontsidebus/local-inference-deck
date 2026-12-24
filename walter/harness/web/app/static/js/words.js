/* The words for the codes of the event protocol and the API. Pure. */

const NOTICES = {
  frontier_fallback: "The budget breaker answered with local coder: the frontier budget of this key is used up.",
  tools_withheld: "Some tools were not offered to the model in this run.",
  server_down: "A tool server is not reachable; its tools were left out.",
  thinking_dropped: "The model's earlier reasoning could not be sent back and was dropped.",
  rate_limited: "The gateway is rate limiting; the call is retried after a wait.",
  gateway_retry: "The gateway answered with an error or could not be reached; the call is retried a few times, with a growing wait in between.",
  worker_model_fallback: "A worker ran on a fallback model: the one the model index names was not available.",
};

const WITHHELD = {
  admin_only: "admins only",
  frontier_private: "may return private data, which does not go to a frontier model",
  frontier_hostile: "returns untrusted text, which does not go to a frontier model",
  tainted: "not offered after private or untrusted data entered the conversation",
  needs_approval: "needs an approval, and a worker has nobody to ask",
  server_down: "its server is not reachable",
  disabled_by_user: "switched off for this conversation",
  not_selected: "not switched on for this conversation",
};

const LIMITS = {
  steps: "the step limit", wall: "the time limit", tokens: "the token limit", cost: "the cost ceiling",
  tool_calls: "the tool-call limit", delegations: "the delegation limit",
};

const STATUS = {
  running: "running", completed: "completed", failed: "failed", cancelled: "stopped", limit: "stopped at a limit",
  interrupted: "interrupted", ok: "ok", error: "error", denied: "denied", timeout: "timed out",
};

const SERVER_STATES = {
  ok: "ok", down: "not reachable", unconfigured: "no credentials on this host", disabled: "disabled",
  auth_failed: "credentials refused",
};

const MODEL_REASONS = {
  not_on_key: "the gateway key does not hold this model",
  no_price: "no known price, so its cost ceiling could not be enforced",
};

const CLASSES = {
  internal: "facts about our own systems", private: "may contain users' prompts and responses",
  hostile: "text that may be written by attackers", external: "third-party content",
};

const pick = (map, code, fallback) => (Object.hasOwn(map, code) ? map[code] : fallback);

export const noticeText = (n) => pick(NOTICES, n.code, n.message || String(n.code));
export const withheldText = (reason) => pick(WITHHELD, reason, String(reason));
export const limitText = (h) =>
  (h.scope === "run" ? "A worker reached " : "The turn reached ") + pick(LIMITS, h.limit, String(h.limit)) +
  (h.max != null ? " (" + h.value + " of " + h.max + ")" : "") + ".";
export const statusText = (s) => pick(STATUS, s, String(s));
export const serverStateText = (s) => pick(SERVER_STATES, s, String(s));
export const modelReasonText = (r) => pick(MODEL_REASONS, r, String(r));
export const classText = (c) => pick(CLASSES, c, String(c));

/* chip class of a status */
export function statusClass(s) {
  if (s === "ok" || s === "completed") return "chip-st chip-ok";
  if (s === "running") return "chip-st chip-run";
  if (s === "cancelled" || s === "limit" || s === "interrupted" || s === "timeout" || s === "unconfigured" || s === "disabled") return "chip-st chip-warn";
  return "chip-st chip-bad";
}

export function fallbackText(f) {
  return "The budget breaker answered with local " + (f.model || "coder") + " instead of " + (f.from || "the frontier model") +
    ". That answer cost nothing; frontier models return when the budget does.";
}
