/* State that arrives late or from elsewhere: a turn whose stream was lost and that ended meanwhile, the
   verdicts of two rounds on one band, a class added in the Files panel that the composer hears of, a file
   dropped while none can be attached, and the first Timeline of a page, drawn once its panel is in the page.
   And answers that arrive when another conversation is shown: a message sent with Enter while one is being
   read, a change of model or title, a file on its way, a class, a team. */

import assert from "node:assert/strict";
import test from "node:test";
import { catalogue } from "./catalogue.mjs";
import { load, wire } from "./common.mjs";
import { byAttr, byClass, byTag, fakeEventSource, fakeFetch, install, settle, shownText } from "./fakedom.mjs";

const document = install();
const R = await load("reduce.js");
const G = await load("graph.js");
const api = await load("api.js");
const state = await load("state.js");
const { createComposer } = await load("views/composer.js");
const { createChat } = await load("views/chat.js");
const { createSidebar } = await load("views/sidebar.js");
const { createInspector } = await load("views/inspector.js");
const { createTimeline } = await load("views/timeline.js");
const { createFilesPanel } = await load("views/files.js");
const admin = await load("views/admin.js");

const orch = wire("turn-orchestrator");
const swarm = wire("turn-swarm");
const SID = swarm[0].turn_id;
const final = (events) => events.reduce((t, e) => R.reduce(t, e), null);
function hiddenUp(el, stop) { for (let n = el; n && n !== stop; n = n.parentNode) if (n.hidden) return true; return false; }
const buttons = (node, label) => byTag(node, "button").filter((b) => b.textContent === label && !hiddenUp(b, node));
const journalOf = (events) => events.filter((e) => e.type !== "reasoning.delta" && e.type !== "text.delta").map((e) => {
  const { text: _t, reasoning: _r, arguments: _a, preview: _p, message: _m, ...rest } = e;
  return rest;
});
const treeLines = (node) => byAttr(byClass(node, "amap-tree")[0], "role", "treeitem").map((n) => byClass(n, "gt-text")[0].textContent);

const conv = { id: "c_00000000000000c1", title: "Notes", mode: "single", model: "coder", options: { web: true, servers: [] }, taint: [], created: 1, updated: 2 };
const REAL = { "./inspector.js": "views/inspector.js", "./files.js": "views/files.js", "./agentmap.js": "views/agentmap.js", "../graph.js": "graph.js" };

function server(reply, more = {}) {
  const log = [];
  globalThis.fetch = fakeFetch({
    "GET /api/v1/conversations": () => ({ conversations: [{ ...conv, running: false }], more: false }),
    ["GET /api/v1/conversations/" + conv.id]: () => reply(),
    ...more,
  }, log);
  return { log, calls: (method, path) => log.filter((c) => c.method === method && c.path === path) };
}

function chatHost(getTurn = async () => ({ status: "running" })) {
  const es = fakeEventSource();
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const chat = createChat({
    store, sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {},
  }, { EventSource: es.Source, requestFrame: (fn) => fn(), clientId: () => "client-1", now: () => 1797976800, getTurn, load: async (path) => load(REAL[path]) });
  return { chat, es };
}

/* ---------- 1: a stream that was lost before the end of its turn ---------- */

/* A conversation whose one turn runs; after `ended()` the server says it is over. */
function lostStream({ trace }) {
  let over = false;
  const srv = server(() => (over ? { conversation: conv, turns: [final(swarm)], active_turn: null }
    : { conversation: conv, turns: [final(swarm.slice(0, 1))], active_turn: SID }), {
    ["GET /api/v1/turns/" + SID + "/trace"]: trace,
  });
  const host = chatHost(async () => ({ status: over ? "completed" : "running" }));
  return { ...host, srv, ended: () => { over = true; } };
}

test("inspector: a turn whose stream was lost and that ended meanwhile is read from the journal", async (t) => {
  const { chat, es, srv, ended } = lostStream({ trace: () => ({ turn_id: SID, trace_id: null, complete: true, events: journalOf(swarm) }) });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  buttons(byClass(chat.node, "chat-head")[0], "Map")[0].click();
  await settle();
  for (const e of swarm.slice(0, 20)) es.last().emit(e);
  await settle();
  const partial = treeLines(chat.node);
  const asked = srv.calls("GET", "/api/v1/turns/" + SID + "/trace").length;        // the panel was opened before the first event

  // what a turn that was followed to its end shows
  const whole = createInspector({ api });
  for (const e of swarm) whole.feed(SID, e);
  whole.open("map");
  const want = treeLines(whole.node);
  assert.notDeepEqual(partial, want);

  ended();
  es.last().fail(2);                      // CLOSED: the events are gone, and the turn is over
  await settle();
  assert.equal(srv.calls("GET", "/api/v1/turns/" + SID + "/trace").length, asked + 1, "the journal is read in place of what arrived");
  assert.deepEqual(treeLines(chat.node), want, "the picture is the turn's, not that of its first events");
  assert.equal(byClass(chat.node, "insp-note")[0].textContent, "");
  // and its timeline counts the steps the turn took
  buttons(byClass(chat.node, "chat-head")[0], "Timeline")[0].click();
  await settle();
  const bits = byClass(byClass(chat.node, "tl-sum")[0], "chip").map((c) => c.textContent);
  assert.ok(bits.includes("steps 3 of 12"), bits.join(" | "));
  assert.match(byClass(chat.node, "tl-verdicts")[0].textContent, /review-panel \(panel\): approve/);
  assert.equal(srv.calls("GET", "/api/v1/turns/" + SID + "/trace").length, asked + 1, "read once");
});

test("inspector: a lost stream whose journal cannot be read is shown as what had arrived, in words", async (t) => {
  const { chat, es, srv, ended } = lostStream({ trace: () => ({ status: 404, body: { error: { code: "not_found", message: "no such turn" } } }) });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  for (const e of swarm.slice(0, 20)) es.last().emit(e);
  ended();
  es.last().fail(2);
  await settle();
  // the panel is opened for the first time after the loss: it is given what the stream had said, and how the turn stands
  buttons(byClass(chat.node, "chat-head")[0], "Map")[0].click();
  await settle();
  assert.equal(srv.calls("GET", "/api/v1/turns/" + SID + "/trace").length, 1);
  const said = byClass(chat.node, "insp-note")[0].textContent;
  assert.match(said, /^The live stream of this turn was lost before its end: this is only what had arrived\. The journal of this turn could not be read: /);
  const lines = treeLines(chat.node);
  assert.ok(lines.length > 0 && lines.every((line) => !/thinking|writing|queued|waiting/.test(line)), "nothing is left running\n" + lines.join("\n"));
});

test("inspector: a lost stream with an empty journal keeps what arrived and says so; one that goes on is not read again", async () => {
  const log = [];
  let events = [];
  globalThis.fetch = fakeFetch({ ["GET /api/v1/turns/" + SID + "/trace"]: () => ({ turn_id: SID, trace_id: null, complete: true, events }) }, log);
  const view = createInspector({ api });
  view.open("map");
  for (const e of swarm.slice(0, 20)) view.feed(SID, e);
  view.setTurns([{ id: SID, status: "running" }]);
  await settle();
  assert.equal(log.length, 0, "a turn that still runs is the stream's");
  const before = treeLines(view.node);
  view.setTurns([{ id: SID, status: "completed" }]);
  await settle();
  assert.equal(log.length, 1);
  assert.equal(treeLines(view.node).length, before.length, "what arrived is still shown");
  assert.match(byClass(view.node, "insp-note")[0].textContent, /only what had arrived\. This turn has no journal to read the rest from\./);
  view.setTurns([{ id: SID, status: "completed" }]);
  await settle();
  assert.equal(log.length, 1, "asked once");

  // a turn that was followed to its last event is never read from the journal
  events = journalOf(swarm);
  const done = createInspector({ api });
  done.open("map");
  for (const e of swarm) done.feed(SID, e);
  done.setTurns([{ id: SID, status: "completed" }]);
  await settle();
  assert.equal(log.length, 1);

  // a journal that was asked for while the turn ran (its first events were missed) is read again after the loss
  const late = createInspector({ api });
  late.setTurns([{ id: SID, status: "running" }]);
  events = journalOf(swarm.slice(0, 10));
  late.open("map");                       // asks for the journal
  for (const e of swarm.slice(10, 20)) late.feed(SID, e);
  events = journalOf(swarm);
  late.setTurns([{ id: SID, status: "completed" }]);
  await settle();
  const whole = createInspector({ api });
  for (const e of swarm) whole.feed(SID, e);
  whole.open("map");
  assert.deepEqual(treeLines(late.node), treeLines(whole.node));
});

/* ---------- 2: the verdicts of two rounds ---------- */

/* Acceptance A5.b: the critic rejects once and then approves. author 6 s, critic 4 s, author 6 s, critic 4 s,
   then the root's answer, 5 s. */
function refineGraph() {
  const T = "t_d0000000000000dd", ROOT = "r_d000000000000000", SW = "s_d000000000000001", CALL = "k_d000000000000001";
  const W = (n) => "r_d00000000000000" + n;
  const events = [];
  const push = (at, type, body = {}) => events.push({ seq: events.length + 1, ts: 1797980000 + at, turn_id: T, type, ...body });
  const usage = { prompt_tokens: 1, completion_tokens: 1, cached_tokens: 0, reasoning_tokens: 0 };
  push(0, "turn.started", { mode: "swarm", model: "coder", limits: { steps: 12, turn_cost_usd: 1.0, turn_wall_s: 900, delegations: 8 } });
  push(0, "run.started", { run_id: ROOT, parent_run_id: null, role: "root", model: "coder", task_type: null, goal: null, delegate_call_id: null });
  push(0, "step.started", { run_id: ROOT, step: 1 });
  push(0, "tool.started", { run_id: ROOT, tool_call_id: CALL, call_id: "c1", name: "swarm", server: null, arguments: "{}", decision: "run" });
  push(0, "swarm.started", { swarm_id: SW, run_id: ROOT, tool_call_id: CALL, name: "draft-and-critique", pattern: "refine",
    members: [{ name: "author", role: "code", count: 1 }, { name: "critic", role: "review", count: 1 }], rounds_max: 2, runs_max: 5 });
  const member = (n, name, round, from, to) => {
    push(from, "run.started", { run_id: W(n), parent_run_id: ROOT, role: "worker", model: "coder", task_type: "review", goal: "g", delegate_call_id: CALL,
      max_steps: 12, swarm_id: SW, member: name, round, after: n > 1 ? [W(n - 1)] : [] });
    push(from, "step.started", { run_id: W(n), step: 1 });
    push(to, "run.completed", { run_id: W(n), status: "completed", reason: null, steps: 1, usage, cost_usd: 0, model_answered: "coder", fallback: false });
  };
  member(1, "author", 1, 0, 6);
  member(2, "critic", 1, 6, 10);
  member(3, "author", 1, 10, 16);
  member(4, "critic", 2, 16, 20);
  push(20, "swarm.completed", { swarm_id: SW, run_id: ROOT, status: "completed", stop_reason: "approved", rounds: 2, runs: 4, verdict: "approve",
    tally: { approve: 1, reject: 1, abstain: 0, voters: [{ member: "critic", verdict: "reject", classes: [] }, { member: "critic", verdict: "approve", classes: [] }] },
    usage, cost_usd: 0, duration_ms: 20000 });
  push(20, "tool.completed", { run_id: ROOT, tool_call_id: CALL, status: "ok", preview: "", result_chars: 0, truncated: false, data_class: null, duration_ms: 1, error: null, child_run_id: null });
  push(25, "run.completed", { run_id: ROOT, status: "completed", reason: null, steps: 2, usage, cost_usd: 0, model_answered: "coder", fallback: false });
  push(25, "turn.completed", { status: "completed", reason: null, usage, cost_usd: 0, cost_known: true, fallback: false, duration_ms: 25000, taint: [] });
  return events.reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
}

const CHAR = 6;                           // a letter of the 10 px mono face is no narrower than this
/* the words of the picture as boxes: a right-anchored text of n letters on its row */
function wordBoxes(view) {
  return byClass(view.node, "tl-verdict").filter((t) => t.textContent).map((t) => {
    assert.equal(t.getAttribute("text-anchor"), "end");
    const right = Number(t.getAttribute("x"));
    return { text: t.textContent, left: right - Array.from(t.textContent).length * CHAR, right, y: Number(t.getAttribute("y")) };
  });
}

test("timeline: the verdicts of two rounds and the reason the swarm stopped are never drawn over each other", () => {
  const g = refineGraph();
  for (const width of [280, 320, 495, 668, 900, 1400]) {
    const view = createTimeline();
    view.render(g, { now: null, width });
    const boxes = wordBoxes(view);
    for (const a of boxes) {
      assert.ok(a.left >= 136 - 0.01 && a.right <= width, width + ": " + a.text + " is inside the plot (" + a.left + ".." + a.right + ")");
      for (const b of boxes) {
        if (a === b || a.y !== b.y) continue;
        assert.ok(a.right <= b.left || b.right <= a.left, width + ": '" + a.text + "' " + a.left + ".." + a.right + " over '" + b.text + "' " + b.left + ".." + b.right);
      }
    }
    const said = boxes.map((b) => b.text);
    if (width >= 495) {
      assert.ok(said.includes("reject"), width + ": the first round ends in reject: " + said.join(" | "));
      assert.equal(said.join(" · "), "reject · approve", String(width));
    }
    // the words are above the lanes, inside their band, and the lanes begin under them
    const bands = byClass(view.node, "tl-band");
    const top = Number(bands[0].getAttribute("y"));
    const lanes = byClass(view.node, "tl-lane").map((l) => Number(l.getAttribute("y")));
    for (const b of boxes) assert.ok(b.y - 9 >= top && b.y < lanes[1], width + ": " + b.text + " at " + b.y);
    assert.ok(Number(byClass(view.node, "tl-svg")[0].getAttribute("height")) >= lanes[lanes.length - 1] + 20);
    assert.equal(byClass(view.node, "tl-verdicts")[0].textContent,
      "draft-and-critique (draft and critique): round 1: reject; round 2: approve; stopped because the critic approved the draft");
  }
  // no word lies over the band of another round: there it would read as what that round came to
  const view = createTimeline();
  view.render(g, { now: null, width: 1400 });
  const bands = byClass(view.node, "tl-band").map((b) => Number(b.getAttribute("x")));
  wordBoxes(view).forEach((w, i) => assert.ok(w.left >= bands[i], w.text));
});

/* ---------- 3 and 4: the composer's files ---------- */

const fileOf = (over = {}) => ({ id: "f_00000000000000a1", conversation_id: conv.id, origin: "upload", name: "access.log", kind: "text", classes: ["external"],
  version: 1, bytes: 40, chars: 40, lines: 2, state: "live", meta: { hidden_chars: 0, defanged: 0, title: null }, created: 1, updated: 2, ...over });

function composer(more = {}, cat = catalogue()) {
  const c = createComposer({ onSend: async () => true, onStop() {}, onConfig() {}, ensureConversation: async () => conv.id, onFiles() {}, ...more });
  c.set({ catalogue: cat, config: { ...state.draftConfig(cat), mode: "single", model: "frontier/claude-fable-5-2" } });
  return { c, cat };
}

test("composer: a class added in the Files panel changes where the attachment is said to go", () => {
  const { c } = composer();
  assert.equal(c.attachFile(fileOf()).ok, true);
  const where = () => byClass(c.node, "att-where")[0].textContent;
  const before = where();
  assert.match(before, /will be sent to anthropic/);

  c.files([fileOf({ classes: ["confidential", "external"] })]);       // what the panel lists after `Add class`
  assert.deepEqual(c.attachments()[0].classes, ["confidential", "external"]);
  assert.notEqual(where(), before);
  assert.match(where(), /^stays on local models/);
  assert.doesNotMatch(shownText(c.node), /will be sent to anthropic/);
  const chip = byClass(c.node, "comp-chip")[0];
  assert.match(shownText(chip), /local-only/);

  // a class is never removed: a list that is older than what is held takes nothing away
  c.files([fileOf({ classes: ["external"] })]);
  assert.deepEqual(c.attachments()[0].classes, ["confidential", "external"]);
  assert.match(where(), /^stays on local models/);
  // a list that says nothing new draws nothing again
  const select = byClass(c.node, "att-class")[0];
  c.files([fileOf({ classes: ["confidential", "external"] })]);
  assert.equal(byClass(c.node, "att-class")[0], select);
  // and a deleted file still leaves the message
  c.files([fileOf({ state: "deleted" })]);
  assert.deepEqual(c.attachments(), []);
  assert.match(shownText(c.node), /access\.log was deleted and is no longer attached\./);
});

test("composer: a file dropped while none can be attached is not left to the browser, and the reason is said", async () => {
  const posts = [];
  globalThis.fetch = fakeFetch({ ["POST /api/v1/conversations/" + conv.id + "/files"]: (body) => { posts.push(body); return { status: 201, body: fileOf({ name: body.name }) }; } });
  const { c, cat } = composer();
  const notes = { name: "notes.txt", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") };
  const drag = { dataTransfer: { types: ["Files"], files: [notes] } };

  // a turn runs
  c.set({ running: true });
  assert.equal(c.node.dispatch("dragover", drag).defaultPrevented, true, "the composer is the drop target: the tab does not open the file");
  assert.equal(c.node.dispatch("drop", drag).defaultPrevented, true);
  await settle();
  assert.equal(posts.length, 0);
  assert.match(byClass(c.node, "comp-file-note")[0].textContent, /attach when this turn has ended/);

  // the conversation is being loaded: nothing said why until a file is dropped
  c.set({ running: false });
  c.set({ locked: true });
  assert.equal(byClass(c.node, "comp-file-note")[0].textContent, "");
  assert.equal(c.node.dispatch("dragover", drag).defaultPrevented, true);
  assert.equal(c.node.dispatch("drop", drag).defaultPrevented, true);
  await settle();
  assert.equal(posts.length, 0);
  assert.equal(byClass(c.node, "comp-file-note")[0].textContent, "Files cannot be attached right now.");
  c.set({ locked: false });
  assert.equal(byClass(c.node, "comp-file-note")[0].textContent, "", "the reason is said for as long as it holds");

  // files are switched off
  c.set({ catalogue: { ...cat, files: { ...cat.files, enabled: false } } });
  assert.equal(c.node.dispatch("dragover", drag).defaultPrevented, true);
  assert.equal(c.node.dispatch("drop", drag).defaultPrevented, true);
  assert.equal(byClass(c.node, "comp-file-note")[0].textContent, "Files are switched off.");
  c.set({ catalogue: cat });

  // text that is dragged into the message box is the box's own business
  assert.notEqual(c.node.dispatch("dragover", { dataTransfer: { types: ["text/plain"], files: [] } }).defaultPrevented, true);
  // and a file that can be attached is
  assert.equal(c.node.dispatch("dragover", drag).defaultPrevented, true);
  c.node.dispatch("drop", drag);
  await settle();
  assert.deepEqual(posts, [{ name: "notes.txt", text: "notes" }]);
  assert.equal(byClass(c.node, "comp-chip").length, 1);
});

/* ---------- 5: the first Timeline of a page ---------- */

test("chat: the first Timeline of a page is drawn as wide as its panel, which is in the page by then", async (t) => {
  const OID = orch[0].turn_id;
  const srv = server(() => ({ conversation: conv, turns: [final(orch.slice(0, 1))], active_turn: OID }));
  // the inspector's body has a width only while it is in the page, as a laid out box has
  const real = await load(REAL["./inspector.js"]);
  const inPage = (node) => { for (let n = node; n; n = n.parentNode) if (n === document.body) return true; return false; };
  const es = fakeEventSource();
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const chat = createChat({ store, sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {} }, {
    EventSource: es.Source, requestFrame: (fn) => fn(), clientId: () => "client-1", now: () => 1797976800, getTurn: async () => ({ status: "completed" }),
    load: async (path) => {
      if (path !== "./inspector.js") return load(REAL[path]);
      return { createInspector: (options) => {
        const view = real.createInspector(options);
        const body = byClass(view.node, "insp-body")[0];
        Object.defineProperty(body, "clientWidth", { get: () => (inPage(body) ? 424 : 0) });
        return view;
      } };
    },
  });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  // the turn is followed to its end before any panel is opened: no journal answer will draw it a second time
  for (const e of orch) es.last().emit(e);
  await settle();
  buttons(byClass(chat.node, "chat-head")[0], "Timeline")[0].click();
  await settle();
  const picture = byClass(chat.node, "tl-svg")[0];
  assert.equal(picture.getAttribute("width"), "400", "the room of the panel, not the 640 px of a panel that is nowhere");
  assert.equal(srv.calls("GET", "/api/v1/turns/" + OID + "/trace").length, 0);
});

/* ---------- 6: an answer that arrives when another conversation is shown ---------- */

const ALPHA = { ...conv, title: "Alpha", model: "frontier/claude-fable-5-2" };
const BETA = { ...conv, id: "c_00000000000000c2", title: "Beta" };
const gate = () => { let open; const wait = new Promise((r) => { open = r; }); return { wait, open }; };
const fileIn = (node) => byTag(node, "input").find((i) => i.getAttribute("type") === "file");
const enter = (box) => box.dispatch("keydown", { key: "Enter" });

/* Alpha (on a frontier model) and Beta (on a local one); `routes` adds or replaces answers. */
function twoConversations(routes = {}) {
  const log = [];
  globalThis.fetch = fakeFetch({
    "GET /api/v1/conversations": () => ({ conversations: [{ ...ALPHA, running: false }, { ...BETA, running: false }], more: false }),
    ["GET /api/v1/conversations/" + ALPHA.id]: () => ({ conversation: ALPHA, turns: [], active_turn: null }),
    ["GET /api/v1/conversations/" + BETA.id]: () => ({ conversation: BETA, turns: [], active_turn: null }),
    ...routes,
  }, log);
  const es = fakeEventSource();
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const sidebar = createSidebar();
  const chat = createChat({ store, sidebar, setConnection() {}, setBanner() {}, refreshCatalogue() {} },
    { EventSource: es.Source, requestFrame: (fn) => fn(), clientId: () => "client-1", now: () => 1797976800, getTurn: async () => ({ status: "running" }), load: async (path) => load(REAL[path]) });
  const row = (id) => byTag(sidebar.node, "a").find((a) => a.href === "#/c/" + id);
  return { chat, es, sidebar, log, row, posts: () => log.filter((c) => c.method === "POST").map((c) => c.path) };
}

test("chat: Enter sends nothing while a conversation is being read or a change of its model is being saved", async (t) => {
  const beta = gate(), patch = gate();
  const { chat, posts } = twoConversations({
    ["GET /api/v1/conversations/" + BETA.id]: async () => { await beta.wait; return { conversation: BETA, turns: [], active_turn: null }; },
    ["PATCH /api/v1/conversations/" + BETA.id]: async (body) => { await patch.wait; return { ...BETA, ...body }; },
    "POST /api/v1/conversations": (body) => ({ status: 201, body: { ...conv, id: "c_00000000000000c9", ...body } }),
    "POST /api/v1/conversations/c_00000000000000c9/turns": () => ({ status: 202, body: { turn_id: SID } }),
    ["POST /api/v1/conversations/" + BETA.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID } }),
  });
  t.after(() => chat.close());      // a turn that is followed keeps a clock running
  await chat.open(ALPHA.id);
  const box = byTag(chat.node, "textarea")[0];
  box.value = "only for the local model"; box.dispatch("input");

  // Beta was clicked and has not answered: the page holds no conversation, and still Alpha's frontier model
  const opened = chat.open(BETA.id);
  await settle();
  assert.equal(buttons(chat.node, "Send")[0].disabled, true);
  enter(box);
  await settle();
  assert.deepEqual(posts(), [], "no conversation is made for the text, and no turn is started on Alpha's model");
  assert.equal(box.value, "only for the local model");
  beta.open();
  await opened;
  await settle();
  assert.equal(byClass(chat.node, "chat-title")[0].textContent, "Beta");

  // the model of Beta is being changed: until the server has said which model it is, nothing is sent either
  const model = byTag(chat.node, "select").find((x) => x.getAttribute("aria-label") === "Model");
  model.value = "coder-fast"; model.dispatch("change");
  await settle();
  enter(box);
  await settle();
  assert.deepEqual(posts(), []);
  patch.open();
  await settle();
  enter(box);
  await settle();
  chat.close();
  assert.deepEqual(posts(), ["/api/v1/conversations/" + BETA.id + "/turns"], "and when it is saved, Enter sends to Beta");
});

test("chat: a change of model or of the title that is answered late stays with its own conversation", async (t) => {
  const patch = gate();
  const { chat, sidebar, log, row } = twoConversations({
    ["PATCH /api/v1/conversations/" + ALPHA.id]: async (body) => { await patch.wait; return { ...ALPHA, ...body }; },
    ["POST /api/v1/conversations/" + BETA.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID } }),
    ["POST /api/v1/conversations/" + ALPHA.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID } }),
  });
  t.after(() => chat.close());      // a turn that is followed keeps a clock running
  await sidebar.refresh();
  await chat.open(ALPHA.id);
  const model = byTag(chat.node, "select").find((x) => x.getAttribute("aria-label") === "Model");
  model.value = "coder-fast"; model.dispatch("change");
  await settle();
  await chat.open(BETA.id);
  await settle();
  patch.open();                          // Alpha's PATCH answers while Beta is shown
  await settle();
  assert.equal(byClass(chat.node, "chat-title")[0].textContent, "Beta", "the head is Beta's");
  assert.equal(model.value, "coder", "and so is the model");
  assert.match(row(ALPHA.id).parentNode.textContent, /coder-fast/, "the row of Alpha in the list says what was saved");
  assert.doesNotMatch(row(BETA.id).parentNode.textContent, /coder-fast/);
  const box = byTag(chat.node, "textarea")[0];
  box.value = "a question for Beta"; box.dispatch("input");
  assert.equal(buttons(chat.node, "Send")[0].disabled, false, "the composer is not left locked or unlocked by the other conversation's answer");
  buttons(chat.node, "Send")[0].click();
  await settle();
  chat.close();
  assert.deepEqual(log.filter((c) => c.method === "POST").map((c) => c.path), ["/api/v1/conversations/" + BETA.id + "/turns"]);
});

test("chat: a title that is saved late renames its own conversation, in the list too, and not the one shown", async (t) => {
  const patch = gate();
  const { chat, sidebar, row } = twoConversations({
    ["PATCH /api/v1/conversations/" + ALPHA.id]: async (body) => { await patch.wait; return { ...ALPHA, ...body }; },
  });
  t.after(() => chat.close());      // a turn that is followed keeps a clock running
  await sidebar.refresh();
  await chat.open(ALPHA.id);
  buttons(chat.node, "Rename")[0].click();
  const titleBox = byClass(chat.node, "chat-title-in")[0];
  titleBox.value = "Alpha, renamed";
  titleBox.dispatch("keydown", { key: "Enter" });
  await settle();
  await chat.open(BETA.id);
  await settle();
  patch.open();
  await settle();
  chat.close();
  assert.equal(byClass(chat.node, "chat-title")[0].textContent, "Beta");
  assert.equal(row(BETA.id).textContent, "Beta");
  assert.equal(row(ALPHA.id).textContent, "Alpha, renamed");
});

test("chat: a file that is stored after another conversation was opened is no attachment of that one", async (t) => {
  const upload = gate();
  const stored = [];
  const { chat, log } = twoConversations({
    ["POST /api/v1/conversations/" + ALPHA.id + "/files"]: async (body) => { await upload.wait; stored.push(body.name); return { status: 201, body: fileOf({ name: body.name }) }; },
    ["POST /api/v1/conversations/" + BETA.id + "/files"]: (body) => { stored.push("beta:" + body.name); return { status: 201, body: fileOf({ name: body.name, conversation_id: BETA.id }) }; },
    ["POST /api/v1/conversations/" + BETA.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID } }),
  });
  t.after(() => chat.close());      // a turn that is followed keeps a clock running
  await chat.open(ALPHA.id);
  const input = fileIn(chat.node);
  input.files = [{ name: "secret-notes.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }, { name: "second.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("more") }];
  input.dispatch("change");
  await settle();
  assert.match(byClass(chat.node, "comp-file-note")[0].textContent, /Storing 1 file/);
  await chat.open(BETA.id);
  await settle();
  assert.equal(byClass(chat.node, "comp-file-note")[0].textContent, "", "Beta stores nothing");
  upload.open();
  await settle();
  assert.equal(byClass(chat.node, "comp-chip").length, 0, "Beta's message has no chip of Alpha's file");
  assert.deepEqual(stored, ["secret-notes.md"], "the second file of the batch is not stored in the conversation that is open now");
  assert.equal(byClass(chat.node, "comp-file-note")[0].textContent, "");
  const box = byTag(chat.node, "textarea")[0];
  box.value = "a question for Beta"; box.dispatch("input");
  assert.equal(buttons(chat.node, "Send")[0].disabled, false, "and nothing is counted as still being stored");
  buttons(chat.node, "Send")[0].click();
  await settle();
  chat.close();
  const turn = log.find((c) => c.method === "POST" && c.path.endsWith("/turns"));
  assert.equal(turn.path, "/api/v1/conversations/" + BETA.id + "/turns");
  assert.equal(turn.body.attachments, undefined, "the turn of Beta goes out without a file of Alpha");
});

test("composer: a class or a team that answers after another conversation is shown changes nothing there", async () => {
  const mark = gate(), teams = gate();
  globalThis.fetch = fakeFetch({
    ["PATCH /api/v1/files/" + fileOf().id]: async () => { await mark.wait; return fileOf({ classes: ["confidential", "external"] }); },
    "GET /api/v1/teams": async () => { await teams.wait; return { teams: [{ name: "mine", pattern: "panel", members: [{ name: "reviewer", role: "review", count: 3, lens: [] }], rounds: 1, quorum: "majority", description: "" }] }; },
  });
  const cat = catalogue();
  cat.swarms.push({ ...cat.swarms[0], name: "my.mine", origin: "user" });
  const { c } = composer({}, cat);
  assert.equal(c.attachFile(fileOf()).ok, true);
  const select = byClass(c.node, "att-class")[0];
  select.value = "confidential"; select.dispatch("change");
  buttons(c.node, "Add class")[0].click();
  buttons(c.node, "Edit")[0].click();
  await settle();
  c.clear();                                              // another conversation is shown
  assert.equal(c.attachFile(fileOf({ id: "f_00000000000000f2", name: "other.md" })).ok, true);
  mark.open(); teams.open();
  await settle();
  assert.deepEqual(c.attachments().map((a) => [a.name, a.classes]), [["other.md", ["external"]]]);
  assert.equal(c.swarm(), null, "no team is chosen in a conversation that asked for none");
  assert.equal(byClass(c.node, "comp-file-note")[0].textContent, "");
});

/* ---------- 7: a conversation that cannot be read ---------- */

test("chat: a conversation that cannot be read takes no message, and is read again on request", async (t) => {
  let up = false;
  const { chat, posts, log } = twoConversations({
    ["GET /api/v1/conversations/" + BETA.id]: () => (up ? { conversation: BETA, turns: [], active_turn: null } : { status: 502, body: { error: { code: "bad_gateway", message: "the gateway failed" } } }),
    ["POST /api/v1/conversations/" + BETA.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID } }),
  });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(ALPHA.id);                       // on a frontier model
  const box = byTag(chat.node, "textarea")[0];
  box.value = "only for the local model"; box.dispatch("input");
  box.focus();
  await chat.open(BETA.id);
  assert.equal(byClass(chat.node, "chat-title")[0].textContent, "Not loaded");
  assert.match(shownText(chat.node), /could not be read: the gateway failed/);
  assert.doesNotMatch(shownText(chat.node), /Claude Fable|Pick a mode/, "nothing of the conversation before, and no new chat");
  assert.equal(buttons(chat.node, "Send").length, 0);
  enter(box);
  const input = fileIn(chat.node);
  input.files = [{ name: "notes.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  assert.deepEqual(posts(), [], "nothing is sent to, or stored in, a conversation made on Alpha's model");

  const again = buttons(chat.node, "Try again")[0];
  assert.equal(document.activeElement, again, "the keyboard went from the message box to what can be done");
  again.click();
  await settle();
  assert.equal(log.filter((c) => c.path.endsWith(BETA.id)).length, 2);
  assert.equal(document.activeElement, again, "it failed again: the same button");
  up = true;
  again.click();
  await settle();
  assert.equal(byClass(chat.node, "chat-title")[0].textContent, "Beta");
  assert.equal(buttons(chat.node, "Try again").length, 0);
  assert.equal(document.activeElement, box);
  assert.equal(box.value, "only for the local model");
  enter(box);
  await settle();
  assert.deepEqual(posts(), ["/api/v1/conversations/" + BETA.id + "/turns"]);
});

/* ---------- 8: answers that arrive in another order than they were asked for ---------- */

test("state.latest: the newest answer stays, a change drops what was asked before it and reads again", async () => {
  const waiting = [], taken = [];
  const read = state.latest((x) => new Promise((ok, fail) => waiting.push({ ok, fail, x })), (answer, x) => taken.push(answer + x));
  const first = read("!"), second = read("?");
  waiting[1].ok("new"); await second;
  waiting[0].ok("old"); await first;
  assert.deepEqual(taken, ["new?"]);
  // in the order they were asked for, each is taken
  const a = read("a"), b = read("b");
  waiting[2].ok("1"); await a;
  waiting[3].ok("2"); await b;
  assert.deepEqual(taken, ["new?", "1a", "2b"]);
  // overtaken by a change of the page's own: not taken, and asked once more
  const c = read("c");
  read.wrote();
  waiting[4].ok("before"); await settle();
  assert.equal(waiting.length, 6);
  waiting[5].ok("after"); await c;
  assert.deepEqual(taken, ["new?", "1a", "2b", "afterc"]);
  // a failure is thrown, unless the answer would have been dropped
  const d = read("d"), e = read("e");
  waiting[7].ok("3"); await e;
  waiting[6].fail(new Error("late")); await d;
  const f = read("f");
  waiting[8].fail(new Error("down"));
  await assert.rejects(f, /down/);
  assert.equal(taken.length, 5);
});

test("admin: two quick changes: a list read before the second one does not hide it", async () => {
  const tool = (name) => ({ name, exposed_as: "docs__" + name, description: name, input_schema: {}, enabled: false, policy: "ask", status: "ok", hash: "h" });
  const tools = [tool("a"), tool("b")];
  const gates = [];
  const change = (i) => (body) => { tools[i] = { ...tools[i], ...body }; return tools[i]; };
  globalThis.fetch = fakeFetch({
    "GET /api/v1/admin/mcp/servers": async () => {
      const now = structuredClone(tools), g = gates.shift();
      if (g) await g.wait;
      return { servers: [{ slug: "docs", name: "Docs", kind: "onboarded", state: "ok", enabled: true, url: "https://docs.example.com/mcp", tools: now }] };
    },
    "PATCH /api/v1/admin/mcp/servers/docs/tools/a": change(0),
    "PATCH /api/v1/admin/mcp/servers/docs/tools/b": change(1),
  });
  const root = document.createElement("div");
  await admin.render(root, "connections", { alive: () => true, isAdmin: true, catalogue: () => null, refreshCatalogue() {} });
  const boxes = () => byClass(root, "tooldef").map((row) => byTag(row, "input")[0]);
  const set = async (i, on) => { boxes()[i].checked = on; boxes()[i].dispatch("change"); await settle(); };
  const slow = gate(), quick = gate();
  gates.push(slow, quick);
  await set(0, true);
  await set(1, true);
  quick.open(); await settle();
  slow.open(); await settle();
  assert.deepEqual(boxes().map((b) => b.checked), [true, true], "what the server has");
  assert.equal(tools.every((x) => x.enabled), true);
});

test("composer: a team that is saved late is not chosen for a later message, nor over another choice", async () => {
  for (const then of ["send", "none"]) {
    const put = gate(), sent = [], cat = catalogue();
    globalThis.fetch = fakeFetch({ "PUT /api/v1/teams/mine": async () => { await put.wait; return { name: "mine" }; } });
    let c = null;
    c = composer({
      onSend: async (text, extra) => { sent.push([text, extra.swarm]); return true; },
      onTeams: async () => { c.set({ catalogue: { ...cat, swarms: [...cat.swarms, { ...cat.swarms[0], name: "my.mine", origin: "user" }] } }); },
    }, cat).c;
    const radio = (value) => byTag(c.node, "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === value);
    const choose = (value) => { radio(value).checked = true; radio(value).dispatch("change"); };
    choose("custom");
    const name = byTag(c.node, "input").find((i) => i.getAttribute("aria-label") === "Name");
    name.value = "mine"; name.dispatch("input");
    const box = byTag(c.node, "textarea").find((x) => x.getAttribute("aria-label") === "Message");
    box.value = "first"; box.dispatch("input");
    buttons(c.node, "Save as team")[0].click();
    await settle();
    if (then === "send") buttons(c.node, "Send")[0].click(); else choose("");
    await settle();
    put.open();
    await settle();
    assert.ok(radio("my.mine"), "the team is stored and listed");
    assert.equal(c.swarm(), null, then + ": and not chosen");
    assert.match(byClass(c.node, "team-status")[0].textContent, /Saved as my\.mine\./);
    if (then === "send") {
      box.value = "second, plain"; box.dispatch("input");
      buttons(c.node, "Send")[0].click();
      await settle();
      assert.deepEqual(sent.map(([text, swarm]) => [text, !!swarm]), [["first", true], ["second, plain", false]]);
    }
  }
});

test("files panel: a file that is opened while the list is read does not cost the list its answer", async () => {
  let listed = [fileOf({ id: "f_00000000000000f1", name: "f1.md" }), fileOf({ id: "f_00000000000000f2", name: "f2.md" })];
  let slow = null;
  const told = [];
  globalThis.fetch = fakeFetch({
    ["GET /api/v1/conversations/" + conv.id + "/files"]: async () => { const now = listed; if (slow) await slow.wait; return { files: now, usage: null }; },
    "GET /api/v1/files/f_00000000000000f2": () => ({ ...listed.find((f) => f.name === "f2.md"), versions: [], preview: { text: "second", truncated: false } }),
  });
  const panel = createFilesPanel({ api, conversationId: conv.id, onFiles: (files) => told.push(files.map((f) => f.name + ":" + f.state)) });
  await settle();
  listed = [fileOf({ id: "f_00000000000000f3", name: "f3.md" }), listed[1], { ...listed[0], state: "deleted" }];
  slow = gate();
  panel.refresh();
  await settle();
  buttons(panel.node, "f2.md")[0].click();
  await settle();
  slow.open();
  await settle();
  assert.equal(buttons(panel.node, "f1.md").length, 0, "the deleted file is not offered");
  assert.equal(buttons(panel.node, "f3.md").length, 1, "the new one is listed");
  assert.deepEqual(told.at(-1), ["f3.md:live", "f2.md:live", "f1.md:deleted"]);
  assert.match(shownText(panel.node), /second/, "and the file that was opened is open");
});

test("sidebar: a list that was asked for before a delete and a rename does not undo them", async () => {
  let items = [{ ...conv, title: "One", running: false }, { ...conv, id: BETA.id, title: "Old title", running: false }];
  let slow = null;
  globalThis.fetch = fakeFetch({ "GET /api/v1/conversations": async () => { const now = items, g = slow; slow = null; if (g) await g.wait; return { conversations: now, more: false }; } });
  const sidebar = createSidebar();
  await sidebar.refresh();
  const g = slow = gate();
  sidebar.refresh();
  await settle();
  items = [{ ...items[1], title: "New title" }, { ...conv, id: "c_00000000000000c3", title: "Three", running: false }];
  sidebar.remove(conv.id);
  sidebar.patch(BETA.id, { title: "New title" });
  g.open();
  await settle();
  assert.deepEqual(byClass(sidebar.node, "conv-t").map((a) => a.textContent), ["New title", "Three"], "and the list is read again for what else is new");
});

test("chat: a title that was read before a rename does not take the rename back", async (t) => {
  let slow = null, title = "Old title";
  const turn = final(orch);
  const { chat, es } = twoConversations({
    ["GET /api/v1/conversations/" + ALPHA.id]: async () => {
      const now = title, g = slow; slow = null;
      if (g) await g.wait;
      return { conversation: { ...ALPHA, title: now }, turns: [{ ...turn, status: "running" }], active_turn: turn.id };
    },
    ["PATCH /api/v1/conversations/" + ALPHA.id]: (body) => { title = body.title; return { ...ALPHA, title }; },
  });
  t.after(() => chat.close());
  await chat.open(ALPHA.id);
  const g = slow = gate();
  for (const e of orch) es.last().emit(e);           // the turn ends: the title is read again
  await settle();
  buttons(chat.node, "Rename")[0].click();
  const box = byClass(chat.node, "chat-title-in")[0];
  box.value = "Renamed by user"; box.dispatch("keydown", { key: "Enter" });
  await settle();
  const shown = () => byClass(chat.node, "chat-title")[0].textContent;
  assert.equal(shown(), "Renamed by user");
  g.open();
  await settle();
  assert.equal(shown(), "Renamed by user");
});

test("inspector: a journal that could not be read for the moment is asked for again", async () => {
  const OTHER = "t_00000000000000e1";
  let down = true, slow = null;
  const log = [];
  globalThis.fetch = fakeFetch({
    ["GET /api/v1/turns/" + SID + "/trace"]: async () => { if (slow) await slow.wait; return down ? { status: 503, body: null } : { turn_id: SID, trace_id: null, complete: true, events: journalOf(swarm) }; },
    ["GET /api/v1/turns/" + OTHER + "/trace"]: () => ({ turn_id: OTHER, trace_id: null, complete: true, events: [] }),
  }, log);
  const asked = () => log.filter((c) => c.path.includes(SID)).length;
  const view = createInspector({ api });
  document.body.append(view.node);
  view.setTurns([{ id: OTHER, status: "completed" }, { id: SID, status: "completed" }]);
  view.open("map");
  await settle();
  assert.equal(asked(), 1);
  view.setTurns([{ id: OTHER, status: "completed" }, { id: SID, status: "completed" }]);
  await settle();
  assert.equal(asked(), 1, "not by itself");
  view.close(); view.open("map"); await settle();
  assert.equal(asked(), 2, "opened again");
  view.show(OTHER); view.show(SID); await settle();
  assert.equal(asked(), 3, "shown again");
  const again = buttons(view.node, "Try again")[0];
  again.focus();
  again.click(); await settle();
  assert.equal(asked(), 4);
  assert.equal(document.activeElement, again, "it failed once more: the button is still there");
  down = false; slow = gate();
  again.click(); await settle();
  assert.equal(again.disabled, true);
  slow.open(); await settle();
  assert.ok(treeLines(view.node).length > 0, "the map is drawn");
  assert.equal(buttons(view.node, "Try again").length, 0);
  assert.equal(document.activeElement && document.activeElement.id, "insp-tab-map");
  view.node.remove();
});

/* ---------- a change that is made, refused or measured while something else runs ---------- */

test("chat: the model cannot be changed while the first file makes the conversation, and the page shows what the server holds", async (t) => {
  const made = gate(), NEW = "c_00000000000000c9";
  let answer = {};
  const { chat, log } = twoConversations({
    "POST /api/v1/conversations": async (body) => { await made.wait; return { status: 201, body: { ...conv, id: NEW, ...body, ...answer } }; },
    ["POST /api/v1/conversations/" + NEW + "/files"]: (body) => ({ status: 201, body: fileOf({ name: body.name, conversation_id: NEW }) }),
    ["PATCH /api/v1/conversations/" + NEW]: (body) => ({ ...conv, id: NEW, ...body }),
  });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(null);
  const model = byTag(chat.node, "select").find((x) => x.getAttribute("aria-label") === "Model");
  model.value = "frontier/claude-fable-5-2"; model.dispatch("change");
  const input = fileIn(chat.node);
  input.files = [{ name: "s.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  assert.equal(model.disabled, true);
  assert.ok(byClass(chat.node, "seg").every((b) => b.disabled), "the mode is locked too");
  model.value = "coder"; model.dispatch("change");        // a list that was open already
  await settle();
  assert.equal(model.value, "frontier/claude-fable-5-2", "what is shown is what the request asked for");
  const box = byTag(chat.node, "textarea")[0];
  box.value = "go"; box.dispatch("input"); enter(box);
  await settle();
  assert.equal(log.filter((c) => c.method === "POST").length, 1, "no second conversation, and no turn");
  made.open();
  await settle();
  assert.equal(model.disabled, false);
  assert.match(byClass(chat.node, "att-where")[0].textContent, /will be sent to anthropic/);
  model.value = "coder"; model.dispatch("change");
  await settle();
  assert.deepEqual(log.filter((c) => c.method === "PATCH").map((c) => c.body), [{ model: "coder" }], "and now the change reaches the server");

  // a server that made it with another model is believed
  answer = { model: "coder-fast" };
  await chat.open(null);
  input.files = [{ name: "s.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  assert.equal(model.value, "coder-fast");
});

test("chat: a conversation that is not made leaves the draft unlocked", async (t) => {
  const { chat } = twoConversations({ "POST /api/v1/conversations": () => ({ status: 500, body: { error: { code: "internal", message: "no" } } }) });
  t.after(() => chat.close());
  await chat.open(null);
  const input = fileIn(chat.node);
  input.files = [{ name: "s.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  assert.equal(byTag(chat.node, "select").find((x) => x.getAttribute("aria-label") === "Model").disabled, false);
  assert.equal(byClass(chat.node, "comp-file-note")[0].textContent, "no");
});

test("composer: a class that is refused is not left standing in the select, and nothing is sent while one is being added", async () => {
  let answer = gate(), refuse = true;
  const sent = [], patches = [];
  globalThis.fetch = fakeFetch({ ["PATCH /api/v1/files/" + fileOf().id]: async (body) => {
    patches.push(body.class);
    await answer.wait;
    if (refuse) throw new TypeError("network");
    return fileOf({ classes: ["confidential", "external"] });
  } });
  const { c } = composer({ onSend: async (text) => { sent.push(text); return true; } });
  c.attachFile(fileOf());
  const box = byTag(c.node, "textarea")[0], select = byClass(c.node, "att-class")[0];
  box.value = "go"; box.dispatch("input");
  const choose = () => { select.value = "confidential"; select.dispatch("change"); buttons(c.node, "Add class")[0].click(); };
  choose();
  await settle();
  box.dispatch("input");
  assert.equal(select.value, "confidential", "what was chosen stays while it is being stored");
  assert.equal(buttons(c.node, "Send")[0].disabled, true);
  enter(box);
  await settle();
  assert.deepEqual(sent, [], "the file is not yet what the reader said it is");
  answer.open();
  await settle();
  assert.equal(select.value, "external", "the class the file has");
  assert.notEqual(byClass(c.node, "comp-file-note")[0].textContent, "");
  assert.equal(buttons(c.node, "Send")[0].disabled, false);
  refuse = false;
  choose();
  await settle();
  assert.deepEqual(patches, ["confidential", "confidential"], "and it can be asked for again");
  assert.equal(select.value, "confidential");
  assert.equal(buttons(c.node, "Send")[0].disabled, true, "a local-only file does not go to a frontier model");
});

test("admin: a switch that was refused shows what is stored, also when the list cannot be read again", async (t) => {
  let down = false;
  const listed = [{ slug: "docs", name: "Docs", kind: "onboarded", state: "ok", enabled: true, tools: [], url: "https://docs.example.com/mcp" }];
  globalThis.fetch = fakeFetch({
    "GET /api/v1/admin/mcp/servers": () => { if (down) throw new TypeError("network"); return { servers: listed }; },
    "PATCH /api/v1/admin/mcp/servers/docs": () => { throw new TypeError("network"); },
  });
  const root = document.createElement("main");
  document.body.append(root);
  t.after(() => root.remove());
  await admin.render(root, "connections", { alive: () => true, isAdmin: true, catalogue: () => catalogue(), refreshCatalogue() {} });
  const enabled = byTag(byClass(root, "panel")[0], "input")[0];
  assert.equal(enabled.checked, true);
  down = true;
  enabled.checked = false; enabled.dispatch("change");
  await settle();
  assert.equal(enabled.checked, true);
});

test("chat: the panel of a new chat shows nothing of the conversation before it", async (t) => {
  const NEW = "c_00000000000000c9", turn = final(swarm);
  const { chat } = twoConversations({
    ["GET /api/v1/conversations/" + ALPHA.id]: () => ({ conversation: ALPHA, turns: [turn], active_turn: null }),
    ["GET /api/v1/turns/" + SID + "/trace"]: () => ({ turn_id: SID, trace_id: "c0ffee00c0ffee00c0ffee00c0ffee00", complete: true, events: journalOf(swarm) }),
    "POST /api/v1/conversations": (body) => ({ status: 201, body: { ...conv, id: NEW, ...body } }),
    ["POST /api/v1/conversations/" + NEW + "/files"]: (body) => ({ status: 201, body: fileOf({ name: body.name, conversation_id: NEW }) }),
  });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(ALPHA.id);
  const map = () => buttons(byClass(chat.node, "chat-head")[0], "Map")[0];
  map().click();
  await settle();
  assert.equal(byClass(chat.node, "insp-trace-id")[0].textContent, "c0ffee00c0ffee00c0ffee00c0ffee00");
  await chat.open(null);
  const input = fileIn(chat.node);
  input.files = [{ name: "s.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  map().click();
  await settle();
  assert.equal(byClass(chat.node, "insp-trace-id")[0].textContent, "none");
  assert.equal(byClass(chat.node, "insp-note")[0].textContent, "This conversation has no turn yet.");
  assert.equal(byClass(chat.node, "insp-turn")[0].hidden, true);
});

test("files panel: a file that is opened while another one is being deleted stays open", async () => {
  const go = gate();
  const two = fileOf({ id: "f_00000000000000f2", name: "two.md" }), three = fileOf({ id: "f_00000000000000f3", name: "three.md" });
  let listed = [two, three];
  const read = (f) => () => ({ ...f, versions: [], preview: { text: "text of " + f.name, truncated: false } });
  globalThis.fetch = fakeFetch({
    ["GET /api/v1/conversations/" + conv.id + "/files"]: () => ({ files: listed, usage: null }),
    ["GET /api/v1/files/" + two.id]: read(two),
    ["GET /api/v1/files/" + three.id]: read(three),
    ["DELETE /api/v1/files/" + two.id]: async () => { await go.wait; listed = [{ ...two, state: "deleted" }, three]; return { status: 204, body: null }; },
  });
  const panel = createFilesPanel({ api, conversationId: conv.id });
  await settle();
  buttons(panel.node, "two.md")[0].click();
  await settle();
  buttons(panel.node, "Delete")[0].click();
  buttons(panel.node, "Really delete this file?")[0].click();
  await settle();
  buttons(panel.node, "three.md")[0].click();
  await settle();
  go.open();
  await settle();
  assert.match(shownText(panel.node), /two\.md \(deleted\)/);
  assert.equal(buttons(panel.node, "three.md")[0].getAttribute("aria-expanded"), "true");
  assert.match(shownText(panel.node), /text of three\.md/);
  assert.equal(buttons(panel.node, "Delete").length, 1);
});

test("inspector: the timeline of an ended turn is drawn again when the panel gets another width", async (t) => {
  const watched = [];
  globalThis.ResizeObserver = class { constructor(fn) { this.fn = fn; } observe(node) { watched.push({ node, fn: this.fn }); } };
  t.after(() => { delete globalThis.ResizeObserver; });
  const view = createInspector({ api });
  const body = byClass(view.node, "insp-body")[0];
  let width = 528;
  Object.defineProperty(body, "clientWidth", { get: () => width });
  for (const e of swarm) view.feed(SID, e);
  view.open("time");
  const drawn = () => byClass(view.node, "tl-svg")[0].getAttribute("width");
  assert.equal(drawn(), "504");
  assert.equal(watched.length, 1);
  assert.notEqual(watched[0].node, body, "a draw changes the height of the body: it is not what is watched");
  const resize = (to) => { width = to; watched[0].fn([]); };
  resize(351);
  assert.equal(drawn(), "327");
  resize(550);
  assert.equal(drawn(), "526");
  resize(270);
  assert.equal(drawn(), "280", "the least it is drawn at, and not the width of a panel that is nowhere");
});

/* ---------- what is only passed on the way, and what changed elsewhere ---------- */

test("composer: a class is added by Add class alone, and a class that was chosen and not added is not sent past", async () => {
  const patches = [], sent = [];
  globalThis.fetch = fakeFetch({ ["PATCH /api/v1/files/" + fileOf().id]: (body) => { patches.push(body.class); return fileOf({ classes: ["external", body.class].sort() }); } });
  const { c } = composer({ onSend: async (text) => { sent.push(text); return true; } });
  c.attachFile(fileOf());
  const box = byTag(c.node, "textarea")[0], select = byClass(c.node, "att-class")[0], [add] = buttons(c.node, "Add class");
  box.value = "go"; box.dispatch("input");
  assert.equal(add.disabled, true, "nothing is chosen");
  // the arrow keys pass one class on the way to the next
  for (const cls of ["confidential", "hostile"]) { select.value = cls; select.dispatch("change"); await settle(); }
  assert.deepEqual(patches, []);
  assert.equal(select.value, "hostile");
  assert.equal(buttons(c.node, "Send")[0].disabled, true);
  enter(box);
  await settle();
  assert.deepEqual(sent, []);
  assert.match(byClass(c.node, "comp-note")[0].textContent, /^access\.log is not marked “written by an attacker” yet: press Add class, or choose “an ordinary file” again\.$/);
  c.set({ catalogue: catalogue() });
  assert.equal(select.value, "hostile", "a redraw does not take the choice back");
  add.click();
  await settle();
  assert.deepEqual(patches, ["hostile"], "one request, for the class that was meant");
  assert.deepEqual(c.attachments()[0].classes, ["external", "hostile"]);
  assert.equal(add.disabled, true);
  // back to the class the file goes by: nothing is left to add
  select.value = "confidential"; select.dispatch("change");
  assert.equal(add.disabled, false);
  select.value = "hostile"; select.dispatch("change");
  assert.equal(add.disabled, true);
  enter(box);
  await settle();
  assert.deepEqual(sent, ["go"]);
  assert.deepEqual(patches, ["hostile"]);
});

test("composer: the open list of the conversation's files has a class that was added and a file that was stored since", async () => {
  const one = fileOf({ name: "one.md" }), fresh = fileOf({ id: "f_00000000000000a7", name: "new.md" });
  let slow = null;
  globalThis.fetch = fakeFetch({
    ["PATCH /api/v1/files/" + one.id]: () => ({ ...one, classes: ["confidential", "external"] }),
    ["POST /api/v1/conversations/" + conv.id + "/files"]: () => ({ status: 201, body: fresh }),
    ["DELETE /api/v1/files/" + fresh.id]: () => ({ status: 204, body: null }),
  });
  let listed = [one];
  const { c } = composer({ listFiles: async () => { const got = listed; if (slow) await slow.wait; return got; } });
  buttons(c.node, "From this conversation")[0].click();
  await settle();
  const list = byClass(c.node, "comp-stored")[0];
  buttons(list, "one.md")[0].click();
  const select = byClass(c.node, "att-class")[0];
  select.value = "confidential"; select.dispatch("change");
  buttons(c.node, "Add class")[0].click();
  await settle();
  buttons(c.node, "Remove")[0].click();
  buttons(list, "one.md")[0].click();
  assert.deepEqual(c.attachments()[0].classes, ["confidential", "external"]);
  assert.match(byClass(c.node, "att-where")[0].textContent, /^stays on local models/);

  const input = fileIn(c.node);
  input.files = [{ name: "new.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  const again = buttons(list, "new.md");
  assert.equal(again.length, 1, "the list has the file the conversation holds now");
  assert.match(shownText(again[0].parentNode), /attached/);
  // no message was sent with it: Remove deletes it, and the open list offers it no longer
  buttons(byClass(c.node, "comp-chip")[1], "Remove")[0].click();
  await settle();
  assert.equal(buttons(list, "new.md").length, 0);
  assert.equal(c.attachments().length, 1);

  // a list that was asked for before the file was stored is read once more
  c.clear();
  slow = gate(); listed = [];
  buttons(c.node, "From this conversation")[0].click();
  await settle();
  input.files = [{ name: "new.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  listed = [fresh];
  slow.open();
  await settle();
  assert.equal(buttons(list, "new.md").length, 1);
});

/* the turn of a stored conversation: one question, one answer, and the tools it called */
const storedTurn = (n, text, more = {}) => {
  const id = "t_f00000000000000" + n, base = final(wire("turn-single"));
  return { ...base, id, user: { ...base.user, id: "m_f00000000000000" + n, text, attachments: [] }, runs: [{ ...base.runs[0], id: "r_f00000000000000" + n, items: [] }], ...more };
};
const asked = (chat) => byClass(chat.node, "umsg").map((n) => n.textContent);

test("chat: a turn that was added elsewhere is read when the list says so, and stands in its place", async (t) => {
  const first = storedTurn(1, "first"), phone = storedTurn(2, "from the phone"), mine = "t_f000000000000003";
  let turns = [first], updated = 2, active = null, title = "Beta";
  const { chat, sidebar, es, log, row } = twoConversations({
    "GET /api/v1/conversations": () => ({ conversations: [{ ...BETA, title, updated, running: !!active }], more: false }),
    ["GET /api/v1/conversations/" + BETA.id]: () => ({ conversation: { ...BETA, title, updated }, turns, active_turn: active }),
    ["POST /api/v1/conversations/" + BETA.id + "/turns"]: (body) => { turns = [...turns, storedTurn(3, body.text, { status: "running" })]; updated = 9; return { status: 202, body: { turn_id: mine } }; },
  });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  const reads = () => log.filter((c) => c.method === "GET" && c.path === "/api/v1/conversations/" + BETA.id).length;
  await chat.open(BETA.id);
  await sidebar.refresh();
  await settle();
  assert.equal(reads(), 1, "a list that says nothing new reads nothing");
  const kept = byClass(chat.node, "turn")[0];
  const box = byTag(chat.node, "textarea")[0];
  box.value = "half a thou"; box.dispatch("input"); box.focus();

  turns = [first, phone]; updated = 5;
  await sidebar.refresh();                         // what the page does when the tab is looked at again, and every 30 s
  await settle();
  assert.deepEqual(asked(chat), ["first", "from the phone"]);
  assert.equal(byClass(chat.node, "turn")[0], kept);
  assert.equal(box.value, "half a thou");
  assert.equal(document.activeElement, box);
  assert.equal(reads(), 2);

  // pressing the open conversation in the list, whose address is the one that is shown
  turns = [first, phone, storedTurn(4, "again from the phone")]; updated = 7;
  row(BETA.id).click();
  await settle();
  assert.deepEqual(asked(chat), ["first", "from the phone", "again from the phone"]);

  // a turn that was added and not seen before the reader's own message is not a hole behind it
  turns = [...turns, storedTurn(5, "unseen")]; updated = 8;
  box.value = "second here"; box.dispatch("input"); enter(box);
  await settle();
  assert.deepEqual(asked(chat), ["first", "from the phone", "again from the phone", "unseen", "second here"]);
  assert.equal(es.made.filter((s) => !s.closed).length, 1, "the page follows its own turn, once");
});

test("chat: a turn that runs elsewhere is followed", async (t) => {
  let turns = [], active = null, updated = 2;
  const { chat, sidebar, es } = twoConversations({
    "GET /api/v1/conversations": () => ({ conversations: [{ ...BETA, updated, running: !!active }], more: false }),
    ["GET /api/v1/conversations/" + BETA.id]: () => ({ conversation: { ...BETA, updated }, turns, active_turn: active }),
  });
  t.after(() => chat.close());
  await chat.open(BETA.id);
  active = SID; updated = 5;
  turns = [{ ...final(swarm.slice(0, 1)), runs: [] }];
  await sidebar.refresh();
  await settle();
  assert.equal(es.made.length, 1);
  assert.equal(chat.isRunning(), true);
  assert.equal(buttons(chat.node, "Stop").length, 1);
  // its end is not undone by an answer from before it
  for (const e of swarm) es.last().emit(e);
  await settle();
  assert.equal(chat.isRunning(), false);
  assert.equal(es.made.length, 1);
  assert.match(byClass(chat.node, "turn-foot")[0].textContent, /done|completed/i);
});

test("chat: a deleted file leaves the messages it was sent with and the results that quoted it", async (t) => {
  const FILE = fileOf({ name: "notes.md", kind: "markdown" });
  const call = (preview) => ({ kind: "tool", id: "k_f000000000000001", name: "file_read", server: null, arguments: { name: "notes.md" }, status: "ok", preview, result_chars: 4000,
    truncated: false, data_class: "external", duration_ms: 3, decision: "allow", rule: "none", approval: null, error: null, artifact: null });
  const turnWith = (chip, preview) => {
    const base = storedTurn(1, "read it");
    return { ...base, user: { ...base.user, attachments: [{ file_id: FILE.id, name: "notes.md", version: 1, chars: 40, lines: 2, classes: ["external"], inline: null, state: chip }] },
      runs: [{ ...base.runs[0], items: [call(preview)] }] };
  };
  let live = true;
  const { chat, log } = twoConversations({
    ["GET /api/v1/conversations/" + BETA.id]: () => ({ conversation: BETA, turns: [live ? turnWith("live", "1| # secret words") : turnWith("deleted", "[removed with the file]")], active_turn: null }),
    ["GET /api/v1/conversations/" + BETA.id + "/files"]: () => ({ files: [{ ...FILE, state: live ? "live" : "deleted" }], usage: null }),
    ["GET /api/v1/files/" + FILE.id]: () => ({ ...FILE, versions: [], preview: { text: "x", truncated: false } }),
    ["DELETE /api/v1/files/" + FILE.id]: () => { live = false; return { status: 204, body: null }; },
    "GET /api/v1/tool-calls/k_f000000000000001": () => ({ result: "1| # secret words, and all the rest" }),
  });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(BETA.id);
  const page = byClass(chat.node, "transcript")[0];
  buttons(page, "Show the complete result")[0].click();
  await settle();
  assert.match(page.textContent, /secret words, and all the rest/);
  buttons(byClass(chat.node, "chat-head")[0], "Files")[0].click();
  await settle();
  const side = byClass(chat.node, "chat-side")[0];
  buttons(side, "notes.md")[0].click();
  await settle();
  buttons(side, "Delete")[0].click();
  buttons(side, "Really delete this file?")[0].click();
  await settle();
  assert.doesNotMatch(page.textContent, /secret words/, "neither the preview nor the complete result that was read before");
  assert.match(page.textContent, /\[removed with the file\]/);
  assert.match(byClass(page, "umsg-files")[0].textContent, /notes\.md \(deleted\)/);
  const reads = () => log.filter((c) => c.method === "GET" && c.path === "/api/v1/conversations/" + BETA.id).length;
  const before = reads();
  buttons(side, "Refresh")[0].click();
  await settle();
  assert.equal(reads(), before, "a deletion that is known reads nothing again");
});

test("chat: back from an admin page, the next message has its files and its team, in a new chat as well", async (t) => {
  const { chat } = twoConversations();
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  const team = () => byTag(chat.node, "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === "custom");
  const line = () => byClass(chat.node, "comp-team-h")[0].textContent;
  const box = byTag(chat.node, "textarea")[0];
  await chat.open(BETA.id);
  globalThis.fetch = ((had) => async (path, init) => (String(path).endsWith("/files") && init && init.method === "POST"
    ? { status: 201, ok: true, redirected: false, json: async () => fileOf({ name: "notes.md" }) } : had(path, init)))(globalThis.fetch);
  const input = fileIn(chat.node);
  input.files = [{ name: "notes.md", size: 5, arrayBuffer: async () => new TextEncoder().encode("notes") }];
  input.dispatch("change");
  await settle();
  team().checked = true; team().dispatch("change");
  box.value = "review it"; box.dispatch("input");
  const chosen = line();
  assert.match(chosen, /custom/);
  chat.close(); chat.node.remove();                  // the admin page takes the chat's place
  document.body.append(chat.node);
  await chat.open(BETA.id);
  await settle();
  assert.equal(line(), chosen);
  assert.equal(byClass(chat.node, "comp-chip").length, 1);
  assert.equal(box.value, "review it");
  // another conversation gets none of it, as before
  chat.close();
  await chat.open(ALPHA.id);
  assert.equal(line(), "Team: none");
  assert.equal(byClass(chat.node, "comp-chip").length, 0);

  await chat.open(null);
  const model = byTag(chat.node, "select").find((x) => x.getAttribute("aria-label") === "Model");
  model.value = "coder-fast"; model.dispatch("change");
  team().checked = true; team().dispatch("change");
  chat.close();
  await chat.open(null);
  assert.equal(line(), chosen);
  assert.equal(model.value, "coder-fast");
});

test("chat: a title that is being typed stays when the lost stream makes the page read the conversation again", async (t) => {
  let ended = false;
  const { chat, es } = twoConversations({
    ["GET /api/v1/conversations/" + BETA.id]: () => (ended ? { conversation: BETA, turns: [final(swarm)], active_turn: null }
      : { conversation: BETA, turns: [{ ...final(swarm.slice(0, 1)), runs: [] }], active_turn: SID }),
  });
  const again = createChat({ store: state.createStore({ me: null, catalogue: catalogue() }), sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {} },
    { EventSource: es.Source, requestFrame: (fn) => fn(), getTurn: async () => ({ status: "completed" }), load: async (path) => load(REAL[path]) });
  chat.close();
  document.body.append(again.node);
  t.after(() => { again.close(); again.node.remove(); });
  await again.open(BETA.id);
  assert.equal(again.isRunning(), true);
  buttons(again.node, "Rename")[0].click();
  const title = byClass(again.node, "chat-title-in")[0];
  title.value = "My careful long title";
  ended = true;
  es.last().fail(2);
  await settle();
  assert.equal(again.isRunning(), false);
  assert.equal(title.hidden, false);
  assert.equal(title.value, "My careful long title");
  assert.equal(document.activeElement, title);
});

test("admin: the answer to an earlier search is not shown, and Probe and add empties only what was sent", async (t) => {
  const slow = gate(), probe = gate();
  const posts = [];
  globalThis.fetch = fakeFetch({
    "GET /api/v1/admin/settings": () => ({ settings: {}, schema: {} }),
    "POST /api/v1/admin/search/test": async (body) => { if (body.query === "slow one") await slow.wait; return { ok: true, provider: "searxng", results: [{ title: "about " + body.query, url: "https://docs.example.com/", snippet: "" }] }; },
    "GET /api/v1/admin/mcp/servers": () => ({ servers: [] }),
    "POST /api/v1/admin/mcp/servers": async (body) => { posts.push(body); await probe.wait; return { slug: "one", name: body.name, tools: [] }; },
  });
  const root = document.createElement("main");
  document.body.append(root);
  t.after(() => root.remove());
  const ctx = { alive: () => true, isAdmin: true, catalogue, refreshCatalogue() {} };
  await admin.render(root, "search", ctx);
  const query = byTag(root, "input").find((i) => i.getAttribute("placeholder") === "a test query");
  for (const words of ["slow one", "second"]) { query.value = words; query.dispatch("keydown", { key: "Enter" }); }
  await settle();
  slow.open();
  await settle();
  assert.match(byClass(root, "hits")[0].textContent, /about second/);

  await admin.render(root, "connections", ctx);
  const at = (hint) => byTag(root, "input").find((i) => (i.getAttribute("placeholder") || "").startsWith(hint));
  const name = at("Docs search"), url = at("the https address"), secret = at("value (write-only)");
  const header = byAttr(root, "aria-label", "Credential header")[0];
  name.value = "One"; url.value = "https://one.example.com/mcp";
  header.value = "X-API-Key"; header.dispatch("change"); secret.value = "first-credential";
  buttons(root, "Probe and add")[0].click();
  await settle();
  name.value = "Second server";
  probe.open();
  await settle();
  assert.deepEqual(posts, [{ name: "One", url: "https://one.example.com/mcp", auth: { header: "X-API-Key", value: "first-credential" } }]);
  assert.equal(name.value, "Second server", "typed for the next server");
  assert.equal(url.value, "");
  assert.equal(secret.value, "", "the credential that was stored does not stay");
  assert.equal(header.value, "");
});
