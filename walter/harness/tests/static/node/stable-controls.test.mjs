/* Controls that stay the same nodes from frame to frame, and cards that say what is true of their file: a
   panel that opens on the live turn, the team control, the Files panel, the lanes of a team's card, the
   timeline's table and the detail of a run under the keyboard, `Save as team` staying open, a card whose
   file is gone, and the provenance of another version. Then the lists that are drawn again and again: the
   chips and the servers of the composer, the controls of a tool card and of `Save as file`, the admin pages,
   the conversation list and the turn picker; and `dom.keyed`, which all of them are drawn with. */

import assert from "node:assert/strict";
import test from "node:test";
import { catalogue } from "./catalogue.mjs";
import { load, wire } from "./common.mjs";
import { byAttr, byClass, byTag, fakeEventSource, fakeFetch, findAll, install, settle, shownText } from "./fakedom.mjs";

const document = install();
const R = await load("reduce.js");
const G = await load("graph.js");
const api = await load("api.js");
const dom = await load("dom.js");
const state = await load("state.js");
const { createTranscript } = await load("views/transcript.js");
const { createComposer } = await load("views/composer.js");
const { createChat } = await load("views/chat.js");
const { createSidebar } = await load("views/sidebar.js");
const { createInspector } = await load("views/inspector.js");
const { createTimeline } = await load("views/timeline.js");
const { createFilesPanel } = await load("views/files.js");
const { artifactCard } = await load("views/cards.js");
const admin = await load("views/admin.js");

const orch = wire("turn-orchestrator");
const swarm = wire("turn-swarm");
const OID = orch[0].turn_id, SID = swarm[0].turn_id;
const final = (events) => events.reduce((t, e) => R.reduce(t, e), null);
const graphOf = (events) => events.reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
function hiddenUp(el, stop) { for (let n = el; n && n !== stop; n = n.parentNode) if (n.hidden) return true; return false; }
const buttons = (node, label) => byTag(node, "button").filter((b) => b.textContent === label && !hiddenUp(b, node));
const labelled = (node, label) => findAll(node, (e) => e.getAttribute("aria-label") === label)[0];
const radioOf = (node, value) => byTag(node, "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === value);
/* what a reader does with a radio, a select and a box: the control has the keyboard, then it changes */
const choose = (radio) => { radio.focus(); radio.checked = true; radio.dispatch("change"); };
const pick = (select, value) => { select.focus(); select.value = value; select.dispatch("change"); };
const inPage = (node, root) => { for (let n = node; n; n = n.parentNode) if (n === root) return true; return false; };

const conv = { id: "c_00000000000000c1", title: "Notes", mode: "single", model: "coder", options: { web: true, servers: [] }, taint: [], created: 1, updated: 2 };

function server(reply, more = {}) {
  const log = [];
  const routes = {
    "GET /api/v1/conversations": () => ({ conversations: [{ ...conv, running: false }], more: false }),
    ["GET /api/v1/conversations/" + conv.id]: () => reply(),
    ...more,
  };
  globalThis.fetch = fakeFetch(routes, log);
  return { log, routes, calls: (method, path) => log.filter((c) => c.method === method && c.path === path) };
}

const REAL = { "./inspector.js": "views/inspector.js", "./files.js": "views/files.js", "./agentmap.js": "views/agentmap.js", "../graph.js": "graph.js" };

function chatHost() {
  const es = fakeEventSource();
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const chat = createChat({
    store, sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {},
  }, { EventSource: es.Source, requestFrame: (fn) => fn(), clientId: () => "client-1", now: () => 1797976800, getTurn: async () => ({ status: "running" }),
       load: async (path) => load(REAL[path]) });
  return { chat, es };
}

/* ---------- 1: Map opens on the live turn ---------- */

test("chat: Map and Timeline open on the live turn, also after the panel was opened and closed on an older one", async (t) => {
  server(() => ({ conversation: conv, turns: [final(orch)], active_turn: null }), {
    ["GET /api/v1/turns/" + OID + "/trace"]: () => ({ turn_id: OID, trace_id: null, complete: true, events: orch }),
    ["POST /api/v1/conversations/" + conv.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID, events: "/api/v1/turns/" + SID + "/events" } }),
  });
  const { chat, es } = chatHost();
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });   // a failed check must not leave the turn's ticker behind
  await chat.open(conv.id);
  const head = byClass(chat.node, "chat-head")[0];
  const map = buttons(head, "Map")[0];

  map.click();
  await settle();
  const picker = byClass(chat.node, "insp-turn")[0];
  assert.equal(picker.value, OID);
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=map&t=" + OID);
  map.click();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id, "closed");

  const box = byTag(chat.node, "textarea")[0];
  box.value = "And the second question?"; box.dispatch("input");
  buttons(chat.node, "Send")[0].click();
  await settle();
  for (const e of swarm.slice(0, 20)) es.last().emit(e);

  map.click();
  await settle();
  assert.equal(picker.value, SID, "the picker is on the turn that runs");
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=map&t=" + SID, "and so is the address");
  const tree = byAttr(chat.node, "role", "treeitem").map((n) => n.getAttribute("data-run-id"));
  assert.ok(tree.includes("r_c000000000000001"), "the tree lists the runs of the live turn");
  assert.ok(!tree.includes("r_b000000000000001"), "not those of the turn before");

  // the same for Timeline, and a turn the reader picked while a panel was open is kept until the next one starts
  map.click();
  buttons(head, "Timeline")[0].click();
  await settle();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=time&t=" + SID);
  picker.value = OID; picker.dispatch("change");
  await settle();
  buttons(head, "Timeline")[0].click();
  buttons(head, "Map")[0].click();
  await settle();
  assert.equal(picker.value, OID, "what the reader chose is where the panel opens again");
});

/* ---------- 2: the team control under the keyboard ---------- */

function composer(more = {}) {
  const cat = catalogue();
  cat.swarms.push({ name: "draft-review", origin: "index", description: "", pattern: "refine", rounds: 1, runs_max: 3, runs_at_once: 1,
    members: [{ name: "author", role: "review", count: 1, model: "coder" }, { name: "critic", role: "logs", count: 1, model: "coder" }],
    takes_rounds: true, needs_items: false, local_root_only: false, available: true, reason: null });
  const maps = { "./agentmap.js": { createAgentMap: () => ({ node: document.createElement("div"), render() {}, tick() {} }) }, "../graph.js": { fromSpec: () => ({}) } };
  const c = createComposer({ onSend: async () => true, onStop() {}, onConfig() {}, load: async (path) => maps[path], ...more });
  c.set({ catalogue: cat, config: state.draftConfig(cat) });
  document.body.append(c.node);
  return { c, cat };
}

test("the team control: a radio that is chosen is still the radio, and keeps the keyboard", async () => {
  const { c } = composer();
  const held = { none: radioOf(c.node, ""), panel: radioOf(c.node, "review-panel"), refine: radioOf(c.node, "draft-review"), custom: radioOf(c.node, "custom") };
  const rows = byClass(c.node, "team-row").slice();

  choose(held.panel);
  await settle();
  assert.equal(radioOf(c.node, "review-panel"), held.panel, "the list was drawn again around the radio");
  assert.ok(inPage(held.panel, c.node));
  assert.equal(document.activeElement, held.panel, "the next arrow key goes on from here");
  assert.deepEqual([held.none.checked, held.panel.checked], [false, true]);
  assert.deepEqual(c.swarm(), { team: "review-panel" });

  // what an arrow key does: the next radio gets the focus and is checked
  held.panel.checked = false;
  choose(held.refine);
  await settle();
  assert.equal(document.activeElement, held.refine);
  assert.deepEqual(c.swarm(), { team: "draft-review", rounds: 1 });
  held.refine.checked = false;
  choose(held.custom);
  await settle();
  assert.equal(document.activeElement, held.custom);
  for (const [value, node] of [["", held.none], ["review-panel", held.panel], ["draft-review", held.refine], ["custom", held.custom]]) {
    assert.equal(radioOf(c.node, value), node, value || "No team");
  }
  assert.deepEqual(byClass(c.node, "team-row").slice(0, rows.length), rows, "and the rows are the same rows");
  c.node.remove();
});

test("the team control: the composed form keeps its controls from change to change", async () => {
  const { c } = composer();
  choose(radioOf(c.node, "custom"));
  await settle();
  const box = byClass(c.node, "team-custom")[0];
  const pattern = byClass(box, "team-pattern")[0];

  pick(pattern, "pipeline");
  await settle();
  assert.equal(byClass(box, "team-pattern")[0], pattern, "Pattern is the same select");
  assert.equal(document.activeElement, pattern);
  assert.equal(pattern.value, "pipeline");
  assert.deepEqual(c.swarm(), { pattern: "pipeline", roles: ["research", "logs"] });

  const role = byClass(box, "team-role")[1];
  pick(role, "review");
  assert.equal(byClass(box, "team-role")[1], role, "a role is the same select");
  assert.equal(document.activeElement, role);
  assert.deepEqual(c.swarm(), { pattern: "pipeline", roles: ["research", "review"] });

  const add = buttons(box, "Add a member")[0];
  add.focus();
  add.click();
  assert.equal(buttons(box, "Add a member")[0], add, "Add a member is the same button");
  assert.equal(document.activeElement, add, "so it can be pressed again");
  add.click();
  assert.equal(byClass(box, "team-role").length, 4);
  assert.equal(byClass(box, "team-role")[1], role);

  const remove = buttons(box, "Remove")[1];
  remove.focus();
  remove.click();
  assert.equal(buttons(box, "Remove")[1], remove);
  assert.equal(document.activeElement, remove);
  assert.equal(byClass(box, "team-role").length, 3);

  // the last step leaves the control behind: the keyboard stays in the form
  pick(pattern, "fanout");
  for (let n = 3; n < 6; n++) { add.focus(); add.click(); }
  assert.equal(buttons(box, "Add a member").length, 0, "a team has at most six members");
  assert.ok(inPage(document.activeElement, box), "the keyboard is on " + (document.activeElement && document.activeElement.getAttribute("aria-label")));
  assert.equal(document.activeElement, byClass(box, "team-role")[5]);

  // a number: the same box, and what was entered is brought into the range
  pick(pattern, "refine");
  const rounds = labelled(box, "Rounds");
  rounds.focus();
  rounds.value = "9"; rounds.dispatch("change");
  assert.equal(labelled(box, "Rounds"), rounds);
  assert.equal(document.activeElement, rounds);
  assert.equal(rounds.value, "2");
  assert.equal(c.swarm().rounds, 2);
  c.node.remove();
});

/* ---------- 9: Save as team stays open ---------- */

test("the team control: Save as team stays open through a save, keeps what was typed and the keyboard", async () => {
  const log = [];
  const routes = { "PUT /api/v1/teams/panel-a": () => ({ status: 409, body: { error: { code: "too_many_teams", message: "you already have 20 teams" } } }) };
  globalThis.fetch = fakeFetch(routes, log);
  let cat = null;
  const made = composer({ onTeams: async () => { made.c.set({ catalogue: cat }); } });
  const c = made.c;
  cat = made.cat;
  choose(radioOf(c.node, "custom"));
  await settle();
  const box = byClass(c.node, "team-custom")[0];
  const section = byClass(box, "team-save")[0];
  section.open = true;
  const name = labelled(box, "Name");
  name.value = "panel-a"; name.dispatch("input");
  const save = buttons(section, "Save as team")[0];
  save.focus();
  save.click();
  assert.equal(save.textContent, "Saving…");
  assert.equal(byClass(box, "team-save")[0], section, "the section is the one the reader opened");
  await settle();
  assert.match(shownText(c.node), /you already have 20 teams/);
  assert.equal(byClass(box, "team-save")[0], section);
  assert.equal(section.open, true, "and it is still open: the fields to correct are in sight");
  assert.equal(labelled(box, "Name"), name);
  assert.equal(name.value, "panel-a");
  assert.equal(buttons(section, "Save as team")[0], save);
  assert.equal(document.activeElement, save, "Save can be pressed again");

  // a save that worked: the stored team is chosen, and the keyboard goes on at its radio
  const entry = { name: "my.panel-a", origin: "user", description: "", pattern: "panel", rounds: 1, runs_max: 3, runs_at_once: 1,
    members: [{ name: "research", role: "research", count: 3, model: "coder-fast" }], takes_rounds: false, needs_items: false, local_root_only: false, available: true, reason: null };
  routes["PUT /api/v1/teams/panel-a"] = (body) => { cat = { ...cat, swarms: [...cat.swarms, entry] }; return { name: "panel-a", ...body, updated: 1 }; };
  save.click();
  await settle();
  assert.deepEqual(c.swarm(), { team: "my.panel-a" });
  assert.equal(document.activeElement, radioOf(c.node, "my.panel-a"));
  // back in the form, it is as it was left
  choose(radioOf(c.node, "custom"));
  assert.equal(byClass(box, "team-save")[0], section);
  assert.equal(section.open, true);

  // the user's own teams: Delete and `Really delete?` are one button
  const mine = byClass(c.node, "team-mine")[0];
  const del = buttons(mine, "Delete")[0];
  del.focus();
  del.click();
  assert.equal(del.textContent, "Really delete?");
  assert.equal(document.activeElement, del);
  c.node.remove();
});

/* ---------- 3 and 5: the Files panel ---------- */

const CID = conv.id;
const REPORT = "f_00000000000000a1";
const LINE_2 = "[harness provenance] report.md v2. Written by model coder (root). It read: third-party content. Not reviewed by a person.";
const LINE_1 = "[harness provenance] report.md v1. Written by model coder-fast (worker, task logs). It read: third-party content. Not reviewed by a person.";
/* `meta` of GET /files/{id}?version=N is of version N (7.7) */
const META_1 = { hidden_chars: 0, defanged: 1, title: "First draft", provenance: LINE_1 };
const reportOf = (over = {}) => ({
  id: REPORT, conversation_id: CID, origin: "artifact", name: "report.md", kind: "markdown", classes: ["external"], version: 2,
  bytes: 9, chars: 9, lines: 2, state: "live", meta: { hidden_chars: 4, defanged: 3, title: "Second draft", provenance: LINE_2 }, created: 1797976800, updated: 1797976900,
  ...over,
});
const versionsOf = (extra = {}) => [1, 2].map((n) => ({
  version: n, bytes: n === 1 ? 5 : 9, chars: n === 1 ? 5 : 9, lines: n, classes: ["external"], run_id: null, turn_id: null, created: 1797976800 + n, has_content: true, ...(extra[n] || {}),
}));

function fileServer({ versions = {}, more = {} } = {}) {
  const log = [];
  const store = { list: [reportOf()] };
  const routes = {
    ["GET /api/v1/conversations/" + CID + "/files"]: () => ({ files: store.list, usage: { bytes: 9, max_bytes: 20000000, count: 1, max_count: 50 } }),
    ["GET /api/v1/files/" + REPORT]: (_b, url) => ({ ...store.list[0], ...(url.searchParams.get("version") === "1" ? { meta: META_1 } : {}),
      versions: versionsOf(versions), preview: { text: "text of version " + (url.searchParams.get("version") ?? "2"), truncated: false } }),
    ["DELETE /api/v1/files/" + REPORT]: () => { store.list = [reportOf({ state: "deleted" })]; return { status: 204, body: null }; },
    ...more,
  };
  globalThis.fetch = fakeFetch(routes, log);
  return { log, store, routes, calls: (method, path) => log.filter((c) => c.method === method && c.path === path) };
}

test("files panel: the control that was used is still there, and keeps the keyboard", async () => {
  const srv = fileServer();
  const panel = createFilesPanel({ api, conversationId: CID });
  document.body.append(panel.node);
  await settle();
  const name = buttons(panel.node, "report.md")[0];
  name.focus();
  name.click();
  await settle();
  assert.equal(buttons(panel.node, "report.md")[0], name, "the file's button is the same button");
  assert.equal(document.activeElement, name);
  assert.equal(name.getAttribute("aria-expanded"), "true");

  const picker = labelled(panel.node, "Version of report.md");
  const preview = byClass(panel.node, "file-preview")[0];
  const links = byTag(panel.node, "a");
  const del = buttons(panel.node, "Delete")[0];
  const add = buttons(panel.node, "Add class")[0];

  // reading the list again (a turn started or ended, a file was attached) leaves the open file as it is
  await panel.refresh();
  assert.equal(labelled(panel.node, "Version of report.md"), picker);
  assert.equal(byClass(panel.node, "file-preview")[0], preview, "the preview is not built again: the reader's place in it stays");
  assert.deepEqual(byTag(panel.node, "a"), links);
  assert.equal(buttons(panel.node, "Add class")[0], add);

  pick(picker, "1");
  await settle();
  assert.equal(labelled(panel.node, "Version of report.md"), picker, "the version picker is the same select");
  assert.equal(document.activeElement, picker);
  assert.equal(picker.value, "1");
  assert.match(shownText(byClass(panel.node, "file-preview")[0]), /text of version 1/);
  assert.deepEqual(byTag(panel.node, "a").map((a) => a.href), ["/api/v1/files/" + REPORT + "/content?version=1&raw=0", "/api/v1/files/" + REPORT + "/content?version=1&raw=1"]);

  // the two steps of a delete are one button
  del.focus();
  del.click();
  assert.equal(srv.calls("DELETE", "/api/v1/files/" + REPORT).length, 0);
  assert.equal(del.textContent, "Really delete this file?");
  assert.equal(buttons(panel.node, "Really delete this file?")[0], del);
  assert.equal(document.activeElement, del, "Enter again confirms");
  del.click();
  await settle();
  assert.equal(srv.calls("DELETE", "/api/v1/files/" + REPORT).length, 1);
  assert.match(shownText(panel.node), /report\.md \(deleted\)/);
  panel.node.remove();
});

test("files panel: another version is described with its own provenance, title and counts, not the current version's", async () => {
  fileServer();
  const panel = createFilesPanel({ api, conversationId: CID });
  await settle();
  buttons(panel.node, "report.md")[0].click();
  await settle();
  const said = () => byClass(panel.node, "file-provenance")[0].textContent;
  assert.equal(said(), LINE_2, "the current version: the server's own line");
  assert.match(shownText(panel.node), /Title: Second draft/);
  assert.match(shownText(panel.node), /3 addresses made inert/);

  const picker = labelled(panel.node, "Version of report.md");
  picker.value = "1"; picker.dispatch("change");
  await settle();
  assert.match(byClass(byClass(panel.node, "file-detail")[0], "file-facts")[0].textContent, /^written by a run · v1 · 5 B · 1 line/);
  assert.doesNotMatch(said(), /v2|root/, "nothing of version 2 is said about version 1");
  assert.equal(said(), LINE_1, "who wrote version 1: the line its download starts with");
  assert.match(shownText(byClass(panel.node, "file-detail")[0]), /Title: First draft/);
  assert.match(shownText(byClass(panel.node, "file-detail")[0]), /1 address made inert/);
  assert.doesNotMatch(shownText(byClass(panel.node, "file-detail")[0]), /Second draft|3 addresses|invisible/);

  picker.value = "2"; picker.dispatch("change");
  await settle();
  assert.equal(said(), LINE_2);
});

/* ---------- 4: a file that is gone ---------- */

test("cards: the card of a file that was deleted in the Files panel says so and offers no download; its chip leaves the message", async (t) => {
  const ART = "f_c000000000000002";
  const file = (over = {}) => ({ id: ART, conversation_id: conv.id, origin: "artifact", name: "review.md", kind: "markdown", classes: ["external"], version: 1,
    bytes: 103, chars: 103, lines: 5, state: "live", meta: { hidden_chars: 0, defanged: 0, title: null }, created: 1, updated: 2, ...over });
  let listed = [file()];
  const srv = server(() => ({ conversation: conv, turns: [final(swarm)], active_turn: null }), {
    ["GET /api/v1/conversations/" + conv.id + "/files"]: () => ({ files: listed, usage: { bytes: 103, max_bytes: 20000000, count: 1, max_count: 50 } }),
    ["GET /api/v1/files/" + ART]: () => ({ ...listed[0], versions: [{ version: 1, bytes: 103, chars: 103, lines: 5, classes: ["external"], created: 1, has_content: true }], preview: { text: "# Review", truncated: false } }),
    ["DELETE /api/v1/files/" + ART]: () => { listed = [file({ state: "deleted" })]; return { status: 204, body: null }; },
  });
  const { chat } = chatHost();
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  await settle();
  const card = byClass(byClass(chat.node, "transcript")[0], "art-card")[0];
  assert.deepEqual(byTag(card, "a").map((a) => a.textContent), ["Download"]);
  assert.equal(buttons(card, "Open").length, 1);

  buttons(byClass(chat.node, "chat-head")[0], "Files")[0].click();
  await settle();
  const side = byClass(chat.node, "chat-side")[0];
  buttons(side, "review.md")[0].click();
  await settle();
  buttons(side, "Delete")[0].click();
  buttons(side, "Really delete this file?")[0].click();
  await settle();
  assert.equal(srv.calls("DELETE", "/api/v1/files/" + ART).length, 1);
  assert.equal(byClass(byClass(chat.node, "transcript")[0], "art-card")[0], card);
  assert.match(shownText(card), /review\.md \(deleted\)/);
  assert.equal(byTag(card, "a").length, 0, "no download of a file that is gone");
  assert.equal(buttons(card, "Open").length, 0);

  // a file that was attached to the next message and deleted since is taken off it, with a word
  const { c } = composer();
  const attached = [];
  const picked = { name: "notes.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") };
  globalThis.fetch = fakeFetch({ ["POST /api/v1/conversations/" + conv.id + "/files"]: () => ({ status: 201, body: file({ id: "f_00000000000000b1", origin: "upload", name: "notes.md" }) }) });
  c.node.remove();
  const own = createComposer({ onSend: async (_t, extra) => { attached.push(extra.attachments); return true; }, onStop() {}, onConfig() {}, ensureConversation: async () => conv.id, onFiles() {} });
  const cat = catalogue();
  own.set({ catalogue: cat, config: state.draftConfig(cat) });
  const input = byTag(own.node, "input").find((i) => i.getAttribute("type") === "file");
  input.files = [picked]; input.dispatch("change");
  await settle();
  assert.deepEqual(own.attachments().map((a) => a.id), ["f_00000000000000b1"]);
  own.files([file({ id: "f_00000000000000b1", name: "notes.md" })]);
  assert.equal(own.attachments().length, 1, "a file that is still there stays attached");
  own.files([file({ id: "f_00000000000000b1", name: "notes.md", state: "deleted" })]);
  assert.deepEqual(own.attachments(), []);
  assert.equal(byClass(own.node, "comp-chip").length, 0);
  assert.match(shownText(own.node), /notes\.md was deleted and is no longer attached\./);
});

test("cards: a version whose content is no longer kept has no download, and a download never leaves the page", async () => {
  const ART = "f_c000000000000002";
  let current = 12;
  const asked = [];
  const reader = {
    seg: encodeURIComponent,
    get: async (path, params) => {
      asked.push(params);
      return { id: ART, name: "review.md", origin: "artifact", version: current, classes: ["external"], bytes: 500, state: "live", meta: { hidden_chars: 0, defanged: 0, title: null },
        versions: [{ version: current, bytes: 500, chars: 500, lines: 9, classes: ["external"], has_content: true }, { version: 1, bytes: 103, chars: 103, lines: 5, classes: ["external"], has_content: current < 11 }],
        preview: { text: "", truncated: false } };
    },
  };
  // a reloaded card: it reads its file once, and the answer says that version 1 is not kept
  const old = artifactCard({ file_id: ART, name: "review.md", version: 1 }, { api: reader });
  await settle();
  assert.equal(byTag(old, "a").length, 0);
  assert.equal(buttons(old, "Open").length, 0);
  assert.match(shownText(old), /The content of this version is no longer kept\./);

  // a card built from the stream never read the file: the list of files tells it that the file moved on
  current = 1;
  const transcript = createTranscript({ approve: async () => ({}), loadResult: async () => ({ result: "" }), api: reader });
  let turn = null, live = R.newLive();
  for (const e of swarm) { turn = R.reduce(turn, e); live = R.reduceLive(live, e); transcript.render([turn], { lives: { [turn.id]: live } }); }
  const card = byClass(transcript.node, "art-card")[0];
  const link = byTag(card, "a")[0];
  asked.length = 0;
  transcript.files([{ id: ART, name: "review.md", state: "live", version: 1 }]);
  await settle();
  assert.equal(asked.length, 0, "nothing is asked while the card's version is the current one");
  assert.equal(byTag(card, "a")[0], link, "and the control stays the control");
  current = 12;
  transcript.files([{ id: ART, name: "review.md", state: "live", version: 12 }]);
  transcript.files([{ id: ART, name: "review.md", state: "live", version: 12 }]);
  await settle();
  assert.deepEqual(asked, [{ version: 1 }], "asked once");
  assert.equal(byTag(card, "a").length, 0);
  assert.match(shownText(card), /v1/);
  assert.match(shownText(card), /The content of this version is no longer kept\./);

  // Open is one button from press to press
  current = 1;
  const fresh = artifactCard({ file_id: ART, name: "review.md", version: 1, classes: ["external"] }, { api: reader });
  const open = buttons(fresh, "Open")[0];
  open.focus();
  open.click();
  await settle();
  assert.equal(buttons(fresh, "Close")[0], open);
  assert.equal(document.activeElement, open);

  // the anchor is a download: an answer that is no file (404) is not shown in place of the app
  const a = dom.download(ART, 1, "Download");
  assert.equal(a.hasAttribute("download"), true);
  assert.equal(a.getAttribute("download"), "", "the name is the server's, from Content-Disposition");
  assert.equal(a.getAttribute("target"), null);
});

/* ---------- 6: the lanes of a team's card ---------- */

test("transcript: a team's card and its lanes stay in the page while members start, end and report", () => {
  const shown = [];
  const view = createTranscript({ approve: async () => ({}), loadResult: async () => ({ result: "" }), showInMap: (t, r) => shown.push(r) });
  document.body.append(view.node);
  let turn = null, live = R.newLive();
  const feed = (e) => { turn = R.reduce(turn, e); live = R.reduceLive(live, e); view.render([turn], { lives: { [turn.id]: live } }); };
  const second = swarm.findIndex((e) => e.type === "run.started" && e.run_id === "r_c000000000000002");
  for (const e of swarm.slice(0, second + 1)) feed(e);
  const card = byClass(view.node, "swarm-card")[0];
  const lane = byAttr(view.node, "data-run-id", "r_c000000000000002")[0];
  const lanes = lane.parentNode;
  const inMap = buttons(lane, "Show in map")[0];
  inMap.focus();

  const last = swarm.findIndex((e) => e.type === "swarm.completed");
  for (const e of swarm.slice(second + 1, last + 1)) {
    feed(e);
    assert.equal(byClass(view.node, "swarm-card")[0], card, "the card after " + e.type);
    assert.equal(lane.parentNode, lanes, "the lane after " + e.type);
    assert.equal(document.activeElement, inMap, "the focus after " + e.type + " of " + (e.run_id || ""));
  }
  assert.equal(byClass(view.node, "swarm-card").length, 1);
  assert.deepEqual(byClass(card, "run-lane").map((n) => n.getAttribute("data-run-id")), ["r_c000000000000001", "r_c000000000000002", "r_c000000000000003"]);
  assert.match(shownText(byClass(card, "swarm-h")[0]), /3 of 3 runs done/, "the words of the card did change");
  assert.equal(byClass(card, "swarm-verdict").length, 1);
  assert.equal(byClass(card, "swarm-stop").length, 1);
  inMap.click();
  assert.deepEqual(shown, ["r_c000000000000002"]);

  // an approval inside a lane: the two answers keep the keyboard while another member goes on
  const member = "r_c000000000000001";
  const view2 = createTranscript({ approve: async () => ({}), loadResult: async () => ({ result: "" }) });
  turn = null; live = R.newLive();
  const feed2 = (e) => { turn = R.reduce(turn, e); live = R.reduceLive(live, e); view2.render([turn], { lives: { [turn.id]: live } }); };
  const until = swarm.findIndex((e) => e.type === "step.started" && e.run_id === member) + 1;
  for (const e of swarm.slice(0, until)) feed2(e);
  const call = { run_id: member, tool_call_id: "k_c0000000000000a1", name: "artifact_write", server: null, arguments: "{\"name\": \"review.md\"}" };
  feed2({ type: "tool.started", turn_id: SID, seq: 900, ts: 1797976900, ...call, call_id: "call_w1", decision: "ask", rule: "none", step: 1 });
  feed2({ type: "approval.requested", turn_id: SID, seq: 901, ts: 1797976900, ...call, approval_id: "a_c0000000000000a1", reason: "this call writes a file", expires: 1797977020.0 });
  const allow = buttons(view2.node, "Allow this call")[0];
  allow.focus();
  feed2({ type: "run.tools", turn_id: SID, seq: 902, ts: 1797976901, run_id: "r_c000000000000002", offered: [], withheld: [] });
  feed2({ type: "run.completed", turn_id: SID, seq: 903, ts: 1797976902, run_id: "r_c000000000000002", status: "completed", reason: null, usage: swarm.find((e) => e.type === "run.completed").usage, cost_usd: 0, steps: 1 });
  feed2({ type: "swarm.progress", turn_id: SID, seq: 904, ts: 1797976903, ...Object.fromEntries(Object.entries(swarm.find((e) => e.type === "swarm.progress")).filter(([k]) => !["type", "turn_id", "seq", "ts"].includes(k))) });
  assert.equal(buttons(view2.node, "Allow this call")[0], allow);
  assert.equal(document.activeElement, allow, "Enter still answers");
  view.node.remove();
});

/* ---------- 7: the timeline's table ---------- */

test("timeline: the table of a running turn is the same table from second to second", () => {
  const until = swarm.findIndex((e) => e.type === "message.completed" && e.run_id === "r_c000000000000001");
  let g = graphOf(swarm.slice(0, until));
  const view = createTimeline();
  view.render(g, { now: g.ts + 1 });
  byTag(view.node, "button").find((b) => b.textContent === "Show as table").click();
  const holder = byClass(view.node, "tl-table")[0];
  const table = byTag(holder, "table")[0];
  const rows = byTag(byTag(holder, "tbody")[0], "tr").slice();
  assert.equal(rows.length, g.spans.filter((s) => Object.hasOwn(g.nodes, s.lane)).length);
  const running = g.spans.findIndex((s) => s.t1 == null);
  assert.ok(running >= 0, "a span is running");
  const ended = g.spans.findIndex((s) => s.t1 != null);
  const cells = (tr) => byTag(tr, "td").map((td) => td.textContent);
  const before = rows.map(cells);
  const endedText = byTag(rows[ended], "td").map((td) => td.firstChild);

  for (let s = 2; s <= 5; s++) view.tick(g.ts + s);
  assert.equal(byTag(holder, "table")[0], table, "the table is not replaced");
  assert.deepEqual(byTag(byTag(holder, "tbody")[0], "tr"), rows, "nor is a row");
  assert.notEqual(cells(rows[running])[5], before[running][5], "the duration of a running span goes on");
  assert.deepEqual(cells(rows[ended]), before[ended]);
  assert.deepEqual(byTag(rows[ended], "td").map((td) => td.firstChild), endedText, "a row that did not change was not written: a selection in it stays");

  // the next events add rows below; the rows above stay
  for (const e of swarm.slice(until, until + 3)) g = G.reduceGraph(g, e);
  view.render(g, { now: g.ts });
  const now = byTag(byTag(holder, "tbody")[0], "tr");
  assert.equal(byTag(holder, "table")[0], table);
  assert.ok(now.length > rows.length);
  assert.deepEqual(now.slice(0, rows.length), rows);
  assert.deepEqual(byTag(holder, "th").map((th) => th.textContent), ["Run", "Step", "Kind", "What", "Start", "Duration", "Status", "Tok/s"]);

  // a turn in which nothing ran yet says so, in the same table
  const empty = createTimeline();
  empty.render(graphOf(swarm.slice(0, 1)), { now: 1 });
  byTag(empty.node, "button").find((b) => b.textContent === "Show as table").click();
  assert.match(shownText(byClass(empty.node, "tl-table")[0]), /nothing has run yet/);
});

/* ---------- 8: the detail of the selected run ---------- */

test("inspector: Show in the transcript is one button while the selected run works", () => {
  const asked = [];
  const view = createInspector({ api: { get: async () => ({ events: [] }), seg: encodeURIComponent }, onSelectRun: (id, how) => asked.push([id, how || null]), now: () => 1797976800 });
  document.body.append(view.node);
  view.setTurns([{ id: SID, status: "running" }]);
  view.open("map");
  const worker = "r_c000000000000001";
  const started = swarm.findIndex((e) => e.type === "step.started" && e.run_id === worker);
  for (const e of swarm.slice(0, started + 1)) view.feed(SID, e);
  view.select(worker);
  const detail = byClass(view.node, "insp-detail")[0];
  assert.equal(detail.hidden, false);
  const goTo = buttons(detail, "Show in the transcript")[0];
  const said = shownText(detail);
  goTo.focus();
  const done = swarm.findIndex((e) => e.type === "run.completed" && e.run_id === worker);
  for (const e of swarm.slice(started + 1, done + 1)) {
    view.feed(SID, e);
    assert.equal(buttons(detail, "Show in the transcript")[0], goTo, "after " + e.type);
    assert.equal(document.activeElement, goTo, "the focus after " + e.type);
  }
  assert.notEqual(shownText(detail), said, "the words about the run did change");
  assert.equal(detail.lastChild, goTo, "the button is still the last thing in the pane");
  goTo.click();
  assert.deepEqual(asked.at(-1), [worker, { show: true }]);

  // another run: the same button goes to that one
  view.select("r_c000000000000002");
  assert.equal(buttons(detail, "Show in the transcript")[0], goTo);
  goTo.click();
  assert.deepEqual(asked.at(-1), ["r_c000000000000002", { show: true }]);
  view.node.remove();
});

/* ---------- the lists that are drawn again: one helper, and every view that has such a list ---------- */

const single = wire("turn-single");
const gate = () => { let open; const wait = new Promise((r) => { open = r; }); return { wait, open }; };
const fileOf = (over = {}) => ({ id: "f_00000000000000a1", conversation_id: conv.id, origin: "upload", name: "access.log", kind: "text", classes: ["external"],
  version: 1, bytes: 40, chars: 40, lines: 2, state: "live", meta: { hidden_chars: 0, defanged: 0, title: null }, created: 1, updated: 2, ...over });

test("dom.keyed: a view per key, made once, written to, put in order; what is gone leaves", () => {
  const parent = dom.el("ul");
  let made = 0;
  const draw = (items) => dom.keyed(parent, items, (i) => i.id, (i) => { made++; return { node: dom.el("li", {}, dom.button(i.id, () => {})), n: 0 }; },
    (view, i) => { view.n++; dom.setText(view.node.firstChild, i.label); });
  document.body.append(parent);
  draw([{ id: "a", label: "A" }, { id: "b", label: "B" }, { id: "c", label: "C" }]);
  const [a, b, c] = byTag(parent, "button");
  b.focus();
  const views = draw([{ id: "c", label: "C2" }, { id: "b", label: "B2" }, { id: "d", label: "D" }, { id: "b", label: "twice" }]);
  assert.deepEqual(byTag(parent, "button").map((n) => n.textContent), ["C2", "B2", "D"]);
  assert.equal(byTag(parent, "button")[0], c);
  assert.equal(byTag(parent, "button")[1], b);
  assert.equal(document.activeElement, b, "the control that stays where it is keeps the keyboard");
  assert.equal(made, 4);
  assert.deepEqual([...views.keys()].sort(), ["b", "c", "d"], "the views that are left, by key");
  assert.equal(views.get("b").n, 2, "a key that is listed twice is drawn once");
  assert.equal(inPage(a, parent), false);
  // a node may be the view itself
  const options = dom.el("select");
  dom.keyed(options, ["x", "y"], (v) => v, (v) => dom.el("option", { value: v }), (o, v) => dom.setText(o, v.toUpperCase()));
  assert.deepEqual(byTag(options, "option").map((o) => o.textContent), ["X", "Y"]);
  parent.remove();
});

test("composer: the chips and the server boxes are the same controls after they were used, and typing goes on while a message is sent", async (t) => {
  const first = fileOf(), second = fileOf({ id: "f_00000000000000a2", name: "notes.md" });
  globalThis.fetch = fakeFetch({ ["PATCH /api/v1/files/" + first.id]: () => ({ ...first, classes: ["confidential", "external"] }) });
  const cat = catalogue();
  let config = state.draftConfig(cat);
  const sending = gate();
  const sent = [];
  const c = createComposer({ onSend: async (text) => { sent.push(text); await sending.wait; return true; }, onStop() {},
    onConfig: (change) => { config = { ...config, ...change }; c.set({ config }); }, ensureConversation: async () => conv.id, onFiles() {} });
  document.body.append(c.node);
  t.after(() => c.node.remove());
  c.set({ catalogue: cat, config });
  assert.equal(c.attachFile(first).ok, true);
  assert.equal(c.attachFile(second).ok, true);
  const selects = () => byClass(c.node, "att-class");
  const [one, two] = selects();
  assert.deepEqual([one.getAttribute("aria-label"), one.value], ["Class of access.log", "external"]);

  // a class is chosen with the keyboard: the select that was used is the select, with the class the file has now
  pick(one, "confidential");
  assert.deepEqual(byTag(one, "option").map((o) => o.disabled), [false, false, false], "until it is added, the way back is open");
  const [add] = buttons(c.node, "Add class");
  add.focus(); add.click();
  assert.equal(document.activeElement, one, "nothing is left to add: the keyboard is at the select again");
  await settle();
  assert.equal(buttons(c.node, "Add class")[0], add);
  assert.deepEqual(c.attachments()[0].classes, ["confidential", "external"]);
  assert.equal(selects()[0], one);
  assert.equal(document.activeElement, one);
  assert.equal(one.value, "confidential");
  assert.deepEqual(byTag(one, "option").map((o) => o.disabled), [true, false, false], "a class is added, never taken away");
  assert.match(shownText(byClass(c.node, "comp-chip")[0]), /local-only[\s\S]*stays on local models/);

  // the catalogue is read again and a health number of the model changed: nothing a chip says did
  two.focus();
  const next = catalogue();
  next.models.find((m) => m.id === config.model).health = { state: "up", retry_in_s: 30, hold: null };
  c.set({ catalogue: next });
  assert.equal(selects()[1], two);
  assert.equal(document.activeElement, two);

  // a server is switched on with Space: the box is the box, ticked, with the keyboard
  const boxes = () => byTag(byClass(c.node, "comp-servers")[0], "input");
  const [docs, wiki] = boxes();
  docs.focus(); docs.checked = true; docs.dispatch("change");
  assert.deepEqual(config.options.servers, ["docs"]);
  assert.deepEqual(boxes(), [docs, wiki]);
  assert.equal(document.activeElement, docs);
  assert.equal(docs.checked, true);
  assert.equal(wiki.disabled, true, "a server that is down cannot be switched on");

  // Remove: the chip is gone, and the keyboard goes on at the chip that is left, then at Attach
  const removes = () => buttons(byClass(c.node, "comp-chips")[0], "Remove");
  const [removeOne, removeTwo] = removes();
  removeOne.focus(); removeOne.click();
  assert.deepEqual(c.attachments().map((a) => a.name), ["notes.md"]);
  assert.deepEqual(removes(), [removeTwo]);
  assert.equal(document.activeElement, removeTwo);
  removeTwo.click();
  assert.deepEqual(c.attachments(), []);
  assert.equal(document.activeElement, byTag(c.node, "input").find((i) => i.getAttribute("type") === "file"));

  // what is typed while the request is on its way is the next message: it is not thrown away with the one sent
  const box = byTag(c.node, "textarea")[0];
  box.value = "first"; box.dispatch("input");
  box.dispatch("keydown", { key: "Enter" });
  await settle();
  assert.deepEqual(sent, ["first"]);
  box.value = "first and then more"; box.dispatch("input");
  sending.open();
  await settle();
  assert.equal(box.value, "and then more");
  box.value = "second"; box.dispatch("input");
  box.dispatch("keydown", { key: "Enter" });
  await settle();
  assert.equal(box.value, "", "a box that still holds what was sent is emptied");
  assert.deepEqual(sent, ["first", "second"]);
});

test("transcript: the controls of a tool card and of Save as file are the same nodes through the press that uses them", async (t) => {
  // `Show the complete result`
  const loaded = gate();
  const turn = final(single);
  const big = { ...turn, runs: [{ ...turn.runs[0], items: turn.runs[0].items.map((i) => (i.kind === "tool" ? { ...i, result_chars: 9000, truncated: true } : i)) }] };
  let refuse = "that name is taken";
  const view = createTranscript({ approve: async () => ({}), loadResult: async () => { await loaded.wait; return { result: "THE WHOLE RESULT" }; },
    saveAnswer: async (_id, name) => { if (refuse) throw new Error(refuse); return fileOf({ name, origin: "artifact" }); } });
  document.body.append(view.node);
  t.after(() => view.node.remove());
  view.render([big], {});
  const card = byClass(view.node, "tool-card")[0];
  const more = buttons(card, "Show the complete result")[0];
  more.focus(); more.click();
  await settle();
  assert.equal(byTag(byClass(card, "tool-b")[0], "button")[0], more, "the button that was pressed is the one that says Loading…");
  assert.equal(more.textContent, "Loading…");
  assert.equal(more.disabled, true);
  assert.equal(dom.holdsFocus(more), true, "a control that is off has no focus in a browser: it is remembered as the one that had it");
  loaded.open();
  await settle();
  assert.match(shownText(card), /THE WHOLE RESULT/);
  assert.equal(inPage(more, view.node), false);
  assert.equal(document.activeElement, byClass(card, "tool-h")[0], "the button is gone with its use: the keyboard is on the head of its card");

  // `Save as file` with a name the server refuses: the field is the field, with the keyboard and the name
  const answer = byClass(view.node, "amsg").find((a) => buttons(a, "Save as file").length);
  const open = buttons(answer, "Save as file")[0];
  open.click();
  const name = byClass(answer, "msg-save-name")[0];
  assert.equal(document.activeElement, name);
  name.value = "taken.md";
  name.dispatch("keydown", { key: "Enter" });
  await settle();
  assert.match(shownText(answer), /that name is taken/);
  assert.equal(byClass(answer, "msg-save-name")[0], name);
  assert.equal(inPage(name, view.node), true);
  assert.equal(document.activeElement, name, "the name is corrected where the reader is");
  assert.equal(name.value, "taken.md");
  // saved: the form closes, and the keyboard goes on at the button that opens it
  refuse = null;
  name.value = "free.md";
  name.dispatch("keydown", { key: "Enter" });
  await settle();
  assert.match(shownText(answer), /free\.md/);
  assert.equal(buttons(answer, "Save as file")[0], open);
  assert.equal(document.activeElement, open);
});

test("transcript: Allow and Deny are the same buttons while the question is open, whatever the answer does", async (t) => {
  const at = single.findIndex((e) => e.type === "approval.requested") + 1;
  let fail = true;
  const view = createTranscript({ loadResult: async () => ({ result: "" }), approve: async () => { if (fail) throw new Error("the answer did not arrive"); return {}; } });
  document.body.append(view.node);
  t.after(() => view.node.remove());
  let turn = null;
  for (const e of single.slice(0, at)) turn = R.reduce(turn, e);
  view.render([turn], {});
  const prompt = byClass(view.node, "approval")[0];
  const allow = buttons(prompt, "Allow this call")[0], deny = buttons(prompt, "Deny")[0];
  view.tick(1797976920.0 - 30);
  allow.focus(); allow.click();
  await settle();
  assert.match(shownText(prompt), /the answer did not arrive/);
  assert.deepEqual([buttons(prompt, "Allow this call")[0], buttons(prompt, "Deny")[0]], [allow, deny]);
  assert.equal(document.activeElement, allow, "the answer is given again from where the reader is");
  assert.equal(allow.disabled, false);
  assert.match(shownText(prompt), /denied automatically in 30 s/, "and the countdown was not wiped by the redraw");
  fail = false;
  allow.click();
  await settle();
  assert.doesNotMatch(shownText(prompt), /did not arrive/);
  assert.equal(allow.disabled, true);
  // the stream says how it was resolved: the question leaves, and the keyboard goes on at the head of the card
  view.render([R.reduce(turn, single[at])], {});
  assert.equal(prompt.hidden, true);
  assert.equal(document.activeElement, byClass(view.node, "tool-h")[0]);
});

const SETTINGS = () => ({
  settings: { "limits.steps": 12, "privacy.private_tools": "admins", "privacy.private_to_frontier": false, "search.provider": "off" },
  schema: {
    "limits.steps": { type: "int", min: 1, max: 30, default: 12, help: "" },
    "privacy.private_tools": { type: "enum", enum: ["admins", "everyone"], default: "admins", help: "" },
    "privacy.private_to_frontier": { type: "bool", default: false, help: "" },
    "search.provider": { type: "enum", enum: ["off", "searxng", "tavily"], default: "off", help: "" },
  },
});
const adminCtx = () => ({ alive: () => true, isAdmin: true, catalogue, refreshCatalogue() {} });
const panelOf = (root, title) => byClass(root, "panel").find((p) => byTag(p, "h2")[0].textContent === title);

test("admin: saving one panel of settings leaves what was chosen in another, and the page is not built again", async (t) => {
  let stored = SETTINGS();
  const srv = server(() => ({}), {
    "GET /api/v1/admin/settings": () => stored,
    "PUT /api/v1/admin/settings": (body) => { stored = { ...stored, settings: { ...stored.settings, ...body } }; return stored; },
    "PUT /api/v1/admin/search/secret": (body) => ({ provider: body.provider, has_secret: true }),
  });
  const root = document.createElement("main");
  document.body.append(root);
  t.after(() => root.remove());
  await admin.render(root, "limits", adminCtx());
  const limits = panelOf(root, "Limits"), privacy = panelOf(root, "Privacy");
  const steps = byTag(limits, "input")[0], who = byTag(privacy, "select")[0];
  steps.value = "20";
  who.value = "everyone";                       // chosen, not saved yet
  const save = buttons(limits, "Save")[0];
  save.focus(); save.click();
  await settle();
  assert.deepEqual(srv.calls("PUT", "/api/v1/admin/settings").map((c) => c.body), [{ "limits.steps": 20 }]);
  assert.equal(srv.calls("GET", "/api/v1/admin/settings").length, 1, "the settings are not read again to build the page");
  assert.equal(panelOf(root, "Privacy"), privacy);
  assert.equal(byTag(privacy, "select")[0], who);
  assert.equal(who.value, "everyone", "the unsaved choice of the other panel is still there");
  assert.equal(document.activeElement, save);
  assert.equal(save.disabled, false);
  assert.match(shownText(limits), /Saved: limits\.steps\./);
  // and it is still a change when its own panel is saved; the saved value of the first is no change any more
  buttons(privacy, "Save")[0].click();
  save.click();
  await settle();
  assert.deepEqual(srv.calls("PUT", "/api/v1/admin/settings").map((c) => c.body), [{ "limits.steps": 20 }, { "privacy.private_tools": "everyone" }]);
  assert.match(shownText(limits), /Nothing changed\./);

  // the search page: a key that was typed and a query stay through a save of the settings above them
  const page = document.createElement("main");
  await admin.render(page, "search", adminCtx());
  const [form, secret] = byClass(page, "panel");
  const key = byTag(secret, "input")[0];
  key.value = "example-key";
  byTag(form, "select")[0].value = "searxng";
  buttons(form, "Save")[0].click();
  await settle();
  assert.equal(byClass(page, "panel")[1], secret);
  assert.equal(key.value, "example-key");
  assert.match(shownText(form), /Saved: search\.provider\./);
});

const tool = (name, over = {}) => ({ name, exposed_as: "x__" + name, description: "does " + name, input_schema: { type: "object" }, hash: "a".repeat(64), enabled: false, policy: "ask", status: "ok", read_only_hint: false, previous: null, ...over });
const mcp = (slug, name, tools) => ({ slug, name, kind: "onboarded", url: "https://" + slug + ".example.com/mcp", auth_header: "Authorization", has_secret: true, enabled: true, state: "ok", detail: null, era: "modern", data_class: "external", last_checked: 1797976800, tools });

test("admin: a change to one server leaves what was typed into another, and the control that was used keeps the keyboard", async (t) => {
  let listed = [mcp("docs", "Docs", [tool("search"), tool("fetch")]), mcp("wiki", "Wiki", [tool("page")])];
  const patch = (slug, name) => (body) => {
    listed = listed.map((s) => (s.slug !== slug ? s : { ...s, tools: s.tools.map((x) => (x.name === name ? { ...x, ...body, hash: x.hash } : x)) }));
    return listed.find((s) => s.slug === slug).tools.find((x) => x.name === name);
  };
  const srv = server(() => ({}), {
    "GET /api/v1/admin/mcp/servers": () => ({ servers: listed }),
    "PATCH /api/v1/admin/mcp/servers/docs/tools/search": patch("docs", "search"),
    "DELETE /api/v1/admin/mcp/servers/wiki": () => { listed = listed.filter((s) => s.slug !== "wiki"); return { status: 204, body: null }; },
  });
  const root = document.createElement("main");
  document.body.append(root);
  t.after(() => root.remove());
  await admin.render(root, "connections", adminCtx());
  const docs = panelOf(root, "Docs"), wiki = panelOf(root, "Wiki");
  const manage = byClass(wiki, "manage")[0];
  manage.open = true;
  const secret = byTag(manage, "input").find((i) => i.getAttribute("type") === "password");
  const rename = byTag(manage, "input").find((i) => i.getAttribute("aria-label") === "Name");
  secret.value = "example-token";
  rename.value = "Wiki, the new one";
  assert.match(shownText(docs), /Tools: 0 of 2 enabled/);

  const row = byClass(docs, "tooldef")[0];
  const enable = byTag(row, "input")[0];
  enable.focus(); enable.checked = true; enable.dispatch("change");
  await settle();
  assert.deepEqual(srv.calls("PATCH", "/api/v1/admin/mcp/servers/docs/tools/search")[0].body, { enabled: true, hash: "a".repeat(64) });
  assert.equal(panelOf(root, "Docs"), docs);
  assert.equal(panelOf(root, "Wiki"), wiki);
  assert.equal(byTag(byClass(docs, "tooldef")[0], "input")[0], enable);
  assert.equal(document.activeElement, enable, "the box that was ticked is the box");
  assert.equal(enable.checked, true);
  assert.match(shownText(docs), /Tools: 1 of 2 enabled/);
  assert.match(shownText(row), /enabled · ask/);
  assert.equal(secret.value, "example-token", "the credential that was being typed for another server is still in its field");
  assert.equal(rename.value, "Wiki, the new one");
  assert.equal(manage.open, true);
  assert.equal(inPage(secret, root), true);

  // the policy select of the same row, then the confirmation of a removal: one control each, from the keyboard
  const policy = byTag(row, "select")[0];
  pick(policy, "auto");
  await settle();
  assert.equal(byTag(row, "select")[0], policy);
  assert.equal(document.activeElement, policy);
  assert.equal(policy.value, "auto");
  const remove = buttons(wiki, "Remove server")[0];
  remove.focus(); remove.click();
  await settle();
  assert.equal(remove.textContent, "Really remove this server?");
  assert.equal(document.activeElement, remove, "the confirmation is the button that asked for it");
  assert.equal(srv.calls("DELETE", "/api/v1/admin/mcp/servers/wiki").length, 0);
  remove.click();
  await settle();
  assert.equal(srv.calls("DELETE", "/api/v1/admin/mcp/servers/wiki").length, 1);
  assert.equal(panelOf(root, "Wiki"), undefined);
  assert.equal(panelOf(root, "Docs"), docs);
  listed = [];
  buttons(docs, "Refresh tools")[0].click();
  await settle();
  assert.match(shownText(root), /No servers\./);
});

test("sidebar: a conversation's link is the same link when the list is read again", async () => {
  let titles = ["First", "Second", "Third"];
  server(() => ({}), {
    "GET /api/v1/conversations": () => ({ conversations: titles.map((title, i) => ({ id: "c_00000000000000c" + (i + 1), title, mode: "single", model: "coder", updated: 9 - i, running: i === 0 })), more: false }),
  });
  const sidebar = createSidebar();
  document.body.append(sidebar.node);
  await sidebar.refresh();
  const links = () => byTag(byClass(sidebar.node, "conv-list")[0], "a");
  const [first, second, third] = links();
  second.focus();
  titles = ["First", "Second, renamed", "Third"];
  await sidebar.refresh();                       // what the page does every half minute
  assert.deepEqual(links(), [first, second, third]);
  assert.equal(document.activeElement, second);
  assert.equal(second.textContent, "Second, renamed");
  sidebar.setActive("c_00000000000000c3");
  sidebar.patch("c_00000000000000c1", { model: "coder-fast" });
  assert.deepEqual(links(), [first, second, third]);
  assert.equal(document.activeElement, second);
  assert.equal(third.parentNode.getAttribute("aria-current"), "page");
  assert.equal(second.parentNode.getAttribute("aria-current"), null);
  assert.match(first.parentNode.textContent, /coder-fast/);
  assert.deepEqual(byClass(sidebar.node, "run-dot").map((d) => d.hidden), [false, true, true]);
  sidebar.remove("c_00000000000000c1");
  assert.deepEqual(links(), [second, third]);
  assert.equal(document.activeElement, second);
  sidebar.node.remove();
});

test("inspector: the options of the turn picker stay when a turn ends", () => {
  const view = createInspector({ api: { get: async () => ({ events: [] }), seg: encodeURIComponent }, now: () => 1797976800 });
  document.body.append(view.node);
  view.setTurns([{ id: OID, status: "completed" }, { id: SID, status: "running" }]);
  view.open("map");
  const picker = byClass(view.node, "insp-turn")[0];
  const options = byTag(picker, "option");
  assert.deepEqual(options.map((o) => o.textContent), ["Turn 1 · completed", "Turn 2 · running"]);
  picker.focus();
  view.setTurns([{ id: OID, status: "completed" }, { id: SID, status: "completed" }]);
  assert.deepEqual(byTag(picker, "option"), options, "the list that may be open is not replaced under the reader");
  assert.equal(options[1].textContent, "Turn 2 · completed");
  assert.equal(picker.value, SID);
  view.node.remove();
});

test("dom.setDisabled: the control that was switched off under the keyboard gets it back, unless the reader went elsewhere", async () => {
  const box = dom.el("div"), one = dom.el("button"), two = dom.el("button");
  box.append(one, two);
  document.body.append(box);
  one.focus();
  dom.setDisabled(one, true);
  await settle();
  assert.equal(document.activeElement, null, "what a browser does with a control that is switched off");
  assert.equal(dom.holdsFocus(box), true, "the reader is still here");
  assert.equal(dom.holdsFocus(two), false);
  dom.setDisabled(two, true);
  dom.setDisabled(two, false);
  assert.equal(document.activeElement, null, "another control takes nothing");
  dom.setDisabled(one, false);
  assert.equal(document.activeElement, one);
  dom.setDisabled(one, true);
  await settle();
  two.focus();
  dom.setDisabled(one, false);
  assert.equal(document.activeElement, two, "a reader who went on is not fetched back");
  two.blur();
  dom.setDisabled(one, true);
  dom.setDisabled(one, false);
  assert.equal(document.activeElement, null, "nor by a later request");
  box.remove();
});

test("chat: a server that is switched on in a conversation keeps the keyboard through the request that saves it", async (t) => {
  const saved = gate();
  server(() => ({ conversation: conv, turns: [], active_turn: null }), {
    ["PATCH /api/v1/conversations/" + conv.id]: async (body) => { await saved.wait; return { ...conv, ...body }; },
  });
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const chat = createChat({ store, sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {} },
    { EventSource: fakeEventSource().Source, requestFrame: (fn) => fn() });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  const docs = byTag(byClass(chat.node, "comp-servers")[0], "input")[0];
  docs.focus(); docs.checked = true; docs.dispatch("change");
  await settle();
  assert.equal(docs.disabled, true, "nothing is changed while the change is being saved");
  saved.open();
  await settle();
  assert.equal(docs.disabled, false);
  assert.equal(docs.checked, true);
  assert.equal(document.activeElement, docs);
});

test("the team control: an angle belongs to its member, whoever is removed or gets another role", async () => {
  const c = createComposer({ onSend: async () => true, onStop() {}, onConfig() {}, load: async (path) => load(REAL[path]) });
  document.body.append(c.node);
  const cat = catalogue();
  c.set({ catalogue: cat, config: state.draftConfig(cat) });
  choose(radioOf(c.node, "custom"));
  const roles = () => byClass(c.node, "team-role");
  const angles = () => findAll(c.node, (e) => e.tagName === "INPUT" && /^Angle of /.test(e.getAttribute("aria-label") || "")).map((b) => [b.getAttribute("aria-label"), b.value]);
  while (roles().length < 3) buttons(c.node, "Add a member")[0].click();
  ["review", "review", "logs"].forEach((role, i) => pick(roles()[i], role));
  ["security", "clarity", "errors"].forEach((v, i) => {
    const box = findAll(c.node, (e) => /^Angle of /.test(e.getAttribute("aria-label") || ""))[i];
    box.focus(); box.value = v; box.dispatch("input");
  });
  assert.deepEqual(angles(), [["Angle of review", "security"], ["Angle of review-2", "clarity"], ["Angle of logs", "errors"]]);
  const kept = labelled(c.node, "Angle of review-2");
  buttons(c.node, "Remove")[0].click();
  assert.deepEqual(angles(), [["Angle of review", "clarity"], ["Angle of logs", "errors"]]);
  assert.equal(labelled(c.node, "Angle of review"), kept, "the same box, under its new name");
  assert.equal(kept.parentNode.textContent, "Angle of review");
  pick(roles()[1], "research");
  assert.deepEqual(angles(), [["Angle of review", "clarity"], ["Angle of research", "errors"]]);

  const puts = [];
  globalThis.fetch = fakeFetch({ "PUT /api/v1/teams/two": (body) => { puts.push(body); return {}; } });
  const name = labelled(c.node, "Name");
  name.value = "two"; name.dispatch("input");
  buttons(c.node, "Save as team")[0].click();
  await settle();
  assert.deepEqual(puts[0].members, [{ name: "review", role: "review", count: 1, lens: ["clarity"] }, { name: "research", role: "research", count: 1, lens: ["errors"] }]);
  c.node.remove();
});

test("the team control: a pattern that is only passed on the way takes no member and no angle away", async () => {
  const c = createComposer({ onSend: async () => true, onStop() {}, onConfig() {}, load: async (path) => load(REAL[path]) });
  document.body.append(c.node);
  const cat = catalogue();
  c.set({ catalogue: cat, config: state.draftConfig(cat) });
  choose(radioOf(c.node, "custom"));
  const roles = () => byClass(c.node, "team-role").map((s) => s.value);
  const boxes = () => findAll(c.node, (e) => /^Angle of /.test(e.getAttribute("aria-label") || ""));
  const pattern = byClass(c.node, "team-pattern")[0];
  while (roles().length < 4) buttons(c.node, "Add a member")[0].click();
  ["review", "review", "review", "review"].forEach((role, i) => pick(byClass(c.node, "team-role")[i], role));
  ["one", "two", "three", "four"].forEach((v, i) => { const box = boxes()[i]; box.focus(); box.value = v; box.dispatch("input"); });
  const angles = () => boxes().map((b) => b.value);
  // panel -> refine -> pipeline, then up over refine and panel to map and on to fanout
  pick(pattern, "refine");
  assert.deepEqual([roles().length, angles()], [2, ["one", "two"]]);
  assert.deepEqual(c.swarm(), { pattern: "refine", roles: ["review", "review"], rounds: 1 }, "only what the pattern takes is sent");
  assert.match(shownText(c.node), /2 more members are kept for a pattern that takes more, and not sent\./);
  pick(pattern, "pipeline");
  assert.deepEqual([roles().length, angles()], [4, ["one", "two", "three", "four"]]);
  pick(pattern, "map");
  assert.deepEqual(c.swarm().roles, ["review"]);
  pick(pattern, "fanout");
  assert.deepEqual([roles().length, angles()], [4, ["one", "two", "three", "four"]]);
  assert.doesNotMatch(shownText(c.node), /more members? (is|are) kept/);
  c.node.remove();

  // what the form filled in for a pattern goes with it, and a count is brought into range only where it is used
  const d = createComposer({ onSend: async () => true, onStop() {}, onConfig() {}, load: async (path) => load(REAL[path]) });
  document.body.append(d.node);
  d.set({ catalogue: cat, config: state.draftConfig(cat) });
  choose(radioOf(d.node, "custom"));
  const select = byClass(d.node, "team-pattern")[0];
  pick(select, "fanout");
  const count = labelled(d.node, "Count");
  count.value = "1"; count.dispatch("change");
  const before = d.swarm();
  for (const p of ["map", "panel", "refine", "pipeline", "refine", "panel", "map", "fanout"]) pick(select, p);
  assert.deepEqual(d.swarm(), before);
  d.node.remove();
});
