/* Safe DOM construction. Trace content is whatever was sent to a model or returned by one, so nothing in this app ever
   parses a string as markup: text goes in through textContent, attributes through a small allowlist, and
   links through `link()` which only accepts in-app hash routes or https URLs. */

const SVGNS = "http://www.w3.org/2000/svg";
const BLOCKED_ATTR = /^(on|style$|href$|src$|srcdoc$|action$|formaction$|xlink:)/i;

function apply(node, attrs) {
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") node.setAttribute("class", v);
    else if (k === "text") node.textContent = String(v);
    else if (BLOCKED_ATTR.test(k)) throw new Error("attribute not allowed: " + k);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
}

export function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  apply(n, attrs);
  for (const k of kids.flat()) if (k != null && k !== false) n.append(k);
  return n;
}

export function svg(tag, attrs = {}, ...kids) {
  const n = document.createElementNS(SVGNS, tag);
  apply(n, attrs);
  for (const k of kids) if (k != null) n.append(k);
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
/* Rebuild a container only when the data it shows changed. */
export function swap(node, key, build) {
  if (!node || node._key === key) return;
  node._key = key;
  node.replaceChildren(...[build()].flat().filter((k) => k != null));
}
export function on(node, type, fn, opts) {
  node.addEventListener(type, fn, opts);
  return node;
}

export function button(label, onClick, attrs = {}) {
  return on(el("button", { type: "button", class: "btn", ...attrs, text: label }), "click", onClick);
}

export function panel(title, { accent = "", span = "", tag = null } = {}, ...kids) {
  const id = "p-" + title.toLowerCase().replace(/[^a-z0-9]+/g, "-") + "-" + (panel.n = (panel.n || 0) + 1);
  const head = el("div", { class: "panel-h" }, el("h2", { id, text: title }), tag);
  return el("section", { class: ["panel", accent, span].filter(Boolean).join(" "), "aria-labelledby": id }, head, ...kids);
}

export function chip(text, cls = "") {
  return el("span", { class: ("chip " + cls).trim(), text, title: text });
}
/* A table from rows of cells. Cells are strings (rendered as text) or nodes built by this module. */
export function table(headers, rows, { empty = "nothing to show", caption = null, cls = null } = {}) {
  const head = el("tr", {}, headers.map((h) => el("th", { scope: "col", class: h.r ? "r" : null, text: h.label ?? h })));
  const body = rows.length
    ? rows.map((cells) => el("tr", {}, cells.map((c, i) => {
        const td = el("td", { class: [headers[i]?.r ? "r" : "", headers[i]?.wrap ? "wrap" : ""].join(" ").trim() || null });
        if (c instanceof Node) td.append(c);
        else { td.textContent = c == null ? "—" : String(c); if (c != null) td.title = String(c); }
        return td;
      })))
    : [el("tr", {}, el("td", { colspan: headers.length, class: "dim", text: empty }))];
  return el("div", { class: "table-wrap" },
    el("table", { class: cls ? "tbl " + cls : "tbl" }, caption ? el("caption", { class: "note", text: caption }) : null, el("thead", {}, head), el("tbody", {}, body)));
}

export function meter(fraction, { capped = false, color = null } = {}) {
  const i = el("i");
  i.style.transform = `scaleX(${Math.max(0, Math.min(1, fraction || 0)).toFixed(3)})`;
  if (color) i.style.setProperty("--mc", color);
  return el("div", { class: capped ? "meter capped" : "meter", "aria-hidden": "true" }, i);
}
