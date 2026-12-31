/* The words for the codes of the event protocol and the API. Pure. */

const NOTICES = {
  frontier_fallback: "The budget breaker answered with a local model: the frontier budget of this key is used up.",
  tools_withheld: "Some tools were not offered to the model in this run.",
  server_down: "A tool server is not reachable; its tools were left out.",
  thinking_dropped: "The model's earlier reasoning could not be sent back and was dropped.",
  rate_limited: "The gateway is rate limiting; the call is retried after a wait.",
  gateway_retry: "The gateway answered with an error or could not be reached; the call is retried a few times, with a growing wait in between.",
  worker_model_fallback: "A worker runs on another model than the first choice for its task.",
  model_down: "A model was skipped; the turn continues on another one.",
  swarm_partial: "The swarm ended before every planned run had run.",
  upload_head_only: "An attached file is too long to go into the prompt whole; the model can read the rest with the file tools.",
  file_refused: "A file was not written: a file limit was reached.",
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
  frontier_confidential: "may return local-only data, which never goes to a frontier model",
  trusted_input_only: "returns text from outside, which this model may not read; choose another model to use it",
  log_reader_only: "read by the log reader only; ask about these logs in a chat on a local model such as coder",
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
  down: "switched off or not answering",
};

/* ---------- version 2: selection, waiting, swarms, files ---------- */

/* why the model a run asked for was passed over: "<model> <these words>" */
const SELECT_WHY = {
  ok: "is available",
  not_tried: "was not needed",
  excluded: "did not answer",
  wrong_role: "cannot take this role",
  not_on_key: "is not on the gateway key",
  no_price: "has no known price",
  missing_capability: "lacks a capability this task needs",
  taint_blocks_frontier: "is a frontier model, and this run holds data that stays local",
  trusted_input_only: "may not read text from outside",
  held: "is switched off by an admin",
  breaker_open: "is not answering",
  half_open_busy: "is being tried again by another run",
  busy: "was busy",
};

const SELECT_REASONS = {
  first_choice: "the first choice for this task",
  user_choice: "the model of this conversation",
  spill_busy: "the first choice was busy, so a less loaded model was chosen",
  fallback_down: "the first choice is off or not answering",
  fallback_unavailable: "the first choice is not available here",
  fallback_capability: "the first choice lacks a capability this task needs",
  fallback_taint: "the first choice is a frontier model, and this run holds data that stays local",
  fallback_trusted_input: "the first choice may not read text from outside",
  failover: "the model stopped answering, so the run moved on",
  none: "no model is available",
};

/* the why that stands for a reason when the record names no candidate */
const REASON_WHY = {
  spill_busy: "busy", fallback_down: "breaker_open", fallback_unavailable: "not_on_key",
  fallback_capability: "missing_capability", fallback_taint: "taint_blocks_frontier",
  fallback_trusted_input: "trusted_input_only", failover: "breaker_open",
};

const SELECT_VERDICTS = { chosen: "chosen", skipped: "passed over", not_tried: "not tried" };

const FAILOVER_REASONS = {
  not_answering: "is not answering", breaker_open: "is not answering", held: "is switched off by an admin",
};

const WAITING = {
  worker_slot: "waiting for a free worker slot",
  model_slot: "waiting for the model",
  retry: "the model is not answering; trying again",
  hold: "the model is switched off by an admin; trying it again",
};

const MODEL_STATES = { up: "up", down: "down", probing: "being tried again" };

const HOLDS = {
  down: "Off until I switch it back on",
  probe: "Off, but try it every 5 minutes",
};

const PATTERNS = {
  fanout: "fan-out", map: "one worker per item", panel: "panel", refine: "draft and critique", pipeline: "pipeline",
};

const PHASES = {
  spawn: "members at work", collect: "collecting the reports", vote: "counting the verdicts", revise: "revising the draft",
};

const STOP_REASONS = {
  done: "every planned run has reported",
  approved: "the critic approved the draft",
  no_change: "the draft no longer changed",
  round_limit: "the round limit was reached",
  member_failed: "a member failed, and the next one needed its report",
  limit: "a limit of the turn was reached",
  cancelled: "stopped",
};

const VERDICTS = { approve: "approve", reject: "reject", abstain: "abstain" };

const QUORUMS = { majority: "more than half approve", unanimous: "everyone approves", any: "at least one approves" };

const SWARM_REASONS = {
  no_model: "no model is available for its members",
  invalid: "the model index changed and this team no longer fits it",
  local_root_only: "this team reads sources that stay on the deck",
};

const RULES = {
  not_offered: "the tool was not offered to this run",
  admin_only: "admins only",
  frontier: "its result does not go to a frontier model",
  trusted_input: "this model may not read text from outside",
  tainted: "not after private or untrusted data entered the conversation",
  exfiltration: "the arguments could carry data out of the conversation",
  egress: "the address is not allowed",
  policy: "the tool's policy",
  needs_approval: "needs an approval",
  none: "no rule applied",
  limit: "a limit was reached",
  invalid_arguments: "the arguments were not valid",
  model_unavailable: "no model is available for it",
  denied: "denied",
  internal: "the check failed, so the call was denied",
};

const INLINE = {
  full: "given to the model in full",
  head: "too long for the prompt: it holds the beginning, and the model can read the rest with the file tools",
  none: "not given to the model; it can read it with the file tools",
};

const ORIGINS = { upload: "uploaded", artifact: "written by a run" };

const ERRORS = {
  swarm_unavailable: "this team cannot run right now",
  files_disabled: "files are switched off",
  unsupported_file: "this kind of file is not accepted",
  bad_file_name: "this file name is not accepted",
  too_many_files: "the conversation holds as many files as it may",
  file_quota: "your file storage is full",
  bad_team: "this team is not valid",
  too_many_teams: "you have as many teams as you may",
};

const CLASSES = {
  internal: "facts about our own systems", private: "may contain users' prompts and responses",
  hostile: "text that may be written by attackers", external: "third-party content",
  confidential: "local-only",
};

const pick = (map, code, fallback) => (Object.hasOwn(map, code) ? map[code] : fallback);

/* The notices whose message says which model or which files: the words say what happened, the event's message
   who and why (busy, held by an admin, not answering: one code stands for all of them, so the words name no
   cause). The journal keeps no message, so the words have to stand alone too. */
const SAYS_WHICH = new Set(["frontier_fallback", "model_down", "worker_model_fallback", "upload_head_only"]);

export function noticeText(n) {
  if (!Object.hasOwn(NOTICES, n.code)) return n.message || String(n.code);
  return NOTICES[n.code] + (SAYS_WHICH.has(n.code) && n.message ? " (" + String(n.message) + ")" : "");
}
export const withheldText = (reason) => pick(WITHHELD, reason, String(reason));
export const limitText = (h) =>
  (h.scope === "run" ? "A worker reached " : "The turn reached ") + pick(LIMITS, h.limit, String(h.limit)) +
  (h.max != null ? " (" + h.value + " of " + h.max + ")" : "") + ".";
export const statusText = (s) => pick(STATUS, s, String(s));
export const serverStateText = (s) => pick(SERVER_STATES, s, String(s));
export const modelReasonText = (r) => pick(MODEL_REASONS, r, String(r));
export const classText = (c) => pick(CLASSES, c, String(c));

/* What follows "2 of 3 done" when a run of a team did not complete: ", 1 stopped", ", 1 failed" or both.
   A run that was stopped, failed or reached a limit ended, and is not done. */
export function endedText(stopped, failed) {
  const n = (v) => (Number.isSafeInteger(v) && v > 0 ? v : 0);
  return (n(stopped) ? ", " + n(stopped) + " stopped" : "") + (n(failed) ? ", " + n(failed) + " not completed" : "");
}

export const selectWhyText = (why) => pick(SELECT_WHY, why, String(why));
export const selectReasonText = (reason) => pick(SELECT_REASONS, reason, String(reason));
export const selectVerdictText = (v) => pick(SELECT_VERDICTS, v, String(v));
export const failoverText = (e) => String(e.from) + " " + pick(FAILOVER_REASONS, e.reason, "is not answering") + "; the run continues on " + String(e.to);
export const modelStateText = (s) => pick(MODEL_STATES, s, String(s));
export const holdText = (kind) => pick(HOLDS, kind, String(kind));
export const patternText = (p) => pick(PATTERNS, p, String(p));
export const phaseText = (p) => pick(PHASES, p, String(p));
export const stopReasonText = (r) => (r == null ? "" : pick(STOP_REASONS, r, String(r)));
/* Why a swarm ended, as a clause after `verb`: "ended because the critic approved the draft". A stop is no
   "because": it is what happened. */
export const stoppedText = (verb, r) => (r === "cancelled" ? "stopped before it was done" : verb + " because " + stopReasonText(r));
export const verdictText = (v) => pick(VERDICTS, v, String(v));
export const quorumText = (q) => pick(QUORUMS, q, String(q));
export const swarmReasonText = (r) => pick(SWARM_REASONS, r, String(r));
export const ruleText = (r) => pick(RULES, r, String(r));
export const inlineText = (m) => pick(INLINE, m, String(m));
export const originText = (o) => pick(ORIGINS, o, String(o));
/* the server's own message when it sent one: it says which team, file or limit */
export const errorText = (code, message = null) => message || pick(ERRORS, code, String(code));

/* Why a run is not on the model it asked for, as one phrase that names that model ("coder-fast was busy",
   "coder-fast is not answering"); "" when it is, or when nothing was recorded (a version 1 run). */
export function selectionText(selection) {
  if (!selection || typeof selection !== "object") return "";
  const { requested, chosen, reason } = selection;
  if (chosen == null) return pick(SELECT_REASONS, "none", "");
  if (requested == null || requested === chosen) return "";
  let why = pick(REASON_WHY, reason, null);
  if (reason !== "spill_busy" && reason !== "failover") {
    // the record's own line about the model that was asked for says it more exactly (held, wrong_role, ...)
    const first = (Array.isArray(selection.candidates) ? selection.candidates : []).find((c) => c && c.model === requested);
    if (first && first.verdict === "skipped" && Object.hasOwn(SELECT_WHY, first.why)) why = first.why;
  }
  return why ? String(requested) + " " + SELECT_WHY[why] : pick(SELECT_REASONS, reason, String(reason));
}

/* What a run waits for, from run.waiting: {waiting_for, model, position, wait_ms}. */
export function waitingText(w) {
  if (!w) return "";
  const model = w.model == null ? null : String(w.model);
  const ahead = typeof w.position === "number" && w.position > 0 ? " (" + w.position + " ahead)" : "";
  if (w.waiting_for === "worker_slot") return "waiting for a free worker slot" + (model ? " on " + model : "") + ahead;
  if (w.waiting_for === "model_slot") return "waiting for " + (model || "the model") + ahead;
  if (w.waiting_for === "retry" || w.waiting_for === "hold") {
    const s = typeof w.wait_ms === "number" && w.wait_ms >= 0 ? Math.max(1, Math.round(w.wait_ms / 1000)) : null;
    return (model || "the model") + (w.waiting_for === "hold" ? " is switched off by an admin; trying it again" : " is not answering; trying again") + (s == null ? "" : " in " + s + " s");
  }
  return pick(WAITING, w.waiting_for, String(w.waiting_for));
}

/* The header pill for models that are off: reduce.modelsOff(catalogue) -> "coder-fast is off; workers use coder". */
export function modelsOffText(off) {
  const list = Array.isArray(off) ? off : [];
  if (!list.length) return "";
  const names = list.map((m) => String(m.id));
  const said = names.length === 1 ? names[0] + " is off"
    : names.slice(0, -1).join(", ") + " and " + names[names.length - 1] + " are off";
  const instead = [...new Set(list.map((m) => m.instead).filter((id) => id != null && !names.includes(String(id))))];
  return said + (instead.length ? "; workers use " + instead.join(" and ") : "");
}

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
