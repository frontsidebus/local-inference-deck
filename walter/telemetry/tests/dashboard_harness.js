/* Runs build/app/static/app.js in node against a small fake DOM (no browser, no dependencies) and prints what the
   mode pill, the GPU slots and the Gaming VM panel show for each snapshot. Driven by test_dashboard_modes.py:
     node dashboard_harness.js <app.js>   stdin: JSON [snapshot, ...]   stdout: JSON [result, ...]
   Each result also has `dropped`: the pill and banner after the stream then fails.
   The fake DOM only does what app.js needs: elements remember text, classes, attributes and children;
   querySelector finds [attr="value"] among real descendants and otherwise hands out one placeholder per selector. */
"use strict";
const fs = require("fs");
const vm = require("vm");

class El {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.dataset = {}; this.style = {};
    this.className = ""; this.textContent = ""; this.title = ""; this.hidden = false; this.q = {};
    const self = this;
    this.classList = {
      contains: (c) => self.className.split(/\s+/).includes(c),
      toggle: (c, on) => {
        const set = new Set(self.className.split(/\s+/).filter(Boolean));
        if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c);
        self.className = [...set].join(" ");
      },
      add: (c) => self.classList.toggle(c, true),
      remove: (c) => self.classList.toggle(c, false),
    };
  }
  get parentElement() { return (this.q[":parent"] ??= new El("div")); }
  get firstChild() { return this.children[0] || (this.q[":first"] ??= new El("i")); }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k.startsWith("data-")) this.dataset[k.slice(5)] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  append(...kids) { for (const k of kids) this.children.push(typeof k === "string" ? Object.assign(new El("#text"), { textContent: k }) : k); }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  replaceWith() {}
  addEventListener() {}
  getBoundingClientRect() { return { width: 300, height: 60, left: 0, top: 0 }; }
  find(attr, val) {
    for (const c of this.children) {
      if (c.attrs[attr] === val) return c;
      const hit = c.find(attr, val);
      if (hit) return hit;
    }
    return null;
  }
  querySelector(sel) {
    const m = /^\[([\w-]+)="([^"]*)"\]$/.exec(sel);
    const hit = m && this.find(m[1], m[2]);
    if (hit) return hit;
    if (sel.startsWith(":scope")) return null;
    return (this.q[sel] ??= new El("div"));
  }
  querySelectorAll() { return []; }
}

async function show(src, snapshot) {
  const doc = new El("#document");
  doc.body = new El("body");
  doc.hidden = false;
  const cards = ["0", "1"].map((i) => { const c = new El("section"); c.setAttribute("data-gpu", i); return c; });
  doc.querySelectorAll = (sel) => (sel === "section.gpu[data-gpu]" ? cards : []);
  doc.createElement = (t) => new El(t);
  doc.createElementNS = (_, t) => new El(t);
  cards.forEach((c, i) => { doc.q[`#gpu${i}`] = c; });
  doc.querySelector("#gaming").hidden = true;       // index.html ships both hidden
  doc.querySelector("#mode-pill").hidden = true;
  const on = {};
  doc.addEventListener = (ev, fn) => { on[ev] = fn; };
  let es = null;
  class ES { constructor() { this.readyState = 1; this.on = {}; es = this; } addEventListener(ev, fn) { this.on[ev] = fn; } close() {} }
  const ctx = {
    document: doc, window: { matchMedia: () => ({ matches: true }) }, console: { warn: (...a) => { throw new Error(a.join(" ")); } },
    fetch: async () => ({ ok: true, json: async () => ({ snapshot, history: { window_s: 1800, series: {} }, viewer: null }) }),
    EventSource: ES, setInterval: () => 0, setTimeout: () => 0, clearTimeout: () => {},
    requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
  };
  vm.runInNewContext(src, ctx, { filename: "app.js" });
  await on.DOMContentLoaded();
  es.on.open();                                       // the stream connects and delivers the same snapshot
  es.on.snapshot({ data: JSON.stringify(snapshot) });
  const pill = doc.querySelector("#mode-pill");
  const slot = (c) => {
    const kind = c.classList.contains("is-lent") ? "lent" : c.classList.contains("is-missing") ? "missing" : "live";
    if (kind === "live") return { kind };
    const L = (k) => c._lent.querySelector(`[data-l="${k}"]`);
    const out = { kind, host: c.classList.contains("is-host"), href: c._lent.getAttribute("href"), cta: !L("cta").hidden };
    for (const k of ["name", "chip", "big", "sub", "live"]) out[k] = L(k).textContent;
    return out;
  };
  const live = {
    pill: { hidden: pill.hidden, cls: pill.className, text: pill.querySelector(".pill-text").textContent, title: pill.title },
    gaming_shown: !doc.querySelector("#gaming").hidden,
    gpu0: slot(cards[0]), gpu1: slot(cards[1]),
  };
  es.on.error();                                      // the stream drops (Walter restarting, or an outage)
  const ban = doc.querySelector("#banner");
  live.dropped = { pill: pill.querySelector(".pill-text").textContent, banner: ban.textContent, switch_banner: ban.classList.contains("banner-switch") };
  return live;
}

(async () => {
  // app.js logs e.message only; keep the stack so a harness gap is easy to find
  const src = fs.readFileSync(process.argv[2], "utf8").replace(/console\.warn\(("[^"]+"), e\.message\)/g, "console.warn($1, e.stack)");
  const out = [];
  for (const snapshot of JSON.parse(fs.readFileSync(0, "utf8"))) out.push(await show(src, snapshot));
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { console.error(e.stack || String(e)); process.exit(1); });
