/* Focus, the keyboard and what is said aloud, across the chat, its panel and the map: an approval inside a
   folded swarm lane, controls that are not rebuilt under the pointer, an address that follows without taking
   the focus, a journal read that does not overwrite the live graph, the way back from the map at a narrow
   width, the map's last words, the rounds of a stored team, the tabs and the tree under the keyboard. */

import assert from "node:assert/strict";
import test from "node:test";
import { catalogue } from "./catalogue.mjs";
import { load, wire } from "./common.mjs";
import { byAttr, byClass, byTag, fakeEventSource, fakeFetch, findAll, install, settle, shownText } from "./fakedom.mjs";

install();
const R = await load("reduce.js");
const G = await load("graph.js");
const dom = await load("dom.js");
const api = await load("api.js");
const state = await load("state.js");
const { createTranscript } = await load("views/transcript.js");
const { createComposer } = await load("views/composer.js");
const { createChat } = await load("views/chat.js");
const { createSidebar } = await load("views/sidebar.js");
const { createAgentMap } = await load("views/agentmap.js");
const { createInspector } = await load("views/inspector.js");

const orch = wire("turn-orchestrator");
const swarm = wire("turn-swarm");
const OID = orch[0].turn_id, SID = swarm[0].turn_id;
const noActions = { approve: async () => ({}), loadResult: async () => ({ result: "" }), showInMap() {} };
const final = (events) => events.reduce((t, e) => R.reduce(t, e), null);
const graphOf = (events) => events.reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
function hiddenUp(el, stop) { for (let n = el; n && n !== stop; n = n.parentNode) if (n.hidden) return true; return false; }
const buttons = (node, label) => byTag(node, "button").filter((b) => b.textContent === label && !hiddenUp(b, node));
const labelled = (node, label) => findAll(node, (e) => e.getAttribute("aria-label") === label)[0];
/* a node is drawn: nothing above it is hidden, and no folded <details> holds it outside its summary */
function drawn(el, stop) {
  for (let n = el; n && n !== stop; n = n.parentNode) {
    if (n.hidden) return false;
    const p = n.parentNode;
    if (p && p.tagName === "DETAILS" && !p.open && n.tagName !== "SUMMARY") return false;
  }
  return true;
}
const treeText = (view) => byAttr(view.node, "role", "treeitem").map((n) => byClass(n, "gt-text")[0].textContent);

/* ---------- the chat view against a fake server ---------- */

const conv = { id: "c_00000000000000c1", title: "Notes", mode: "single", model: "coder", options: { web: true, servers: [] }, taint: [], created: 1, updated: 2 };

function server(reply, more = {}) {
  const log = [];
  const routes = {
    "GET /api/v1/conversations": () => ({ conversations: [{ ...conv, running: false }], more: false }),
    ["GET /api/v1/conversations/" + conv.id]: () => reply(),
    ...more,
  };
  globalThis.fetch = fakeFetch(routes, log);
  return { log, routes };
}

/* the views of the other modules as they are, fetched through the loader */
const REAL = { "./inspector.js": "views/inspector.js", "./files.js": "views/files.js", "./agentmap.js": "views/agentmap.js", "../graph.js": "graph.js" };
const realLoad = async (path) => load(REAL[path]);

function chatHost({ load: loader = realLoad } = {}) {
  const es = fakeEventSource();
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const made = [];
  const chat = createChat({
    store, sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {},
  }, { EventSource: es.Source, requestFrame: (fn) => fn(), clientId: () => "client-1", now: () => 1797976800, getTurn: async () => ({ status: "running" }),
       load: async (path) => { const m = await loader(path); made.push(path); return m; } });
  return { chat, es, made };
}

/* every `hashchange` the page dispatches to itself: main.js answers each by moving the focus to the view */
function hashChanges() {
  const seen = [];
  globalThis.window.addEventListener("hashchange", () => seen.push(globalThis.location.hash));
  return seen;
}
const dispatched = hashChanges();

/* ---------- 1: an approval a swarm member needs ---------- */

test("transcript: an approval that a swarm member needs is in sight, and said outside its lane", () => {
  const member = "r_c000000000000001";
  const until = swarm.findIndex((e) => e.type === "step.started" && e.run_id === member) + 1;
  const view = createTranscript(noActions);
  let turn = null, live = R.newLive();
  const feed = (e) => {
    turn = R.reduce(turn, e);
    live = R.reduceLive(live, e);
    view.render([turn], { lives: { [turn.id]: live } });
  };
  for (const e of swarm.slice(0, until)) feed(e);
  const lane = byAttr(view.node, "data-run-id", member)[0];
  assert.equal(lane.tagName, "DETAILS");
  assert.equal(lane.open, false, "a member's run is folded to its head line");
  assert.equal(byClass(view.node, "turn-approval").length, 0);

  const call = { run_id: member, tool_call_id: "k_c0000000000000a1", name: "artifact_write", server: null, arguments: "{\"name\": \"review.md\"}" };
  feed({ type: "tool.started", turn_id: SID, seq: 900, ts: 1797976900, ...call, call_id: "call_w1", decision: "ask", rule: "none", step: 1 });
  feed({ type: "approval.requested", turn_id: SID, seq: 901, ts: 1797976900, ...call, approval_id: "a_c0000000000000a1",
         reason: "this call writes a file and needs your approval", expires: 1797977020.0 });
  assert.equal(R.pendingApprovals(turn).length, 1);

  const prompt = byClass(view.node, "approval").find((n) => !n.hidden);
  assert.ok(prompt, "the prompt is there");
  assert.ok(drawn(prompt, view.node), "and nothing folded hides it");
  assert.equal(lane.open, true, "the lane of the member that asks is opened");
  assert.equal(buttons(prompt, "Allow this call").length, 1);
  assert.match(shownText(byClass(lane, "run-h")[0]), /waiting for approval/, "the lane's head says so");
  assert.match(shownText(byClass(view.node, "swarm-h")[0]), /1 waiting for approval/, "and so does the team's");
  const notes = byClass(view.node, "turn-notes")[0];
  assert.equal(notes.hidden, false);
  assert.match(shownText(notes), /1 call is waiting for your approval/);

  // the reader may fold the lane again: it is opened once per question, not on every frame
  lane.open = false;
  feed({ type: "run.waiting", turn_id: SID, seq: 902, ts: 1797976901, run_id: "r_c000000000000002", waiting_for: "worker_slot", model: "coder", position: 1, wait_ms: null });
  assert.equal(lane.open, false);

  feed({ type: "approval.resolved", turn_id: SID, seq: 903, ts: 1797976902, approval_id: "a_c0000000000000a1", run_id: member, tool_call_id: call.tool_call_id, decision: "allow", by: "alice" });
  assert.equal(byClass(view.node, "approval").filter((n) => !n.hidden).length, 0);
  assert.doesNotMatch(shownText(byClass(lane, "run-h")[0]), /waiting for approval/);
  assert.doesNotMatch(shownText(byClass(view.node, "swarm-h")[0]), /waiting for approval/);
  assert.equal(byClass(view.node, "turn-approval").length, 0);
});

/* ---------- 2: controls are not rebuilt under the pointer ---------- */

test("chat: Map, Timeline, Files and Show in map are the same buttons from frame to frame, and keep the focus", async () => {
  server(() => ({ conversation: conv, turns: [], active_turn: OID }));
  const { chat, es } = chatHost();
  document.body.append(chat.node);
  await chat.open(conv.id);
  const deltas = orch.map((e, i) => (e.type === "text.delta" ? i : -1)).filter((i) => i >= 0);
  for (const e of orch.slice(0, deltas[1] + 1)) es.last().emit(e);

  const head = byClass(chat.node, "chat-head")[0];
  const held = {
    Map: buttons(head, "Map")[0], Timeline: buttons(head, "Timeline")[0], Files: buttons(head, "Files")[0],
    Rename: buttons(head, "Rename")[0], Delete: buttons(head, "Delete")[0],
    foot: buttons(byClass(chat.node, "turn-foot")[0], "Show in map")[0],
  };
  for (const [name, node] of Object.entries(held)) assert.ok(node, name);
  held.Map.focus();
  const text = orch[deltas[1]];
  es.last().emit({ ...text, seq: text.seq + 0.5, text: " more" });
  assert.equal(buttons(head, "Map")[0], held.Map);
  assert.equal(buttons(head, "Timeline")[0], held.Timeline);
  assert.equal(buttons(head, "Files")[0], held.Files);
  assert.equal(buttons(head, "Rename")[0], held.Rename);
  assert.equal(buttons(head, "Delete")[0], held.Delete);
  assert.equal(buttons(byClass(chat.node, "turn-foot")[0], "Show in map")[0], held.foot);
  assert.equal(document.activeElement, held.Map, "the keyboard stays on the control");
  held.foot.focus();
  es.last().emit({ ...text, seq: text.seq + 0.6, text: " and more" });
  assert.equal(document.activeElement, held.foot);
  assert.match(shownText(byClass(chat.node, "turn-foot")[0]), /running/, "the foot is still drawn");

  // a worker's head: its own delta redraws the head around the button, not the button
  const worker = orch.findIndex((e) => e.type === "text.delta" && e.run_id === "r_b000000000000001");
  for (const e of orch.slice(deltas[1] + 1, worker + 1)) es.last().emit(e);
  const lane = byAttr(chat.node, "data-run-id", "r_b000000000000001")[0];
  const inMap = buttons(byClass(lane, "run-h")[0], "Show in map")[0];
  inMap.focus();
  es.last().emit({ ...orch[worker], seq: orch[worker].seq + 0.5, text: " more" });
  es.last().emit(orch[worker + 1]);
  assert.equal(buttons(byClass(lane, "run-h")[0], "Show in map")[0], inMap);
  assert.equal(document.activeElement, inMap);
  assert.match(shownText(byClass(lane, "run-h")[0]), /Worker/);

  // the controls still do what they say
  held.Rename.click();
  assert.equal(buttons(head, "Save")[0], held.Rename);
  assert.equal(buttons(head, "Cancel").length, 1);
  buttons(head, "Cancel")[0].click();
  assert.equal(buttons(head, "Rename")[0], held.Rename);
  assert.equal(buttons(head, "Cancel").length, 0);
  held.Delete.click();
  assert.equal(held.Delete.textContent, "Really delete?");
  assert.equal(held.Delete.getAttribute("title"), "The running turn is stopped first.");
  chat.close();
  chat.node.remove();
});

/* ---------- 3: the address follows the inspector without taking the focus ---------- */

test("chat: the address follows the panel, the tab and the turn without a hashchange, so the focus stays", async () => {
  const done = final(orch);
  let active = null;
  server(() => ({ conversation: conv, turns: [done], active_turn: active }), {
    ["GET /api/v1/turns/" + OID + "/trace"]: () => ({ turn_id: OID, trace_id: null, complete: true, events: orch }),
    ["POST /api/v1/conversations/" + conv.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID, events: "/api/v1/turns/" + SID + "/events" } }),
  });
  const { chat, es } = chatHost();
  document.body.append(chat.node);
  await chat.open(conv.id);
  dispatched.length = 0;
  const head = byClass(chat.node, "chat-head")[0];

  buttons(head, "Map")[0].click();
  await settle();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=map&t=" + OID);
  assert.deepEqual(dispatched, [], "opening a panel tells nobody that the route changed");

  // the reader types the next message and sends it: the map follows the new turn, the box keeps the keyboard
  const box = byTag(chat.node, "textarea")[0];
  box.focus();
  box.value = "And the second question?"; box.dispatch("input");
  buttons(chat.node, "Send")[0].click();
  await settle();
  box.focus();
  for (const e of swarm.slice(0, 3)) es.last().emit(e);
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=map&t=" + SID, "the address names the live turn");
  assert.deepEqual(dispatched, []);
  assert.equal(document.activeElement, box);

  // the turn picker and the tabs inside the inspector
  const picker = byClass(chat.node, "insp-turn")[0];
  picker.focus();
  picker.value = OID; picker.dispatch("change");
  await settle();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=map&t=" + OID);
  byAttr(chat.node, "role", "tab")[1].click();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=time&t=" + OID);
  buttons(head, "Timeline")[0].click();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id);
  assert.deepEqual(dispatched, []);
  chat.close();
  chat.node.remove();
});

test("state: a quiet navigate writes the address and dispatches nothing; a replace still does", () => {
  dispatched.length = 0;
  globalThis.location.hash = "#/";
  state.navigate({ view: "chat", id: conv.id, query: { p: "map", t: OID } }, { replace: true, quiet: true });
  assert.equal(globalThis.location.hash, "#/c/" + conv.id + "?p=map&t=" + OID);
  assert.deepEqual(dispatched, []);
  state.navigate({ view: "chat", id: conv.id }, { replace: true });
  assert.deepEqual(dispatched, ["#/c/" + conv.id]);
  dispatched.length = 0;
});

/* ---------- 4: a journal read that answers after the stream has begun ---------- */

test("inspector: a journal that answers after the stream began from its first event does not replace the live graph", async () => {
  let answer = null;
  const gate = new Promise((resolve) => { answer = resolve; });
  const asked = [];
  const view = createInspector({
    api: { seg: api.seg, get: async (path) => { asked.push(path); return gate; } }, now: () => 1000, copy: async () => {},
  });
  view.setTurns([{ id: OID, status: "running" }]);
  view.open("map");
  assert.deepEqual(asked, ["/api/v1/turns/" + OID + "/trace"], "nothing was fed yet: the journal is asked");
  const workers = orch.map((e, i) => (e.type === "run.started" && e.role === "worker" ? i : -1)).filter((i) => i >= 0);
  const fedTo = workers[1] + 1;
  for (const e of orch.slice(0, fedTo)) view.feed(OID, e);
  assert.equal(treeText(view).length, 3, "the root and both workers");
  const before = treeText(view);

  answer({ turn_id: OID, trace_id: "c0ffee00c0ffee00c0ffee00c0ffee00", complete: true, events: orch.slice(0, 4) });
  await settle();
  assert.deepEqual(treeText(view), before, "the older snapshot is not drawn over what the stream said");
  assert.equal(byClass(view.node, "insp-note")[0].textContent, "", "and the reading note is gone");
  for (const e of orch.slice(fedTo)) view.feed(OID, e);
  const whole = graphOf(orch);
  assert.deepEqual(treeText(view), whole.order.map((id) => G.describe(whole.nodes[id], whole)), "as if the journal had never been asked");
  assert.equal(asked.length, 1);

  // the same when the journal cannot be read: the stream is whole, nothing is wrong
  let refuse = null;
  const failing = new Promise((_resolve, reject) => { refuse = reject; });
  const second = createInspector({ api: { seg: api.seg, get: async () => failing }, now: () => 1000, copy: async () => {} });
  second.setTurns([{ id: OID, status: "running" }]);
  second.open("map");
  for (const e of orch.slice(0, fedTo)) second.feed(OID, e);
  refuse(new Error("no journal"));
  await settle();
  assert.equal(byClass(second.node, "insp-note")[0].textContent, "");
  assert.equal(treeText(second).length, 3);
});

/* ---------- 5: from the map to the transcript where the panel covers it ---------- */

test("chat: where the panel covers the transcript, Show in the transcript leaves the panel and goes there", async () => {
  const done = final(orch);
  server(() => ({ conversation: conv, turns: [done], active_turn: null }), {
    ["GET /api/v1/turns/" + OID + "/trace"]: () => ({ turn_id: OID, trace_id: null, complete: true, events: orch }),
  });
  const { chat } = chatHost();
  document.body.append(chat.node);
  await chat.open(conv.id);
  const side = byClass(chat.node, "chat-side")[0];
  const scroller = byClass(chat.node, "chat-scroll")[0];
  const worker = byAttr(byClass(chat.node, "transcript")[0], "data-run-id", "r_b000000000000001")[0];
  const pickInTree = () => byClass(byAttr(byClass(chat.node, "amap-tree")[0], "data-run-id", "r_b000000000000001")[0], "gt-row")[0].click();
  const goTo = () => buttons(byClass(chat.node, "insp-detail")[0], "Show in the transcript")[0];

  // a wide window: the transcript is beside the map, and choosing a run scrolls it
  buttons(chat.node, "Map")[0].click();
  await settle();
  pickInTree();
  assert.equal(worker.scrolledIntoView, 1);
  assert.equal(side.hidden, false);
  goTo().click();
  assert.equal(worker.scrolledIntoView, 2);
  assert.equal(side.hidden, false, "nothing to leave: both are in sight");

  // below 1180 px the style sheet takes the transcript out while a panel is open: it has no box
  scroller.offsetParent = null;
  pickInTree();
  assert.equal(side.hidden, false, "choosing a run in the tree, which is the whole map here, keeps the map");
  assert.equal(worker.scrolledIntoView, 2, "and scrolls nothing that cannot be seen");
  assert.equal(byClass(chat.node, "insp-detail")[0].getAttribute("data-run-id"), "r_b000000000000001");
  goTo().click();
  assert.equal(side.hidden, true, "the panel is left");
  assert.equal(byClass(chat.node, "chat-body")[0].getAttribute("class"), "chat-body");
  assert.equal(worker.scrolledIntoView, 3, "and the run is brought into view");
  assert.equal(document.activeElement, scroller, "with the keyboard in the transcript");
  assert.equal(globalThis.location.hash, "#/c/" + conv.id);
  chat.close();
  chat.node.remove();
});

/* ---------- 6: the map's status line ---------- */

test("agent map: the end of the turn is said at once, and another turn's picture announces nothing", () => {
  for (const [events, last] of [[orch, "The turn has ended: completed."], [swarm, "The turn has ended: completed."]]) {
    const view = createAgentMap();
    const status = byClass(view.node, "amap-status")[0];
    let g = G.newGraph(), now = 100;
    const end = events.length - 4;
    events.slice(0, end).forEach((e, i) => {
      g = G.reduceGraph(g, e);
      view.render(g);
      now += 0.7;
      if (i % 2) view.tick(now);
    });
    // the engine sends the last events together, and the page stops its clock with the turn
    for (const e of events.slice(end)) { g = G.reduceGraph(g, e); view.render(g); }
    assert.ok(byAttr(view.node, "role", "treeitem").every((n) => n.getAttribute("class").split(" ").includes("gt-done")), "every run is done");
    assert.equal(status.textContent, last);
  }

  // a stored turn that failed says how it ended
  const view = createAgentMap();
  const status = byClass(view.node, "amap-status")[0];
  const half = graphOf(orch.slice(0, 12));
  view.render(half);
  view.render(G.closeGraph(half, "failed"));
  assert.equal(status.textContent, "The turn has ended: failed.");

  // the reader picks another turn: its nodes did not change, they are another picture
  view.tick(500);
  view.render(graphOf(swarm));
  assert.equal(status.textContent, "", "nothing of the turn before is said about this one");
  view.tick(510);
  assert.equal(status.textContent, "");
  // and back to a turn that is still running, as a new picture as well
  const running = graphOf(orch.slice(0, 12));
  view.render(running);
  view.tick(520);
  assert.equal(status.textContent, "");
});

/* ---------- 7: the rounds of a stored refine team ---------- */

test("the team control: the Rounds of a stored team change the runs the page says and draws", async () => {
  const cat = catalogue();
  cat.limits = { ...cat.limits, swarm_rounds: 4 };
  cat.swarms.push({ origin: "index", description: "", name: "draft-review", pattern: "refine", rounds: 2, runs_max: 5, runs_at_once: 1,
    takes_rounds: true, needs_items: false, local_root_only: false, available: true, reason: null,
    members: [{ name: "author", role: "research", count: 1, model: "coder-fast" }, { name: "critic", role: "review", count: 1, model: "coder" }] });
  const maps = [];
  const realGraph = await load("graph.js");
  const modules = {
    "../graph.js": realGraph,
    "./agentmap.js": { createAgentMap() {
      const view = { node: document.createElement("div"), renders: [], render(graph) { view.renders.push(graph); }, tick() {} };
      maps.push(view);
      return view;
    } },
  };
  const c = createComposer({ onSend: async () => true, onStop() {}, onConfig() {}, load: async (path) => modules[path] });
  c.set({ catalogue: cat, config: { mode: "single", model: "coder", options: { web: true, servers: [] } } });
  const radio = byTag(c.node, "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === "draft-review");
  radio.checked = true; radio.dispatch("change");
  await settle();
  const facts = byClass(c.node, "team-facts")[0];
  const planned = () => maps.at(-1).renders.at(-1).order.length - 1;
  assert.equal(facts.textContent, "up to 5 runs · runs one at a time");
  assert.equal(planned(), 5);

  const rounds = labelled(c.node, "Rounds");
  rounds.value = "4"; rounds.dispatch("input");
  await settle();
  assert.deepEqual(c.swarm(), { team: "draft-review", rounds: 4 });
  assert.equal(facts.textContent, "up to 9 runs · runs one at a time");
  assert.equal(planned(), 9);

  rounds.value = "1"; rounds.dispatch("input");
  await settle();
  assert.deepEqual(c.swarm(), { team: "draft-review", rounds: 1 });
  assert.equal(facts.textContent, "up to 3 runs · runs one at a time");
  assert.equal(planned(), 3);

  // the server runs no more rounds than its limit: the page counts what will run
  c.set({ catalogue: { ...cat, limits: { ...cat.limits, swarm_rounds: 2 } } });
  rounds.value = "4"; rounds.dispatch("input");
  await settle();
  assert.match(facts.textContent, /^up to 5 runs · runs one at a time · the server runs at most 2 rounds$/);
  assert.equal(planned(), 5);
});

/* ---------- 8: the inspector's tabs under the keyboard ---------- */

test("inspector: the tabs are moved through with the arrow keys, Home and End", () => {
  const changes = [];
  const view = createInspector({ api: { seg: api.seg, get: async () => ({ events: [] }) }, onChange: (c) => changes.push(c.tab), now: () => 1000, copy: async () => {} });
  view.setTurns([{ id: OID, status: "completed" }]);
  for (const e of orch) view.feed(OID, e);
  view.open("map");
  document.body.append(view.node);
  const [mapTab, timeTab] = byAttr(view.node, "role", "tab");
  const list = byAttr(view.node, "role", "tablist")[0];
  const selected = () => byAttr(view.node, "role", "tab").filter((t) => t.getAttribute("aria-selected") === "true").map((t) => t.textContent);
  const key = (k) => list.dispatch("keydown", { key: k, target: document.activeElement });
  mapTab.focus();
  assert.deepEqual(selected(), ["Map"]);
  changes.length = 0;

  let e = key("ArrowRight");
  assert.equal(e.defaultPrevented, true);
  assert.deepEqual(selected(), ["Timeline"]);
  assert.equal(document.activeElement, timeTab, "the focus goes with the selection");
  assert.equal(timeTab.getAttribute("tabindex"), "0");
  assert.equal(mapTab.getAttribute("tabindex"), "-1");
  assert.equal(byAttr(view.node, "role", "tabpanel").filter((p) => !p.hidden).length, 1);
  key("ArrowRight");
  assert.deepEqual(selected(), ["Map"], "past the last tab is the first");
  assert.equal(document.activeElement, mapTab);
  key("ArrowLeft");
  assert.deepEqual(selected(), ["Timeline"]);
  key("Home");
  assert.deepEqual(selected(), ["Map"]);
  key("End");
  assert.deepEqual(selected(), ["Timeline"]);
  assert.equal(document.activeElement, timeTab);
  e = key("a");
  assert.notEqual(e.defaultPrevented, true, "any other key is left alone");
  assert.deepEqual(selected(), ["Timeline"]);
  assert.deepEqual(changes, ["time", "map", "time", "map", "time"], "the chat view hears each change");
  view.node.remove();
});

/* ---------- 9: the tree keeps the keyboard while runs start ---------- */

test("agent map: the tree item that has the focus keeps it when a run starts", () => {
  const view = createAgentMap();
  document.body.append(view.node);
  const tree = byClass(view.node, "amap-tree")[0];
  const itemOf = (id) => byAttr(tree, "data-run-id", id)[0];
  const starts = swarm.map((e, i) => (e.type === "run.started" && e.role === "worker" ? i : -1)).filter((i) => i >= 0);
  let g = G.newGraph();
  const feed = (from, to) => { for (const e of swarm.slice(from, to)) { g = G.reduceGraph(g, e); view.render(g); } };
  feed(0, starts[0]);
  const root = itemOf("r_c000000000000000");
  tree.dispatch("keydown", { key: "Home" });
  assert.equal(document.activeElement, root);

  feed(starts[0], starts[0] + 1);
  assert.equal(byAttr(tree, "role", "treeitem").length, 2);
  assert.equal(document.activeElement, root, "the first member started: the root item was not taken out of the page");
  feed(starts[0] + 1, starts[1] + 1);
  tree.dispatch("keydown", { key: "ArrowDown" });
  const first = itemOf("r_c000000000000001");
  assert.equal(document.activeElement, first);
  feed(starts[1] + 1, starts[2] + 1);
  assert.equal(byAttr(tree, "role", "treeitem").length, 4);
  assert.equal(document.activeElement, first, "nor a member's item when the next one starts");
  assert.deepEqual(byAttr(root, "role", "group")[0].children.map((n) => n.getAttribute("data-run-id")),
    ["r_c000000000000001", "r_c000000000000002", "r_c000000000000003"], "and the items are in start order");
  tree.dispatch("keydown", { key: "ArrowDown" });
  assert.equal(document.activeElement, itemOf("r_c000000000000002"), "the next arrow key goes on from there");

  // an order that does change still leaves the keyboard where it was
  const many = { ...g, order: [g.order[0], g.order[3], g.order[2], g.order[1]] };
  view.render(many);
  assert.deepEqual(byAttr(root, "role", "group")[0].children.map((n) => n.getAttribute("data-run-id")),
    ["r_c000000000000003", "r_c000000000000002", "r_c000000000000001"]);
  assert.equal(document.activeElement, itemOf("r_c000000000000002"));
  view.node.remove();
});

/* ---------- controls that go when they are used ---------- */

test("chat: a control that goes when it is used leaves the keyboard at the one that follows it", async (t) => {
  const srv = server(() => ({ conversation: conv, turns: [], active_turn: null }), {
    ["POST /api/v1/conversations/" + conv.id + "/turns"]: () => ({ status: 202, body: { turn_id: OID } }),
    ["POST /api/v1/turns/" + OID + "/stop"]: () => ({}),
    ["PATCH /api/v1/conversations/" + conv.id]: (body) => ({ ...conv, ...body }),
  });
  assert.ok(srv);
  const { chat, es } = chatHost();
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  const at = () => { const a = document.activeElement; return a && !hiddenUp(a, document.body) ? a : null; };
  const press = async (label) => { const b = buttons(chat.node, label)[0]; b.focus(); b.click(); await settle(); };

  for (const name of ["Map", "Timeline", "Files"]) {
    const opener = buttons(chat.node, name)[0];
    await press(name);
    const shut = buttons(byClass(chat.node, "chat-side-h")[0], "Close")[0];
    shut.focus(); shut.click();
    await settle();
    assert.equal(at(), opener, name);
  }

  const rename = buttons(chat.node, "Rename")[0];
  const box = byClass(chat.node, "chat-title-in")[0];
  await press("Rename");
  assert.equal(at(), box);
  box.dispatch("keydown", { key: "Escape" });
  assert.equal(at(), rename, "Escape");
  await press("Rename");
  await press("Cancel");
  assert.equal(at(), rename, "Cancel");
  await press("Rename");
  box.value = "Another"; box.dispatch("keydown", { key: "Enter" });
  await settle();
  assert.equal(at(), rename, "saved with Enter");

  const text = byTag(chat.node, "textarea").find((x) => x.getAttribute("aria-label") === "Message");
  text.value = "go"; text.dispatch("input");
  await press("Send");
  assert.equal(at(), text, "sent");
  await press("Stop");
  es.last().emit({ ...orch[0], seq: 1 });
  es.last().emit({ ...orch.at(-1), seq: 2 });
  await settle();
  assert.equal(buttons(chat.node, "Stop").length, 0);
  assert.equal(at(), text, "stopped");
});

/* ---------- a streaming answer ---------- */

test("transcript: a streaming answer grows in place, and is read out when it is complete", () => {
  const view = createTranscript(noActions);
  const text = "The **first** paragraph, with a [link](https://docs.example.com/a).\n\n- one\n- two *em*\n\n```js\nlet a = 1;\nlet b = 2;\n```\n\nThe last `code` words.";
  const RID = "r_a0000000000000f1", MID = "m_a0000000000000f1", TID = "t_a0000000000000f1";
  const turnOf = (n, open) => ({ id: TID, status: open ? "running" : "completed", reason: null, mode: "single", model: "coder", usage: R.zeroUsage(), cost_usd: 0, cost_known: true, fallback: false,
    started: 1, ended: open ? null : 2, user: null, trace_id: null, swarm: null, swarms: [],
    runs: [{ id: RID, parent_run_id: null, role: "root", status: open ? "running" : "completed", steps: 1, items: [{ kind: "message", id: MID, text: text.slice(0, n), reasoning: "", open }] }] });
  let first = null, code = null, anchor = null;
  const body = () => byClass(view.node, "md")[0];
  for (let n = 1; n <= text.length; n++) {
    view.render([turnOf(n, true)]);
    const fresh = createTranscript(noActions);
    fresh.render([turnOf(n, true)]);
    const shape = (node) => (node.nodeType === 3 ? node.data : [node.tagName, ...[...node.attributes].map(String), node.href || "", ...node.childNodes.map(shape)]);
    assert.deepEqual(shape(body()), shape(byClass(fresh.node, "md")[0]), "what is grown is what is drawn at once: " + n);
    if (n === 20) first = body().firstChild;
    if (!anchor && n > text.indexOf("\n\n")) anchor = byTag(body(), "a")[0];
    if (!code && n > text.indexOf("```js") + 5) code = byTag(body(), "pre")[0] || null;
  }
  assert.ok(first && body().firstChild === first, "the first paragraph is still the same node");
  assert.ok(anchor && byTag(body(), "a")[0] === anchor, "and so is a link");
  assert.ok(code && byTag(body(), "pre")[0] === code, "and a code block, from its first line on");
  const message = byClass(view.node, "amsg")[0];
  assert.equal(message.getAttribute("aria-busy"), "true");
  assert.equal(byClass(view.node, "turn-foot")[0].getAttribute("aria-live"), "off");
  view.render([turnOf(text.length, false)]);
  assert.equal(message.getAttribute("aria-busy"), null);
  assert.equal(byClass(view.node, "turn-foot")[0].getAttribute("aria-live"), null, "how the turn ended is said");
});

test("transcript: the countdown of a question is not read out every second", () => {
  const view = createTranscript(noActions);
  const i = orch.findIndex((e) => e.type === "tool.started");
  const call = orch[i];
  let turn = null;
  for (const e of [...orch.slice(0, i + 1), { type: "approval.requested", turn_id: OID, seq: 900, ts: 1, run_id: call.run_id, tool_call_id: call.tool_call_id, name: call.name,
    server: null, arguments: "{}", approval_id: "a_c0000000000000a1", reason: "why", expires: 100 }]) turn = R.reduce(turn, e);
  view.render([turn]);
  view.tick(40);
  const count = findAll(view.node, (e) => e.tagName === "SPAN" && /denied automatically in 60 s/.test(e.textContent))[0];
  assert.equal(count.getAttribute("aria-live"), "off");
});

test("chat: the first message of a new chat leaves the keyboard at the message, whether it is taken or refused", async (t) => {
  let refuse = true;
  server(() => ({ conversation: conv, turns: [], active_turn: null }), {
    "POST /api/v1/conversations": () => ({ status: 201, body: conv }),
    ["DELETE /api/v1/conversations/" + conv.id]: () => ({}),
    ["POST /api/v1/conversations/" + conv.id + "/turns"]: () => (refuse ? { status: 429, body: { error: { code: "rate", message: "too many" } } } : { status: 202, body: { turn_id: OID } }),
  });
  globalThis.location.hash = "#/";
  const { chat } = chatHost();
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(null);
  const text = byTag(chat.node, "textarea").find((x) => x.getAttribute("aria-label") === "Message");
  text.value = "hello"; text.dispatch("input");
  const before = dispatched.length;
  const send = buttons(chat.node, "Send")[0];
  send.focus(); send.click(); await settle();
  assert.equal(globalThis.location.hash, "#/");
  assert.ok(document.activeElement === send, "refused: Send again");
  refuse = false;
  send.click(); await settle();
  assert.equal(globalThis.location.hash, "#/c/" + conv.id);
  assert.ok(document.activeElement === text);
  assert.equal(dispatched.length, before, "main.js answers a hashchange by moving the focus to the view");
});

/* ---------- a control that leaves with its row ---------- */

test("dom: the keyboard of a control that is taken out or hidden goes to the one that is named, or to the nearest", () => {
  const button = (text) => dom.el("button", { text });
  const row = (text) => dom.el("li", {}, button(text), button(text + "!"));
  const above = button("above"), list = dom.el("ul"), below = button("below"), outside = button("outside");
  const main = dom.el("main", {}, dom.el("div", {}, above, list, below));
  document.body.append(outside, main);
  const at = () => (document.activeElement ? document.activeElement.textContent : null);
  const [a, b, c] = [row("a"), row("b"), row("c")];
  dom.place(list, a, b, c);
  b.lastChild.focus();
  dom.place(list, a, c);
  assert.equal(at(), "c", "what took its place");
  dom.place(list, a);
  assert.equal(at(), "a", "what stands before it, at its first control");
  dom.place(list, c, a);
  assert.equal(at(), "a", "a control that was moved is still in use");
  dom.setHidden(a.firstChild, true);
  assert.equal(at(), "a!");
  dom.setHidden(a.lastChild, true, () => c.lastChild);
  assert.equal(at(), "c!", "the one that is named");
  below.disabled = true;
  dom.fill(list);
  assert.equal(at(), "above", "one level up; a control that is off takes nothing");
  above.focus();
  dom.fill(list, row("new"));
  assert.equal(at(), "above", "a keyboard that is elsewhere stays");
  dom.fill(main, dom.el("div", {}, button("other view")));
  assert.equal(at(), null, "the search ends at the view: main.js goes on from there");
  outside.remove(); main.remove();
});

test("files panel, sidebar, admin: a control that leaves with what it was about leaves the keyboard in the view", async (t) => {
  const at = () => document.activeElement;
  const press = async (b) => { assert.ok(b); b.focus(); b.click(); await settle(); };

  // Files: Delete goes with the file it was pressed for
  const file = (n) => ({ id: "f_00000000000000f" + n, name: n + ".md", kind: "markdown", origin: "upload", classes: [], version: 1, bytes: 1, chars: 1, lines: 1, state: "live", meta: null, created: 1, updated: 1 });
  let files = [file(1), file(2)];
  server(() => ({}), {
    ["GET /api/v1/conversations/" + conv.id + "/files"]: () => ({ files, usage: null }),
    "GET /api/v1/files/f_00000000000000f1": () => ({ ...file(1), versions: [], preview: { text: "one", truncated: false } }),
    "DELETE /api/v1/files/f_00000000000000f1": () => { files = [{ ...file(1), state: "deleted" }, file(2)]; return { status: 204, body: null }; },
  });
  const { createFilesPanel } = await load("views/files.js");
  const panel = createFilesPanel({ api, conversationId: conv.id });
  document.body.append(panel.node);
  await settle();
  await press(buttons(panel.node, "1.md")[0]);
  await press(buttons(panel.node, "Delete")[0]);
  await press(buttons(panel.node, "Really delete this file?")[0]);
  assert.equal(at(), buttons(panel.node, "2.md")[0]);
  panel.node.remove();

  // Older, with the last page: the first conversation that it brought
  const row = (n) => ({ ...conv, id: "c_00000000000000c" + n, title: "T" + n, updated: 10 - n, running: false });
  globalThis.fetch = fakeFetch({ "GET /api/v1/conversations": (_b, url) => (url.searchParams.get("before") ? { conversations: [row(3), row(4)], more: false } : { conversations: [row(1), row(2)], more: true }) });
  const sidebar = createSidebar();
  document.body.append(sidebar.node);
  await sidebar.refresh();
  await press(buttons(sidebar.node, "Older")[0]);
  assert.equal(buttons(sidebar.node, "Older").length, 0);
  assert.equal(at() && at().textContent, "T3");
  sidebar.node.remove();

  // Remove server: the server that took its place, then the form below
  let servers = ["one", "two"].map((slug) => ({ slug, name: slug, kind: "onboarded", state: "ok", enabled: true, tools: [], url: "https://docs.example.com/mcp" }));
  const drop = (slug) => () => { servers = servers.filter((s) => s.slug !== slug); return { status: 204, body: null }; };
  globalThis.fetch = fakeFetch({ "GET /api/v1/admin/mcp/servers": () => ({ servers }), "DELETE /api/v1/admin/mcp/servers/one": drop("one"), "DELETE /api/v1/admin/mcp/servers/two": drop("two") });
  const admin = await load("views/admin.js");
  const root = document.createElement("main");
  document.body.append(root);
  t.after(() => root.remove());
  await admin.render(root, "connections", { alive: () => true, isAdmin: true, catalogue: () => catalogue(), refreshCatalogue() {} });
  const panels = () => byClass(root, "panel");
  const [one, two, onboard] = panels();
  for (const p of [one, two]) byClass(p, "manage")[0].open = true;
  await press(buttons(one, "Remove server")[0]);
  await press(buttons(one, "Really remove this server?")[0]);
  assert.equal(panels().length, 2);
  assert.ok(two.contains(at()));
  await press(buttons(two, "Remove server")[0]);
  await press(buttons(two, "Really remove this server?")[0]);
  assert.ok(onboard.contains(at()));
});

test("the team control: Delete of a team and the switch to a local model leave the keyboard at a team", async (t) => {
  const cat = catalogue();
  cat.swarms.push({ ...cat.swarms[0], name: "my.one", origin: "user" }, { ...cat.swarms[0], name: "my.two", origin: "user" },
    { ...cat.swarms[0], name: "deck-only", local_root_only: true });
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: cat });
  const frontier = { ...conv, model: "frontier/claude-fable-5-2" };
  let refuse = true;
  server(() => ({ conversation: frontier, turns: [], active_turn: null }), {
    "DELETE /api/v1/teams/one": () => ({ status: 204, body: null }),
    "DELETE /api/v1/teams/two": () => ({ status: 204, body: null }),
    ["PATCH /api/v1/conversations/" + conv.id]: (body) => (refuse ? { status: 409, body: { error: { code: "turn_running", message: "no" } } } : { ...frontier, ...body }),
  });
  const gone = new Set();
  const chat = createChat({ store, sidebar: createSidebar(), setConnection() {}, setBanner() {},
    refreshCatalogue: async () => { store.set({ catalogue: { ...cat, swarms: cat.swarms.filter((s) => !gone.has(s.name)) } }); } },
    { EventSource: fakeEventSource().Source, requestFrame: (fn) => fn(), load: realLoad });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);
  byClass(chat.node, "comp-team")[0].open = true;
  const press = async (b) => { assert.ok(b); b.focus(); b.click(); await settle(); };
  const rowOf = (name) => byAttr(byClass(chat.node, "team-list")[0], "data-team", name)[0];
  const change = () => buttons(rowOf("deck-only"), "Switch this conversation to coder")[0];

  await press(change());
  assert.ok(change() && document.activeElement === change(), "refused: the button is there to be pressed again");
  refuse = false;
  await press(change());
  assert.equal(change(), undefined);
  assert.equal(document.activeElement, byTag(rowOf("deck-only"), "input")[0], "the team that can be chosen now");

  const mine = byClass(chat.node, "team-mine")[0];
  for (const [name, next] of [["one", () => buttons(mine, "Edit")[0]], ["two", () => byTag(byClass(chat.node, "team-list")[0], "input")[0]]]) {
    await press(buttons(mine, "Delete")[0]);
    gone.add("my." + name);
    await press(buttons(mine, "Really delete?")[0]);
    assert.equal(document.activeElement, next(), name);
  }
});
