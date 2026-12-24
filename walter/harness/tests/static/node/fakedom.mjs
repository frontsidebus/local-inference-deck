/* A small stand-in for the DOM, enough to run the views under node: elements with attributes, children,
   text, listeners and the handful of properties the views touch. It has no parser of any kind, so a view
   that tried to build markup from a string would simply not work here. */

class TextNode {
  constructor(text) { this.nodeType = 3; this.data = String(text); this.parentNode = null; }
  get textContent() { return this.data; }
  get nextSibling() { return sibling(this, 1); }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
}

function sibling(node, step) {
  const p = node.parentNode;
  if (!p) return null;
  return p.childNodes[p.childNodes.indexOf(node) + step] || null;
}

const REFLECTED_BOOL = ["hidden", "disabled"];
const REFLECTED_TEXT = ["title", "id"];

export class Element {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = String(tag).toUpperCase();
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
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  hasAttribute(k) { return this.attributes.has(k); }
  removeAttribute(k) { this.attributes.delete(k); }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() { return sibling(this, 1); }
  get className() { return this.getAttribute("class") || ""; }
  get classList() {
    const el = this;
    const read = () => el.className.split(/\s+/).filter(Boolean);
    return {
      contains: (c) => read().includes(c),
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
  removeChild(kid) {
    const i = this.childNodes.indexOf(kid);
    if (i >= 0) { this.childNodes.splice(i, 1); kid.parentNode = null; }
    return kid;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  insertBefore(kid, ref) {
    const node = this._adopt(kid);
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(node); else this.childNodes.splice(i, 0, node);
    return node;
  }
  replaceChildren(...kids) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    this.append(...kids);
  }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.replaceChildren(...(v === "" || v == null ? [] : [String(v)])); }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  dispatch(type, event = {}) {
    const e = { type, target: this, preventDefault() { e.defaultPrevented = true; }, ...event };
    for (const fn of this.listeners[type] || []) fn(e);
    return e;
  }
  click() { if (!this.disabled) return this.dispatch("click"); }
  focus() { this.focused++; }
  scrollIntoView() { this.scrolledIntoView++; }
  querySelector(sel) { return findAll(this, matcher(sel))[0] || null; }
  querySelectorAll(sel) { return findAll(this, matcher(sel)); }
}
for (const name of REFLECTED_BOOL) {
  Object.defineProperty(Element.prototype, name, {
    get() { return this.attributes.has(name); },
    set(v) { if (v) this.attributes.set(name, ""); else this.attributes.delete(name); },
  });
}
for (const name of REFLECTED_TEXT) {
  Object.defineProperty(Element.prototype, name, {
    get() { return this.attributes.get(name) ?? ""; },
    set(v) { this.attributes.set(name, String(v)); },
  });
}

function matcher(sel) {
  const parts = sel.trim().split(/\s+/);
  const one = (el, part) => (part[0] === "#" ? el.id === part.slice(1)
    : part[0] === "." ? el.classList.contains(part.slice(1)) : el.tagName === part.toUpperCase());
  return (el) => {
    if (!one(el, parts[parts.length - 1])) return false;
    let p = el.parentNode;
    for (let i = parts.length - 2; i >= 0; i--) {
      while (p && !one(p, parts[i])) p = p.parentNode;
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
export const byTag = (node, tag) => findAll(node, (e) => e.tagName === tag.toUpperCase());

/* The text a reader gets: hidden subtrees left out */
export function shownText(node) {
  if (node.nodeType === 3) return node.data;
  if (node.hidden) return "";
  return node.childNodes.map(shownText).join(node.tagName === "DIV" || node.tagName === "SECTION" ? "\n" : "");
}

/* Installs document, window, location and history. Returns the document. */
export function install() {
  const body = new Element("body");
  const html = new Element("html");
  html.append(body);
  const windowListeners = {};
  const document = {
    createElement: (tag) => new Element(tag),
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
