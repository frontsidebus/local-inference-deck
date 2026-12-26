/* The admin pages: connections (MCP servers and their tools), search, models, limits and privacy, audit,
   routing.

   Onboarding a server means reading what it says about itself before any of it reaches a model: every
   tool arrives disabled, its full description and schema are shown as text, and a tool whose definition
   changed shows the approved version next to the new one until an admin accepts it.
   Secrets are write-only here as everywhere: the server reports only whether one is stored, and a field
   that took one is emptied as soon as the server has stored it.
   What a change led to is said where the admin is looking: the onboarding form answers beside its own
   button, and the list of servers, which can be many screens long, answers in a line that stays at the
   top of the page while it scrolls.
   Routing shows what the engine knows about every model (the breaker, the slots, the queue) and what each
   task would get right now, and holds the switch for a model whose GPU is about to be used for something
   else. It is read again every 5 seconds while it is open; a row is updated in place, so a button an admin
   is about to press does not move under the pointer.
   The same holds for every page that is drawn again after a change: a saved panel of settings writes what
   the server stored into the controls it has, and the list of servers is one panel per server, kept, whose
   controls are written to. Nothing an admin typed or chose and did not send yet is lost to another change,
   and the control that was used keeps the keyboard. */

import * as api from "../api.js";
import { button, checkbox, chip, el, field, fill, keyed, link, note, on, panel, place, setClass, setDisabled, setHidden, setText, table } from "../dom.js";
import { cell, int, ms, pretty, time } from "../fmt.js";
import { ADMIN_ROUTES, latest } from "../state.js";
import { classText, holdText, modelReasonText, modelStateText, selectReasonText, selectVerdictText, selectWhyText, selectionText, serverStateText, statusClass } from "../words.js";

const TAB_LABELS = { connections: "Connections", search: "Search", models: "Models", limits: "Limits and privacy", audit: "Audit", routing: "Routing" };
const HEADER_CHOICES = ["Authorization", "X-API-Key"];
const SERVERS = "/api/v1/admin/mcp/servers";
const ROUTING = "/api/v1/admin/routing";
export const ROUTING_POLL_MS = 5000;

const message = (e, fallback) => (e && e.message ? e.message : fallback);

function say(status, text, bad = false) {
  setClass(status, status.getAttribute("class").split(/\s+/).filter((c) => c && c !== "err").concat(bad ? ["err"] : []).join(" "));
  setText(status, text);
}

function textInput(attrs = {}) {
  return el("input", { type: "text", autocomplete: "off", spellcheck: "false", ...attrs });
}

/* The answer to a request empties a field only of what was sent: what was typed while it was on its way is
   for the next one. */
function clearSent(input, sent) {
  if (input.value === sent) input.value = "";
}

/* ---------- settings: a form drawn from the server's schema ---------- */

function kindOf(spec, value) {
  const t = String((spec && spec.type) || "").toLowerCase();
  if (spec && Array.isArray(spec.enum) && spec.enum.length) return "enum";
  if (t.startsWith("bool") || typeof (spec && spec.default) === "boolean" || typeof value === "boolean") return "bool";
  if (t.startsWith("int")) return "int";
  if (t === "float" || t === "number" || typeof (spec && spec.default) === "number" || typeof value === "number") return "float";
  if (t.startsWith("list") || t === "array" || Array.isArray(spec && spec.default) || Array.isArray(value)) return "list";
  return "text";
}

/* one setting -> {key, node, read() -> value, or throws an Error with words for the user; set(value) shows a
   value the server stored} */
export function settingControl(key, spec, value) {
  const kind = kindOf(spec, value);
  const help = [spec && spec.help, spec && spec.min != null ? "from " + spec.min : null, spec && spec.max != null ? "to " + spec.max : null,
                spec && spec.default !== undefined ? "default " + (spec.default === "" || (Array.isArray(spec.default) && !spec.default.length) ? "empty" : cell(spec.default)) : null].filter(Boolean).join(" · ");
  let control, read, set;
  if (kind === "enum") {
    control = el("select", {}, spec.enum.map((v) => el("option", { value: String(v), text: String(v) })));
    read = () => spec.enum.find((v) => String(v) === control.value);
    set = (v) => { control.value = String(v); };
  } else if (kind === "bool") {
    const box = checkbox(key, false);
    box.append(el("span", { class: "note set-help", text: help }));
    set = (v) => { box.box.checked = v === true; };
    set(value);
    return { key, node: el("div", { class: "set set-bool" }, box), read: () => box.box.checked, set };
  } else if (kind === "int" || kind === "float") {
    control = el("input", { type: "number", step: kind === "int" ? "1" : "any", min: spec && spec.min, max: spec && spec.max, inputmode: kind === "int" ? "numeric" : "decimal" });
    set = (v) => { control.value = v == null ? "" : String(v); };
    read = () => {
      const n = Number(control.value);
      if (control.value.trim() === "" || !Number.isFinite(n) || (kind === "int" && !Number.isInteger(n))) throw new Error(key + ": a " + (kind === "int" ? "whole " : "") + "number is needed");
      return n;
    };
  } else if (kind === "list") {
    control = el("textarea", { rows: "4", spellcheck: "false", placeholder: "one per line" });
    set = (v) => { control.value = (Array.isArray(v) ? v : []).join("\n"); };
    read = () => control.value.split(/[\n,]/).map((s) => s.trim()).filter(Boolean);
  } else {
    control = textInput();
    set = (v) => { control.value = v == null ? "" : String(v); };
    read = () => control.value.trim();
  }
  set(value);
  return { key, node: el("div", { class: "set" }, field(key, control), help ? el("p", { class: "note set-help", text: help }) : null), read, set };
}

/* whether a control still holds the value that was sent: another one was entered since, and is not written over */
function stillReads(control, sent) {
  try { return JSON.stringify(control.read()) === JSON.stringify(sent); } catch { return false; }
}

/* A panel with the settings whose key passes `want`, and a save button that sends only what changed.
   `state` is {settings, schema} as the server sent them, shared by the panels of a page. A save writes what
   the server stored into `state` and into the controls of this panel, and into nothing else: the page is
   not read and built again, so what was changed in another panel and not saved yet is still there. */
function settingsPanel(title, state, want, onSaved, accent = "") {
  const keys = Object.keys(state.schema).filter(want).sort();
  const controls = keys.map((k) => settingControl(k, state.schema[k], state.settings[k]));
  const status = note();
  const save = button("Save", async () => {
    const changed = {};
    try {
      for (const c of controls) {
        const v = c.read();
        if (JSON.stringify(v) !== JSON.stringify(state.settings[c.key])) changed[c.key] = v;
      }
    } catch (e) { status.setAttribute("class", "note err"); setText(status, e.message); return; }
    if (!Object.keys(changed).length) { status.setAttribute("class", "note"); setText(status, "Nothing changed."); return; }
    setDisabled(save, true);
    try {
      const res = await api.put("/api/v1/admin/settings", changed);
      const stored = res && res.settings && typeof res.settings === "object" ? res.settings : {};
      for (const c of controls) {
        if (!Object.hasOwn(changed, c.key)) continue;
        state.settings[c.key] = Object.hasOwn(stored, c.key) ? stored[c.key] : changed[c.key];
        // the server may store a value in another form than it was entered in: the control shows what is stored
        if (JSON.stringify(state.settings[c.key]) !== JSON.stringify(changed[c.key]) && stillReads(c, changed[c.key])) c.set(state.settings[c.key]);
      }
      status.setAttribute("class", "note");
      setText(status, "Saved: " + Object.keys(changed).join(", ") + ".");
      onSaved(res);
    } catch (e) {
      status.setAttribute("class", "note err");
      setText(status, message(e, "the settings were not saved"));
    }
    setDisabled(save, false);
  }, { class: "btn btn-go" });
  return { node: panel(title, { accent }, el("div", { class: "sets" }, controls.map((c) => c.node)), el("div", { class: "toolbar" }, save, status)), status };
}

/* ---------- connections ---------- */

/* One tool of a server: a view that is made once and written to at every read of the list. Its box and its
   select are the same controls before and after the change they asked for. */
function toolRow(slug, first, act) {
  let tool = first;
  const path = SERVERS + "/" + api.seg(slug) + "/tools/" + api.seg(first.name);
  const enable = checkbox("", false,
    // enabling approves the definition drawn in this row: its hash goes along, and the server refuses another
    (checked) => act(() => api.patch(path, checked ? { enabled: true, hash: tool.hash } : { enabled: false })));
  const enableWords = enable.box.nextSibling;
  const policy = el("select", { "aria-label": "Approval policy of " + first.name },
    [["ask", "ask before every call"], ["auto", "run without asking"]].map(([v, label]) => el("option", { value: v, text: label })));
  on(policy, "change", () => act(() => api.patch(path, { policy: policy.value })));

  const definition = (title, d) => el("div", { class: "def" },
    el("h4", { text: title }),
    el("pre", { class: "json", text: d.description || "(no description)" }),
    el("pre", { class: "json", text: pretty(d.input_schema ?? {}) }));
  const summary = el("summary", {});
  const changedNote = el("p", { class: "note warn", text: "This tool's definition changed after it was approved. It stays disabled until an admin has read both versions and accepts the new one." });
  const missingNote = el("p", { class: "note warn", text: "The server no longer lists this tool." });
  const toolbar = el("div", { class: "toolbar" }, enable, field("Policy", policy));
  const details = el("details", { class: "tooldef" }, summary);
  let body = null, bodyKey = null, headKey = null;

  return {
    node: details,
    update(next) {
      tool = next;
      const changed = tool.status === "changed";
      setText(enableWords, changed ? "Accept the new definition and enable" : "Enabled");
      if (enable.box.checked !== !!tool.enabled) enable.box.checked = !!tool.enabled;
      const no = tool.status === "missing" && !tool.enabled;
      setDisabled(enable.box, no);
      if (policy.value !== tool.policy) policy.value = tool.policy;
      const head = JSON.stringify([tool.name, tool.exposed_as, tool.status, tool.enabled, tool.policy, tool.read_only_hint]);
      if (head !== headKey) {
        headKey = head;
        fill(summary,
          el("span", { class: "mono", text: tool.name }),
          el("span", { class: "tag", text: tool.exposed_as || "" }),
          chip(tool.status, tool.status === "ok" ? "chip-st chip-ok" : tool.status === "changed" ? "chip-st chip-warn" : "chip-st chip-bad"),
          tool.enabled ? chip("enabled · " + tool.policy, "chip-st chip-ok") : chip("disabled", "chip-none chip-st"),
          tool.read_only_hint ? el("span", { class: "note", title: "What the server says about itself. It never changes policy.", text: "says it is read-only" }) : null);
      }
      const key = JSON.stringify([changed, tool.previous ?? null, tool.description, tool.input_schema]);
      if (key !== bodyKey) {
        bodyKey = key;
        body = changed && tool.previous
          ? el("div", { class: "defs" }, definition("Approved before", tool.previous), definition("What the server sends now", tool))
          : definition("Description and input schema, as the server sent them", tool);
      }
      place(details, summary, changed ? changedNote : null, tool.status === "missing" ? missingNote : null, body, toolbar);
    },
  };
}

/* One server: its panel is made once and written to at every read of the list. What an admin typed into it
   (a new name, a credential) stays through a change made anywhere on the page, `Remove server` and `Really
   remove this server?` are one button, and a section that was opened stays open. */
function serverPanel(first, act) {
  const slug = first.slug;
  const own = first.kind === "onboarded";
  const base = SERVERS + "/" + api.seg(slug);
  const facts = el("dl", { class: "kv kv2" });
  const enabled = checkbox("Enabled", false, (checked) => act(() => api.patch(base, { enabled: checked })));
  const refresh = button("Refresh tools", () => act(() => api.post(base + "/refresh", {})), { class: "btn btn-mini" });
  let manage = null, name = null, header = null, remove = null;
  let shownName = null, shownHeader, confirming = false, factsKey = null;
  if (own) {
    name = textInput({ "aria-label": "Name", maxlength: "80" });
    header = headerPicker();
    remove = button("Remove server", () => {
      if (!confirming) { confirming = true; setText(remove, "Really remove this server?"); return; }
      confirming = false;
      setText(remove, "Remove server");
      act(() => api.del(base));
    }, { class: "btn btn-mini neg" });
    manage = el("details", { class: "manage" }, el("summary", { text: "Rename, credentials, remove" }),
      el("div", { class: "toolbar" }, field("Name", name),
        button("Rename", () => act(() => api.patch(base, { name: name.value.trim() })), { class: "btn btn-mini" })),
      el("div", { class: "toolbar" }, header.node,
        button("Replace credentials", () => act(async () => { const auth = header.read(true); await api.patch(base, { auth }); header.clear(); }), { class: "btn btn-mini" }),
        button("Remove credentials", () => act(() => api.patch(base, { auth: null })), { class: "btn btn-mini neg" })),
      el("div", { class: "toolbar" }, remove));
  }
  const state = el("span", { class: "chip" });
  const toolsHead = el("h3", {});
  const toolList = el("div", { class: "tooldefs" });
  const noTools = el("p", { class: "note", text: "No tools known." });
  const node = panel(first.name || slug, { accent: own ? "acc-purple" : "", tag: el("span", { class: "chips" }, el("span", { class: "tag", text: first.kind }), state) },
    facts, el("div", { class: "toolbar" }, enabled, refresh), manage, toolsHead, toolList, noTools);
  const title = node.querySelector("h2");

  return {
    node,
    update(server) {
      setText(title, server.name || slug);
      const words = serverStateText(server.state);
      setClass(state, ("chip " + statusClass(server.state)).trim());
      setText(state, words);
      if (state.title !== words) state.title = words;
      const said = [
        ["slug", server.slug], ["address", server.url], ["protocol era", server.era],
        ["data class", server.data_class ? server.data_class + " (" + classText(server.data_class) + ")" : null],
        ["credentials", server.auth_header ? server.auth_header + (server.has_secret ? ": stored" : ": missing on this host") : server.has_secret ? "stored" : "none"],
        ["last checked", server.last_checked ? time(server.last_checked) + " UTC" : null],
        ["detail", server.detail],
      ].filter(([, v]) => v != null && v !== "");
      const key = JSON.stringify(said);
      if (key !== factsKey) { factsKey = key; fill(facts, said.map(([k, v]) => [el("dt", { text: k }), el("dd", { text: String(v) })])); }
      if (enabled.box.checked !== !!server.enabled) enabled.box.checked = !!server.enabled;
      if (own) {
        // the name and the header the server has now, unless the admin is writing another one there
        const stored = server.name || "";
        if (stored !== shownName) {
          if (name.value === (shownName ?? "") || document.activeElement !== name) name.value = stored;
          shownName = stored;
        }
        const head = server.auth_header || null;
        if (head !== shownHeader) { header.show(head); shownHeader = head; }
      }
      const tools = server.tools || [];
      const live = tools.filter((t) => t.enabled).length;
      setText(toolsHead, "Tools: " + live + " of " + tools.length + " enabled" + (own ? " (at most 30)" : ""));
      keyed(toolList, tools, (t) => t.name, (t) => toolRow(slug, t, act), (view, t) => view.update(t));
      setHidden(toolList, !tools.length);
      setHidden(noTools, tools.length > 0);
    },
  };
}

/* header name and value; read(required) -> {header, value} or null, or throws; clear() empties the value,
   which is write-only, reset() the whole picker (both only of what `read` took for the request: what was
   entered since stays), and show(header) names the header a server has now */
function headerPicker(current = null) {
  const choice = el("select", { "aria-label": "Credential header" },
    el("option", { value: "", text: "no credentials" }),
    HEADER_CHOICES.map((h) => el("option", { value: h, text: h })),
    el("option", { value: "other", text: "another header…" }));
  const other = textInput({ "aria-label": "Header name", placeholder: "X-…-Key or X-…-Token", maxlength: "60", hidden: true });
  const show = (header) => {
    const custom = !!header && !HEADER_CHOICES.includes(header);
    choice.value = custom ? "other" : header || "";
    other.hidden = !custom;
    other.value = custom ? header : "";
  };
  show(current);
  const value = el("input", { type: "password", autocomplete: "off", "aria-label": "Header value", placeholder: "value (write-only)", maxlength: "4096" });
  on(choice, "change", () => { other.hidden = choice.value !== "other"; });
  let sent = { header: "", value: "" };       // what the picker held when it was last read
  const named = () => (choice.value === "other" ? other.value.trim() : choice.value);
  return {
    node: el("span", { class: "toolbar" }, field("Header", choice), other, field("Value", value)),
    read(required = false) {
      const header = named();
      sent = { header, value: value.value };
      if (!header) { if (required) throw new Error("Pick the header the credentials go into."); return null; }
      if (!value.value) throw new Error("The header value is empty.");
      return { header, value: value.value };
    },
    clear() { clearSent(value, sent.value); },
    show,
    reset() {
      clearSent(value, sent.value);
      if (value.value || named() !== sent.header) return;      // the next credential is being entered
      other.value = ""; other.hidden = true; choice.value = "";
    },
  };
}

async function connections(root, ctx) {
  const status = note("status-bar");   /* changes to the servers listed: stays in view while the list scrolls */
  const added = note();                /* the onboarding form: in its toolbar, beside the button */
  const list = el("div", { class: "stack" });
  let servers = [];

  const none = el("div", { class: "empty", text: "No servers." });
  const drawList = () => {
    keyed(list, servers, (s) => s.kind + ":" + s.slug, (s) => serverPanel(s, act), (view, s) => view.update(s));
    if (!servers.length) list.append(none);
  };

  /* run one change, then read the list again: the server is the only record of its state. The outcome is
     written to `where`; the other status line is emptied, so that only the last change is spoken for. */
  async function act(change, where = status) {
    say(where === status ? added : status, "");
    say(where, "Working…");
    reload.wrote();   /* a list that was asked for before this change says nothing about it, nor one read meanwhile */
    try {
      const said = await change();   /* a change may return its own words; most return what the server sent */
      say(where, typeof said === "string" && said ? said : "Done.");
    } catch (e) {
      say(where, message(e, "the change was refused"), true);
      drawList();     /* the control that was used shows again what is stored, also when the list cannot be read */
    }
    reload.wrote();
    try { await reload(); } catch (e) {
      say(where, where.textContent + " The list was not read again: " + message(e, "the harness does not answer") + ". What is shown may be out of date.", true);
    }
  }
  const reload = latest(() => api.get(SERVERS), (res) => {
    if (!ctx.alive()) return;
    servers = res.servers || [];
    drawList();
  });

  const name = textInput({ maxlength: "80", placeholder: "Docs search" });
  const url = textInput({ maxlength: "2000", inputmode: "url", placeholder: "the https address of its MCP endpoint" });
  const header = headerPicker();
  const add = button("Probe and add", async () => {
    setDisabled(add, true);
    try {
      await act(async () => {
        if (!name.value.trim() || !url.value.trim()) throw new Error("A name and an https address are needed.");
        const sent = { name: name.value, url: url.value, auth: header.read(false) };
        const made = await api.post(SERVERS, { name: sent.name.trim(), url: sent.url.trim(), auth: sent.auth });
        /* stored: nothing of it stays in the page, the credential least of all */
        clearSent(name, sent.name); clearSent(url, sent.url); header.reset();
        const count = ((made && made.tools) || []).length;
        return "Added " + ((made && (made.name || made.slug)) || "the server") + ": "
          + (count ? (count === 1 ? "its 1 tool is" : "its " + count + " tools are") + " listed above, disabled until you enable them." : "it lists no tools.");
      }, added);
    } finally { setDisabled(add, false); }
    /* the list above the form was drawn again, and a server added to it pushes the form down the page */
    if (ctx.alive() && typeof onboard.scrollIntoView === "function") onboard.scrollIntoView({ block: "nearest" });
  }, { class: "btn btn-go" });
  const onboard = panel("Onboard a server", { accent: "acc-magenta" },
    el("p", { class: "prose", text: "Streamable HTTP over https only. The address must be public, or named in the deployment's private allow-list. The server is probed once; its tools arrive disabled, each with the policy \u201cask\u201d. A user then switches the server on per conversation." }),
    el("div", { class: "toolbar" }, field("Name", name), field("Address", url, { class: "fld grow" })),
    el("div", { class: "toolbar" }, header.node, add, added));

  fill(root, el("div", { class: "conn" }, status, el("div", { class: "stack" }, list, onboard)));
  await reload();
}

/* ---------- search ---------- */

async function search(root, ctx) {
  const state = await api.get("/api/v1/admin/settings");
  if (!ctx.alive()) return;
  const form = settingsPanel("Web search and fetch", state, (k) => k.startsWith("search."), () => ctx.refreshCatalogue());

  const key = el("input", { type: "password", autocomplete: "off", maxlength: "4096", "aria-label": "API key" });
  const keyNote = note();
  const secret = panel("Provider key", { accent: "acc-yellow" },
    el("p", { class: "prose", text: "The key of the API provider (tavily) is stored in a file on the backend, outside the backups. It is never shown again." }),
    el("div", { class: "toolbar" }, field("Key", key), button("Store key", async () => {
      if (!key.value) { keyNote.setAttribute("class", "note err"); setText(keyNote, "The key is empty."); return; }
      const sent = key.value;
      try {
        const res = await api.put("/api/v1/admin/search/secret", { provider: "tavily", key: sent });
        clearSent(key, sent);
        keyNote.setAttribute("class", "note");
        setText(keyNote, res && res.has_secret ? "Stored for " + res.provider + "." : "Not stored.");
      } catch (e) { keyNote.setAttribute("class", "note err"); setText(keyNote, message(e, "the key was not stored")); }
    }), keyNote));

  const query = textInput({ maxlength: "400", placeholder: "a test query" });
  const out = el("div", {});
  let asked = 0;                       // the number of the last test: an answer to an earlier one is not shown
  const run = async () => {
    if (!query.value.trim()) return;
    const mine = ++asked;
    fill(out, el("p", { class: "note", text: "Searching…" }));
    try {
      const res = await api.post("/api/v1/admin/search/test", { query: query.value.trim() });
      if (!ctx.alive() || mine !== asked) return;
      fill(out,
        el("p", { class: res.ok ? "note" : "note err", text: (res.ok ? "The provider " + res.provider + " answered." : "The provider " + (res.provider || "") + " failed: " + (res.error || "no detail")) }),
        el("ol", { class: "hits" }, (res.results || []).map((h) => el("li", {},
          el("strong", { text: h.title || "(no title)" }), " ", el("span", { class: "mono dim", text: h.url || "" }),
          el("p", { class: "note", text: h.snippet || "" })))));
    } catch (e) { if (mine === asked) fill(out, el("p", { class: "note err", text: message(e, "the test failed") })); }
  };
  on(query, "keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); run(); } });
  const test = panel("Test", { accent: "acc-green" }, el("div", { class: "toolbar" }, field("Query", query, { class: "fld grow" }), button("Search", run)), out);

  fill(root, form.node, secret, test);
}

/* ---------- models (read-only) ---------- */

async function models(root, ctx) {
  const res = await api.get("/api/v1/admin/model-index");
  if (!ctx.alive()) return;
  const cat = ctx.catalogue() || {};
  const problems = res.problems || [];
  fill(root,
    panel("Model index", { accent: problems.length ? "acc-yellow" : "" },
      el("p", { class: "prose", text: "Which model runs which kind of delegated task. The index is a file of the deployment; it is shown here and changed there." }),
      problems.length ? el("ul", { class: "turn-notes" }, problems.map((p) => el("li", { class: "warn", text: p }))) : el("p", { class: "note", text: "No problems found in the file." }),
      table(["Task type", "Worker model", "For"], (cat.tasks || []).map((t) => [t.type, t.model, t.description || ""]), { empty: "no task types" }),
      el("p", { class: "note", text: "Orchestrator default: " + ((cat.orchestrator && cat.orchestrator.default) || "none") + " · local orchestrators " + (cat.orchestrator && cat.orchestrator.allow_local ? "allowed" : "not allowed") })),
    panel("Models on the gateway key", { accent: "acc-purple" },
      table(["Model", "Label", "Route", "Provider", "Roles", "State", { label: "In / Mtok", r: true }, { label: "Out / Mtok", r: true }],
        (cat.models || []).map((m) => [m.id, m.label, m.route, m.provider, (m.roles || []).join(", "),
          m.available ? chip("available", "chip-st chip-ok") : chip(modelReasonText(m.reason), "chip-st chip-bad"),
          m.price ? "$" + m.price.input_per_mtok : "—", m.price ? "$" + m.price.output_per_mtok : "—"]), { empty: "no models" })),
    panel("The parsed file", {}, el("pre", { class: "json", text: pretty(res.index ?? {}) })));
}

/* ---------- limits and privacy ---------- */

async function limits(root, ctx) {
  const state = await api.get("/api/v1/admin/settings");
  if (!ctx.alive()) return;
  const saved = () => ctx.refreshCatalogue();
  const groups = [
    ["Defaults", (k) => k.startsWith("defaults.") || k.startsWith("orchestrator."), ""],
    ["Limits", (k) => k.startsWith("limits."), "acc-yellow"],
    ["Privacy", (k) => k.startsWith("privacy."), "acc-magenta"],
  ];
  const known = (k) => k.startsWith("search.") || groups.some(([, want]) => want(k));
  const panels = groups.map(([title, want, accent]) => settingsPanel(title, state, want, saved, accent));
  if (Object.keys(state.schema).some((k) => !known(k))) panels.push(settingsPanel("Other", state, (k) => !known(k), saved));
  fill(root,
    panels.map((p) => p.node),
    el("p", { class: "note", text: "Privacy: trace content is for admins and local models unless widened here. Widening is the owner's decision; every change is written to the audit log." }));
}

/* ---------- audit ---------- */

async function audit(root, ctx) {
  const res = await api.get("/api/v1/admin/audit", { limit: 200 });
  if (!ctx.alive()) return;
  fill(root, panel("Audit log", {},
    table(["Time (UTC)", "Actor", "Action", { label: "Detail", wrap: true }],
      (res.entries || []).map((e) => [time(e.ts), e.actor, e.action, cell(e.detail, 600)]), { empty: "no entries" })));
}

/* ---------- routing: health, slots and queue per model, the hold switch, the chain of every task ---------- */

/* the chip of a model's state: looked up, and the state is said in words beside the colour */
const STATE_CHIPS = { up: "chip chip-st chip-ok", down: "chip chip-st chip-bad", probing: "chip chip-st chip-warn" };
const HOLD_BUTTONS = ["down", "probe"];

const list = (v) => (Array.isArray(v) ? v : []);
const count = (v) => (typeof v === "number" && Number.isFinite(v) ? int(v) : "—");

function stateWords(model) {
  const health = model.health || {};
  const words = [modelStateText(health.state)];
  if (health.hold) words.push("held by an admin");
  if (model.available === false && model.reason && model.reason !== "down") words.push(modelReasonText(model.reason));
  return words.join(" · ");
}

function breakerWords(health) {
  const parts = [];
  if (typeof health.failures === "number" && health.failures > 0) parts.push(health.failures === 1 ? "1 failure in a row" : int(health.failures) + " failures in a row");
  if (health.last_error) parts.push("last: " + cell(health.last_error, 80));
  if (typeof health.retry_in_s === "number" && health.retry_in_s > 0) parts.push("tried again in " + Math.ceil(health.retry_in_s) + " s");
  const t = health.transitions || {};
  // the breaker's own changes: a hold is said in its own column and counts as none (9.10)
  if (typeof t.down === "number" && t.down > 0) parts.push("went down " + (t.down === 1 ? "once" : int(t.down) + " times"));
  return parts.length ? parts.join(" · ") : "closed";
}

function holdWords(health) {
  if (!health.hold) return "Not held.";
  return "Held: " + holdText(health.hold) + (health.held_until != null ? " (until " + time(health.held_until) + " UTC)" : "") + ".";
}

/* one row per model, made once and then written to: the buttons stay where they are between two reads */
function modelRow(id, hold) {
  const state = el("span", { class: "chip" });
  const cells = {
    facts: el("span", { class: "note route-facts" }),
    slots: el("td", { class: "r" }), runs: el("td", { class: "r" }), queue: el("td", { class: "wrap" }),
    breaker: el("td", { class: "wrap" }), held: el("span", { class: "note route-held" }),
  };
  const buttons = Object.fromEntries(HOLD_BUTTONS.map((kind) => [kind, button(holdText(kind), () => hold(id, kind), { class: "btn btn-mini" })]));
  const release = button("Release", () => hold(id, "off"), { class: "btn btn-mini" });
  const tr = el("tr", { "data-model": id },
    el("td", { class: "wrap" }, el("span", { class: "mono", text: id }), cells.facts),
    el("td", {}, state), cells.slots, cells.runs, cells.queue, cells.breaker,
    el("td", { class: "wrap" }, cells.held, el("div", { class: "toolbar route-hold" }, HOLD_BUTTONS.map((k) => buttons[k]), release)));
  return {
    tr,
    update(model, busy) {
      const health = model.health || {};
      const queue = model.queue || {};
      setText(cells.facts, [model.route, list(model.capabilities).join(", "), model.intermittent ? "intermittent" : null].filter(Boolean).join(" · "));
      setClass(state, Object.hasOwn(STATE_CHIPS, health.state) ? STATE_CHIPS[health.state] : "chip chip-st chip-none");
      setText(state, stateWords(model));
      if (state.title !== state.textContent) state.title = state.textContent;
      setText(cells.slots, count(queue.in_flight) + " of " + count(model.slots));
      setText(cells.runs, count(queue.runs));
      setText(cells.queue, count(queue.queued) + (queue.queued > 0 && queue.oldest_wait_ms != null ? " · oldest waits " + ms(queue.oldest_wait_ms) : ""));
      setText(cells.breaker, breakerWords(health));
      setText(cells.held, holdWords(health));
      for (const kind of HOLD_BUTTONS) {
        const off = busy || health.hold === kind;
        setDisabled(buttons[kind], off);
      }
      const none = busy || !health.hold;
      setDisabled(release, none);
    },
  };
}

/* the dry-run selection of a task, for an empty taint: why this model, and what became of each candidate */
function dryRunWords(selection) {
  if (!selection || typeof selection !== "object") return "";
  const lead = selectionText(selection) || selectReasonText(selection.reason);
  const each = list(selection.candidates).filter((c) => c && typeof c === "object").map((c) =>
    String(c.model) + ": " + selectVerdictText(c.verdict) + (c.verdict === "skipped" ? " (" + selectWhyText(c.why) + ")" : ""));
  return [lead, ...each].filter(Boolean).join("; ");
}

function gatewayWords(gateway) {
  const g = gateway || {};
  return "Gateway: " + count(g.in_flight) + " of " + count(g.limit) + " calls in flight · " +
    (g.prices_age_s == null ? "prices not read yet" : "prices read " + Math.round(g.prices_age_s) + " s ago") +
    (g.unreachable ? " · NOT REACHABLE: calls are retried, and no model is marked down for it" : "");
}

async function routing(root, ctx) {
  const status = note("status-bar");
  const gateway = el("p", { class: "note route-gateway" });
  const warnings = el("div", { class: "route-warnings" });
  const body = el("tbody");
  const tasks = el("div", { class: "route-tasks" });
  const rows = new Map();
  let order = "";
  let drawn = "";
  let busy = false;
  let last = null;

  function draw(res) {
    last = res;
    const models = list(res.models).filter((m) => m && typeof m.id === "string");
    const ids = models.map((m) => m.id).join("\n");
    if (ids !== order) {
      order = ids;
      for (const id of [...rows.keys()]) if (!models.some((m) => m.id === id)) rows.delete(id);
      for (const m of models) if (!rows.has(m.id)) rows.set(m.id, modelRow(m.id, hold));
      // a row that stays is not taken out of the table: the button an admin is on keeps the keyboard
      place(body, models.length ? models.map((m) => rows.get(m.id).tr) : el("tr", {}, el("td", { colspan: 7, class: "dim", text: "the index lists no model" })));
    }
    for (const m of models) rows.get(m.id).update(m, busy);
    setText(gateway, gatewayWords(res.gateway));

    const rest = JSON.stringify([res.index, res.tasks]);
    if (rest === drawn) return;
    drawn = rest;
    const index = res.index || {};
    const warned = list(index.warnings).map(String);
    fill(warnings,
      el("p", { class: "note", text: "Model index version " + (index.version ?? "unknown") + "." }),
      warned.length ? el("ul", { class: "turn-notes" }, warned.map((w) => el("li", { class: "warn", text: w })))
                    : el("p", { class: "note", text: "The index has no warnings." }));
    fill(tasks, table(["Task", { label: "Chain", wrap: true }, "Spread", "Needs", "Runs on now", { label: "Dry run", wrap: true }],
      list(res.tasks).filter((t) => t && typeof t === "object").map((t) => [
        t.type, list(t.models).join(" \u2192 "), t.spread ? "over the chain" : "no", list(t.needs).join(", ") || "nothing",
        t.effective == null ? chip("no model", "chip-st chip-bad") : String(t.effective), dryRunWords(t.selection)]),
      { empty: "no task types" }));
  }

  const load = latest(() => api.get(ROUTING), (res) => { if (ctx.alive()) draw(res || {}); });

  async function hold(model, kind) {
    if (busy) return;
    busy = true;
    if (last) draw(last);
    say(status, "Working…");
    let said, bad = false;
    try {
      await api.post(ROUTING + "/hold", { model, hold: kind });
      said = kind === "off" ? model + " is released: calls go to it again." : model + " is held: " + holdText(kind) + ".";
      ctx.refreshCatalogue();   /* the header pill of every user says it too */
    } catch (e) {
      said = message(e, "the hold was refused");
      bad = true;
    }
    busy = false;
    load.wrote();             /* a read from before the hold does not bring the old state back */
    try { await load(); } catch { if (last) draw(last); }
    if (ctx.alive()) say(status, said, bad);
  }

  fill(root, el("div", { class: "conn" }, status, el("div", { class: "stack" },
    panel("Models", { accent: "acc-purple" },
      el("p", { class: "prose", text: "What the engine knows about each model right now. A model that stops answering is skipped by itself and tried again later. The hold is for a model you are about to switch off: \u201c" + holdText("down") + "\u201d sends it no call for 12 hours or until it is released; \u201c" + holdText("probe") + "\u201d lets one real call try it every 5 minutes and releases itself on the first answer. A hold survives a restart." }),
      el("div", { class: "table-wrap" }, el("table", { class: "tbl route-models" },
        el("thead", {}, el("tr", {}, ["Model", "State", "Slots in use", "Runs", "Queue", "Breaker", "Hold"].map((h, i) =>
          el("th", { scope: "col", class: i === 2 || i === 3 ? "r" : null, text: h })))),
        body)),
      gateway),
    panel("Tasks", {},
      el("p", { class: "prose", text: "The chain of models of each task type, the model a worker of that type would get now, and how the choice was made for a run that holds no data yet." }),
      tasks),
    panel("Index warnings", { accent: "acc-yellow" }, warnings))));

  await load();

  /* read again every 5 seconds while this page is the one shown; `ctx.every` is the timer of a test */
  const every = ctx.every || ((interval, fn) => { const id = setInterval(fn, interval); return () => clearInterval(id); });
  let stop = null;
  stop = every(ROUTING_POLL_MS, () => {
    if (!ctx.alive()) { if (stop) stop(); return; }
    if (typeof document !== "undefined" && document.hidden) return;
    if (busy) return;
    load().then(
      () => { if (ctx.alive() && status.textContent.startsWith("Not read")) say(status, ""); },
      (e) => { if (ctx.alive()) say(status, "Not read again: " + message(e, "the harness does not answer") + " What is shown may be out of date.", true); });
  });
}

const PAGES = { connections, search, models, limits, audit, routing };

/* ctx: {alive() -> bool, isAdmin, catalogue() -> object, refreshCatalogue()} */
export async function render(root, tab, ctx) {
  const current = ADMIN_ROUTES.includes(tab) ? tab : ADMIN_ROUTES[0];
  const tabs = el("div", { class: "tablist", role: "tablist", "aria-label": "Admin pages" }, ADMIN_ROUTES.map((t) => {
    const a = link("#/admin/" + t, TAB_LABELS[t], { class: "tab", role: "tab", "aria-selected": String(t === current) });
    return a;
  }));
  const page = el("div", { class: "admin-page stack" }, el("p", { class: "note", text: "Loading…" }));
  fill(root, el("div", { class: "admin" }, el("nav", { class: "tabs" }, tabs), page));
  if (!ctx.isAdmin) {
    fill(page, el("div", { class: "empty", text: "These pages are for admins." }));
    return;
  }
  try {
    await PAGES[current](page, ctx);
  } catch (e) {
    if (!ctx.alive()) return;
    fill(page, el("div", { class: "empty note err", text: e && e.code === "not_admin" ? "These pages are for admins." : message(e, "the page could not be loaded") }));
  }
}
