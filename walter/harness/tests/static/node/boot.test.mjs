/* main.js against the real index.html: the page's own elements, a fake server, no intervals. */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { catalogue } from "./catalogue.mjs";
import { load } from "./common.mjs";
import { Element, byClass, fakeFetch, install, settle, shownText } from "./fakedom.mjs";

const document = install();
const html = readFileSync(process.env.HARNESS_INDEX, "utf8");
// every element of the page that has an id, with its classes and its hidden state
for (const m of html.matchAll(/<([a-z0-9]+)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
  const el = new Element(m[1]);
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
let me = { user: { id: "alice", display: "Alice", email: "alice@example.com", is_admin: true }, version: "0.1.0", dev: true };
globalThis.fetch = fakeFetch({
  "GET /api/v1/me": () => me,
  "GET /api/v1/catalogue": () => catalogue(),
  "GET /api/v1/conversations": () => ({ conversations: [{ id: "c_00000000000000c1", title: "Earlier", mode: "single", model: "coder", updated: 5, running: false }], more: false }),
  "GET /api/v1/conversations/c_00000000000000c1": () => ({ conversation: { id: "c_00000000000000c1", title: "Earlier", mode: "single", model: "coder", options: { web: true, servers: [] }, taint: [], created: 1, updated: 5 }, turns: [], active_turn: null }),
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
