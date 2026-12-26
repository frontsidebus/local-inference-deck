/* A small stand-in for the DOM, enough to run the views under node: elements with attributes, children,
   text, listeners and the handful of properties the views touch. It has no parser of any kind, so a view
   that tried to build markup from a string would simply not work here.

   Elements have a namespace: createElement makes HTML elements (tagName in upper case), createElementNS
   keeps the name as given, as a browser does for SVG. The page's hidden <svg id="svg-ns">, from which
   dom.js reads the SVG namespace, is installed with the document. Every setAttribute and removeAttribute
   is counted in `writes`, so a test can tell that a second render of the same picture wrote nothing. */

export const HTML_NS = "http://www.w3.org/1999/xhtml";
export const SVG_NS = "http://www.w3.org/2000/svg";

/* attribute and text writes since the last reset(), over every element */
export const writes = { count: 0, reset() { this.count = 0; } };

class TextNode {
  constructor(text) { this.nodeType = 3; this.data = String(text); this.parentNode = null; }
  get textContent() { return this.data; }
  get nextSibling() { return sibling(this, 1); }
  get previousSibling() { return sibling(this, -1); }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  replaceData(at, count, text) { writes.count++; this.data = this.data.slice(0, at) + text + this.data.slice(at + count); }
}

function sibling(node, step) {
  const p = node.parentNode;
  if (!p) return null;
  return p.childNodes[p.childNodes.indexOf(node) + step] || null;
}

/* A node that leaves the document takes the keyboard focus with it, as in a browser: the focused element
   is nobody (the body) from then on, also when the same node is put back a moment later. */
function unfocus(node) {
  const doc = globalThis.document;
  const at = doc && doc.activeElement;
  if (!at || node.nodeType !== 1) return;
  for (let n = at; n; n = n.parentNode) if (n === node) { doc.activeElement = null; return; }
}

const REFLECTED_BOOL = ["hidden", "disabled"];
const REFLECTED_TEXT = ["title", "id"];

export class Element {
  constructor(tag, namespace = HTML_NS) {
    this.nodeType = 1;
    this.namespaceURI = namespace;
    this.localName = namespace === HTML_NS ? String(tag).toLowerCase() : String(tag);
    this.tagName = namespace === HTML_NS ? String(tag).toUpperCase() : String(tag);
    this.attributes = new Map();
    this.childNodes = [];
    this.parentNode = null;
    this.listeners = {};
    this.value = "";
    this.checked = false;
    this.selected = false;
    this.open = false;
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.focused = 0;
    this.scrolledIntoView = 0;
    if (this.tagName === "SELECT") {
      Object.defineProperty(this, "value", {
        get: () => {
          const opts = this.children.filter((o) => o.tagName === "OPTION");
          const hit = opts.find((o) => o.selected) || opts[0];
          return hit ? hit.getAttribute("value") ?? "" : "";
        },
        set: (v) => { for (const o of this.children) o.selected = o.getAttribute("value") === String(v); },
      });
    }
  }
  setAttribute(k, v) { writes.count++; this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  hasAttribute(k) { return this.attributes.has(k); }
  getAttributeNames() { return [...this.attributes.keys()]; }
  removeAttribute(k) { writes.count++; this.attributes.delete(k); }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get firstElementChild() { return this.children[0] || null; }
  get nextSibling() { return sibling(this, 1); }
  get previousSibling() { return sibling(this, -1); }
  get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
  get dataset() {
    const out = {};
    for (const [k, v] of this.attributes) {
      if (k.startsWith("data-")) out[k.slice(5).replace(/-([a-z])/g, (_m, c) => c.toUpperCase())] = v;
    }
    return out;
  }
  contains(node) { for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }
  matches(sel) { return matcher(sel)(this); }
  closest(sel) { const is = matcher(sel); for (let n = this; n && n.nodeType === 1; n = n.parentNode) if (is(n)) return n; return null; }
  get className() { return this.getAttribute("class") || ""; }
  get classList() {
    const el = this;
    const read = () => el.className.split(/\s+/).filter(Boolean);
    return {
      contains: (c) => read().includes(c),
      add(...cs) { el.setAttribute("class", [...new Set([...read(), ...cs])].join(" ")); },
      remove(...cs) { el.setAttribute("class", read().filter((c) => !cs.includes(c)).join(" ")); },
      toggle(c, on) {
        const set = new Set(read());
        const want = on === undefined ? !set.has(c) : !!on;
        if (want) set.add(c); else set.delete(c);
        el.setAttribute("class", [...set].join(" "));
      },
    };
  }
  _adopt(kid) {
    const node = kid != null && typeof kid === "object" ? kid : new TextNode(kid);
    if (node.parentNode) node.parentNode.removeChild(node);
    node.parentNode = this;
    return node;
  }
  append(...kids) { for (const k of kids) this.childNodes.push(this._adopt(k)); }
  appendChild(kid) { this.append(kid); return kid; }
  prepend(...kids) { const first = this.firstChild; for (const k of kids) this.insertBefore(k, first); }
  before(...kids) { if (this.parentNode) for (const k of kids) this.parentNode.insertBefore(k, this); }
  after(...kids) { if (this.parentNode) { const next = this.nextSibling; for (const k of kids) this.parentNode.insertBefore(k, next); } }
  replaceWith(...kids) { if (this.parentNode) { this.before(...kids); this.remove(); } }
  removeChild(kid) {
    const i = this.childNodes.indexOf(kid);
    if (i >= 0) { this.childNodes.splice(i, 1); kid.parentNode = null; unfocus(kid); }
    return kid;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  replaceChild(kid, old) { this.insertBefore(kid, old); return this.removeChild(old); }
  insertBefore(kid, ref) {
    const node = this._adopt(kid);
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(node); else this.childNodes.splice(i, 0, node);
    return node;
  }
  replaceChildren(...kids) {
    for (const c of this.childNodes) { c.parentNode = null; unfocus(c); }
    this.childNodes = [];
    this.append(...kids);
  }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { writes.count++; this.replaceChildren(...(v === "" || v == null ? [] : [String(v)])); }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  dispatch(type, event = {}) {
    const e = { type, target: this, preventDefault() { e.defaultPrevented = true; }, ...event };
    for (const fn of this.listeners[type] || []) fn(e);
    return e;
  }
  click() { if (!this.disabled) return this.dispatch("click"); }
  focus() {
    this.focused++;
    const doc = globalThis.document;
    if (!doc) return;
    doc.activeElement = this;
    for (const fn of (doc.listeners && doc.listeners.focusin) || []) fn({ type: "focusin", target: this });
  }
  blur() { if (globalThis.document && globalThis.document.activeElement === this) globalThis.document.activeElement = null; }
  getBoundingClientRect() { return { x: 0, y: 0, left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  scrollIntoView() { this.scrolledIntoView++; }
  querySelector(sel) { return findAll(this, matcher(sel))[0] || null; }
  querySelectorAll(sel) { return findAll(this, matcher(sel)); }
}
/* A control that is switched off loses the keyboard too, a moment later (a browser takes it at the next
   frame), and does not get it back by being switched on again. */
function switchedOff(node) {
  const doc = globalThis.document;
  if (!doc || doc.activeElement !== node) return;
  Promise.resolve().then(() => { if (node.disabled && doc.activeElement === node) doc.activeElement = null; });
}
for (const name of REFLECTED_BOOL) {
  Object.defineProperty(Element.prototype, name, {
    get() { return this.attributes.has(name); },
    set(v) { if (v) { this.attributes.set(name, ""); if (name === "disabled") switchedOff(this); } else this.attributes.delete(name); },
  });
}
for (const name of REFLECTED_TEXT) {
  Object.defineProperty(Element.prototype, name, {
    get() { return this.attributes.get(name) ?? ""; },
    set(v) { this.attributes.set(name, String(v)); },
  });
}

/* Selectors: compounds of a tag, #id, .class and [attr] or [attr="value"], joined by spaces (descendant). */
function compound(part) {
  const tests = [];
  const rest = part.replace(/\[([A-Za-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g, (_m, name, a, b, c) => {
    const value = a ?? b ?? c;
    tests.push((el) => (value === undefined ? el.hasAttribute(name) : el.getAttribute(name) === value));
    return "";
  });
  for (const m of rest.matchAll(/([#.]?)([A-Za-z0-9_-]+|\*)/g)) {
    const [, kind, name] = m;
    if (kind === "#") tests.push((el) => el.id === name);
    else if (kind === ".") tests.push((el) => el.classList.contains(name));
    else if (name !== "*") tests.push((el) => el.tagName.toLowerCase() === name.toLowerCase());
  }
  return (el) => tests.every((t) => t(el));
}

function matcher(sel) {
  const parts = sel.trim().split(/\s+/).map(compound);
  return (el) => {
    if (!parts[parts.length - 1](el)) return false;
    let p = el.parentNode;
    for (let i = parts.length - 2; i >= 0; i--) {
      while (p && !(p.nodeType === 1 && parts[i](p))) p = p.parentNode;
      if (!p) return false;
      p = p.parentNode;
    }
    return true;
  };
}

/* every element under `node` (itself excluded) that passes `pred`, in document order */
export function findAll(node, pred) {
  const out = [];
  const walk = (n) => { for (const c of n.children) { if (pred(c)) out.push(c); walk(c); } };
  walk(node);
  return out;
}
export const byClass = (node, cls) => findAll(node, (e) => e.classList.contains(cls));
export const byTag = (node, tag) => findAll(node, (e) => e.tagName.toLowerCase() === tag.toLowerCase());
export const byAttr = (node, name, value) =>
  findAll(node, (e) => (value === undefined ? e.hasAttribute(name) : e.getAttribute(name) === String(value)));

/* The text a reader gets: hidden subtrees left out */
export function shownText(node) {
  if (node.nodeType === 3) return node.data;
  if (node.hidden) return "";
  return node.childNodes.map(shownText).join(node.tagName === "DIV" || node.tagName === "SECTION" ? "\n" : "");
}

/* Installs document, window, location and history. Returns the document. `svgRoot: false` leaves out the
   page's <svg id="svg-ns"> (boot.test.mjs builds it from the real index.html instead). */
export function install({ svgRoot = true } = {}) {
  const body = new Element("body");
  const html = new Element("html");
  html.append(body);
  if (svgRoot) {
    const probe = new Element("svg", SVG_NS);   // what the HTML parser makes of <svg> in the page
    probe.id = "svg-ns";
    probe.setAttribute("class", "hidden");
    body.append(probe);
  }
  const windowListeners = {};
  const document = {
    createElement: (tag) => new Element(tag),
    createElementNS: (namespace, tag) => new Element(tag, namespace),
    createTextNode: (text) => new TextNode(text),
    getElementById: (id) => findAll(html, (e) => e.id === id)[0] || null,
    activeElement: null,
    body,
    documentElement: html,
    hidden: false,
    title: "",
    listeners: {},
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    querySelector: (sel) => html.querySelector(sel),
    querySelectorAll: (sel) => html.querySelectorAll(sel),
  };
  const location = { hash: "" };
  globalThis.document = document;
  globalThis.location = location;
  globalThis.history = { replaceState(_s, _t, hash) { location.hash = hash; } };
  globalThis.HashChangeEvent = class { constructor(type) { this.type = type; } };
  globalThis.window = {
    addEventListener(type, fn) { (windowListeners[type] = windowListeners[type] || []).push(fn); },
    dispatchEvent(e) { for (const fn of windowListeners[e.type] || []) fn(e); return true; },
  };
  return document;
}

/* A fetch that answers from a table of handlers: {"GET /path": (body, url) => value | {status, body}} */
export function fakeFetch(routes, log = []) {
  return async (path, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    const url = new URL(path, "https://harness.example.com");
    const body = init.body ? JSON.parse(init.body) : null;
    log.push({ method, path: url.pathname, query: Object.fromEntries(url.searchParams), body, headers: init.headers || {} });
    const handler = routes[method + " " + url.pathname];
    let out = handler ? await handler(body, url) : { status: 404, body: { error: { code: "not_found", message: "not found" } } };
    if (!out || typeof out.status !== "number" || !("body" in out)) out = { status: 200, body: out };
    return {
      status: out.status, ok: out.status >= 200 && out.status < 300, redirected: false,
      json: async () => { if (out.body == null) throw new Error("no body"); return JSON.parse(JSON.stringify(out.body)); },
    };
  };
}

/* An EventSource whose test holds the other end. */
export function fakeEventSource() {
  const made = [];
  class Source {
    constructor(url) { this.url = url; this.readyState = 0; this.listeners = {}; this.closed = false; made.push(this); }
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
    close() { this.closed = true; this.readyState = 2; }
    /* test side */
    open() { this.readyState = 1; if (this.onopen) this.onopen({}); }
    emit(event) {
      for (const fn of this.listeners[event.type] || []) fn({ data: JSON.stringify(event), lastEventId: String(event.seq) });
    }
    fail(readyState) { this.readyState = readyState; if (this.onerror) this.onerror({}); }
  }
  return { Source, made, last: () => made[made.length - 1] };
}

export const settle = async (n = 12) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };
