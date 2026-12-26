/* Safe DOM construction. What this app shows was written by a model, a tool or a third-party server, so
   nothing here ever parses a string as markup: text goes in as text, attributes through a small
   allow-list, and links through `link()`, which only accepts in-app hash routes or https URLs.

   Graphs are drawn through `svg()`, a second factory with its own, separate allow-lists: nothing that can
   load, link, script or style is on them, and colour comes from classes only. */

/* The attributes an element may be given. Nothing that carries script, style or an address is on the list:
   an anchor gets its address from `link()` (here) or from md.js, both of which check it first. */
const ALLOWED_ATTR = new Set([
  "id", "title", "type", "role", "value", "name", "for", "lang", "hidden", "disabled", "open", "rows", "colspan",
  "scope", "placeholder", "maxlength", "min", "max", "step", "tabindex", "autocomplete", "spellcheck", "inputmode",
  "rel", "target", "multiple", "accept",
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

/* ---------- SVG ---------- */

/* The elements and attributes a drawing may use. No anchor, no reference to another resource (use, image,
   foreignObject, marker, pattern), no script, style or animation element; no address, style, paint or event
   handler attribute. A number that reaches a geometry attribute is computed by layout code. */
const SVG_TAGS = new Set([
  "svg", "g", "path", "rect", "circle", "line", "polyline", "polygon", "text", "tspan", "title", "desc",
]);
const SVG_ATTR = new Set([
  "viewBox", "preserveAspectRatio", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "width", "height",
  "d", "points", "transform", "dx", "dy", "text-anchor", "role", "tabindex", "focusable", "id", "class", "text",
]);

/* The namespace of SVG, read from the page's own hidden <svg id="svg-ns">: no script holds the URL. */
let svgNamespace = null;
function svgNs() {
  if (svgNamespace) return svgNamespace;
  const probe = $("#svg-ns");
  const ns = probe ? probe.namespaceURI : null;
  const page = document.documentElement ? document.documentElement.namespaceURI : null;
  if (!ns || ns === page) throw new Error("the page has no svg element to read the namespace from");
  svgNamespace = ns;
  return ns;
}

const isSvg = (node) => !!svgNamespace && node.namespaceURI === svgNamespace;

export function svg(tag, attrs = {}, ...kids) {
  if (!SVG_TAGS.has(tag)) throw new Error("svg element not allowed: " + tag);
  const n = document.createElementNS(svgNs(), tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (!SVG_ATTR.has(k) && !ALLOWED_PREFIX.test(k)) throw new Error("svg attribute not allowed: " + k);
    if (k === "text") n.textContent = String(v);
    else n.setAttribute(k, v === true ? "" : String(v));
  }
  for (const k of kids.flat(Infinity)) if (k != null && k !== false) n.append(k);
  return n;
}

/* One attribute of a node built here, through the allow-list of its factory, written only when it changed:
   a second render of the same picture writes nothing. null or false removes the attribute. */
export function setAttr(node, name, value) {
  if (!node) return;
  const known = isSvg(node) ? SVG_ATTR.has(name) : name === "class" || name === "text" || ALLOWED_ATTR.has(name);
  if (!known && !ALLOWED_PREFIX.test(name)) throw new Error("attribute not allowed: " + name);
  if (name === "text") return setText(node, value == null || value === false ? "" : String(value));
  if (value == null || value === false) {
    if (node.hasAttribute(name)) node.removeAttribute(name);
    return;
  }
  const text = value === true ? "" : String(value);
  if (node.getAttribute(name) !== text) node.setAttribute(name, text);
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

/* The download control of a stored file. Its address is built here from a file id of the one known form,
   a version number and the raw flag, and from nothing else: a name never reaches a URL. Anything else
   renders as plain text, as in `link()`. The server answers with an attachment (text/plain, nosniff).
   The anchor is marked as a download, so the tab stays on this page also when the server has nothing to
   send any more (404 for a file that was deleted since, or a version whose content is no longer kept): the
   browser takes the answer as a download that failed, and nothing that was typed here is lost. The name of the saved file is
   the one in the server's Content-Disposition. */
const FILE_ID = /^f_[0-9a-f]{16}$/;
export function download(fileId, version, label, { raw = false } = {}) {
  const id = String(fileId);
  const whole = version == null || (Number.isSafeInteger(version) && version >= 1);
  if (!FILE_ID.test(id) || !whole) return el("span", { class: "dl-none", text: label });
  const a = el("a", { class: "btn dl", text: label });
  a.setAttribute("download", "");
  a.href = "/api/v1/files/" + id + "/content?" + (version == null ? "" : "version=" + version + "&") + "raw=" + (raw ? "1" : "0");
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
/* `next`: the control that follows, or a function that answers it, for a keyboard that is in what is hidden
   (see `handOn`). */
export function setHidden(node, hidden, next = null) {
  if (!node || node.hidden === hidden) return;
  const left = !!hidden && holdsFocus(node);
  node.hidden = hidden;
  if (left && node.parentNode) handOn(node.parentNode, Array.from(node.parentNode.childNodes).indexOf(node), next);
}
/* Switches a control off or on. A browser takes the keyboard from a control that is switched off and does not
   give it back, so one that is off only while its request runs would lose the reader at every use. The
   control that had the keyboard is remembered: it gets it back when it is switched on again, unless the
   reader has gone to another one meanwhile. A view sets `disabled` with this and never by itself
   (tests/static: test_static_views_switch_controls_through_the_helper). */
let parked = null;              // the control that was switched off while it had the keyboard
let watching = null;            // the document whose focus is watched
export function setDisabled(node, off) {
  if (!node || node.disabled === !!off) return;
  if (off) {
    if (document.activeElement === node) park(node);
    node.disabled = true;
    return;
  }
  node.disabled = false;
  if (parked !== node) return;
  parked = null;
  if (nobodyFocused()) node.focus({ preventScroll: true });
}
function park(node) {
  if (watching !== document) {
    watching = document;
    document.addEventListener("focusin", (e) => { if (e.target !== parked) parked = null; });
  }
  parked = node;
}
/* Gives the keyboard to a control: now, or when it is switched on again, if nobody has it by then. */
export function focusWhenOn(node) {
  if (!node.disabled) { node.focus({ preventScroll: true }); return; }
  if (!nobodyFocused()) document.activeElement.blur();
  park(node);
}
export const nobodyFocused = () => !document.activeElement || document.activeElement === document.body;
/* Whether the keyboard is in `node`, a control in it that was switched off under the keyboard included. */
export function holdsFocus(node) {
  return node.contains(keyboardAt());
}
const keyboardAt = () => (nobodyFocused() ? parked : document.activeElement);

/* A control that leaves the page or is hidden, by itself or with the row it stands in, takes the keyboard
   with it, and a browser gives it to nobody. The one rule for that is here: `place`, `keyed`, `fill` and
   `setHidden` hand it on to the control that is named, or else to the first control of what stands next: what
   took the place, what stands before it, and then the same one level up. It stays in the view it was in: the
   search ends at the page's <main> (main.js says where the keyboard is after a change of the view) and at a
   <nav>. A view that knows a better place than the nearest one focuses it afterwards. */
const CONTROLS = new Set(["A", "BUTTON", "INPUT", "SELECT", "TEXTAREA", "SUMMARY"]);
function firstControl(node) {
  if (!node || node.nodeType !== 1 || node.hidden) return null;
  if (typeof node.checkVisibility === "function" && !node.checkVisibility()) return null;
  const tab = node.getAttribute("tabindex");
  if ((CONTROLS.has(node.tagName) || tab === "0") && tab !== "-1" && !node.disabled) return node;
  for (const kid of node.children) {
    if (node.tagName === "DETAILS" && !node.open && kid.tagName !== "SUMMARY") continue;
    const found = firstControl(kid);
    if (found) return found;
  }
  return null;
}
function handOn(box, at, next = null) {
  let to = firstControl(typeof next === "function" ? next() : next);
  for (let index = at; !to && box && box.tagName !== "MAIN" && box !== document.body;) {
    const kids = Array.from(box.childNodes);
    for (let i = index; !to && i < kids.length; i++) to = firstControl(kids[i]);
    for (let i = Math.min(index, kids.length) - 1; !to && i >= 0; i--) to = firstControl(kids[i]);
    if (box.tagName === "NAV" || !box.parentNode) break;
    index = Array.from(box.parentNode.childNodes).indexOf(box);
    box = box.parentNode;
  }
  parked = null;
  if (to) to.focus({ preventScroll: true });
}
/* Changes the children of `node` with `work`; `stays(child)` says which of them are still there afterwards. */
function changing(node, stays, work) {
  const held = keyboardAt();
  if (!held || held === node || !node.contains(held)) return work();
  const had = Array.from(node.childNodes);
  const from = had.findIndex((n) => n.contains && n.contains(held));
  const at = had.slice(0, from).filter(stays).length;
  work();
  if (!node.contains(held)) handOn(node, at);
  // it was out of the page for a moment only: it was moved
  else if (nobodyFocused() && parked !== held) held.focus({ preventScroll: true });
}
export function fill(node, ...kids) {
  const want = kids.flat(Infinity).filter((k) => k != null && k !== false);
  changing(node, () => false, () => node.replaceChildren(...want));
  return node;
}
/* The children of `node` become `kids`, in this order, and a child that already stands in its place is not
   touched. `fill` takes every child out and puts the new ones in, and a control that leaves the page for
   a moment loses the keyboard focus, a click that is on its way and a selection; so a view that keeps its
   controls from draw to draw puts them with this. */
export function place(node, ...kids) {
  const want = kids.flat(Infinity).filter((k) => k != null && k !== false).map((k) => (typeof k === "object" ? k : document.createTextNode(String(k))));
  const kept = new Set(want);
  changing(node, (n) => kept.has(n), () => {
    for (const n of Array.from(node.childNodes)) if (!kept.has(n)) n.remove();
    let at = node.firstChild;
    for (const k of want) {
      if (k === at) at = at.nextSibling;
      else node.insertBefore(k, at);
    }
  });
  return node;
}
/* The children of `node` become `kids`, where what is there already is mostly the same: a text that grows. A
   child that is the same element stays, and so do its own children in turn; of a text only what differs is
   written, after what the two have in common. So a selection, the focus on a link and the place in a scrolled
   code block stay while an answer is written, and a reader who hears the page hears what was added. */
export function mend(node, ...kids) {
  let at = node.firstChild;
  for (const k of kids.flat(Infinity).filter((x) => x != null && x !== false)) {
    const kid = typeof k === "object" ? k : document.createTextNode(String(k));
    const next = at ? at.nextSibling : null;
    if (!at) node.append(kid);
    else if (at.nodeType === 3 && kid.nodeType === 3) {
      const had = at.data, want = kid.data;
      let same = 0;
      while (same < had.length && same < want.length && had[same] === want[same]) same++;
      if (had !== want) at.replaceData(same, had.length - same, want.slice(same));
    } else if (sameElement(at, kid)) mend(at, Array.from(kid.childNodes));
    else node.replaceChild(kid, at);
    at = next;
  }
  while (at) { const next = at.nextSibling; at.remove(); at = next; }
  return node;
}
/* the same tag with the same attributes; what is in them is not looked at */
function sameElement(a, b) {
  if (a.nodeType !== 1 || b.nodeType !== 1 || a.tagName !== b.tagName || a.href !== b.href) return false;
  const names = a.getAttributeNames();
  return names.length === b.getAttributeNames().length && names.every((n) => a.getAttribute(n) === b.getAttribute(n));
}
/* The children of `parent` are one view per item, kept by key from draw to draw: `make(item)` is called once
   for a key and answers a node or an object with a `node`; `update(view, item)` writes what changed into it.
   A view whose key is gone leaves, the others are put in the order of `items` with `place`, so a button, a
   box, a select or a link of a list that is drawn again is still the same node: it keeps the keyboard focus,
   an open dropdown and a click that is on its way. A list that holds a control is drawn with this, never
   with `fill` (tests/static: test_static_no_list_of_controls_is_filled). Answers the views by key. */
const KEPT = new WeakMap();
export function keyed(parent, items, keyOf, make, update = null) {
  let have = KEPT.get(parent);
  if (!have) { have = new Map(); KEPT.set(parent, have); }
  const seen = new Set();
  const order = [];
  for (const item of items) {
    const key = String(keyOf(item));
    if (seen.has(key)) continue;
    seen.add(key);
    let view = have.get(key);
    if (!view) { view = make(item); have.set(key, view); }
    if (update) update(view, item);
    order.push(view.nodeType ? view : view.node);
  }
  for (const key of [...have.keys()]) if (!seen.has(key)) have.delete(key);
  place(parent, order);
  return have;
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
