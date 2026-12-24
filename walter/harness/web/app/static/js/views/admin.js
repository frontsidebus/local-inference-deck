/* The admin pages: connections (MCP servers and their tools), search, models, limits and privacy, audit.

   Onboarding a server means reading what it says about itself before any of it reaches a model: every
   tool arrives disabled, its full description and schema are shown as text, and a tool whose definition
   changed shows the approved version next to the new one until an admin accepts it.
   Secrets are write-only here as everywhere: the server reports only whether one is stored, and a field
   that took one is emptied as soon as the server has stored it.
   What a change led to is said where the admin is looking: the onboarding form answers beside its own
   button, and the list of servers, which can be many screens long, answers in a line that stays at the
   top of the page while it scrolls. */

import * as api from "../api.js";
import { button, checkbox, chip, el, field, fill, link, note, on, panel, setClass, setText, table } from "../dom.js";
import { cell, pretty, time } from "../fmt.js";
import { ADMIN_TABS } from "../state.js";
import { classText, modelReasonText, serverStateText, statusClass } from "../words.js";

const TAB_LABELS = { connections: "Connections", search: "Search", models: "Models", limits: "Limits and privacy", audit: "Audit" };
const HEADER_CHOICES = ["Authorization", "X-API-Key"];
const SERVERS = "/api/v1/admin/mcp/servers";

const message = (e, fallback) => (e && e.message ? e.message : fallback);

function say(status, text, bad = false) {
  setClass(status, status.getAttribute("class").split(/\s+/).filter((c) => c && c !== "err").concat(bad ? ["err"] : []).join(" "));
  setText(status, text);
}

function textInput(attrs = {}) {
  return el("input", { type: "text", autocomplete: "off", spellcheck: "false", ...attrs });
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

/* one setting -> {node, read() -> value, or throws an Error with words for the user} */
export function settingControl(key, spec, value) {
  const kind = kindOf(spec, value);
  const help = [spec && spec.help, spec && spec.min != null ? "from " + spec.min : null, spec && spec.max != null ? "to " + spec.max : null,
                spec && spec.default !== undefined ? "default " + (spec.default === "" || (Array.isArray(spec.default) && !spec.default.length) ? "empty" : cell(spec.default)) : null].filter(Boolean).join(" · ");
  let control, read;
  if (kind === "enum") {
    control = el("select", {}, spec.enum.map((v) => { const o = el("option", { value: String(v), text: String(v) }); o.selected = v === value; return o; }));
    read = () => spec.enum.find((v) => String(v) === control.value);
  } else if (kind === "bool") {
    const box = checkbox(key, value === true);
    box.append(el("span", { class: "note set-help", text: help }));
    return { key, node: el("div", { class: "set set-bool" }, box), read: () => box.box.checked };
  } else if (kind === "int" || kind === "float") {
    control = el("input", { type: "number", step: kind === "int" ? "1" : "any", min: spec && spec.min, max: spec && spec.max, inputmode: kind === "int" ? "numeric" : "decimal" });
    control.value = value == null ? "" : String(value);
    read = () => {
      const n = Number(control.value);
      if (control.value.trim() === "" || !Number.isFinite(n) || (kind === "int" && !Number.isInteger(n))) throw new Error(key + ": a " + (kind === "int" ? "whole " : "") + "number is needed");
      return n;
    };
  } else if (kind === "list") {
    control = el("textarea", { rows: "4", spellcheck: "false", placeholder: "one per line" });
    control.value = (Array.isArray(value) ? value : []).join("\n");
    read = () => control.value.split(/[\n,]/).map((s) => s.trim()).filter(Boolean);
  } else {
    control = textInput();
    control.value = value == null ? "" : String(value);
    read = () => control.value.trim();
  }
  return { key, node: el("div", { class: "set" }, field(key, control), help ? el("p", { class: "note set-help", text: help }) : null), read };
}

/* a panel with the settings whose key passes `want`, and a save button that sends only what changed */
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
    save.disabled = true;
    try {
      const res = await api.put("/api/v1/admin/settings", changed);
      onSaved(res, "Saved: " + Object.keys(changed).join(", ") + ".");
    } catch (e) {
      save.disabled = false;
      status.setAttribute("class", "note err");
      setText(status, message(e, "the settings were not saved"));
    }
  }, { class: "btn btn-go" });
  return { node: panel(title, { accent }, el("div", { class: "sets" }, controls.map((c) => c.node)), el("div", { class: "toolbar" }, save, status)), status };
}

/* ---------- connections ---------- */

function toolRow(server, tool, act, open) {
  const key = server.slug + "/" + tool.name;
  const changed = tool.status === "changed";
  const enable = checkbox(changed ? "Accept the new definition and enable" : "Enabled", tool.enabled,
    (checked) => act(() => api.patch(SERVERS + "/" + api.seg(server.slug) + "/tools/" + api.seg(tool.name),
      // enabling approves the definition drawn in this row: its hash goes along, and the server refuses another
      checked ? { enabled: true, hash: tool.hash } : { enabled: false })),
    { disabled: tool.status === "missing" && !tool.enabled });
  const policy = el("select", { "aria-label": "Approval policy of " + tool.name },
    [["ask", "ask before every call"], ["auto", "run without asking"]].map(([v, label]) => { const o = el("option", { value: v, text: label }); o.selected = tool.policy === v; return o; }));
  on(policy, "change", () => act(() => api.patch(SERVERS + "/" + api.seg(server.slug) + "/tools/" + api.seg(tool.name), { policy: policy.value })));

  const definition = (title, d) => el("div", { class: "def" },
    el("h4", { text: title }),
    el("pre", { class: "json", text: d.description || "(no description)" }),
    el("pre", { class: "json", text: pretty(d.input_schema ?? {}) }));
  const body = changed && tool.previous
    ? el("div", { class: "defs" }, definition("Approved before", tool.previous), definition("What the server sends now", tool))
    : definition("Description and input schema, as the server sent them", tool);

  const details = el("details", { class: "tooldef" },
    el("summary", {},
      el("span", { class: "mono", text: tool.name }),
      el("span", { class: "tag", text: tool.exposed_as || "" }),
      chip(tool.status, tool.status === "ok" ? "chip-st chip-ok" : tool.status === "changed" ? "chip-st chip-warn" : "chip-st chip-bad"),
      tool.enabled ? chip("enabled · " + tool.policy, "chip-st chip-ok") : chip("disabled", "chip-none chip-st"),
      tool.read_only_hint ? el("span", { class: "note", title: "What the server says about itself. It never changes policy.", text: "says it is read-only" }) : null),
    changed ? el("p", { class: "note warn", text: "This tool's definition changed after it was approved. It stays disabled until an admin has read both versions and accepts the new one." }) : null,
    tool.status === "missing" ? el("p", { class: "note warn", text: "The server no longer lists this tool." }) : null,
    body,
    el("div", { class: "toolbar" }, enable, field("Policy", policy)));
  details.open = open.has(key);
  on(details, "toggle", () => { if (details.open) open.add(key); else open.delete(key); });
  return details;
}

function serverPanel(server, act, open, confirm) {
  const own = server.kind === "onboarded";
  const base = SERVERS + "/" + api.seg(server.slug);
  const facts = el("dl", { class: "kv kv2" });
  const fact = (k, v) => { if (v != null && v !== "") facts.append(el("dt", { text: k }), el("dd", { text: String(v) })); };
  fact("slug", server.slug);
  fact("address", server.url);
  fact("protocol era", server.era);
  fact("data class", server.data_class ? server.data_class + " (" + classText(server.data_class) + ")" : null);
  fact("credentials", server.auth_header ? server.auth_header + (server.has_secret ? ": stored" : ": missing on this host") : server.has_secret ? "stored" : "none");
  fact("last checked", server.last_checked ? time(server.last_checked) + " UTC" : null);
  fact("detail", server.detail);

  const actions = [
    checkbox("Enabled", server.enabled, (checked) => act(() => api.patch(base, { enabled: checked }))),
    button("Refresh tools", () => act(() => api.post(base + "/refresh", {})), { class: "btn btn-mini" }),
  ];
  let manage = null;
  if (own) {
    const name = textInput({ "aria-label": "Name", maxlength: "80" });
    name.value = server.name || "";
    const header = headerPicker(server.auth_header);
    manage = el("details", { class: "manage" }, el("summary", { text: "Rename, credentials, remove" }),
      el("div", { class: "toolbar" }, field("Name", name),
        button("Rename", () => act(() => api.patch(base, { name: name.value.trim() })), { class: "btn btn-mini" })),
      el("div", { class: "toolbar" }, header.node,
        button("Replace credentials", () => act(async () => { await api.patch(base, { auth: header.read(true) }); header.clear(); }), { class: "btn btn-mini" }),
        button("Remove credentials", () => act(() => api.patch(base, { auth: null })), { class: "btn btn-mini neg" })),
      el("div", { class: "toolbar" },
        button(confirm.has(server.slug) ? "Really remove this server?" : "Remove server", () => {
          if (!confirm.has(server.slug)) { confirm.add(server.slug); act(null); return; }
          confirm.delete(server.slug);
          act(() => api.del(base));
        }, { class: "btn btn-mini neg" })));
    manage.open = open.has(server.slug + "#manage");
    on(manage, "toggle", () => { if (manage.open) open.add(server.slug + "#manage"); else open.delete(server.slug + "#manage"); });
  }
  const tools = server.tools || [];
  const enabled = tools.filter((t) => t.enabled).length;
  return panel(server.name || server.slug, { accent: own ? "acc-purple" : "", tag: el("span", { class: "chips" }, el("span", { class: "tag", text: server.kind }), chip(serverStateText(server.state), statusClass(server.state))) },
    facts,
    el("div", { class: "toolbar" }, actions),
    manage,
    el("h3", { text: "Tools: " + enabled + " of " + tools.length + " enabled" + (own ? " (at most 30)" : "") }),
    tools.length ? el("div", { class: "tooldefs" }, tools.map((t) => toolRow(server, t, act, open))) : el("p", { class: "note", text: "No tools known." }));
}

/* header name and value; read(required) -> {header, value} or null, or throws; clear() empties the value,
   which is write-only, and reset() the whole picker */
function headerPicker(current = null) {
  const custom = !!current && !HEADER_CHOICES.includes(current);
  const choice = el("select", { "aria-label": "Credential header" },
    el("option", { value: "", text: "no credentials" }),
    HEADER_CHOICES.map((h) => el("option", { value: h, text: h })),
    el("option", { value: "other", text: "another header…" }));
  choice.value = custom ? "other" : current || "";
  const other = textInput({ "aria-label": "Header name", placeholder: "X-…-Key or X-…-Token", maxlength: "60", hidden: !custom });
  if (custom) other.value = current;
  const value = el("input", { type: "password", autocomplete: "off", "aria-label": "Header value", placeholder: "value (write-only)", maxlength: "4096" });
  on(choice, "change", () => { other.hidden = choice.value !== "other"; });
  return {
    node: el("span", { class: "toolbar" }, field("Header", choice), other, field("Value", value)),
    read(required = false) {
      const header = choice.value === "other" ? other.value.trim() : choice.value;
      if (!header) { if (required) throw new Error("Pick the header the credentials go into."); return null; }
      if (!value.value) throw new Error("The header value is empty.");
      return { header, value: value.value };
    },
    clear() { value.value = ""; },
    reset() { value.value = ""; other.value = ""; other.hidden = true; choice.value = ""; },
  };
}

async function connections(root, ctx) {
  const open = new Set();
  const confirm = new Set();
  const status = note("status-bar");   /* changes to the servers listed: stays in view while the list scrolls */
  const added = note();                /* the onboarding form: in its toolbar, beside the button */
  const list = el("div", { class: "stack" });
  let servers = [];

  const drawList = () => fill(list, servers.length ? servers.map((s) => serverPanel(s, act, open, confirm)) : el("div", { class: "empty", text: "No servers." }));

  /* run one change, then read the list again: the server is the only record of its state. The outcome is
     written to `where`; the other status line is emptied, so that only the last change is spoken for. */
  async function act(change, where = status) {
    if (!change) { drawList(); return; }
    say(where === status ? added : status, "");
    say(where, "Working…");
    try {
      const said = await change();   /* a change may return its own words; most return what the server sent */
      say(where, typeof said === "string" && said ? said : "Done.");
    } catch (e) {
      say(where, message(e, "the change was refused"), true);
    }
    await reload();
  }
  async function reload() {
    const res = await api.get(SERVERS);
    if (!ctx.alive()) return;
    servers = res.servers || [];
    drawList();
  }

  const name = textInput({ maxlength: "80", placeholder: "Docs search" });
  const url = textInput({ maxlength: "2000", inputmode: "url", placeholder: "the https address of its MCP endpoint" });
  const header = headerPicker();
  const add = button("Probe and add", async () => {
    add.disabled = true;
    try {
      await act(async () => {
        if (!name.value.trim() || !url.value.trim()) throw new Error("A name and an https address are needed.");
        const made = await api.post(SERVERS, { name: name.value.trim(), url: url.value.trim(), auth: header.read(false) });
        /* stored: nothing of it stays in the page, the credential least of all */
        name.value = ""; url.value = ""; header.reset();
        const count = ((made && made.tools) || []).length;
        return "Added " + ((made && (made.name || made.slug)) || "the server") + ": "
          + (count ? (count === 1 ? "its 1 tool is" : "its " + count + " tools are") + " listed above, disabled until you enable them." : "it lists no tools.");
      }, added);
    } finally { add.disabled = false; }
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

async function search(root, ctx, flash = "") {
  const state = await api.get("/api/v1/admin/settings");
  if (!ctx.alive()) return;
  const form = settingsPanel("Web search and fetch", state, (k) => k.startsWith("search."), (_, msg) => { ctx.refreshCatalogue(); search(root, ctx, msg); });
  if (flash) setText(form.status, flash);

  const key = el("input", { type: "password", autocomplete: "off", maxlength: "4096", "aria-label": "API key" });
  const keyNote = note();
  const secret = panel("Provider key", { accent: "acc-yellow" },
    el("p", { class: "prose", text: "The key of the API provider (tavily) is stored in a file on the backend, outside the backups. It is never shown again." }),
    el("div", { class: "toolbar" }, field("Key", key), button("Store key", async () => {
      if (!key.value) { keyNote.setAttribute("class", "note err"); setText(keyNote, "The key is empty."); return; }
      try {
        const res = await api.put("/api/v1/admin/search/secret", { provider: "tavily", key: key.value });
        key.value = "";
        keyNote.setAttribute("class", "note");
        setText(keyNote, res && res.has_secret ? "Stored for " + res.provider + "." : "Not stored.");
      } catch (e) { keyNote.setAttribute("class", "note err"); setText(keyNote, message(e, "the key was not stored")); }
    }), keyNote));

  const query = textInput({ maxlength: "400", placeholder: "a test query" });
  const out = el("div", {});
  const run = async () => {
    if (!query.value.trim()) return;
    fill(out, el("p", { class: "note", text: "Searching…" }));
    try {
      const res = await api.post("/api/v1/admin/search/test", { query: query.value.trim() });
      if (!ctx.alive()) return;
      fill(out,
        el("p", { class: res.ok ? "note" : "note err", text: (res.ok ? "The provider " + res.provider + " answered." : "The provider " + (res.provider || "") + " failed: " + (res.error || "no detail")) }),
        el("ol", { class: "hits" }, (res.results || []).map((h) => el("li", {},
          el("strong", { text: h.title || "(no title)" }), " ", el("span", { class: "mono dim", text: h.url || "" }),
          el("p", { class: "note", text: h.snippet || "" })))));
    } catch (e) { fill(out, el("p", { class: "note err", text: message(e, "the test failed") })); }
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

async function limits(root, ctx, flash = "") {
  const state = await api.get("/api/v1/admin/settings");
  if (!ctx.alive()) return;
  const saved = (_, msg) => { ctx.refreshCatalogue(); limits(root, ctx, msg); };
  const groups = [
    ["Defaults", (k) => k.startsWith("defaults.") || k.startsWith("orchestrator."), ""],
    ["Limits", (k) => k.startsWith("limits."), "acc-yellow"],
    ["Privacy", (k) => k.startsWith("privacy."), "acc-magenta"],
  ];
  const known = (k) => k.startsWith("search.") || groups.some(([, want]) => want(k));
  const panels = groups.map(([title, want, accent]) => settingsPanel(title, state, want, saved, accent));
  if (Object.keys(state.schema).some((k) => !known(k))) panels.push(settingsPanel("Other", state, (k) => !known(k), saved));
  fill(root,
    flash ? el("p", { class: "note", role: "status", text: flash }) : null,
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

const PAGES = { connections, search, models, limits, audit };

/* ctx: {alive() -> bool, isAdmin, catalogue() -> object, refreshCatalogue()} */
export async function render(root, tab, ctx) {
  const current = ADMIN_TABS.includes(tab) ? tab : ADMIN_TABS[0];
  const tabs = el("div", { class: "tablist", role: "tablist", "aria-label": "Admin pages" }, ADMIN_TABS.map((t) => {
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
