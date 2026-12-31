/* The composer: mode switch, model picker, web toggle, onboarded-server toggles, the text, send and stop;
   below the text the files that go with the message and the team that works on it.
   It holds no configuration of its own: `set()` shows what the chat view says, and a change is reported
   through onConfig, which answers by calling `set()` again (with the old values when the server refused).
   What it does hold is what belongs to the next message alone: its attachments and its team. */

import * as api from "../api.js";
import { button, checkbox, el, fill, focusWhenOn, holdsFocus, keyed, nobodyFocused, on, place, setAttr, setClass, setDisabled, setHidden, setText } from "../dom.js";
import { bytes, int } from "../fmt.js";
import { latest, leavesDeck, modelsFor, onboardedServers, pickModel } from "../state.js";
import { modelReasonText, originText, patternText, quorumText, serverStateText, swarmReasonText } from "../words.js";
import { classChips } from "./cards.js";

export const TEXT_CHARS = 32000;      // contracts.LIMITS USER_TEXT_CHARS
export const TEXT_BYTES = 49152;      // contracts.LIMITS USER_TEXT_BYTES
export const TEAM_GOAL_CHARS = 4000;  // contracts.LIMITS DELEGATE_GOAL_CHARS, when the catalogue does not say
export const MAP_ITEMS = 12;          // contracts.LIMITS SWARM_MAP_ITEMS
export const MEMBERS_MAX = 6;         // contracts.LIMITS SWARM_MEMBERS_MAX
export const ROUNDS_MAX = 4;          // the schema's range of `rounds`
export const TEAM_NAME = /^[a-z][a-z0-9-]{0,23}$/;   // contracts.TEAM_NAME_RE
const MODES = [["single", "Single", "one model runs the whole loop with tools"],
               ["orchestrator", "Orchestrator", "a model plans and delegates tasks to workers"]];

/* What each pattern is made of when it is composed here (9.11): how many roles, and which numbers it takes. */
const SHAPES = {
  fanout: { min: 1, max: MEMBERS_MAX, count: 1, hint: "every member works on the same goal at the same time" },
  map: { min: 1, max: 1, items: true, hint: "one run per item, at the same time" },
  panel: { min: 1, max: MEMBERS_MAX, count: 2, hint: "every member votes; none sees another's report" },
  refine: { min: 2, max: 2, rounds: true, hint: "the first member drafts, the second criticises, the first revises" },
  pipeline: { min: 2, max: MEMBERS_MAX, hint: "one after the other; each gets the report of the one before" },
};
const PATTERNS = Object.keys(SHAPES);
const QUORUMS = ["majority", "unanimous", "any"];
/* The classes an upload may be marked with, weakest first, in the words of 7.7. */
const UPLOAD_CLASSES = [["external", "an ordinary file"], ["confidential", "local models only"], ["hostile", "written by an attacker"]];
const LOCAL_TRACE = "calls to local models are recorded in the trace store, where the traces group can read them";
const DECK_ONLY = "this team reads sources that stay on the deck";

/* The text of a picked file. Only UTF-8 is read: any other encoding (a Windows-1252 log, UTF-16) would lose its
   letters without a word, since `File.text()` puts a replacement character in place of what it cannot read. */
async function textOf(file) {
  const raw = await file.arrayBuffer();
  try { return new TextDecoder("utf-8", { fatal: true }).decode(raw); } catch {
    throw new Error(file.name + " is not UTF-8 text, and letters in it would be lost. Save it as UTF-8 and attach it again.");
  }
}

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

const whole = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : null);
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const linesOf = (text) => String(text || "").split("\n").map((s) => s.trim()).filter(Boolean);
const modelOf = (catalogue, id) => ((catalogue && catalogue.models) || []).find((m) => m.id === id) || null;
const isFrontier = (catalogue, id) => { const m = modelOf(catalogue, id); return !!m && m.route === "frontier"; };

/* a model that follows instructions planted in what it reads: it gets no file, no web page and no log */
const trustedInputOnly = (catalogue, id) => { const m = modelOf(catalogue, id); return !!m && m.trusted_input_only === true; };

const localOnly = (file) => (file.classes || []).includes("confidential");

/* The local model, and the mode, in which a conversation can be sent a local-only file: {mode, model}, or null
   when no local model is available. The mode stays when a local model has its role; a local model is an
   orchestrator only while the admins allow it (orchestrator.allow_local), and otherwise the way is single mode. */
export function localTarget(catalogue, mode) {
  const local = ((catalogue && catalogue.models) || []).filter((m) => m.route === "local" && m.available && !m.trusted_input_only);
  const wanted = catalogue && catalogue.defaults ? catalogue.defaults.model : null;
  for (const role of mode === "orchestrator" ? ["orchestrator", "single"] : ["single"]) {
    const fits = local.filter((m) => (m.roles || []).includes(role));
    const found = fits.find((m) => m.id === wanted) || fits[0];
    if (found) return { mode: role, model: found.id };
  }
  return null;
}

/* Where an attached file goes when the message is sent (9.12), in words. */
export function attachmentDestination(file, catalogue, modelId, mode = "single") {
  const model = modelOf(catalogue, modelId);
  const frontier = !!model && model.route === "frontier";
  if (model && model.trusted_input_only === true) return "cannot be sent: " + (model.label || model.id) + " may not read files; choose another model for this conversation";
  if (localOnly(file)) {
    const target = localTarget(catalogue, mode);
    // an advice that can be followed: orchestrator mode may have no local model to switch to
    const way = !target ? ", and no local model is available right now"
      : target.mode !== mode ? ", and orchestrator mode offers no local model: switch it to single mode on a local model to send this file"
        : ": switch it to a local model to send this file";
    return "stays on local models; " + LOCAL_TRACE + (frontier ? ". This conversation is on a frontier model" + way : "");
  }
  if (frontier) return "will be sent to " + (model.provider || model.label || model.id);
  return "goes to the local model" + (model ? " " + model.id : "") + "; " + LOCAL_TRACE;
}

/* "up to 3 runs", and from runs_at_once "runs one at a time on coder" or "up to 2 at a time" */
export function teamFacts(entry, items = []) {
  const out = [];
  const runs = whole(entry.runs_max) ?? (entry.needs_items && items.length ? items.length : null);
  out.push(runs == null ? "one run per item" : "up to " + runs + (runs === 1 ? " run" : " runs"));
  const at = whole(entry.runs_at_once);
  if (at === 1) {
    const models = [...new Set((entry.members || []).map((m) => m && m.model).filter((m) => typeof m === "string" && m))];
    out.push("runs one at a time" + (models.length === 1 ? " on " + models[0] : ""));
  } else if (at != null && at > 1) out.push("up to " + at + " at a time");
  // a vote is worth what its rule says: a "unanimous" team is not a majority one
  if (entry.pattern === "panel" && entry.quorum) out.push("approves when " + quorumText(entry.quorum));
  return out;
}

/* "angles: correctness, security, clarity" of a team of one member; of several, whose each one is: "angles:
   critic (clarity)". "" for a team whose members all get the plain goal. */
export function anglesText(entry) {
  const members = (entry.members || []).filter((m) => m);
  const given = members.map((m) => [String(m.name ?? ""), (Array.isArray(m.lens) ? m.lens : []).filter((a) => typeof a === "string" && a).join(", ")])
    .filter(([, angles]) => angles);
  if (!given.length) return "";
  return "angles: " + (members.length === 1 ? given[0][1] : given.map(([name, angles]) => name + " (" + angles + ")").join(", "));
}

/* The model a worker of this task gets right now (7.3 `effective`), not its first choice: while a model is
   held or down the two differ, and the header pill already names the stand-in. A catalogue of version 1
   has no `effective` and shows the one model it knows. */
export function taskModelText(task) {
  if (!task || task.effective === undefined) return String((task && task.model) ?? "no model");
  return task.effective == null ? "no model" : String(task.effective);
}

/* Why this model cannot be the root of a team's turn, or null (9.11): the root is an orchestrator model, or
   a local model with the role single while swarm.allow_local_root is on, and it works through its tools.
   A model the catalogue does not list is left to the server. */
export function teamRootProblem(catalogue, id) {
  const m = modelOf(catalogue, id);
  if (!m) return null;
  const roles = m.roles || [];
  const localRoots = !catalogue.orchestrator || catalogue.orchestrator.swarm_local_root !== false;
  const name = String(m.label || m.id);
  if (!(roles.includes("orchestrator") || (m.route === "local" && roles.includes("single") && localRoots))) {
    return name + " cannot run a team: that takes an orchestrator model" +
      (localRoots ? " or a local model" : "; local models may not run one (swarm.allow_local_root is off)");
  }
  if (Array.isArray(m.capabilities) && !m.capabilities.includes("tools")) return name + " cannot call tools, which a team needs";
  return null;
}

/* Why these members, one after the other, are no team the server accepts, or null (section 10): a member that
   reads sensitive sources may not hand its report, directly or through later members, to one that can send
   text outward. In a refine each reads the other's report. `tools_group` of a task says which side it is on;
   a catalogue without it leaves the rule to the server. */
export function handoffProblem(catalogue, pattern, roles) {
  if (pattern !== "refine" && pattern !== "pipeline") return null;
  const group = (role) => (((catalogue && catalogue.tasks) || []).find((t) => t && t.type === role) || {}).tools_group;
  for (let i = 0; i < roles.length; i++) {
    if (group(roles[i]) !== "sensitive") continue;
    const to = roles.find((role, j) => (pattern === "refine" ? j !== i : j > i) && group(role) === "open_world");
    if (to) return roles[i] + " reads sensitive sources and would hand its report to " + to + ", which can send text outward. Choose another role for one of them.";
  }
  return null;
}

/* How many members of a team work at the same time (7.3 `runs_at_once`), as the engine computes it: the
   members are selected one after the other, a `spread` task takes the least loaded model of its chain
   (9.10) and every other one its effective model; per model the smaller of its members and its slots. */
export function membersAtOnce(catalogue, members, { sequential = false, perMember = null } = {}) {
  if (sequential) return 1;
  const tasks = (catalogue && catalogue.tasks) || [];
  const slots = (id) => whole((modelOf(catalogue, id) || {}).slots) || 1;
  const load = {};
  for (const member of members) {
    const task = tasks.find((t) => t && t.type === member.role);
    const first = task ? task.effective ?? null : null;
    if (!first) continue;
    const count = perMember ?? (whole(member.count) || 1);
    const route = (modelOf(catalogue, first) || {}).route;
    const chain = task.spread === true && Array.isArray(task.models) ? task.models.filter((id) => {
      const m = modelOf(catalogue, id);
      return id === first || (!!m && m.available !== false && m.route === route && (m.roles || []).includes("worker") &&
        (task.needs || []).every((need) => (m.capabilities || []).includes(need)));
    }) : [first];
    for (let k = 0; k < count; k++) {
      let best = chain[0];
      for (const id of chain) if ((load[id] || 0) / slots(id) < (load[best] || 0) / slots(best)) best = id;
      load[best] = (load[best] || 0) + 1;
    }
  }
  let at = 0;
  for (const [id, wanted] of Object.entries(load)) at += Math.min(wanted, slots(id));
  const most = whole(catalogue && catalogue.limits && catalogue.limits.workers_parallel);
  return most ? Math.min(at, most) : at;
}

/* The local model a team that may only run under a local root can be switched to, or null. */
export function localRoot(catalogue) {
  const models = (catalogue && catalogue.models) || [];
  const fits = (m) => m.route === "local" && m.available && (m.roles || []).includes("single") && !teamRootProblem(catalogue, m.id);
  const wanted = catalogue && catalogue.defaults ? catalogue.defaults.model : null;
  return models.find((m) => m.id === wanted && fits(m)) || models.find(fits) || null;
}

/* handlers: onSend(text, {attachments: [file id], swarm: option | null}) -> Promise<bool | null> (true: sent, clear
   the box; false: refused; null: no answer, so it may have been sent), onStop(), onConfig({mode?, model?, options?}); for attachments ensureConversation() -> Promise<conversation
   id> (the first attach creates the conversation), onFiles() (a file was stored or changed) and listFiles() ->
   Promise<[File]> (the files the conversation already holds: an upload of an earlier message, a report a model
   wrote); for teams onTeams() (a team was saved or deleted: read the catalogue again); load: how the views of
   the planned shape are fetched, replaceable in tests */
export function createComposer({ onSend, onStop, onConfig, ensureConversation = null, onFiles = null, onTeams = null, listFiles = null, load = (path) => import(path) }) {
  let state = { catalogue: null, config: null, fresh: false, running: false, stopping: false, locked: false, error: "" };
  let sending = false;
  /* The message a refusal was about (its text, files, team and rounds), or null. `error` comes from the chat
     view and stays there; once the message on screen is another one it is no longer said, and does not hide
     what the composer has to say about the new one. */
  let refused = null;
  let modelKey = null;
  /* What is shown belongs to one conversation, and `clear()` says that another one is shown now. A request
     that was sent for the one before (a file being stored, a class being added, a team being read) answers
     into `scope`: when it is no longer the same number, the answer is not this conversation's and is dropped. */
  let scope = 0;

  /* ---------- what belongs to the next message ---------- */
  let attached = [];            // File objects of the API, in the order attached
  let uploading = 0, fileError = "", filesKey = null;
  let fileSaid = "";            // what became of the file that was taken off the message
  const unsent = new Set();     // ids of the files stored from here that no message was sent with: Remove deletes them
  const removing = new Set();   // ids of those that are being deleted: until that is done nothing is sent
  const marking = new Map();    // file id -> the class that is being added to it: until that is stored nothing is sent
  const staged = new Map();     // file id -> the class its select shows and `Add class` would add: nothing is sent with it either
  let choice = "";              // "" (no team), a name of catalogue.swarms, or "custom"
  let rounds = null;            // of the chosen team, when it takes rounds
  /* The composed form. A member is {id, role, angles}: its angles (one per instance) are part of it, so they
     go with it when it is removed and stay with it when another one is, or when it gets another role.
     A select changes at every arrow key, so a pattern may only be passed on the way to another one, and what
     the form holds is not cut to what a pattern takes: `inTeam` and `countNow` read of it what the pattern
     uses, and the rest is there again under the next one. A member the form filled in itself (`filled`) goes
     with the pattern that needed it, unless the reader made it theirs. */
  let custom = { pattern: "panel", members: [], count: 3, rounds: 1, quorum: "majority", name: "", description: "" };
  let memberIds = 0;
  const newMember = (role, angles = [], filled = false) => ({ id: ++memberIds, role, angles, filled });
  const inTeam = () => custom.members.slice(0, SHAPES[custom.pattern].max);
  const leastCount = () => (custom.pattern === "panel" ? 2 : 1);
  const countNow = () => clamp(custom.count, leastCount(), MEMBERS_MAX);
  const ownMembers = () => custom.members.map((m) => (m.filled ? { ...m, filled: false } : m));
  const rolesOf = () => inTeam().map((m) => m.role);
  /* Counts what the reader did about the team: a choice, an edit, a message that was sent. A request about a
     team answers later, and chooses a team only when nothing of that happened since it was made. */
  let teamStep = 0;
  let teamKey = null, customKey = null, managerKey = null, shapeKey = null, shapeRun = 0, map = null;
  let teamNote = "", teamErr = false, saving = false, confirming = null;
  let editing = null, replacing = null;     // the stored team the form was opened from; the name whose team the next press replaces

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
  /* a new chat whose local default is off, and no other local model is up: where the text will go */
  const away = el("p", { class: "note warn comp-away", role: "status", hidden: true });

  /* ---------- attachments ---------- */
  const fileIn = on(el("input", { type: "file", class: "comp-file-in", multiple: true, "aria-label": "Attach files" }), "change", () => {
    const picked = Array.from(fileIn.files || []);
    fileIn.value = "";
    attach(picked);
  });
  const attachLabel = el("label", { class: "btn btn-mini comp-attach" }, el("span", { text: "Attach" }), fileIn);
  const fileNote = el("span", { class: "note comp-file-note" });
  let dropRefused = false;                // a file was dropped while none could be attached
  const chips = el("div", { class: "comp-chips" });
  /* a file the conversation already holds: the list is read when it is opened, and one press attaches */
  let stored = null, storedOpen = false, storedRun = 0, storedNote = "", storedKey = null;
  const storedBtn = button("From this conversation", () => toggleStored(), { class: "btn btn-mini comp-stored-btn", hidden: !listFiles });
  setAttr(storedBtn, "aria-expanded", "false");
  const storedList = el("ul", { class: "comp-stored", "aria-label": "Files of this conversation", hidden: true });
  const storedEmpty = el("li", { class: "note comp-stored-row" });
  const files = el("div", { class: "comp-files" }, el("div", { class: "comp-files-h" }, attachLabel, storedBtn, fileNote), storedList, chips);

  /* ---------- the team ---------- */
  const teamSum = el("summary", { class: "comp-team-h" });
  const teamList = el("ul", { class: "team-list", role: "radiogroup", "aria-label": "Team" });
  const roundsIn = on(el("input", { type: "number", class: "team-num", min: "1", max: String(ROUNDS_MAX), step: "1", "aria-label": "Rounds" }), "input", () => {
    const v = Number(roundsIn.value);
    rounds = Number.isSafeInteger(v) ? clamp(v, 1, ROUNDS_MAX) : null;
    draw();
  });
  const roundsFld = el("label", { class: "fld team-fld", hidden: true }, el("span", { text: "Rounds" }), roundsIn);
  const itemsIn = on(el("textarea", { class: "team-items", rows: "3", "aria-label": "Items, one per line", placeholder: "One item per line: each gets its own run.", spellcheck: "false" }), "input", () => draw());
  const itemsFld = el("label", { class: "fld team-fld", hidden: true }, el("span", { text: "Items" }), itemsIn);
  const customBox = el("div", { class: "team-custom", hidden: true });
  const facts = el("p", { class: "note team-facts", hidden: true });
  const shape = el("div", { class: "team-shape", hidden: true });
  const goal = el("p", { class: "note team-goal", hidden: true });
  const teamStatus = el("p", { class: "note team-status", role: "status", "aria-live": "polite" });
  const manager = el("div", { class: "team-mine", hidden: true });
  /* The list and its controls on one side, the planned shape on the other (below, where there is no room
     beside): the picture is seen whole next to the team it is of, and nothing scrolls inside a scrolling box. */
  const team = el("details", { class: "comp-team" }, teamSum,
    el("div", { class: "comp-team-b" },
      el("div", { class: "team-main" }, teamList, customBox, el("div", { class: "team-opts" }, roundsFld, itemsFld), facts, goal, teamStatus, manager),
      shape));

  const node = el("div", { class: "composer" },
    el("div", { class: "comp-bar" }, modes, el("label", { class: "comp-model" }, el("span", { class: "cls", text: "Model" }), model), web, servers),
    tasks,
    el("div", { class: "comp-row" }, text, el("div", { class: "comp-actions" }, sendBtn, stopBtn)),
    el("div", { class: "comp-extra" }, files, team),
    away, status);

  const frozen = () => state.running || state.locked || sending;
  const swarms = () => ((state.catalogue && state.catalogue.swarms) || []).filter((s) => s && typeof s.name === "string");
  const taskTypes = () => ((state.catalogue && state.catalogue.tasks) || []).filter((t) => t && typeof t.type === "string");
  const limits = () => (state.catalogue && state.catalogue.limits) || {};
  const goalMax = () => whole(limits().team_goal_chars) || TEAM_GOAL_CHARS;
  const roundsCap = () => clamp(whole(limits().swarm_rounds) || ROUNDS_MAX, 1, ROUNDS_MAX);
  const fileRules = () => (state.catalogue && state.catalogue.files) || null;
  const items = () => linesOf(itemsIn.value);

  /* ---------- attachments: reading, storing, the chips ---------- */

  /* Why nothing can be attached right now, or "" */
  function attachBlock() {
    const rules = fileRules();
    if (!rules || rules.enabled === false) return "Files are switched off.";
    if (state.running) return "attach when this turn has ended";
    if (!ensureConversation) return "Files cannot be attached here.";
    return "";
  }

  async function attach(picked) {
    const rules = fileRules();
    if (!picked.length || attachBlock() || state.locked) return;
    const mine = scope;
    fileError = ""; fileSaid = "";
    const perTurn = whole(rules.per_turn) ?? 8;
    const allowed = Array.isArray(rules.extensions) ? rules.extensions.map((x) => String(x).toLowerCase()) : null;
    for (const f of picked) {
      const name = String(f.name || "");
      const dot = name.lastIndexOf(".");
      const ext = dot >= 0 ? name.slice(dot).toLowerCase() : "";
      if (attached.length + uploading >= perTurn) { fileError = "A message takes at most " + perTurn + (perTurn === 1 ? " file." : " files."); break; }
      if (allowed && !allowed.includes(ext)) { fileError = name + ": only text files are accepted (" + allowed.join(", ") + ")."; continue; }
      if (whole(rules.upload_bytes) != null && typeof f.size === "number" && f.size > rules.upload_bytes) {
        fileError = name + " is larger than " + bytes(rules.upload_bytes) + "."; continue;
      }
      uploading++;
      draw();
      try {
        const content = await textOf(f);
        if (mine !== scope) return;
        if (whole(rules.upload_chars) != null && content.length > rules.upload_chars) {
          throw new Error(name + " is longer than " + int(rules.upload_chars) + " characters.");
        }
        const cid = await ensureConversation();
        // another conversation is shown: the files that were picked are not stored in it
        if (mine !== scope) return;
        const stored = await api.post("/api/v1/conversations/" + api.seg(cid) + "/files", { name, text: content });
        // the file is stored, in the conversation it was picked for; it is no attachment of the one shown now
        if (mine !== scope) return;
        attached = [...attached.filter((a) => a.id !== stored.id), stored];
        unsent.add(stored.id);
        filesKnown([stored]);
        readStored.wrote();
        if (onFiles) onFiles();
      } catch (e) {
        if (mine !== scope) return;
        // the server's own words: which rule refused the file
        fileError = e && e.message ? e.message : name + " was not stored";
      }
      uploading--;
    }
    draw();
  }

  /* Why this file of the conversation cannot go with the next message, or "" */
  function attachProblem(file) {
    const rules = fileRules();
    const block = attachBlock();
    if (block || state.locked || sending) return block || "Files cannot be attached right now.";
    if (!file || typeof file.id !== "string" || file.state === "deleted") return "This file is no longer stored.";
    if (attached.some((a) => a.id === file.id)) return String(file.name) + " is already attached.";
    const perTurn = whole(rules.per_turn) ?? 8;
    if (attached.length + uploading >= perTurn) return "A message takes at most " + perTurn + (perTurn === 1 ? " file." : " files.");
    return "";
  }

  /* A file the conversation already holds goes with the next message: nothing is stored again. */
  function attachStored(file) {
    const problem = attachProblem(file);
    if (problem) return { ok: false, message: problem };
    fileError = ""; fileSaid = "";
    attached = [...attached, { ...file }];
    draw();
    return { ok: true, message: String(file.name) + " is attached to the next message." };
  }

  /* What a file has become since the open list was read (it was stored, it got a class): the list offers the
     file as it is now. A class is never removed, so an older answer takes none away. */
  const withClasses = (file, more) => {
    const held = Array.isArray(file.classes) ? file.classes : [];
    const added = (Array.isArray(more) ? more : []).filter((c) => typeof c === "string" && !held.includes(c));
    return added.length ? { ...file, classes: [...held, ...added].sort() } : file;
  };
  function filesKnown(now) {
    if (!stored) return;
    const byId = new Map(now.map((f) => [f.id, f]));
    const had = new Set(stored.map((f) => f.id));
    stored = [...now.filter((f) => !had.has(f.id)), ...stored.map((f) => (byId.has(f.id) ? withClasses({ ...f, ...byId.get(f.id) }, f.classes) : f))]
      .filter((f) => f.state !== "deleted");
    storedNote = stored.length ? "" : "This conversation holds no file yet.";
  }
  const readStored = latest(() => listFiles(), (got, mine) => {
    if (mine !== storedRun) return;
    stored = (Array.isArray(got) ? got : []).filter((f) => f && typeof f.id === "string" && f.state !== "deleted");
    storedNote = stored.length ? "" : "This conversation holds no file yet.";
  });

  async function toggleStored() {
    storedOpen = !storedOpen;
    const mine = ++storedRun;
    if (!storedOpen) { draw(); return; }
    stored = null; storedNote = "Reading the files…";
    draw();
    try {
      await readStored(mine);
      if (mine !== storedRun) return;
    } catch (e) {
      if (mine !== storedRun) return;
      stored = []; storedNote = e && e.message ? e.message : "the files could not be read";
    }
    draw();
  }

  function drawStored(off) {
    setHidden(storedBtn, !listFiles);
    setDisabled(storedBtn, off);
    if (off && storedOpen) { storedOpen = false; storedRun++; }
    setAttr(storedBtn, "aria-expanded", String(storedOpen));
    setHidden(storedList, !storedOpen);
    if (!storedOpen) { storedKey = null; return; }
    const key = JSON.stringify([stored && stored.map((f) => [f.id, f.name, f.origin, f.version, f.bytes, f.classes]), attached.map((a) => a.id), storedNote, uploading]);
    if (key === storedKey) return;
    storedKey = key;
    // One row per file, kept. The file that was just attached is no longer offered: its button is switched
    // off, and the keyboard that was on it goes on at the next file that can be attached.
    const views = keyed(storedList, stored || [], (file) => file.id, (first) => {
      const id = first.id;
      const pick = button("", () => {
        const file = (stored || []).find((f) => f.id === id);
        const done = file ? attachStored(file) : { ok: false, message: "This file is no longer stored." };
        if (!done.ok) { fileError = done.message; draw(); }
      }, { class: "btn btn-mini comp-stored-pick mono" });
      const facts = el("span", { class: "note" });
      return { node: el("li", { class: "comp-stored-row", "data-file-id": id }, pick, facts), pick, facts, classes: null, chips: [] };
    }, (view, file) => {
      const problem = attachProblem(file);
      const taken = attached.some((a) => a.id === file.id);
      setText(view.pick, String(file.name));
      setDisabled(view.pick, !!problem);
      const title = problem || "Attach " + String(file.name) + " to this message";
      if (view.pick.title !== title) view.pick.title = title;
      setText(view.facts, [originText(file.origin), whole(file.version) ? "v" + file.version : null, bytes(file.bytes), taken ? "attached" : null].filter(Boolean).join(" · "));
      const classes = JSON.stringify(file.classes || []);
      if (classes !== view.classes) { view.classes = classes; view.chips = classChips(file.classes); }
      place(view.node, view.pick, view.facts, view.chips);
    });
    if (!views.size) storedList.append(storedEmpty);
    setText(storedEmpty, storedNote);
    const at = document.activeElement;
    if (at && at.disabled && storedList.contains(at)) {
      const next = Array.from(storedList.querySelectorAll("button")).find((b) => !b.disabled);
      (next || storedBtn).focus();
    }
  }

  /* Remove. A file that is only taken off the message would still be the conversation's, and the model of the
     next message could list and read it. So a file that was stored for this message alone is deleted, and
     nothing is sent before that is done; one the conversation held before stays, and the page says what
     that means. */
  async function takeOff(id, chip) {
    const file = attached.find((a) => a.id === id);
    if (!file || removing.has(id) || sending) return;
    const mine = scope, name = String(file.name);
    fileError = ""; fileSaid = "";
    if (unsent.has(id)) {
      removing.add(id);
      draw();
      let failed = null;
      try { await api.del("/api/v1/files/" + api.seg(id)); } catch (e) { if (!(e && e.status === 404)) failed = e || {}; }
      if (mine !== scope) return;
      removing.delete(id);
      if (failed) {
        fileError = name + " could not be deleted, so a model can still read it: " + (failed.message || "the request failed") + ".";
        draw();
        return;
      }
      fileSaid = name + " was deleted.";
    } else fileSaid = name + " is off this message. It is still in Files, where a model can read it until you delete it there.";
    const at = attached.findIndex((a) => a.id === id);
    const held = holdsFocus(chip);
    const deleted = unsent.delete(id);
    attached = attached.filter((a) => a.id !== id);
    staged.delete(id);
    if (deleted) { filesKnown([{ ...file, state: "deleted" }]); readStored.wrote(); if (onFiles) onFiles(); }
    draw();
    // the button went with its chip: the keyboard goes on at the chip that took its place, or at Attach
    if (!held) return;
    const next = attached[Math.min(at, attached.length - 1)];
    const view = next ? chipViews.get(next.id) : null;
    (view ? view.remove : fileIn).focus();
  }

  async function mark(file, cls) {
    const mine = scope;
    fileError = ""; fileSaid = "";
    staged.delete(file.id);
    marking.set(file.id, cls);
    draw();
    const over = () => { if (marking.get(file.id) === cls) marking.delete(file.id); };
    try {
      const next = await api.patch("/api/v1/files/" + api.seg(file.id), { class: cls });
      if (mine !== scope) return;
      over();
      attached = attached.map((a) => (a.id === file.id ? { ...a, ...next } : a));
      filesKnown([{ ...file, ...next }]);
      readStored.wrote();
      if (onFiles) onFiles();
    } catch (e) {
      if (mine !== scope) return;
      over();
      fileError = e && e.message ? e.message : "the class was not added";
    }
    draw();
  }

  /* The class the file goes by in its select: the strongest it has. */
  const strongestOf = (file) => {
    const held = new Set(file.classes || []);
    return held.has("hostile") ? "hostile" : held.has("confidential") ? "confidential" : "external";
  };
  /* The class that was chosen for a file and not added yet, or null. */
  const stagedOf = (file) => {
    const cls = staged.get(file.id);
    return cls && !(file.classes || []).includes(cls) ? cls : null;
  };

  /* One chip per attached file, kept for as long as the file is attached: its class select, `Add class` and
     its Remove are the same controls from draw to draw (the catalogue is read again every minute, and a class
     that was just added draws the chip again), so they keep the keyboard, and a select that is open stays open.
     A class can never be taken away, and a closed select changes at every arrow key: choosing one only shows
     it, and `Add class` adds it, as in the Files panel. */
  function chipView(first) {
    const id = first.id;
    const now = () => attached.find((a) => a.id === id) || first;
    const name = el("span", { class: "att-n mono" });
    const size = el("span", { class: "dim" });
    const options = UPLOAD_CLASSES.map(([value, label]) => el("option", { value, text: label }));
    const pickClass = el("select", { class: "att-class", title: "What this file is. Choose a class, then press Add class. A class can be added, never taken away." }, options);
    on(pickClass, "change", () => {
      if (pickClass.value === strongestOf(now())) staged.delete(id); else staged.set(id, pickClass.value);
      draw();
    });
    const addClass = button("Add class", () => {
      const cls = stagedOf(now());
      if (!cls || marking.has(id)) return;
      // there is nothing to add once it is pressed: the keyboard goes on at the select it belongs to
      if (holdsFocus(addClass)) pickClass.focus();
      mark(now(), cls);
    }, { class: "btn btn-mini" });
    const remove = button("Remove", () => takeOff(id, node), { class: "btn btn-mini" });
    const where = el("span", { class: "note att-where" });
    let target = null;                     // {mode, model}: where a local-only file could be sent
    const move = button("", () => {
      if (!target) return;
      const { mode, model: id } = target;
      onConfig(mode === state.config.mode ? { model: id } : { mode, model: id });
      text.focus();                        // the button goes when the switch is made: the message is what is left to do
    }, { class: "btn btn-mini att-move" });
    const node = el("div", { class: "att-chip comp-chip", "data-file-id": id }, name, size, pickClass, addClass, remove, where);
    let classesKey = null, classes = [];
    return {
      node, remove, pickClass,
      update(file, off) {
        setText(name, String(file.name));
        setText(size, bytes(file.bytes));
        const key = JSON.stringify(file.classes || []);
        if (key !== classesKey) { classesKey = key; classes = classChips(file.classes); }
        target = (localOnly(file) && isFrontier(state.catalogue, state.config.model)) || trustedInputOnly(state.catalogue, state.config.model) ? localTarget(state.catalogue, state.config.mode) : null;
        if (target) setText(move, target.mode === state.config.mode ? "Switch this conversation to " + target.model : "Switch to single mode on " + target.model);
        setDisabled(move, off);
        place(node, name, size, classes, pickClass, addClass, remove, where, target ? move : null);
        setAttr(pickClass, "aria-label", "Class of " + file.name);
        setAttr(addClass, "aria-label", "Add class to " + file.name);
        const held = new Set(file.classes || []);
        UPLOAD_CLASSES.forEach(([value], i) => {
          // classes only grow: what the file has cannot be added again. The class it goes by stays open, as
          // the way back from a choice that was not added.
          const no = (held.has(value) || value === "external") && value !== strongestOf(file);
          setDisabled(options[i], no);
        });
        setDisabled(pickClass, off);
        setDisabled(remove, sending);
        setText(remove, removing.has(id) ? "Removing…" : "Remove");
        setAttr(remove, "title", unsent.has(id) ? "Delete this file: no message was sent with it."
          : "Take it off this message. The file stays in Files, where a model can still read it.");
        setText(where, attachmentDestination(file, state.catalogue, state.config.model, state.config.mode));
      },
      /* The select shows the class the file has, the one that was chosen for it, or the one that is being
         added. Written at every draw, since the reader changes it too: a class that was refused is no longer
         shown as if the file had it. */
      showClass(off) {
        const cls = marking.get(id) || stagedOf(now()) || strongestOf(now());
        if (pickClass.value !== cls) pickClass.value = cls;
        setDisabled(addClass, off || marking.has(id) || removing.has(id) || !stagedOf(now()));
      },
    };
  }
  let chipViews = new Map();

  function drawFiles() {
    const { catalogue, config } = state;
    const block = attachBlock();
    const off = !!block || state.locked || sending;
    setDisabled(fileIn, off);
    const rules = fileRules();
    const accept = rules && Array.isArray(rules.extensions) ? rules.extensions.join(",") : "";
    if (fileIn.getAttribute("accept") !== accept) fileIn.setAttribute("accept", accept);
    setClass(attachLabel, "btn btn-mini comp-attach" + (off ? " is-off" : ""));
    attachLabel.title = block || "Attach text files to this message. They are stored with the conversation.";
    if (!off) dropRefused = false;        // the reason is said for as long as it holds
    const refused = dropRefused ? block || "Files cannot be attached right now." : "";
    setText(fileNote, fileError || (uploading ? "Storing " + uploading + (uploading === 1 ? " file…" : " files…") : block && (state.running || attached.length) ? block : refused || fileSaid));
    setClass(fileNote, "note comp-file-note" + (fileError ? " err" : ""));
    drawStored(off);
    const root = modelOf(catalogue, config.model);
    // of the model only what a chip says: its health numbers change at every read of the catalogue
    const key = JSON.stringify([attached.map((a) => [a.id, a.name, a.bytes, a.classes, unsent.has(a.id), removing.has(a.id)]), config.model, off, sending,
      config.mode, localTarget(catalogue, config.mode), root && [root.route, root.provider, root.label]]);
    if (key !== filesKey) {
      filesKey = key;
      chipViews = keyed(chips, attached, (file) => file.id, chipView, (view, file) => view.update(file, off));
    }
    for (const view of chipViews.values()) view.showClass(off);
  }

  /* Why the message cannot go with the attached files as they are, or null. A class that was chosen and not
     added would be believed to hold ("local models only") while the file went out without it. And a local-only
     file in a conversation on a frontier model is refused by the server, whatever the mode or the team. */
  function filesProblem() {
    const open = attached.find((a) => stagedOf(a) && !marking.has(a.id));
    if (open) {
      const words = (cls) => (UPLOAD_CLASSES.find(([value]) => value === cls) || [cls, cls])[1];
      return String(open.name) + " is not marked “" + words(stagedOf(open)) + "” yet: press Add class, or choose “" + words(strongestOf(open)) + "” again.";
    }
    if (attached.length && trustedInputOnly(state.catalogue, state.config.model)) {
      return state.config.model + " may not read files, because it follows instructions hidden in them. Choose another model, or remove the " + (attached.length === 1 ? "file." : "files.");
    }
    const held = isFrontier(state.catalogue, state.config.model) ? attached.filter(localOnly) : [];
    if (!held.length) return null;
    return held.map((a) => String(a.name)).join(", ") + (held.length === 1 ? " is" : " are") + " for local models only, and this conversation is on a frontier model.";
  }

  /* The composer takes a dragged file whether or not one can be attached now: a drop the page does not take
     is the browser's, which opens the file in the tab, over the page and what was typed. A drop that cannot
     be attached is swallowed and answered with the reason. (A drag of text is left to the message box.) */
  const dragsFiles = (e) => {
    const types = e.dataTransfer && e.dataTransfer.types;
    return !types || Array.from(types).includes("Files");
  };
  on(node, "dragover", (e) => { if (dragsFiles(e)) e.preventDefault(); });
  on(node, "drop", (e) => {
    const dropped = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
    if (!dropped.length) return;
    e.preventDefault();
    if (attachBlock() || state.locked || sending) { dropRefused = true; draw(); return; }
    attach(dropped);
  });

  /* ---------- the team: the chosen entry, the composed form, what is sent ---------- */

  const entryOf = (name) => swarms().find((s) => s.name === name) || null;

  function effective(role) {
    const t = taskTypes().find((x) => x.type === role);
    return t ? t.effective ?? null : null;
  }

  /* The members of the composed form as a stored team has them: one member with a count, or one each. */
  function customMembers() {
    const shapeOf = SHAPES[custom.pattern];
    const all = inTeam();
    if (all.length === 1 && shapeOf.count) return [{ id: all[0].id, name: memberName(all[0].role, []), role: all[0].role, count: countNow(), angles: all[0].angles }];
    const taken = [];
    return all.map(({ id, role, angles }, i) => {
      const fixed = custom.pattern === "refine" ? ["author", "critic"][i] : null;
      const name = fixed || memberName(role, taken);
      taken.push(name);
      return { id, name, role, count: 1, angles };
    });
  }

  /* Whether a member of this role binds its team to a local model at the root (7.3), as the server decides it. */
  const deckOnly = (role) => (taskTypes().find((t) => t.type === role) || {}).local_root_only === true;

  /* The composed form as a catalogue entry (7.3), for the facts and the planned shape. */
  function customEntry() {
    const members = customMembers().map(({ name, role, count }) => ({ name, role, count, model: effective(role) }));
    const pattern = custom.pattern;
    const sequential = pattern === "refine" || pattern === "pipeline";
    const instances = members.reduce((n, m) => n + m.count, 0);
    const n = pattern === "map" ? items().length : instances;
    const atOnce = membersAtOnce(state.catalogue, members, { sequential, perMember: pattern === "map" ? n : null });
    const without = members.filter((m) => !m.model).length;
    const available = members.length > 0 && (sequential ? without === 0 : without < members.length);
    return {
      name: "custom-" + pattern, origin: "custom", description: "", pattern,
      rounds: pattern === "refine" ? custom.rounds : 1,
      runs_max: pattern === "map" ? null : pattern === "refine" ? 1 + 2 * custom.rounds : instances,
      runs_at_once: atOnce || null, members,
      takes_rounds: pattern === "refine", needs_items: pattern === "map",
      local_root_only: members.some((m) => deckOnly(m.role)),
      quorum: pattern === "panel" ? "majority" : null,      // what runs: the form's own rule is of the saved team
      available, reason: available ? null : "no_model",
    };
  }

  /* The role a new member starts with: the first task type, looking from the `from`-th on, that the members
     before it can work with. What the form fills in by itself is never a team the server refuses. */
  function nextRole(roles, from = 0) {
    const types = taskTypes().map((t) => t.type);
    const order = types.map((_t, i) => types[(from + i) % types.length]);
    const fits = order.filter((type) => !handoffProblem(state.catalogue, custom.pattern, [...roles, type]));
    const frontier = isFrontier(state.catalogue, state.config.model);
    return fits.find((type) => !(frontier && deckOnly(type))) || fits[0] || order[0];
  }

  /* the composed form in the shape the pattern allows: enough roles, numbers in range; what is more than the
     pattern takes is kept (`inTeam`) */
  function fitCustom() {
    const shapeOf = SHAPES[custom.pattern];
    const types = taskTypes().map((t) => t.type);
    const members = custom.members.filter((m) => types.includes(m.role));
    while (members.length < shapeOf.min && types.length) members.push(newMember(nextRole(members.map((m) => m.role), members.length), [], true));
    custom = { ...custom, members, count: clamp(whole(custom.count) || 1, 1, MEMBERS_MAX), rounds: clamp(whole(custom.rounds) || 1, 1, roundsCap()) };
  }

  const chosenEntry = () => (choice === "custom" ? customEntry() : choice ? entryOf(choice) : null);
  const blockedByRoot = (entry) => !!entry && entry.local_root_only === true && isFrontier(state.catalogue, state.config.model);

  /* The team as it will run: a stored team with the rounds chosen here, of which the server runs no more than
     its limit. A refine team is one draft, then a critique and a revision per round (9.11). */
  function plannedEntry(entry) {
    if (!entry || choice === "custom" || entry.takes_rounds !== true || rounds == null) return entry;
    const run = Math.min(rounds, roundsCap());
    return { ...entry, rounds: run, runs_max: entry.pattern === "refine" ? 1 + 2 * run : entry.runs_max };
  }

  /* How many runs the chosen team reserves (9.11, rule 4): its runs_max, or one per item. */
  function plannedRuns(entry) {
    const planned = plannedEntry(entry);
    return planned.needs_items === true ? items().length : whole(planned.runs_max);
  }

  /* Why the chosen team cannot be sent, or null */
  function teamProblem() {
    if (!choice) return null;
    const entry = chosenEntry();
    if (!entry) return "This team is no longer in the catalogue.";
    if (choice === "custom") {
      const shapeOf = SHAPES[custom.pattern];
      if (!taskTypes().length) return "The model index has no task types to make a team from.";
      if (inTeam().length < shapeOf.min) return patternText(custom.pattern) + " needs " + shapeOf.min + (shapeOf.min === 1 ? " member." : " members.");
      const handoff = handoffProblem(state.catalogue, custom.pattern, rolesOf());
      if (handoff) return handoff;
    }
    if (entry.available === false) return "This team cannot run right now: " + swarmReasonText(entry.reason) + ".";
    if (blockedByRoot(entry)) return DECK_ONLY + ".";
    const root = teamRootProblem(state.catalogue, state.config.model);
    if (root) return root + ".";
    if (entry.needs_items) {
      const n = items().length;
      if (!n) return "This team needs items: one per line.";
      if (n > MAP_ITEMS) return "A team takes at most " + MAP_ITEMS + " items; there are " + n + ".";
    }
    // A team reserves all its runs at once, and a turn may start only so many (limits.delegations): said
    // here, before sending, and not by a 409 afterwards.
    const most = whole(limits().delegations);
    const runs = plannedRuns(entry);
    if (most != null && runs != null && runs > most) {
      const less = entry.needs_items ? " Use fewer items." : entry.takes_rounds || (choice === "custom" && custom.pattern === "refine") ? " Use fewer rounds." : "";
      return "This team needs " + runs + " runs and a turn may start " + most + "." + less;
    }
    if (text.value.length > goalMax()) {
      return "A team's goal may be at most " + int(goalMax()) + " characters; this text has " + int(text.value.length) + ". Longer material belongs in an attached file.";
    }
    return null;
  }

  /* The `swarm` option of the turn request (7.1), or null */
  function swarmOption() {
    if (!choice) return null;
    if (choice === "custom") {
      const shapeOf = SHAPES[custom.pattern];
      const out = { pattern: custom.pattern, roles: rolesOf() };
      if (shapeOf.count && inTeam().length === 1) out.count = countNow();
      if (shapeOf.rounds) out.rounds = custom.rounds;
      if (shapeOf.items) out.items = items();
      return out;
    }
    const entry = entryOf(choice);
    const out = { team: choice };
    if (entry && entry.takes_rounds && rounds != null) out.rounds = rounds;
    if (entry && entry.needs_items) out.items = items();
    return out;
  }

  function choose(value) {
    teamStep++;
    choice = value;
    editing = null; replacing = null;      // a form that is opened by hand is a new team; editTeam says otherwise
    teamNote = ""; teamErr = false; confirming = null;
    const entry = value && value !== "custom" ? entryOf(value) : null;
    rounds = entry && entry.takes_rounds ? clamp(whole(entry.rounds) || 1, 1, ROUNDS_MAX) : null;
    if (value === "custom") fitCustom();
    draw();
  }

  /* the planned shape: both views are another module's, fetched when a team is first chosen */
  async function drawShape(entry) {
    const list = entry && entry.needs_items ? items() : [];
    const key = entry ? JSON.stringify([entry, list]) : null;
    if (key === shapeKey) return;
    shapeKey = key;
    const mine = ++shapeRun;
    if (!entry) { setHidden(shape, true); return; }
    try {
      const [graph, agentmap] = await Promise.all([load("../graph.js"), load("./agentmap.js")]);
      if (mine !== shapeRun) return;
      if (!map) { map = agentmap.createAgentMap({ onSelect() {} }); fill(shape, map.node); }
      map.render(graph.fromSpec(entry, { items: list }), { planned: true });
      setHidden(shape, false);
    } catch {
      // the picture is an extra: the facts above say the same in words, and the team runs without it
      if (mine === shapeRun) setHidden(shape, true);
    }
  }

  function memberText(m) {
    return String(m.name ?? "") + (whole(m.count) > 1 ? " × " + m.count : "") +
      " (" + String(m.role ?? "") + " → " + (m.model == null ? "no model" : String(m.model)) + ")";
  }

  /* The rows of the team list are kept, one per team, and so is the radio of each: choosing a team (with the
     arrow keys that is every step through the group) redraws the list, and a radio that was replaced would
     take the keyboard focus with it. What stands beside a radio is text, and is drawn again when it changed. */
  const teamRows = new Map();              // "none" | "team:<name>" | "custom" -> {node, box, name, label, key}
  function teamRow(key, value, { mono = false, team = null } = {}) {
    let row = teamRows.get(key);
    if (!row) {
      const box = el("input", { type: "radio", name: "team", value });
      on(box, "change", () => { if (box.checked) choose(value); });
      const name = el("span", { class: mono ? "mono" : null });
      const label = el("label", { class: "check team-pick" }, box, name);
      row = { node: el("li", { class: "team-row", "data-team": team }, label), box, name, label, key: null, local: null };
      // one button per row, kept: it is switched off while the switch is saved, and is there again when that failed
      row.move = button("", async () => {
        if (!row.local) return;
        const held = document.activeElement === row.move;
        const fits = (row.local.roles || []).includes(state.config.mode === "orchestrator" ? "orchestrator" : "single");
        const saved = onConfig(fits ? { model: row.local.id } : { mode: "single", model: row.local.id });
        // the button goes with its reason: the keyboard goes on at the team, which can be chosen now
        if (held) focusWhenOn(box);
        await saved;
        if (held && box.disabled && row.local && nobodyFocused()) row.move.focus();
      }, { class: "btn btn-mini" });
      teamRows.set(key, row);
    }
    return row;
  }

  const deckNote = (local) => el("span", { class: "note warn team-deck", text: DECK_ONLY + (local ? "" : ", and no local model may run a team right now") });

  function drawTeamList() {
    const { catalogue, config } = state;
    const off = frozen();
    const list = swarms();
    const noRoot = teamRootProblem(catalogue, config.model);
    const key = JSON.stringify([list, choice, off, config.model, isFrontier(catalogue, config.model), localRoot(catalogue), taskTypes().length, noRoot, choice === "custom" && blockedByRoot(customEntry())]);
    if (key === teamKey) return;
    teamKey = key;
    const order = [];
    const seen = new Set();
    /* one row: the radio as it is now, and what stands beside it when that changed */
    const put = (rowKey, value, words, checked, disabled, cls, rest, opts) => {
      const row = teamRow(rowKey, value, opts);
      seen.add(rowKey);
      if (row.box.checked !== checked) row.box.checked = checked;
      setDisabled(row.box, !!disabled);
      setText(row.name, words);
      setClass(row.node, cls);
      row.local = rest.local || null;
      if (row.local) setText(row.move, "Switch this conversation to " + row.local.id);
      setDisabled(row.move, !!off);
      const drawn = JSON.stringify([rest.key, !!row.local]);
      if (drawn !== row.key) { row.key = drawn; place(row.node, row.label, rest.make(), row.local ? row.move : null); }
      order.push(row.node);
    };
    put("none", "", "No team", choice === "", off, "team-row", { key: [noRoot, list.length > 0], make: () => [
      el("span", { class: "note", text: "the conversation's own mode answers" }),
      // said before anything is chosen or sent, not by a 409 afterwards
      noRoot && list.length ? el("span", { class: "note warn team-root", text: noRoot + ". Change the model of this conversation to start a team." }) : null] });
    for (const entry of list) {
      if (seen.has("team:" + entry.name)) continue;
      const rootOnly = blockedByRoot(entry);
      const usable = entry.available !== false && !rootOnly;
      const local = rootOnly ? localRoot(catalogue) : null;
      put("team:" + entry.name, entry.name, entry.name, choice === entry.name, off || !usable, "team-row" + (usable ? "" : " is-off"), {
        key: [entry, rootOnly], local, make: () => [
          el("span", { class: "tag", text: patternText(entry.pattern) }),
          entry.origin === "user" ? el("span", { class: "tag", text: "mine" }) : null,
          el("span", { class: "note team-members", text: (entry.members || []).map(memberText).join(", ") }),
          entry.pattern === "panel" && entry.quorum ? el("span", { class: "note team-quorum-is", text: "approves when " + quorumText(entry.quorum) }) : null,
          anglesText(entry) ? el("span", { class: "note team-angles", text: anglesText(entry) }) : null,
          entry.description ? el("span", { class: "note team-desc", text: String(entry.description) }) : null,
          entry.available === false ? el("span", { class: "note warn", text: "unavailable: " + swarmReasonText(entry.reason) }) : null,
          rootOnly ? deckNote(local) : null] }, { mono: true, team: entry.name });
    }
    // the composed team as it stands: its roles may bind it to a local model, as a listed team's do
    const bound = choice === "custom" && blockedByRoot(customEntry());
    const local = bound ? localRoot(catalogue) : null;
    put("custom", "custom", "Custom", choice === "custom", off || !taskTypes().length, "team-row", { key: [bound], local, make: () => [
      el("span", { class: "note", text: "compose a team for this message, and save it if it is worth keeping" }), bound ? deckNote(local) : null] });
    for (const rowKey of [...teamRows.keys()]) if (!seen.has(rowKey)) teamRows.delete(rowKey);
    place(teamList, order);
  }

  const angleOf = (member, k) => String(member.angles[k - 1] || "");

  async function saveTeam() {
    const name = custom.name.trim();
    if (!TEAM_NAME.test(name)) { teamNote = "A team's name starts with a letter and holds up to 24 lower-case letters, digits and hyphens."; teamErr = true; draw(); return; }
    const handoff = handoffProblem(state.catalogue, custom.pattern, rolesOf());
    if (handoff) { teamNote = handoff; teamErr = true; draw(); return; }
    const members = [];
    for (const m of customMembers()) {
      const lens = [];
      for (let k = 1; k <= m.count; k++) lens.push(angleOf(m, k).trim());
      const given = lens.filter(Boolean).length;
      if (given && given < m.count) { teamNote = "Give every instance of " + m.name + " an angle, or none."; teamErr = true; draw(); return; }
      members.push({ name: m.name, role: m.role, count: m.count, lens: given ? lens : [] });
    }
    const body = { pattern: custom.pattern, members };
    if (custom.description.trim()) body.description = custom.description.trim();
    if (custom.pattern === "refine") body.rounds = custom.rounds;
    if (custom.pattern === "panel") body.quorum = custom.quorum;
    // The PUT creates or replaces. The team the form was opened from is meant to be replaced; any other team
    // of that name would be lost without a word, so it takes a second press, as deleting one does.
    const there = swarms().find((s) => s.origin === "user" && s.name === "my." + name) || null;
    if (there && editing !== name && replacing !== name) {
      replacing = name;
      teamNote = "You already have a team my." + name + " (" + patternText(there.pattern) + "). Saving replaces it, and it cannot be brought back. Press again to replace it, or choose another name.";
      teamErr = true;
      draw();
      return;
    }
    replacing = null;
    const from = customBox.contains(document.activeElement);
    const mine = scope, step = teamStep;
    saving = true; teamNote = ""; teamErr = false; draw();
    // a team is the user's, not the conversation's: it is saved whatever is shown by then, and the catalogue
    // is read again; what the form does next (the note, the stored team chosen) is for the conversation it was in
    const elsewhere = () => { if (mine === scope) return false; saving = false; draw(); return true; };
    try {
      await api.put("/api/v1/teams/" + api.seg(name), body);
      if (onTeams) await onTeams();
      if (elsewhere()) return;
      teamNote = "Saved as my." + name + (there ? ", in place of the team of that name." : ".");
      editing = null;
      // the stored team is the one that is sent from now on, once the catalogue lists it: in place of the form
      // it was saved from, and not of another choice made meanwhile, nor for a message after the one that was sent
      if (step === teamStep && entryOf("my." + name)) { choice = "my." + name; rounds = custom.pattern === "refine" ? custom.rounds : null; }
    } catch (e) {
      if (elsewhere()) return;
      // the validator's first problem, in its words
      teamNote = e && e.message ? e.message : "the team was not saved";
      teamErr = true;
    }
    saving = false;
    draw();
    // the form was left for the stored team: the keyboard goes on at that team's radio
    const row = step === teamStep && choice !== "custom" ? teamRows.get("team:" + choice) : null;
    if (from && row) row.box.focus();
  }

  async function editTeam(entry) {
    const name = entry.name.replace(/^my\./, "");
    const mine = scope, step = ++teamStep;
    const passed = () => mine !== scope || step !== teamStep;
    teamNote = ""; teamErr = false;
    try {
      const res = await api.get("/api/v1/teams");
      if (passed()) return;             // asked for in another conversation, or before another choice: nothing is chosen
      const stored = ((res && res.teams) || []).find((t) => t && t.name === name);
      if (!stored) throw new Error("this team is no longer stored");
      const members = Array.isArray(stored.members) ? stored.members : [];
      custom = {
        pattern: PATTERNS.includes(stored.pattern) ? stored.pattern : "panel",
        members: members.map((m) => newMember(m.role, (Array.isArray(m.lens) ? m.lens : []).map(String))), count: members.length === 1 ? whole(members[0].count) || 1 : 1,
        rounds: whole(stored.rounds) || 1, quorum: QUORUMS.includes(stored.quorum) ? stored.quorum : "majority",
        name, description: String(stored.description || ""),
      };
      customKey = null;
      choose("custom");
      editing = name;
    } catch (e) {
      if (passed()) return;
      teamNote = e && e.message ? e.message : "the team could not be read"; teamErr = true; draw();
    }
  }

  async function deleteTeam(entry) {
    if (confirming !== entry.name) { confirming = entry.name; draw(); return; }
    confirming = null;
    const mine = scope;
    try {
      await api.del("/api/v1/teams/" + api.seg(entry.name.replace(/^my\./, "")));
      if (choice === entry.name) { choice = ""; rounds = null; }
      if (onTeams) await onTeams();
      if (mine !== scope) { draw(); return; }      // the team is gone; the note was for the conversation before
      teamNote = entry.name + " was deleted."; teamErr = false;
    } catch (e) {
      if (mine !== scope) return;
      teamNote = e && e.message ? e.message : "the team was not deleted"; teamErr = true;
    }
    draw();
  }

  function changeCustom(patch) {
    custom = { ...custom, ...patch };
    teamNote = ""; teamErr = false;        // what was said of the form before (a refused save) is not said of this one
    replacing = null;
    fitCustom();
    customKey = null;
    draw();
  }

  /* The composed form (9.11): a pattern, one role per member, and the numbers the pattern takes; below it
     `Save as team`.

     Every control of the form is made once. A change of the pattern, of a role or of a number draws the form
     again, and so does a save; a control that was replaced then would take the keyboard focus with it after
     every step, and a `Save as team` section that was built again would fold away under the reader. So a
     draw sets values, labels and `disabled`, and puts the controls the pattern takes where they belong. */
  const inForm = (n) => { for (let p = n; p; p = p.parentNode) if (p === customBox) return true; return false; };
  const numberBox = (label, apply) => {
    const box = el("input", { type: "number", class: "team-num", step: "1", "aria-label": label });
    on(box, "change", () => {
      const lo = Number(box.getAttribute("min")), hi = Number(box.getAttribute("max"));
      const v = Number(box.value);
      const next = Number.isSafeInteger(v) ? clamp(v, lo, hi) : lo;
      box.value = String(next);            // what was entered, brought into the range
      apply(next);
    });
    return { box, node: el("label", { class: "fld team-fld" }, el("span", { text: label }), box) };
  };
  const textBox = (label, max, hint, apply) => {
    const box = el("input", { type: "text", class: "team-text", "aria-label": label, maxlength: String(max), placeholder: hint, autocomplete: "off" });
    on(box, "input", () => apply(box.value));
    const words = el("span", { text: label });
    return { box, node: el("label", { class: "fld team-fld" }, words, box), rename(to) { setText(words, to); setAttr(box, "aria-label", to); } };
  };
  /* a value the form holds, shown in its box; what the reader is typing there is left alone */
  const show = (box, value) => { if (box.value !== String(value) && document.activeElement !== box) box.value = String(value); };

  const patternIn = el("select", { "aria-label": "Pattern", class: "team-pattern" }, PATTERNS.map((p) => el("option", { value: p, text: patternText(p) })));
  on(patternIn, "change", () => changeCustom({ pattern: patternIn.value, members: custom.members.filter((m) => !m.filled) }));
  const patternFld = el("label", { class: "fld team-fld" }, el("span", { text: "Pattern" }), patternIn);
  const addMember = button("Add a member", () => {
    if (!taskTypes().length) return;
    changeCustom({ members: [...ownMembers(), newMember(nextRole(rolesOf()))] });
    // the pattern is full and the button left the form: the keyboard goes on at the member it added
    if (!inForm(addMember) && custom.members.length) roleView(custom.members.length - 1).select.focus();
  }, { class: "btn btn-mini" });
  const countIn = numberBox("Count", (v) => changeCustom({ count: v }));
  const customRounds = numberBox("Rounds", (v) => changeCustom({ rounds: v }));
  const customForm = el("div", { class: "toolbar team-form" });
  const customHint = el("p", { class: "note" });
  const nameIn = textBox("Name", 24, "lower-case, digits, hyphens", (v) => {
    custom = { ...custom, name: v };
    // the question was about the other name
    if (replacing !== null) { replacing = null; teamNote = ""; teamErr = false; draw(); }
  });
  const descIn = textBox("Description", 400, "optional; shown here, sent to no model", (v) => { custom = { ...custom, description: v }; });
  const quorumIn = el("select", { "aria-label": "Quorum", class: "team-quorum" }, QUORUMS.map((q) => el("option", { value: q, text: quorumText(q) })));
  on(quorumIn, "change", () => { custom = { ...custom, quorum: quorumIn.value }; draw(); });
  const quorumFld = el("label", { class: "fld team-fld" }, el("span", { text: "Verdict when" }), quorumIn);
  const saveButton = button("Save as team", () => saveTeam(), { class: "btn btn-mini" });
  const saveForm = el("div", { class: "toolbar team-form" });
  const saveBox = el("details", { class: "team-save" }, el("summary", { text: "Save as team" }), saveForm,
    el("p", { class: "note", text: "A team names roles and numbers only: its members get the models, tools and prompts of the model index." }),
    el("p", { class: "note", text: "The verdict rule and the angles belong to a saved team: save it and send the message with it to use them." }));
  const unsaved = el("p", { class: "note warn team-unsaved", role: "status", hidden: true });
  customBox.append(customForm, customHint, saveBox, unsaved);

  /* What the form holds and a message sent without saving does not use, or "" */
  function unsavedText() {
    const left = [];
    if (custom.pattern === "panel" && custom.quorum !== "majority") left.push("the verdict rule (" + quorumText(custom.quorum) + ")");
    if (customMembers().some((m) => Array.from({ length: m.count }, (_x, i) => angleOf(m, i + 1)).some((v) => v.trim()))) left.push("the angles");
    if (!left.length) return "";
    return "Not saved: " + left.join(" and ") + (left.length === 1 && custom.quorum !== "majority" && custom.pattern === "panel" ? " is" : " are") +
      " used by a saved team only. Sent like this, " +
      (custom.pattern === "panel" ? "the panel approves when " + quorumText("majority") + " and every member gets the plain goal." : "every member gets the plain goal.");
  }

  const roleViews = [];                    // by the member's place: {node, fld, label, select, remove, types}
  function roleView(i) {
    if (!roleViews[i]) {
      const select = el("select", { "aria-label": "Role of member " + (i + 1), class: "team-role" });
      on(select, "change", () => changeCustom({ members: ownMembers().map((m, j) => (j === i ? { ...m, role: select.value } : m)) }));
      const label = el("span", {});
      const fld = el("label", { class: "fld team-fld" }, label, select);
      const remove = button("Remove", () => {
        changeCustom({ members: ownMembers().filter((_m, j) => j !== i) });
        // the button went with its member, or the pattern takes no fewer: the keyboard stays in the form
        if (inForm(remove)) return;
        const near = roleViews.slice(0, custom.members.length).reverse().find((v) => inForm(v.remove));
        (near ? near.remove : inForm(addMember) ? addMember : patternIn).focus();
      }, { class: "btn btn-mini" });
      roleViews[i] = { node: el("div", { class: "team-member" }, fld), fld, label, select, remove, types: null };
    }
    return roleViews[i];
  }
  const angleViews = new Map();            // member id and instance -> {node, box, label}

  function drawCustom() {
    setHidden(customBox, choice !== "custom");
    if (choice !== "custom") return;
    const off = frozen() || saving;
    const types = taskTypes();
    const shapeOf = SHAPES[custom.pattern];
    const members = customMembers();
    setText(unsaved, unsavedText());
    setHidden(unsaved, !unsavedText());
    const key = JSON.stringify([custom.pattern, custom.members.map((m) => [m.id, m.role]), countNow(), custom.rounds, custom.quorum, types.map((t) => [t.type, t.effective]), off, saving, replacing, roundsCap()]);
    if (key === customKey) return;
    customKey = key;

    if (patternIn.value !== custom.pattern) patternIn.value = custom.pattern;
    setDisabled(patternIn, off);

    const typesKey = JSON.stringify(types.map((t) => [t.type, t.effective, t.description]));
    const shownMembers = inTeam();
    const roleRows = shownMembers.map(({ role }, i) => {
      const view = roleView(i);
      if (view.types !== typesKey) {
        view.types = typesKey;
        fill(view.select, types.map((t) => el("option", { value: t.type, text: t.type + " → " + (t.effective == null ? "no model" : t.effective), title: t.description || null })));
      }
      if (view.select.value !== role) view.select.value = role;
      setDisabled(view.select, off);
      setText(view.label, custom.pattern === "refine" ? ["Author", "Critic"][i] : custom.pattern === "pipeline" ? "Stage " + (i + 1) : "Member " + (i + 1));
      setDisabled(view.remove, off);
      place(view.node, view.fld, shownMembers.length > shapeOf.min ? view.remove : null);
      return view.node;
    });
    setDisabled(addMember, off || !types.length);
    const counted = !!shapeOf.count && shownMembers.length === 1;
    if (counted) {
      setAttr(countIn.box, "min", String(shapeOf.count));
      setAttr(countIn.box, "max", String(MEMBERS_MAX));
      show(countIn.box, countNow());
    }
    setDisabled(countIn.box, off);
    if (shapeOf.rounds) {
      setAttr(customRounds.box, "min", "1");
      setAttr(customRounds.box, "max", String(roundsCap()));
      show(customRounds.box, custom.rounds);
    }
    setDisabled(customRounds.box, off);
    place(customForm, patternFld, roleRows, shownMembers.length < shapeOf.max ? addMember : null,
      counted ? countIn.node : null, shapeOf.rounds ? customRounds.node : null);
    const unused = custom.members.length - shownMembers.length;
    setText(customHint, patternText(custom.pattern) + ": " + shapeOf.hint + "." +
      (unused ? " " + unused + (unused === 1 ? " more member is" : " more members are") + " kept for a pattern that takes more, and not sent." : ""));

    show(nameIn.box, custom.name);
    setDisabled(nameIn.box, off);
    show(descIn.box, custom.description);
    setDisabled(descIn.box, off);
    if (quorumIn.value !== custom.quorum) quorumIn.value = custom.quorum;
    setDisabled(quorumIn, off);
    const angles = [];
    const wanted = new Set();
    for (const m of members) {
      for (let k = 1; k <= m.count; k++) {
        const id = m.id + "#" + k;
        const label = "Angle of " + (m.count > 1 ? m.name + "#" + k : m.name);
        wanted.add(id);
        let view = angleViews.get(id);
        if (!view) {
          const member = m.id;
          const withAngle = (angles, v) => Array.from({ length: Math.max(angles.length, k) }, (_x, i) => (i === k - 1 ? v : angles[i] || ""));
          view = textBox(label, 200, "optional", (v) => {
            custom = { ...custom, members: ownMembers().map((x) => (x.id === member ? { ...x, angles: withAngle(x.angles, v) } : x)) };
            draw();
          });
          angleViews.set(id, view);
        }
        view.rename(label);                // the name of a member depends on the members before it
        show(view.box, angleOf(m, k));
        setDisabled(view.box, off);
        angles.push(view.node);
      }
    }
    for (const id of [...angleViews.keys()]) if (!wanted.has(id)) angleViews.delete(id);
    setText(saveButton, saving ? "Saving…" : replacing !== null ? "Really replace my." + replacing + "?" : "Save as team");
    setDisabled(saveButton, off);
    place(saveForm, nameIn.node, descIn.node, custom.pattern === "panel" ? quorumFld : null, angles, saveButton);
  }

  /* The user's own teams: a row per team, kept, so that Delete and `Really delete?` are the same button. */
  const managerHead = el("h4", { text: "Your teams" });
  const managerList = el("ul", { class: "team-list" });
  const managerRows = new Map();           // team name -> {node, tag, edit, remove}
  function managerRow(name) {
    let row = managerRows.get(name);
    if (!row) {
      const tag = el("span", { class: "tag" });
      const edit = button("Edit", () => editTeam({ name }), { class: "btn btn-mini" });
      const remove = button("Delete", () => deleteTeam({ name }), { class: "btn btn-mini neg" });
      row = { node: el("li", { class: "team-row", "data-team": name }, el("span", { class: "mono", text: name }), tag, edit, remove), tag, edit, remove };
      managerRows.set(name, row);
    }
    return row;
  }

  function drawManager() {
    const mine = swarms().filter((s) => s.origin === "user");
    const key = JSON.stringify([mine.map((s) => [s.name, s.pattern]), confirming, frozen()]);
    if (key === managerKey) return;
    managerKey = key;
    setHidden(manager, !mine.length);
    const seen = new Set();
    const order = [];
    for (const entry of mine) {
      if (seen.has(entry.name)) continue;
      seen.add(entry.name);
      const row = managerRow(entry.name);
      setText(row.tag, patternText(entry.pattern));
      setDisabled(row.edit, !!frozen());
      setText(row.remove, confirming === entry.name ? "Really delete?" : "Delete");
      setDisabled(row.remove, !!frozen());
      order.push(row.node);
    }
    for (const name of [...managerRows.keys()]) if (!seen.has(name)) managerRows.delete(name);
    place(managerList, order);
    place(manager, mine.length ? [managerHead, managerList] : []);
  }

  function drawTeam() {
    // a team the catalogue no longer lists (deleted elsewhere) is no longer chosen, and that is said
    if (choice && choice !== "custom" && state.catalogue && !entryOf(choice)) {
      teamNote = choice + " is no longer in the catalogue: no team is chosen."; teamErr = true;
      choice = ""; rounds = null;
    }
    if (choice === "custom") fitCustom();
    const entry = chosenEntry();
    setText(teamSum, "Team: " + (choice === "custom" ? "custom (" + patternText(custom.pattern) + ")" : choice || "none"));
    drawTeamList();
    drawCustom();
    drawManager();
    const off = frozen();
    const takesRounds = !!entry && choice !== "custom" && entry.takes_rounds === true;
    setHidden(roundsFld, !takesRounds);
    if (takesRounds) {
      setDisabled(roundsIn, off);
      if (rounds != null && roundsIn.value !== String(rounds) && document.activeElement !== roundsIn) roundsIn.value = String(rounds);
    }
    setHidden(itemsFld, !(entry && entry.needs_items === true));
    setDisabled(itemsIn, off);
    const planned = plannedEntry(entry);  // what will run
    const said = planned ? teamFacts(planned, items()) : [];
    if (takesRounds && rounds != null && rounds > roundsCap()) said.push("the server runs at most " + roundsCap() + " rounds");
    setText(facts, said.join(" · "));
    setHidden(facts, !entry);
    drawShape(planned && !teamProblemOfShape(planned) ? planned : null);
    setHidden(goal, !entry);
    if (entry) {
      const over = text.value.length > goalMax();
      setText(goal, int(text.value.length) + " of " + int(goalMax()) + " characters of a team's goal" + (over ? ": too long to send. Longer material belongs in an attached file." : ""));
      setClass(goal, "note team-goal" + (over ? " err" : ""));
    }
    setText(teamStatus, teamNote);
    setClass(teamStatus, "note team-status" + (teamErr ? " err" : ""));
  }

  /* a composed form that has no member yet has no shape to draw */
  const teamProblemOfShape = (entry) => !Array.isArray(entry.members) || !entry.members.length;

  /* ---------- sending ---------- */

  const messageKey = () => JSON.stringify([text.value, attached.map((a) => [a.id, a.classes]), swarmOption()]);

  async function submit() {
    // Enter comes here whatever the Send button says: while the conversation is being read or a change of
    // its model is being saved (`locked`), the configuration that is held is not the one the text is meant for
    if (sending || state.running || state.locked || !state.config || !state.config.model || uploading || marking.size || removing.size) return;
    const problem = textProblem(text.value);
    if (problem === "empty") return;
    if (problem) { setText(status, problem); status.setAttribute("class", "note comp-note err"); return; }
    if (filesProblem() || teamProblem()) { draw(); return; }
    sending = true;
    teamStep++;
    draw();
    let sent = false;
    const mine = scope, went = text.value, asked = messageKey(), files = attached.map((a) => a.id);
    try { sent = await onSend(went, { attachments: attached.map((a) => a.id), swarm: swarmOption() }); } finally { sending = false; }
    // another conversation is shown: what stands in the box, and what is attached, is that one's
    if (mine !== scope) { draw(); return; }
    // sent, or perhaps sent: a file that a message holds is no longer Remove's to delete
    if (sent !== false) for (const id of files) unsent.delete(id);
    // of the message as it was sent: what was typed while the request was on its way already makes it another
    refused = sent ? null : asked;
    if (sent) {
      // The box is not closed while the request is on its way. What was sent leaves it; what was typed after
      // it meanwhile is the start of the next message and stays.
      text.value = text.value === went ? "" : text.value.startsWith(went) ? text.value.slice(went.length).replace(/^\s+/, "") : text.value;
      // the files and the team were this message's: the next one starts without them
      attached = [];
      staged.clear();
      fileError = ""; fileSaid = "";
      choice = "";
      rounds = null;
      itemsIn.value = "";
      // the team is at work now: the room it was chosen in goes back to the transcript and the map
      team.open = false;
      storedOpen = false; storedRun++;
    }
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
    // the select is the reader's to change too: a choice that was not taken is not left standing in it
    if (key === modelKey) { if (model.value !== (config.model || "")) model.value = config.model || ""; return; }
    modelKey = key;
    const options = list.map((m) => {
      const o = el("option", { value: m.id, text: optionText(m), title: !m.available ? modelReasonText(m.reason) : m.trusted_input_only === true ? "For your own text only: gets no files, web pages or logs" : null, disabled: !m.available });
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
    const off = !!(state.running || state.locked);
    // one box per server, kept: the box that was just ticked is still the box, and keeps the keyboard
    keyed(servers, list, (s) => s.slug, (s) => {
      const slug = s.slug;
      const wrap = checkbox("", false, (checked) => {
        const next = new Set(state.config.options.servers || []);
        if (checked) next.add(slug); else next.delete(slug);
        onConfig({ options: { ...state.config.options, servers: [...next].sort() } });
      });
      wrap.words = wrap.box.nextSibling;
      return wrap;
    }, (wrap, s) => {
      const usable = s.state === "ok" || chosen.has(s.slug);
      setText(wrap.words, s.name || s.slug);
      if (wrap.box.checked !== chosen.has(s.slug)) wrap.box.checked = chosen.has(s.slug);
      const no = !usable || off;
      setDisabled(wrap.box, no);
      const title = "Onboarded server, " + serverStateText(s.state) + ". Its tools ask before every call unless an admin set them to run by themselves.";
      if (wrap.title !== title) wrap.title = title;
    });
  }

  function draw() {
    const { catalogue, config, running, stopping, locked } = state;
    if (!config) return;
    const frozenNow = running || locked || sending;
    for (const b of modeButtons) {
      const sel = b.getAttribute("data-mode") === config.mode;
      b.setAttribute("aria-checked", String(sel));
      setDisabled(b, frozenNow);
    }
    drawModels();
    setDisabled(model, frozenNow);
    const provider = catalogue && catalogue.tools && catalogue.tools.web ? catalogue.tools.web.provider : "off";
    web.box.checked = provider !== "off" && !!(config.options && config.options.web);
    setDisabled(web.box, frozenNow || provider === "off");
    web.title = provider === "off" ? "Web search is switched off by the admins." : "Offer web_search" + (catalogue.tools.web.fetch ? " and web_fetch" : "") + " (" + provider + ") to the model.";
    drawServers();

    const taskList = (catalogue && catalogue.tasks) || [];
    setHidden(tasks, config.mode !== "orchestrator" || !taskList.length);
    setText(tasks, "Workers by task type: " + taskList.map((t) => t.type + " → " + taskModelText(t)).join(" · "));

    drawFiles();
    drawTeam();

    // Send and Stop take each other's place: the keyboard that was on the one that goes is at the message then
    const left = holdsFocus(running ? sendBtn : stopBtn);
    setHidden(stopBtn, !running);
    setDisabled(stopBtn, stopping);
    setText(stopBtn, stopping ? "Stopping…" : "Stop");
    setHidden(sendBtn, running);
    const problem = textProblem(text.value);
    const teamWhy = filesProblem() || teamProblem();
    setDisabled(sendBtn, sending || locked || !config.model || problem === "empty" || !!teamWhy || uploading > 0 || marking.size > 0 || removing.size > 0);
    if (left) text.focus();

    const leaves = state.fresh && !running ? leavesDeck(catalogue, config) : null;
    setHidden(away, !leaves);
    setText(away, leaves ? leaves.from.id + (leaves.from.reason === "down" ? " is off" : " is not available") + ", and no other local model is up: this message will leave the deck and go to " +
      (leaves.to.label || leaves.to.id) + (leaves.to.provider ? " (" + leaves.to.provider + ")" : "") + ", a paid model." : "");

    const error = refused !== null && refused !== messageKey() ? "" : state.error;
    let msg = error || "", cls = error ? "err" : "";
    if (!msg && problem && problem !== "empty") { msg = problem; cls = "err"; }
    else if (!msg && !config.model) { msg = "No model is available for this mode."; cls = "warn"; }
    else if (!msg && teamWhy) { msg = teamWhy; cls = "warn"; }
    else if (!msg && text.value.length > TEXT_CHARS * 0.9) msg = text.value.length.toLocaleString("en-US") + " of " + TEXT_CHARS.toLocaleString("en-US") + " characters";
    setText(status, msg);
    status.setAttribute("class", ("note comp-note " + cls).trim());
  }

  return {
    node,
    /* {catalogue, config: {mode, model, options}, fresh, running, stopping, locked, error} — any subset; fresh: no
       message of this chat has been sent yet */
    set(patch) {
      // another error than the refusal (a stop that did not arrive, a title that was not saved) is of no message
      if ("error" in patch && patch.error !== state.error) refused = null;
      state = { ...state, ...patch };
      draw();
    },
    focus() { text.focus(); },
    text: () => text.value,
    /* another conversation is shown: what was attached and chosen belonged to the one before */
    clear() {
      // whatever was asked for the conversation before answers to nobody (`scope`), a file on its way included
      scope++;
      refused = null;
      uploading = 0;
      marking.clear();
      staged.clear();
      unsent.clear();
      removing.clear();
      attached = []; fileError = ""; fileSaid = ""; filesKey = null;
      choice = ""; rounds = null; itemsIn.value = ""; teamNote = ""; teamErr = false; confirming = null; editing = null; replacing = null;
      team.open = false;
      stored = null; storedOpen = false; storedRun++;
      draw();
    },
    attachments: () => attached.slice(),
    /* file: a File of this conversation (the Files panel's `Attach to the next message`) -> {ok, message} */
    attachFile: (file) => attachStored(file),
    /* files: [File] as the server lists them now. A file that was deleted since it was attached is taken off
       the message, with a word about it: the server would refuse the send. A file that got a class elsewhere
       (the Files panel) has it here too: where an attachment will go is said from its classes. */
    files(list) {
      const listed = (Array.isArray(list) ? list : []).filter((f) => f && typeof f.id === "string");
      const gone = new Set(listed.filter((f) => f.state === "deleted").map((f) => f.id));
      const live = new Map(listed.filter((f) => f.state !== "deleted").map((f) => [f.id, f]));
      const grown = (file) => withClasses(file, live.has(file.id) ? live.get(file.id).classes : null);
      const lost = attached.filter((a) => gone.has(a.id));
      const before = attached;
      attached = attached.filter((a) => !gone.has(a.id)).map(grown);
      filesKnown(listed);
      if (lost.length) fileError = lost.map((a) => String(a.name)).join(", ") + (lost.length === 1 ? " was deleted and is" : " were deleted and are") + " no longer attached.";
      if (lost.length || storedOpen || attached.some((a, i) => a !== before[i])) draw();
    },
    swarm: () => swarmOption(),
  };
}

/* A member's name from its role: what a stored team accepts (lower case, digits, hyphens), and not twice. */
function memberName(role, taken) {
  let base = String(role).toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^[^a-z]+/, "").slice(0, 20) || "member";
  let name = base, n = 1;
  while (taken.includes(name)) name = base + "-" + ++n;
  return name;
}
