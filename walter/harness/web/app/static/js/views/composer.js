/* The composer: mode switch, model picker, web toggle, onboarded-server toggles, the text, send and stop.
   It holds no configuration of its own: `set()` shows what the chat view says, and a change is reported
   through onConfig, which answers by calling `set()` again (with the old values when the server refused). */

import { button, checkbox, el, fill, on, setHidden, setText } from "../dom.js";
import { modelsFor, onboardedServers, pickModel } from "../state.js";
import { modelReasonText, serverStateText } from "../words.js";

export const TEXT_CHARS = 32000;      // contracts.LIMITS USER_TEXT_CHARS
export const TEXT_BYTES = 49152;      // contracts.LIMITS USER_TEXT_BYTES
const MODES = [["single", "Single", "one model runs the whole loop with tools"],
               ["orchestrator", "Orchestrator", "a model plans and delegates tasks to workers"]];

/* Why a text may not be sent, or null */
export function textProblem(text) {
  if (!text.trim()) return "empty";
  if (text.length > TEXT_CHARS) return "The message is longer than " + TEXT_CHARS.toLocaleString("en-US") + " characters.";
  if (new TextEncoder().encode(text).length > TEXT_BYTES) return "The message is larger than 48 KiB.";
  return null;
}

/* A closed select shows one line and cuts what does not fit, so an option's text is kept short: at most
   OPTION_CHARS characters for the models of the model index, which is what the picker holds in a window 360 px
   wide (app.css gives it the whole row there; measured: 336 px, of which 42 are padding and arrow, at up to
   7.2 px a character). The price is input/output per Mtok; PRICE_HINT, the select's title, says so. */
export const OPTION_CHARS = 40;
const PRICE_HINT = "Prices: input/output, in US dollars per million tokens (Mtok).";

const price = (m) => (m.price ? " · $" + m.price.input_per_mtok + "/$" + m.price.output_per_mtok + " per Mtok" : "");

/* The text of a model's option. An unavailable model says so instead of its price (its title says why). */
export function optionText(m) {
  return (m.label || m.id) + (m.available ? price(m) : " — unavailable");
}

/* handlers: onSend(text) -> Promise<bool> (true: sent, clear the box), onStop(), onConfig({mode?, model?, options?}) */
export function createComposer({ onSend, onStop, onConfig }) {
  let state = { catalogue: null, config: null, running: false, stopping: false, locked: false, error: "" };
  let sending = false;
  let modelKey = null, serverKey = null;

  const modeButtons = MODES.map(([value, label, title]) =>
    on(el("button", { type: "button", class: "seg", role: "radio", "data-mode": value, title, text: label }), "click", () => {
      if (!state.config || state.config.mode === value) return;
      onConfig({ mode: value, model: pickModel(state.catalogue, value, state.config.model) });
    }));
  const modes = el("div", { class: "segs", role: "radiogroup", "aria-label": "Mode" }, modeButtons);

  const model = on(el("select", { "aria-label": "Model", title: PRICE_HINT }), "change", () => onConfig({ model: model.value }));
  const web = checkbox("Web", true, (checked) => onConfig({ options: { ...state.config.options, web: checked } }));
  const servers = el("span", { class: "comp-servers" });
  const tasks = el("p", { class: "note comp-tasks", hidden: true });

  const text = el("textarea", { class: "comp-text", rows: "3", "aria-label": "Message", placeholder: "Ask something. Enter sends, Shift+Enter starts a new line.", spellcheck: "true", maxlength: String(TEXT_CHARS + 1000) });
  const sendBtn = button("Send", () => submit(), { class: "btn btn-go" });
  const stopBtn = button("Stop", () => onStop(), { class: "btn btn-stop", hidden: true });
  const status = el("p", { class: "note comp-note", role: "status", "aria-live": "polite" });

  const node = el("div", { class: "composer" },
    el("div", { class: "comp-bar" }, modes, el("label", { class: "comp-model" }, el("span", { class: "cls", text: "Model" }), model), web, servers),
    tasks,
    el("div", { class: "comp-row" }, text, el("div", { class: "comp-actions" }, sendBtn, stopBtn)),
    status);

  async function submit() {
    if (sending || state.running || !state.config || !state.config.model) return;
    const problem = textProblem(text.value);
    if (problem === "empty") return;
    if (problem) { setText(status, problem); status.setAttribute("class", "note comp-note err"); return; }
    sending = true;
    draw();
    let sent = false;
    try { sent = await onSend(text.value); } finally { sending = false; }
    if (sent) text.value = "";
    draw();
  }

  on(text, "keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
  });
  on(text, "input", () => draw());

  function drawModels() {
    const { catalogue, config } = state;
    const list = modelsFor(catalogue, config.mode);
    const key = JSON.stringify([config.mode, config.model, list.map((m) => [m.id, m.label, m.available, m.reason])]);
    if (key === modelKey) return;
    modelKey = key;
    const options = list.map((m) => {
      const o = el("option", { value: m.id, text: optionText(m), title: m.available ? null : modelReasonText(m.reason), disabled: !m.available });
      o.selected = m.id === config.model;
      return o;
    });
    // a conversation may sit on a model that has since left the catalogue or does not fit the mode
    if (config.model && !list.some((m) => m.id === config.model)) {
      const known = ((catalogue && catalogue.models) || []).find((m) => m.id === config.model);
      const o = el("option", { value: config.model, text: ((known && known.label) || config.model) + " — not in this mode", title: "This model is not available in this mode.", disabled: true });
      o.selected = true;
      options.unshift(o);
    }
    if (!options.length) options.push(el("option", { value: "", text: "no model available", disabled: true }));
    fill(model, options);
    model.value = config.model || "";
  }

  function drawServers() {
    const { catalogue, config } = state;
    const list = onboardedServers(catalogue);
    const chosen = new Set((config.options && config.options.servers) || []);
    const key = JSON.stringify([list.map((s) => [s.slug, s.name, s.state, s.tools]), [...chosen].sort(), state.running || state.locked]);
    if (key === serverKey) return;
    serverKey = key;
    fill(servers, list.map((s) => {
      const usable = s.state === "ok" || chosen.has(s.slug);
      const box = checkbox(s.name || s.slug, chosen.has(s.slug), (checked) => {
        const next = new Set(state.config.options.servers || []);
        if (checked) next.add(s.slug); else next.delete(s.slug);
        onConfig({ options: { ...state.config.options, servers: [...next].sort() } });
      }, { disabled: !usable || state.running || state.locked });
      box.title = "Onboarded server, " + serverStateText(s.state) + ". Its tools ask before every call unless an admin set them to run by themselves.";
      return box;
    }));
  }

  function draw() {
    const { catalogue, config, running, stopping, locked, error } = state;
    if (!config) return;
    const frozen = running || locked || sending;
    for (const b of modeButtons) {
      const sel = b.getAttribute("data-mode") === config.mode;
      b.setAttribute("aria-checked", String(sel));
      b.disabled = frozen;
    }
    drawModels();
    model.disabled = frozen;
    const provider = catalogue && catalogue.tools && catalogue.tools.web ? catalogue.tools.web.provider : "off";
    web.box.checked = provider !== "off" && !!(config.options && config.options.web);
    web.box.disabled = frozen || provider === "off";
    web.title = provider === "off" ? "Web search is switched off by the admins." : "Offer web_search" + (catalogue.tools.web.fetch ? " and web_fetch" : "") + " (" + provider + ") to the model.";
    drawServers();

    const taskList = (catalogue && catalogue.tasks) || [];
    setHidden(tasks, config.mode !== "orchestrator" || !taskList.length);
    setText(tasks, "Workers by task type: " + taskList.map((t) => t.type + " → " + t.model).join(" · "));

    setHidden(stopBtn, !running);
    stopBtn.disabled = stopping;
    setText(stopBtn, stopping ? "Stopping…" : "Stop");
    setHidden(sendBtn, running);
    const problem = textProblem(text.value);
    sendBtn.disabled = sending || locked || !config.model || problem === "empty";

    let msg = error || "", cls = error ? "err" : "";
    if (!msg && problem && problem !== "empty") { msg = problem; cls = "err"; }
    else if (!msg && !config.model) { msg = "No model is available for this mode."; cls = "warn"; }
    else if (!msg && text.value.length > TEXT_CHARS * 0.9) msg = text.value.length.toLocaleString("en-US") + " of " + TEXT_CHARS.toLocaleString("en-US") + " characters";
    setText(status, msg);
    status.setAttribute("class", ("note comp-note " + cls).trim());
  }

  return {
    node,
    /* {catalogue, config: {mode, model, options}, running, stopping, locked, error} — any subset */
    set(patch) {
      state = { ...state, ...patch };
      draw();
    },
    focus() { text.focus(); },
    text: () => text.value,
  };
}
