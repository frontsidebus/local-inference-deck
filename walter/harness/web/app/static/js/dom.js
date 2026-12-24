/* Safe DOM construction. What this app shows was written by a model, a tool or a third-party server, so
   nothing here ever parses a string as markup: text goes in as text, attributes through a small
   allow-list, and links through `link()`, which only accepts in-app hash routes or https URLs. */

/* The attributes an element may be given. Nothing that carries script, style or an address is on the list:
   an anchor gets its address from `link()` (here) or from md.js, both of which check it first. */
const ALLOWED_ATTR = new Set([
  "id", "title", "type", "role", "value", "name", "for", "lang", "hidden", "disabled", "open", "rows", "colspan",
  "scope", "placeholder", "maxlength", "min", "max", "step", "tabindex", "autocomplete", "spellcheck", "inputmode",
  "rel", "target",
]);
const ALLOWED_PREFIX = /^(?:aria|data)-[a-z0-9-]+$/;

function apply(node, attrs) {
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") node.setAttribute("class", v);
    else if (k === "text") node.textContent = String(v);
    else if (!ALLOWED_ATTR.has(k) && !ALLOWED_PREFIX.test(k)) throw new Error("attribute not allowed: " + k);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
}

export function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  apply(n, attrs);
  for (const k of kids.flat(Infinity)) if (k != null && k !== false) n.append(k);
  return n;
}

/* An anchor to an in-app route ("#/...") or to an https URL. Anything else renders as plain text. */
export function link(target, text, attrs = {}) {
  const t = String(target);
  if (t.startsWith("#/")) {
    const a = el("a", { ...attrs, text });
    a.href = t;
    return a;
  }
  let url = null;
  try { url = new URL(t); } catch { /* not a URL */ }
  if (!url || url.protocol !== "https:") return el("span", { ...attrs, text });
  const a = el("a", { ...attrs, text, rel: "noopener noreferrer", target: "_blank" });
  a.href = url.href;
  return a;
}

export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));

/* Writes are skipped when nothing changed, so an idle refresh repaints nothing. */
export function setText(node, text) {
  if (node && node.textContent !== text) node.textContent = text;
}
export function setClass(node, cls) {
  if (node && node.getAttribute("class") !== cls) node.setAttribute("class", cls);
}
export function setHidden(node, hidden) {
  if (node && node.hidden !== hidden) node.hidden = hidden;
}
export function fill(node, ...kids) {
  node.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false));
  return node;
}
export function on(node, type, fn, opts) {
  node.addEventListener(type, fn, opts);
  return node;
}

export function button(label, onClick, attrs = {}) {
  return on(el("button", { type: "button", class: "btn", ...attrs, text: label }), "click", onClick);
}

export function panel(title, { accent = "", tag = null } = {}, ...kids) {
  const id = "p-" + title.toLowerCase().replace(/[^a-z0-9]+/g, "-") + "-" + (panel.n = (panel.n || 0) + 1);
  const head = el("div", { class: "panel-h" }, el("h2", { id, text: title }), tag);
  return el("section", { class: ["panel", accent].filter(Boolean).join(" "), "aria-labelledby": id }, head, ...kids);
}

export function chip(text, cls = "") {
  return el("span", { class: ("chip " + cls).trim(), text, title: text });
}

/* A table from rows of cells. Cells are strings (rendered as text) or nodes built by this module. */
export function table(headers, rows, { empty = "nothing to show", cls = null } = {}) {
  const head = el("tr", {}, headers.map((h) => el("th", { scope: "col", class: h.r ? "r" : null, text: h.label ?? h })));
  const body = rows.length
    ? rows.map((cells) => el("tr", {}, cells.map((c, i) => {
        const td = el("td", { class: [headers[i]?.r ? "r" : "", headers[i]?.wrap ? "wrap" : ""].join(" ").trim() || null });
        if (c != null && typeof c === "object") td.append(c);
        else td.textContent = c == null ? "—" : String(c);
        return td;
      })))
    : [el("tr", {}, el("td", { colspan: headers.length, class: "dim", text: empty }))];
  return el("div", { class: "table-wrap" }, el("table", { class: cls ? "tbl " + cls : "tbl" }, el("thead", {}, head), el("tbody", {}, body)));
}

/* A labelled control */
export function field(label, control, attrs = {}) {
  return el("label", { class: "fld", ...attrs }, el("span", { text: label }), control);
}

export function checkbox(label, checked, onChange, attrs = {}) {
  const box = el("input", { type: "checkbox", ...attrs });
  box.checked = !!checked;
  if (onChange) on(box, "change", () => onChange(box.checked, box));
  const wrap = el("label", { class: "check" }, box, el("span", { text: label }));
  wrap.box = box;
  return wrap;
}

/* A status line that screen readers announce */
export function note(cls = "") {
  return el("p", { class: ("note " + cls).trim(), role: "status", "aria-live": "polite" });
}
