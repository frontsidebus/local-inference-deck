/* main.js against the real index.html: the page's own elements, a fake server, no intervals. */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { catalogue, catalogueWithOff } from "./catalogue.mjs";
import { contracts, load } from "./common.mjs";
import { Element, HTML_NS, SVG_NS, byClass, byTag, fakeFetch, install, settle, shownText, writes } from "./fakedom.mjs";

const document = install({ svgRoot: false });     // the page's own <svg id="svg-ns"> is read from index.html below
const html = readFileSync(process.env.HARNESS_INDEX, "utf8");
// every element of the page that has an id, with its classes and its hidden state
for (const m of html.matchAll(/<([a-z0-9]+)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
  const el = m[1] === "svg" ? new Element("svg", SVG_NS) : new Element(m[1]);   // as the HTML parser makes it
  el.id = m[3];
  const cls = /\bclass="([^"]+)"/.exec(m[2]);
  if (cls) el.setAttribute("class", cls[1]);
  if (/\shidden\b/.test(m[2])) el.hidden = true;
  if (cls && cls[1].split(" ").includes("pill")) {
    const text = new Element("span");
    text.setAttribute("class", "pill-text");
    el.append(text);
  }
  document.body.append(el);
}
const timers = [];
globalThis.setInterval = (fn, ms) => { timers.push(ms); return 0; };
globalThis.requestAnimationFrame = (fn) => fn();

const log = [];
let served = catalogue();
const held = [];          // promises the next reads of the catalogue wait for, after the server made its answer
const waits = [];         // the same for the conversation
let me = { user: { id: "alice", display: "Alice", email: "alice@example.com", is_admin: true }, version: "0.1.0", dev: true };
globalThis.fetch = fakeFetch({
  "GET /api/v1/me": () => me,
  "GET /api/v1/catalogue": async () => { const now = served; await held.shift(); return now; },
  "GET /api/v1/conversations": () => ({ conversations: [{ id: "c_00000000000000c1", title: "Earlier", mode: "single", model: "coder", updated: 5, running: false }], more: false }),
  "GET /api/v1/conversations/c_00000000000000c1": async () => (await waits.shift(), { conversation: { id: "c_00000000000000c1", title: "Earlier", mode: "single", model: "coder", options: { web: true, servers: [] }, taint: [], created: 1, updated: 5 }, turns: [], active_turn: null }),
  "GET /api/v1/admin/audit": () => ({ entries: [] }),
}, log);

await load("main.js");
await settle();
const $ = (id) => document.querySelector("#" + id);

test("boot: who is signed in, the budget pill, the connection pill, the list", () => {
  assert.equal($("viewer").textContent, "Alice · admin · dev");
  assert.equal($("viewer").hidden, false);
  assert.equal($("nav-admin").hidden, false);
  assert.equal($("budget-pill").hidden, false);
  assert.equal(byClass($("budget-pill"), "pill-text")[0].textContent, "KEY $1.23 / $25.00 · YOU $0.41 / $5.00 EST.");
  assert.equal($("budget-pill").getAttribute("class"), "pill pill-ok");
  assert.match($("budget-pill").title, /soft budget[\s\S]*daily cap[\s\S]*estimates/);
  assert.equal(byClass($("status-pill"), "pill-text")[0].textContent, "ONLINE");
  assert.match(shownText($("sidebar")), /Earlier/);
  assert.match(shownText($("view")), /Nothing here yet/);
  assert.equal(globalThis.location.hash, "#/");
  assert.equal($("nav-chat").getAttribute("aria-current"), "page");
  assert.deepEqual(timers.sort(), [30000, 60000]);
  assert.deepEqual(log.map((c) => c.path), ["/api/v1/me", "/api/v1/catalogue", "/api/v1/conversations"]);
});

test("routes: a conversation, the admin pages, and back", async () => {
  globalThis.location.hash = "#/c/c_00000000000000c1";
  globalThis.window.dispatchEvent({ type: "hashchange" });
  await settle();
  assert.equal(byClass($("view"), "chat-title")[0].textContent, "Earlier");
  assert.equal(byClass($("sidebar"), "is-active").length, 1);

  globalThis.location.hash = "#/admin/audit";
  globalThis.window.dispatchEvent({ type: "hashchange" });
  await settle();
  assert.equal($("sidebar").hidden, true);
  assert.equal($("view").getAttribute("class"), "view-admin");
  assert.match(shownText($("view")), /Audit log/);
  assert.equal($("nav-admin").getAttribute("aria-current"), "page");
  assert.equal($("nav-chat").getAttribute("aria-current"), null);
  assert.equal(document.title, "Harness · admin · audit");

  globalThis.location.hash = "#/";
  globalThis.window.dispatchEvent({ type: "hashchange" });
  await settle();
  assert.equal($("sidebar").hidden, false);
  assert.equal($("view").getAttribute("class"), "view-chat");
  assert.match(shownText($("view")), /Nothing here yet/);
});

test("routes: the keyboard goes to the view only from nobody or from the link that was used, and not after a new chat", async () => {
  const go = (hash) => { globalThis.location.hash = hash; globalThis.window.dispatchEvent({ type: "hashchange" }); };
  const message = () => byTag($("view"), "textarea").find((x) => x.getAttribute("aria-label") === "Message");
  const link = () => byTag($("sidebar"), "a").find((a) => a.textContent === "Earlier");
  const slow = async (hash, meanwhile) => {
    let open;
    waits.push(new Promise((r) => { open = r; }));
    go(hash);
    await settle();
    meanwhile();
    open();
    await settle();
  };
  const C1 = "#/c/c_00000000000000c1";
  link().focus();
  await slow(C1, () => {});
  assert.ok(document.activeElement === $("view"), "the link that was used");
  go("#/");
  await settle();
  assert.ok(document.activeElement === message(), "a new chat: the message box");
  link().focus();
  await slow(C1, () => message().focus());
  assert.ok(document.activeElement === message(), "a reader who went to the message box is writing there");
  go("#/");
  await settle();
  document.activeElement.blur();
  await slow(C1, () => {});
  assert.ok(document.activeElement === $("view"), "nobody had it");
  go("#/");
  await settle();
});

test("the header pill names a model that is off", async () => {
  const pill = $("models-pill");
  const text = () => byClass(pill, "pill-text")[0].textContent;
  assert.equal(pill.hidden, true, "nothing is off: no pill");
  const refresh = async () => { for (const fn of document.listeners.visibilitychange) fn(); await settle(); };

  served = catalogueWithOff("coder-fast", "down");
  await refresh();
  assert.equal(pill.hidden, false);
  assert.equal(text(), "coder-fast is off; workers use coder");
  assert.equal(pill.getAttribute("class"), "pill pill-degraded");
  assert.equal(pill.getAttribute("role"), null, "the fake page copies ids and classes only");
  assert.match(pill.title, /coder-fast: switched off by an admin \(Off until I switch it back on\)\. Workers that would run on it use coder\./);
  assert.equal($("budget-pill").hidden, false, "beside the budget pill, not instead of it");

  // it is for every user, not for admins only, and it follows the catalogue
  assert.match(readFileSync(process.env.HARNESS_INDEX, "utf8"), /<div id="models-pill" class="pill pill-degraded" role="status" hidden>/);
  served = catalogueWithOff("coder-fast", null);
  await refresh();
  assert.equal(text(), "coder-fast is off; workers use coder");
  assert.match(pill.title, /coder-fast: not answering; it is tried again in 240 s\./);

  served = catalogueWithOff("<b>evil</b>", "probe");
  served.models.push({ id: "<b>evil</b>", label: "x", route: "local", provider: "llamacpp", roles: ["worker"], available: false, reason: "down", price: null, health: { state: "down", retry_in_s: null, hold: "probe" } });
  await refresh();
  assert.equal(text(), "<b>evil</b> is off", "a model id is text");
  assert.equal(byTag(pill, "b").length, 0);

  served = catalogue();
  await refresh();
  assert.equal(pill.hidden, true, "back on: the pill goes");
});

test("an older answer of the catalogue that arrives late does not replace a newer one, nor take the chosen team away", async () => {
  const refresh = () => { for (const fn of document.listeners.visibilitychange) fn(); };
  let open;
  held.push(new Promise((r) => { open = r; }));
  served = catalogueWithOff("coder-fast", "down");
  refresh();                                       // the read that is overtaken: made while coder-fast was held
  await settle();
  served = catalogue();
  served.swarms.push({ ...served.swarms[0], name: "my.late", origin: "user" });
  refresh();
  await settle();
  const radio = () => byTag($("view"), "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === "my.late");
  assert.ok(radio(), "the newer catalogue lists the team that was just saved");
  radio().checked = true; radio().dispatch("change");
  assert.equal($("models-pill").hidden, true);
  open();
  await settle();
  assert.ok(radio() && radio().checked, "the team is still there, and still chosen");
  assert.equal(byClass($("view"), "comp-team-h")[0].textContent, "Team: my.late");
  assert.equal($("models-pill").hidden, true, "the hold that is over does not come back");

  // a team that is really gone is no longer chosen, and the page says so
  served = catalogue();
  refresh();
  await settle();
  assert.equal(byClass($("view"), "comp-team-h")[0].textContent, "Team: none");
  assert.match(byClass($("view"), "team-status")[0].textContent, /my\.late is no longer in the catalogue/);
});

/* ---------- dom.js: the SVG factory, setAttr, download ---------- */

const dom = await load("dom.js");
const SVG_TAGS = ["svg", "g", "path", "rect", "circle", "line", "polyline", "polygon", "text", "tspan", "title", "desc"];
const SVG_ATTRS = ["viewBox", "preserveAspectRatio", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "width", "height",
                   "d", "points", "transform", "dx", "dy", "text-anchor", "role", "tabindex", "focusable", "id", "class"];

test("svg: nodes are made in the namespace of the page's own svg element", () => {
  const probe = $("svg-ns");
  assert.equal(probe.namespaceURI, SVG_NS);
  assert.equal(probe.getAttribute("class"), "hidden");
  for (const tag of SVG_TAGS) {
    const node = dom.svg(tag);
    assert.equal(node.namespaceURI, SVG_NS, tag);
    assert.equal(node.tagName, tag, "the name as given, not upper case");
  }
  const attrs = Object.fromEntries(SVG_ATTRS.map((a) => [a, "1"]));
  const node = dom.svg("rect", { ...attrs, "aria-label": "a node", "data-run-id": "r_1", text: "label" });
  for (const a of SVG_ATTRS) assert.equal(node.getAttribute(a), "1", a);
  assert.equal(node.getAttribute("aria-label"), "a node");
  assert.equal(node.getAttribute("data-run-id"), "r_1");
  assert.equal(node.textContent, "label");
  assert.equal(node.getAttribute("text"), null, "text is the node's text, not an attribute");

  const tree = dom.svg("svg", { viewBox: "0 0 10 10", role: "img", "aria-hidden": true }, dom.svg("g", { class: "node st-done" }, [dom.svg("title", { text: "<b>goal</b>" }), null, false, dom.svg("text", { x: 1, y: 2 }, "<i>x</i>")]));
  assert.equal(tree.getAttribute("aria-hidden"), "");
  assert.equal(byTag(tree, "title")[0].textContent, "<b>goal</b>", "a goal with markup is text");
  assert.equal(byTag(tree, "text")[0].textContent, "<i>x</i>");
  assert.equal(byTag(tree, "b").length + byTag(tree, "i").length, 0);
  assert.equal(dom.svg("g", { class: null, id: false, x: undefined }).attributes.size, 0, "an absent value writes nothing");
  assert.equal(dom.el("div").namespaceURI, HTML_NS, "el still builds HTML");
});

test("svg: anything that is not on the two lists throws", () => {
  for (const tag of ["a", "use", "image", "foreignObject", "script", "style", "animate", "set", "marker", "pattern",
                     "animateTransform", "animateMotion", "iframe", "div", "img", "feImage", "linearGradient", "mask", "clipPath", "defs", "symbol", "view", "SVG", "constructor", "toString", ""]) {
    assert.throws(() => dom.svg(tag), /svg element not allowed/, tag);
  }
  for (const attr of ["href", "xlink:href", "style", "fill", "stroke", "onclick", "onload", "onbegin", "src", "filter", "clip-path", "mask", "marker-end",
                      "font-family", "opacity", "stroke-width", "xmlns", "xml:base", "title", "name", "value", "to", "from", "attributeName", "constructor", "__proto__x", "ARIA-label", "data-", "onfocusin"]) {
    assert.throws(() => dom.svg("rect", { [attr]: "x" }), /svg attribute not allowed/, attr);
  }
  // el's own list did not grow SVG names, and gained only the two of the file input
  for (const attr of ["viewBox", "d", "points", "transform", "x", "width", "href", "style", "src", "onclick", "download"]) {
    assert.throws(() => dom.el("div", { [attr]: "1" }), /attribute not allowed/, attr);
  }
  const input = dom.el("input", { type: "file", multiple: true, accept: ".md,.txt" });
  assert.deepEqual([input.getAttribute("multiple"), input.getAttribute("accept")], ["", ".md,.txt"]);
});

test("setAttr writes only a changed value, through the list of the node's factory", () => {
  const rect = dom.svg("rect", { x: 1, class: "node" });
  const div = dom.el("div", { class: "a" });
  writes.reset();
  dom.setAttr(rect, "x", 1);
  dom.setAttr(rect, "class", "node");
  dom.setAttr(rect, "y", null);
  dom.setAttr(div, "class", "a");
  dom.setAttr(div, "title", false);
  dom.setAttr(null, "x", 1);
  assert.equal(writes.count, 0, "a second render of the same picture writes nothing");

  dom.setAttr(rect, "x", 2);
  dom.setAttr(rect, "aria-label", "queued");
  dom.setAttr(rect, "text", "label");
  dom.setAttr(rect, "text", "label");
  dom.setAttr(div, "title", "why");
  dom.setAttr(div, "hidden", true);
  assert.equal(writes.count, 5);
  assert.deepEqual([rect.getAttribute("x"), rect.getAttribute("aria-label"), rect.textContent, div.getAttribute("title"), div.getAttribute("hidden")], ["2", "queued", "label", "why", ""]);
  dom.setAttr(rect, "aria-label", null);
  dom.setAttr(div, "title", false);
  assert.equal(rect.hasAttribute("aria-label") || div.hasAttribute("title"), false, "null and false take the attribute away");

  for (const attr of ["href", "style", "fill", "stroke", "onclick", "xlink:href", "title"]) assert.throws(() => dom.setAttr(rect, attr, "x"), /attribute not allowed/, attr);
  for (const attr of ["href", "style", "src", "onclick", "viewBox", "d", "x"]) assert.throws(() => dom.setAttr(div, attr, "x"), /attribute not allowed/, attr);
});

test("download: an anchor from a file id, a version and the raw flag, and from nothing else", () => {
  assert.equal(contracts().file_id_re, "^f_[0-9a-f]{16}$");
  const a = dom.download("f_0123456789abcdef", 3, "Download");
  assert.equal(a.tagName, "A");
  assert.equal(a.href, "/api/v1/files/f_0123456789abcdef/content?version=3&raw=0");
  assert.equal(a.textContent, "Download");
  assert.equal(a.getAttribute("target"), null, "the answer is an attachment: the page stays");
  assert.equal(dom.download("f_0123456789abcdef", 3, "Download raw", { raw: true }).href, "/api/v1/files/f_0123456789abcdef/content?version=3&raw=1");
  assert.equal(dom.download("f_0123456789abcdef", 1, "x", { raw: "yes" }).href, "/api/v1/files/f_0123456789abcdef/content?version=1&raw=1");
  assert.equal(dom.download("f_0123456789abcdef", null, "Download").href, "/api/v1/files/f_0123456789abcdef/content?raw=0", "no version: the current one");
  assert.equal(dom.download("f_0123456789abcdef", 2, "<b>report.md</b>").textContent, "<b>report.md</b>", "the label is text");
  assert.equal(dom.download("f_0123456789abcdef", 2, "x", { raw: false, href: "https://attacker.example.com/", version: 9 }).href, "/api/v1/files/f_0123456789abcdef/content?version=2&raw=0");
});

test("dom.download refuses any other id", () => {
  const refused = (id, version = 1) => {
    const node = dom.download(id, version, "Download");
    assert.equal(node.tagName, "SPAN", String(id) + " / " + String(version));
    assert.equal(node.href, undefined);
    assert.equal(node.textContent, "Download", "the label stays, as text");
    assert.equal(byTag(node, "a").length, 0);
  };
  for (const id of ["", "f_0123", "f_0123456789abcdeg", "F_0123456789abcdef", "f_0123456789ABCDEF", "c_0123456789abcdef", "t_0123456789abcdef",
                    "f_0123456789abcdef0", " f_0123456789abcdef", "f_0123456789abcdef\n", "f_0123456789abcdef/../../admin", "../f_0123456789abcdef",
                    "f_0123456789abcdef?raw=1", "f_0123456789abcdef#x", "https://attacker.example.com/f_0123456789abcdef", "report.md", null, undefined, 7, {},
                    ["f_0123456789abcdef", "x"], { toString: () => "f_0123456789abcdef/x" }]) refused(id);
  for (const version of [0, -1, 1.5, "2", "1&raw=1", NaN, Infinity, 2 ** 53, {}, [], true]) refused("f_0123456789abcdef", version);
});
