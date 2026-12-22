/* Hits table shared by Search, the Overview's call lists and the session page: selectable columns,
   expandable rows that load the whole document and show its text readably, click-to-filter values,
   and client-side export of the current page. Everything is rendered as text. */

import * as api from "./api.js";
import { button, el, on } from "./dom.js";
import { cell, conversation, fieldText, flatten, int, pick, toEpoch } from "./fmt.js";

const LONG = new Set(["request_text", "response_text", "reasoning_text", "request_json", "response_json", "error_message",
  "tool_input", "tool_result", "summary", "goal", "reason"]);
const COLLAPSED_CHARS = 1200;

/* One block of text: a labelled, pre-wrapped box. Long text starts collapsed to its beginning. */
export function textBlock(label, text, { role = "", note = null } = {}) {
  const s = text == null ? "" : String(text);
  const long = s.length > COLLAPSED_CHARS;
  const pre = el("pre", { class: "msg-b", tabindex: "0" });
  let open = !long;
  const paint = () => { pre.textContent = open ? s : s.slice(0, COLLAPSED_CHARS).trimEnd() + " …"; };
  const toggle = long ? button("", () => { open = !open; paint(); label2(); }, { class: "btn btn-mini" }) : null;
  const label2 = () => { if (toggle) { toggle.textContent = open ? "collapse" : `show all ${int(s.length)} characters`; toggle.setAttribute("aria-expanded", String(open)); } };
  paint();
  label2();
  const known = ["system", "developer", "user", "assistant", "tool", "error", "reasoning"].includes(role) ? role : "other";
  return el("div", { class: "msg role-" + known },
    el("div", { class: "msg-h" }, el("span", { class: "msg-r", text: label }),
      el("span", { class: "dim", text: `${int(s.length)} chars` + (note ? " · " + note : "") }), toggle),
    pre);
}

function pretty(text) {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

function metaList(doc, onFilter) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v] of flatten(doc)) {
    if (k.startsWith("_") || LONG.has(k) || v == null || v === "") continue;
    const scalar = typeof v !== "object";
    const ops = el("span", { class: "ops" });
    if (onFilter && scalar && k !== "timestamp") {
      ops.append(button("+", () => onFilter(k, v, false), { class: "btn btn-mini", "aria-label": `filter ${k} is this value`, title: "filter for this value" }),
        button("−", () => onFilter(k, v, true), { class: "btn btn-mini neg", "aria-label": `exclude ${k} with this value`, title: "exclude this value" }));
    }
    const shown = fieldText(k, v, 4000);
    dl.append(el("dt", { text: k }), ops, el("dd", { text: shown, title: shown === cell(v, 4000) ? null : cell(v, 400) }));
  }
  return dl;
}

/* A whole document, readably. `capped` names the fields the server cut. */
export function documentView(index, doc, { onFilter = null, capped = [], partial = null } = {}) {
  const cut = (f) => (capped.includes(f) ? "cut by the console" : null);
  const blocks = [];
  if (index === "spark-llm-calls") {
    if (doc.error_message) blocks.push(textBlock("error", doc.error_message, { role: "error", note: cut("error_message") }));
    const conv = typeof doc.request_json === "string" && !capped.includes("request_json") ? conversation(doc.request_json) : null;
    if (conv) {
      blocks.push(el("h3", { text: `Request · ${conv.length} message${conv.length === 1 ? "" : "s"}` }));
      for (const m of conv) blocks.push(textBlock(m.name ? `${m.role} · ${m.name}` : m.role, m.text, { role: m.role }));
    } else if (doc.request_text) {
      blocks.push(el("h3", { text: "Request" }), textBlock("request", doc.request_text, { note: cut("request_text") }));
    }
    if (doc.reasoning_text || doc.response_text) blocks.push(el("h3", { text: "Response" }));
    if (doc.reasoning_text) blocks.push(textBlock("reasoning", doc.reasoning_text, { role: "reasoning", note: cut("reasoning_text") }));
    if (doc.response_text) blocks.push(textBlock("assistant", doc.response_text, { role: "assistant", note: cut("response_text") }));
  } else {
    for (const f of ["goal", "tool_input", "tool_result", "summary", "reason", "error_message"]) {
      if (doc[f] == null || doc[f] === "") continue;
      blocks.push(textBlock(f, f === "tool_input" ? pretty(doc[f]) : doc[f], { role: f === "error_message" ? "error" : "", note: cut(f) }));
    }
  }
  const raw = el("pre", { class: "json", tabindex: "0", "aria-label": "document JSON" });
  const rawBox = on(el("details", {}, el("summary", { class: "note", text: "raw JSON" }), raw), "toggle", () => {
    if (rawBox.open && !raw.textContent) raw.textContent = JSON.stringify(doc, (k, v) => (k.startsWith("_") ? undefined : v), 2);
  });
  return el("div", { class: "doc" },
    partial ? el("p", { class: "note err", text: partial }) : null,
    metaList(doc, onFilter), ...blocks, rawBox);
}

/* The body of an expanded row: the whole document, fetched by its id; the clipped hit if that fails. */
function detail(index, hit, onFilter) {
  const box = el("div", {}, el("p", { class: "note", text: "loading the document…" }));
  if (!hit._id) {
    box.replaceChildren(documentView(index, hit, { onFilter, partial: hit._clipped ? "this document has no id to load it by: long text is shown clipped" : null }));
    return box;
  }
  const at = toEpoch(hit.timestamp);
  api.post("/api/v1/doc", { index, id: hit._id, at: at == null ? null : Math.floor(at) })
    .then((d) => box.replaceChildren(documentView(index, d.doc, { onFilter, capped: d.capped || [] })))
    .catch((e) => box.replaceChildren(documentView(index, hit, { onFilter, partial: `the whole document could not be loaded (${e.message}): long text is shown clipped` })));
  return box;
}

function valueCell(field, value, onFilter) {
  const td = el("td");
  const text = fieldText(field, value);
  if (!text) { td.textContent = "—"; td.setAttribute("class", "dim"); return td; }
  td.title = cell(value, 600);
  if (typeof value === "number") td.setAttribute("class", "r");
  if (field === "status") td.setAttribute("class", value === "failure" || value === "error" || value === "failed" ? "st-bad" : value === "success" || value === "ok" ? "st-ok" : "");
  const scalar = value != null && typeof value !== "object";
  if (onFilter && scalar && field !== "timestamp" && !LONG.has(field) && !field.startsWith("_")) {
    td.append(on(el("button", { type: "button", class: "val", text, "aria-label": `filter ${field} is ${text}; hold Alt to exclude` }),
      "click", (e) => onFilter(field, value, e.altKey)));
  } else td.textContent = text;
  return td;
}

/* hits: documents as a result page carries them. columns: field names. onFilter(field, value, negate) or null. */
export function hitsTable(index, hits, columns, { onFilter = null, empty = "nothing matches" } = {}) {
  const head = el("tr", {}, el("th", { scope: "col" }, el("span", { class: "dim", text: "" })), columns.map((c) => el("th", { scope: "col", text: c })));
  const body = el("tbody");
  if (!hits.length) body.append(el("tr", {}, el("td", { colspan: columns.length + 1, class: "dim", text: empty })));
  hits.forEach((hit, i) => {
    const toggle = el("button", { type: "button", class: "btn btn-mini", "aria-expanded": "false", "aria-label": "show document " + (i + 1), text: "▸" });
    const row = el("tr", {}, el("td", {}, toggle), columns.map((c) => valueCell(c, pick(hit, c), onFilter)));
    let open = null;
    const flip = () => {
      if (open) { open.remove(); open = null; }
      else { open = el("tr", { class: "detail" }, el("td", { colspan: columns.length + 1 }, detail(index, hit, onFilter))); row.after(open); }
      toggle.setAttribute("aria-expanded", String(!!open));
      toggle.textContent = open ? "▾" : "▸";
      row.setAttribute("class", open ? "is-open" : "");
    };
    on(toggle, "click", flip);
    on(row, "dblclick", flip);
    body.append(row);
  });
  return el("div", { class: "table-wrap" }, el("table", { class: "tbl" }, el("thead", {}, head), body));
}

export function columnPicker(all, selected, onChange) {
  const menu = el("div", { class: "cols-menu" });
  for (const f of all) {
    const box = el("input", { type: "checkbox", checked: selected.includes(f) });
    on(box, "change", () => {
      const next = box.checked ? [...selected, f] : selected.filter((x) => x !== f);
      if (next.length) onChange(next); else box.checked = true;
    });
    menu.append(el("label", {}, box, f));
  }
  return el("details", { class: "cols" }, el("summary", { class: "btn", text: `columns (${selected.length})` }), menu);
}

/* ---- export of the page in view; built in the browser, nothing is requested from the server ---- */
export function download(name, mime, text) {
  const url = URL.createObjectURL(new Blob([text], { type: mime }));
  const a = el("a", { download: name });
  a.href = url;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/* CSV cell: quoted, and neutralised against spreadsheet formula injection (the text is not ours). */
export function csvCell(v) {
  let s = cell(v, 32000);
  if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
  return '"' + s.replace(/"/g, '""') + '"';
}

export function toCsv(hits, columns) {
  return [columns.map(csvCell).join(","), ...hits.map((h) => columns.map((c) => csvCell(pick(h, c))).join(","))].join("\r\n") + "\r\n";
}

export function exportButtons(getHits, getColumns, name) {
  const stamp = () => new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
  const clean = (h) => JSON.stringify(h, (k, v) => (k.startsWith("_") ? undefined : v));
  const hint = "this page as shown: long text is clipped (open a row for the whole document)";
  return [
    button("CSV", () => download(`${name}-${stamp()}.csv`, "text/csv", toCsv(getHits(), getColumns())), { title: "export " + hint }),
    button("NDJSON", () => download(`${name}-${stamp()}.ndjson`, "application/x-ndjson", getHits().map(clean).join("\n") + "\n"), { title: "export " + hint }),
  ];
}
