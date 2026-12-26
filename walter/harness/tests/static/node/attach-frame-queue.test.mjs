/* A file of the conversation that goes with a message (the composer and the Files panel), the team control
   closing over the map, the line of a team's frame above the edges, and a queued agent whose queue position
   counts down. */

import assert from "node:assert/strict";
import test from "node:test";
import { catalogue } from "./catalogue.mjs";
import { deepFreeze, load, wire } from "./common.mjs";
import { byAttr, byClass, byTag, fakeEventSource, fakeFetch, findAll, install, settle, shownText } from "./fakedom.mjs";

const document = install();
const R = await load("reduce.js");
const G = await load("graph.js");
const W = await load("words.js");
const api = await load("api.js");
const state = await load("state.js");
const { createComposer } = await load("views/composer.js");
const { createChat } = await load("views/chat.js");
const { createSidebar } = await load("views/sidebar.js");
const { createFilesPanel } = await load("views/files.js");
const { createAgentMap } = await load("views/agentmap.js");

const swarm = wire("turn-swarm");
const SID = swarm[0].turn_id;
function hiddenUp(el, stop) { for (let n = el; n && n !== stop; n = n.parentNode) if (n.hidden) return true; return false; }
const buttons = (node, label) => byTag(node, "button").filter((b) => b.textContent === label && !hiddenUp(b, node));
const radioOf = (node, value) => byTag(node, "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === value);

const conv = { id: "c_00000000000000c1", title: "Notes", mode: "single", model: "coder", options: { web: true, servers: [] }, taint: [], created: 1, updated: 2 };
const REPORT = "f_00000000000000a1", NOTES = "f_00000000000000a2", GONE = "f_00000000000000a3";
const fileOf = (over = {}) => ({
  id: REPORT, conversation_id: conv.id, origin: "artifact", name: "report.md", kind: "markdown", classes: ["external"], version: 2,
  bytes: 9, chars: 9, lines: 2, state: "live", meta: { hidden_chars: 0, defanged: 0, title: null }, created: 1, updated: 2, ...over,
});
const LISTED = [fileOf(), fileOf({ id: NOTES, origin: "upload", name: "notes.md", version: 1, classes: [] }), fileOf({ id: GONE, name: "old.md", state: "deleted" })];
const usage = { bytes: 18, max_bytes: 20000000, count: 2, max_count: 50 };

const REAL = { "./inspector.js": "views/inspector.js", "./files.js": "views/files.js", "./agentmap.js": "views/agentmap.js", "../graph.js": "graph.js" };
const real = async (path) => load(REAL[path]);

function composerWith(more = {}) {
  const sent = [];
  const c = createComposer({ onSend: async (text, extra) => { sent.push({ text, ...extra }); return true; }, onStop() {}, onConfig() {},
    ensureConversation: async () => conv.id, onFiles() {}, listFiles: async () => LISTED, load: real, ...more });
  const cat = catalogue();
  c.set({ catalogue: cat, config: state.draftConfig(cat) });
  document.body.append(c.node);
  return { c, cat, sent };
}

/* ---------- 1: a file the conversation already holds goes with a message ---------- */

test("composer: a file of the conversation is attached from the list, and nothing is stored again", async () => {
  const log = [];
  globalThis.fetch = fakeFetch({}, log);
  const { c, sent } = composerWith();
  const open = buttons(c.node, "From this conversation")[0];
  assert.equal(open.getAttribute("aria-expanded"), "false");
  assert.equal(byClass(c.node, "comp-stored")[0].hidden, true);
  open.click();
  await settle();
  assert.equal(open.getAttribute("aria-expanded"), "true");
  const rows = byClass(c.node, "comp-stored-row");
  assert.deepEqual(rows.map((r) => r.getAttribute("data-file-id")), [REPORT, NOTES], "the live files; a deleted one is not offered");
  assert.match(shownText(rows[0]), /report\.md.*written by a run.*v2/);

  buttons(c.node, "report.md")[0].click();
  assert.deepEqual(c.attachments().map((a) => a.id), [REPORT]);
  const chip = byClass(c.node, "comp-chip")[0];
  assert.equal(chip.getAttribute("data-file-id"), REPORT);
  assert.match(shownText(chip), /report\.md/);
  assert.match(shownText(chip), /goes to the local model coder/, "the chip says where it goes, as for an upload");
  assert.equal(buttons(c.node, "report.md")[0].disabled, true, "it is not offered twice");
  assert.match(shownText(byClass(c.node, "comp-stored-row")[0]), /attached/);

  const box = byTag(c.node, "textarea")[0];
  box.value = "Review report.md."; box.dispatch("input");
  buttons(c.node, "Send")[0].click();
  await settle();
  assert.deepEqual(sent.map((s) => s.attachments), [[REPORT]]);
  assert.equal(log.filter((x) => x.method === "POST").length, 0, "no upload: the file is the stored one");
  assert.deepEqual(c.attachments(), []);
  assert.equal(byClass(c.node, "comp-stored")[0].hidden, true, "the list closes with the message");
  c.node.remove();
});

test("composer: attachFile takes what may go with a message and says why not otherwise", async () => {
  const { c, cat } = composerWith();
  assert.deepEqual(c.attachFile(LISTED[0]), { ok: true, message: "report.md is attached to the next message." });
  assert.deepEqual(c.attachFile(LISTED[0]), { ok: false, message: "report.md is already attached." });
  assert.equal(c.attachFile(LISTED[2]).ok, false, "a deleted file");
  assert.equal(c.attachments().length, 1);

  // no more than a message takes
  const most = cat.files.per_turn;
  for (let n = 1; n < most; n++) assert.equal(c.attachFile(fileOf({ id: "f_0000000000000b" + String(n).padStart(2, "0"), name: "n" + n + ".md" })).ok, true);
  const over = c.attachFile(fileOf({ id: "f_0000000000000bff", name: "last.md" }));
  assert.equal(over.ok, false);
  assert.match(over.message, new RegExp("at most " + most + " files"));

  // not while the turn runs (7.7), and the control says so
  c.clear();
  c.set({ running: true });
  assert.deepEqual(c.attachFile(LISTED[0]), { ok: false, message: "attach when this turn has ended" });
  assert.equal(buttons(c.node, "From this conversation")[0].disabled, true);
  c.set({ running: false });
  assert.equal(c.attachFile(LISTED[0]).ok, true);
  // a file that was deleted since leaves the message and the list
  c.files([fileOf({ state: "deleted" })]);
  assert.deepEqual(c.attachments(), []);
  c.node.remove();

  const without = createComposer({ onSend: async () => true, onStop() {}, onConfig() {} });
  without.set({ catalogue: cat, config: state.draftConfig(cat) });
  assert.equal(buttons(without.node, "From this conversation").length, 0, "no list to read: no control");
});

test("files panel: Attach to the next message hands the listed file to the composer and says what happened", async () => {
  globalThis.fetch = fakeFetch({
    ["GET /api/v1/conversations/" + conv.id + "/files"]: () => ({ files: LISTED, usage }),
    ["GET /api/v1/files/" + REPORT]: () => ({ ...LISTED[0], versions: [], preview: { text: "# Report", truncated: false } }),
  });
  const got = [];
  let running = false, answer = { ok: true, message: "report.md is attached to the next message." };
  const panel = createFilesPanel({ api, conversationId: conv.id, running: () => running, onAttach: (file) => { got.push(file); return answer; } });
  document.body.append(panel.node);
  await settle();
  buttons(panel.node, "report.md")[0].click();
  await settle();
  const attach = buttons(panel.node, "Attach to the next message")[0];
  attach.focus();
  attach.click();
  assert.deepEqual(got, [LISTED[0]], "the File of the list: no versions, no preview");
  assert.equal(byClass(panel.node, "files-status")[0].textContent, "report.md is attached to the next message.");
  assert.equal(buttons(panel.node, "Attach to the next message")[0], attach, "the same button");
  assert.equal(document.activeElement, attach);

  answer = { ok: false, message: "report.md is already attached." };
  attach.click();
  assert.equal(byClass(panel.node, "files-status")[0].textContent, "report.md is already attached.");
  assert.match(byClass(panel.node, "files-status")[0].getAttribute("class"), /err/);

  running = true;
  await panel.refresh();
  assert.equal(attach.disabled, true, "while the turn runs nothing is attached (7.7)");
  panel.node.remove();

  const plain = createFilesPanel({ api, conversationId: conv.id });
  await settle();
  buttons(plain.node, "report.md")[0].click();
  await settle();
  assert.equal(buttons(plain.node, "Attach to the next message").length, 0, "a panel without a composer offers none");
});

test("chat: a report of an earlier turn is given to a team, from the Files panel", async (t) => {
  const log = [];
  globalThis.fetch = fakeFetch({
    "GET /api/v1/conversations": () => ({ conversations: [{ ...conv, running: false }], more: false }),
    ["GET /api/v1/conversations/" + conv.id]: () => ({ conversation: conv, turns: [], active_turn: null }),
    ["GET /api/v1/conversations/" + conv.id + "/files"]: () => ({ files: LISTED, usage }),
    ["GET /api/v1/files/" + REPORT]: () => ({ ...LISTED[0], versions: [], preview: { text: "# Report", truncated: false } }),
    ["POST /api/v1/conversations/" + conv.id + "/turns"]: () => ({ status: 202, body: { turn_id: SID, events: "/api/v1/turns/" + SID + "/events" } }),
  }, log);
  const es = fakeEventSource();
  const store = state.createStore({ me: { user: { id: "alice", is_admin: false } }, catalogue: catalogue() });
  const chat = createChat({ store, sidebar: createSidebar(), setConnection() {}, setBanner() {}, refreshCatalogue() {} },
    { EventSource: es.Source, requestFrame: (fn) => fn(), clientId: () => "client-1", now: () => 1797976800, getTurn: async () => ({ status: "running" }), load: real });
  document.body.append(chat.node);
  t.after(() => { chat.close(); chat.node.remove(); });
  await chat.open(conv.id);

  buttons(byClass(chat.node, "chat-head")[0], "Files")[0].click();
  await settle();
  const side = byClass(chat.node, "chat-side")[0];
  buttons(side, "report.md")[0].click();
  await settle();
  buttons(side, "Attach to the next message")[0].click();
  const chips = byClass(byClass(chat.node, "composer")[0], "comp-chip");
  assert.deepEqual(chips.map((c) => c.getAttribute("data-file-id")), [REPORT]);

  const composer = byClass(chat.node, "composer")[0];
  const details = byClass(composer, "comp-team")[0];
  details.open = true;
  const team = radioOf(composer, "review-panel");
  team.checked = true; team.dispatch("change");
  await settle();
  const box = byTag(composer, "textarea")[0];
  box.value = "Review report.md."; box.dispatch("input");
  buttons(composer, "Send")[0].click();
  await settle();
  const posted = log.filter((c) => c.method === "POST" && c.path === "/api/v1/conversations/" + conv.id + "/turns");
  assert.equal(posted.length, 1);
  assert.deepEqual(posted[0].body.attachments, [REPORT], "the request the page could not make before");
  assert.deepEqual(posted[0].body.swarm, { team: "review-panel" });
  assert.equal(log.filter((c) => c.method === "POST" && c.path.endsWith("/files")).length, 0);
  // the chip of the message that was sent names the file
  assert.match(shownText(byClass(chat.node, "transcript")[0]), /report\.md/);
  // and the team control gave its room back to the transcript and the map
  assert.equal(details.open, false, "the control closes when the message is sent");
});

/* ---------- 2: the team control and the room it takes ---------- */

test("the team control: the planned shape stands beside the list, and the control closes when the message is sent", async () => {
  const { c, sent } = composerWith();
  const details = byClass(c.node, "comp-team")[0];
  const body = byClass(details, "comp-team-b")[0];
  const main = byClass(body, "team-main")[0], shape = byClass(body, "team-shape")[0];
  assert.deepEqual([...body.children], [main, shape], "two parts: what is chosen, and the picture of it");
  assert.ok(byClass(main, "team-list").length === 1 && byClass(main, "team-facts").length === 1 && byClass(main, "team-goal").length === 1);

  details.open = true;
  const team = radioOf(c.node, "review-panel");
  team.checked = true; team.dispatch("change");
  await settle();
  assert.equal(shape.hidden, false);
  const picture = byClass(shape, "amap-svg")[0];
  assert.match(picture.getAttribute("class"), /is-planned/);
  // a planned box holds three lines and is as high as they are: lower than a run's box
  const rects = byClass(picture, "gn-box").map((r) => Number(r.getAttribute("height")));
  assert.ok(rects.length === 4 && rects.every((h) => h === 76), "root and three reviewers, each 76 high: " + rects);
  const texts = byClass(picture, "gn-act").map((n) => Number(n.getAttribute("y")));
  assert.ok(texts.every((y) => y < 76), "the last line of a planned box is inside it");

  const box = byTag(c.node, "textarea")[0];
  box.value = "Review the note."; box.dispatch("input");
  buttons(c.node, "Send")[0].click();
  await settle();
  assert.deepEqual(sent.map((s) => s.swarm), [{ team: "review-panel" }]);
  assert.equal(details.open, false);
  assert.equal(c.swarm(), null);

  // and when another conversation is opened
  details.open = true;
  c.clear();
  assert.equal(details.open, false);
  c.node.remove();
});

/* ---------- 4: the line of a team's frame ---------- */

/* two workers of the root, then a team of two: the members stand in the second row, under a frame */
function mixedGraph() {
  const node = (id, more = {}) => ({ id, role: "worker", parent: "root", swarm: null, ...more });
  const edges = [];
  for (const id of ["w1", "w2", "m1", "m2"]) {
    edges.push({ id: "d:" + id, from: "root", to: id, kind: "delegate", state: "done", data_class: null });
    edges.push({ id: "r:" + id, from: id, to: "root", kind: "result", state: "done", data_class: null });
  }
  edges.push({ id: "h:m1>m2", from: "m1", to: "m2", kind: "handoff", state: "done", data_class: null });
  return {
    order: ["root", "w1", "w2", "m1", "m2"],
    nodes: { root: node("root", { role: "root", parent: null }), w1: node("w1"), w2: node("w2"), m1: node("m1", { swarm: "s1" }), m2: node("m2", { swarm: "s1" }) },
    swarms: { s1: { id: "s1" } }, edges,
  };
}

/* the parts of an edge that run along the head of a frame: horizontal, inside the strip above its members */
function runsInHead(layout, head) {
  const found = [];
  for (const g of layout.groups) {
    for (const edge of layout.edges) {
      for (let i = 1; i < edge.points.length; i++) {
        const [x1, y1] = edge.points[i - 1], [x2, y2] = edge.points[i];
        if (y1 !== y2 || x1 === x2) continue;
        const inStrip = y1 >= g.y && y1 <= g.y + head;
        const overlaps = Math.max(x1, x2) > g.x && Math.min(x1, x2) < g.x + g.w;
        if (inStrip && overlaps) found.push(edge.id + " at y " + y1);
      }
    }
  }
  return found;
}

test("graph: no edge runs along the head of a team's frame, where its label is", async () => {
  const layout = G.layoutTree(mixedGraph(), { nodeW: 220, nodeH: 114, gapX: 28, gapY: 40 });
  assert.equal(layout.groups.length, 1);
  const g = layout.groups[0];
  const head = layout.nodes.m1.y - g.y;
  assert.equal(head, 24, "the strip the label stands in");
  assert.ok(layout.nodes.m1.y > layout.nodes.w1.y, "the team is in a later row than the two workers");
  assert.deepEqual(runsInHead(layout, head), []);
  // the run of a delegate edge into a member lies over the frame, and the edge still ends on the member's top
  const edge = layout.edges.find((x) => x.id === "d:m2").points;
  const flat = edge.filter((p, i) => i > 0 && edge[i - 1][1] === p[1]).map((p) => p[1]);
  assert.ok(flat.every((y) => y < g.y), "every horizontal run is above the frame: " + flat);
  assert.deepEqual(edge[edge.length - 1], [layout.nodes.m2.x + 110, layout.nodes.m2.y]);
  // a team right under the root, and a team of two rows: the same holds
  for (const spec of ["review-panel", "draft-and-critique"]) {
    const entry = catalogue().swarms.find((s) => s.name === spec);
    if (!entry) continue;
    const planned = G.layoutTree(G.fromSpec(entry, { items: [] }));
    assert.deepEqual(runsInHead(planned, 24), [], spec);
  }
  const big = mixedGraph();
  for (const id of ["m3", "m4", "m5", "m6"]) {
    big.order.push(id);
    big.nodes[id] = { id, role: "worker", parent: "root", swarm: "s1" };
    big.edges.push({ id: "d:" + id, from: "root", to: id, kind: "delegate", state: "done", data_class: null });
  }
  assert.deepEqual(runsInHead(G.layoutTree(big), 24), []);
});

test("agent map: the line of a frame is drawn over the edges, with a rim that keeps it readable", async () => {
  const view = createAgentMap();
  view.render(swarm.reduce((g, e) => G.reduceGraph(g, e), G.newGraph()));
  const picture = byClass(view.node, "amap-svg")[0];
  const layers = [...picture.children].map((n) => n.getAttribute("class"));
  assert.deepEqual(layers, ["amap-groups", "amap-edges", "amap-labels", "amap-nodes"]);
  const label = byClass(picture, "gg-label")[0];
  assert.equal(label.parentNode.getAttribute("class"), "amap-labels");
  assert.equal(label.textContent, "review-panel · panel · round 1 · 3 of 3 done · approve (majority)");
  assert.equal(byClass(byClass(picture, "amap-groups")[0], "gg-label").length, 0, "not under the edges");
});

/* ---------- 5: what a queued agent waits for ---------- */

test("a queued member counts down: each run that ends before it is one fewer ahead", () => {
  const seqOf = (pred) => swarm.find(pred).seq;
  const r1 = "r_c000000000000001", r2 = "r_c000000000000002", r3 = "r_c000000000000003";
  const lives = {}, graphs = {};
  let live = R.newLive(), graph = G.newGraph();
  for (const e of swarm) {
    live = deepFreeze(R.reduceLive(live, deepFreeze(e)));
    graph = deepFreeze(G.reduceGraph(graph, e));
    lives[e.seq] = live; graphs[e.seq] = graph;
  }
  const queued = seqOf((e) => e.type === "run.waiting" && e.run_id === r3);
  assert.equal(lives[queued].waiting[r3].position, 2);
  assert.equal(graphs[queued].nodes[r3].waiting.position, 2);

  const firstDone = seqOf((e) => e.type === "run.completed" && e.run_id === r1);
  assert.deepEqual(lives[firstDone].waiting[r3], { waiting_for: "worker_slot", model: "coder", position: 1, wait_ms: null });
  assert.deepEqual(graphs[firstDone].nodes[r3].waiting, { waiting_for: "worker_slot", model: "coder", position: 1, wait_ms: null });
  assert.equal(lives[firstDone].waiting[r2].position, 0);
  assert.equal(W.waitingText(lives[firstDone].waiting[r3]), "waiting for a free worker slot on coder (1 ahead)");
  assert.equal(W.waitingText(lives[firstDone].waiting[r2]), "waiting for a free worker slot on coder", "next: nobody ahead");
  assert.match(G.describe(graphs[firstDone].nodes[r3]), /waiting for a free worker slot on coder \(1 ahead\)/);
  assert.equal(graphs[firstDone].nodes[r3].state, "queued");

  // reviewer#2 works, reviewer#1 is done: one run is ahead of reviewer#3, and the map says one
  const secondWorks = seqOf((e) => e.type === "step.started" && e.run_id === r2);
  assert.equal(graphs[secondWorks].nodes[r1].state, "done");
  assert.equal(graphs[secondWorks].nodes[r2].state, "thinking");
  const view = createAgentMap();
  view.render(graphs[secondWorks]);
  const item = byAttr(byClass(view.node, "amap-tree")[0], "data-run-id", r3)[0];
  assert.match(byClass(item, "gt-text")[0].textContent, /waiting for a free worker slot on coder \(1 ahead\)/);

  const secondDone = seqOf((e) => e.type === "run.completed" && e.run_id === r2);
  const still = lives[secondDone].waiting[r3];
  if (still) assert.equal(still.position, 0);
  // the same after a reload in the middle of the turn: the stream is replayed, and gives the same numbers
  const again = swarm.slice(0, secondWorks).reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
  assert.deepEqual(again.nodes[r3].waiting, graphs[secondWorks].nodes[r3].waiting);
});

test("a run that waits for a place in the turn moves up when any worker ends; one that waits for its model, when one on that model does", () => {
  const base = (seq, type, body) => ({ seq, ts: 1797980000 + seq, turn_id: "t_d0000000000000dd", type, ...body });
  const started = (seq, id, model) => base(seq, "run.started", { run_id: id, parent_run_id: "r_root", role: "worker", model, task_type: "review", goal: null, delegate_call_id: null });
  const done = (seq, id) => base(seq, "run.completed", { run_id: id, status: "completed", reason: null, steps: 1, usage: {}, cost_usd: 0, model_answered: null, fallback: false });
  const wait = (seq, id, model, position) => base(seq, "run.waiting", { run_id: id, waiting_for: "worker_slot", model, position, wait_ms: null });
  const play = (events) => {
    let live = R.newLive(), graph = G.newGraph();
    for (const e of events) { live = R.reduceLive(live, e); graph = G.reduceGraph(graph, e); }
    return { live, graph };
  };
  const head = [base(1, "turn.started", { mode: "orchestrator", model: "frontier", limits: {} }),
    base(2, "run.started", { run_id: "r_root", parent_run_id: null, role: "root", model: "frontier", task_type: null, goal: null, delegate_call_id: null })];

  // the turn runs two workers at once, on two models; the third waits for the turn: both are ahead of it
  const turnWait = [...head, started(3, "r_a", "coder"), started(4, "r_b", "coder-fast"), started(5, "r_c", "coder"), wait(6, "r_c", "coder", 2)];
  let at = play([...turnWait, done(7, "r_b")]);
  assert.equal(at.live.waiting.r_c.position, 1, "a worker on another model ended: one fewer in the turn");
  assert.equal(at.graph.nodes.r_c.waiting.position, 1);
  at = play([...turnWait, done(7, "r_b"), done(8, "r_a")]);
  assert.equal(at.live.waiting.r_c.position, 0);
  assert.equal(at.graph.nodes.r_c.waiting.position, 0);

  // the third waits for its one-slot model, behind the one worker on it: the other model's worker is not ahead
  const modelWait = [...head, started(3, "r_a", "coder"), started(4, "r_b", "coder-fast"), started(5, "r_c", "coder"), wait(6, "r_c", "coder", 1)];
  at = play([...modelWait, done(7, "r_b")]);
  assert.equal(at.live.waiting.r_c.position, 1, "it does not wait for coder-fast");
  assert.equal(at.graph.nodes.r_c.waiting.position, 1);
  at = play([...modelWait, done(7, "r_a")]);
  assert.equal(at.live.waiting.r_c.position, 0);
  assert.equal(at.graph.nodes.r_c.waiting.position, 0);

  // the root ending, a run ending twice, a count that is no count: nothing goes below zero or breaks
  at = play([...modelWait, done(7, "r_a"), done(8, "r_a"), done(9, "r_root")]);
  assert.equal(at.live.waiting.r_c.position, 0);
  at = play([...head, started(3, "r_a", "coder"), started(4, "r_c", "coder"), wait(5, "r_c", "coder", null), done(6, "r_a")]);
  assert.equal(at.live.waiting.r_c.position, null);
  assert.equal(at.graph.nodes.r_c.waiting.position, null);
  // a wait for the model's slot or a retry is another count, and stays what the event said
  at = play([...head, started(3, "r_a", "coder"), started(4, "r_c", "coder"),
    base(5, "run.waiting", { run_id: "r_c", waiting_for: "model_slot", model: "coder", position: 2, wait_ms: null }), done(6, "r_a")]);
  assert.equal(at.live.waiting.r_c.position, 2);
  assert.equal(at.graph.nodes.r_c.waiting.position, 2);
  // a `live` that was made by hand, without the reducer's own part
  const bare = R.reduceLive({ ...R.newLive(), queue: undefined }, wait(1, "r_c", "coder", 1));
  assert.equal(bare.waiting.r_c.position, 1);
});

test("agent map: a frame and the picture are as wide as the frame's line, which is never cut at its end", () => {
  const right = (label) => Number(label.getAttribute("x")) + Array.from(label.textContent).length * 6.6;     // 10 px mono, .06em apart
  const start = { ...swarm.find((e) => e.type === "swarm.started") };
  const upTo = swarm.findIndex((e) => e.type === "run.started" && e.role === "worker") + 1;
  const name = "my.a-name-of-24-characters-x";
  for (const events of [swarm.slice(0, upTo), swarm]) {
    const view = createAgentMap();
    const graph = events.map((e) => (e.type === start.type ? { ...e, name } : e)).reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
    view.render(graph);
    const label = byClass(view.node, "gg-label")[0], frame = byClass(view.node, "gg-box")[0], picture = byClass(view.node, "amap-svg")[0];
    assert.equal(label.textContent, G.swarmText(Object.values(graph.swarms)[0]), "all of the line");
    assert.ok(right(label) <= Number(frame.getAttribute("x")) + Number(frame.getAttribute("width")), "inside its frame");
    assert.ok(right(label) <= Number(picture.getAttribute("width")), "inside the picture");
  }
  // a line that grows moves no box
  const one = swarm.slice(0, upTo).reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
  const id = Object.keys(one.swarms)[0];
  const said = { ...one, swarms: { [id]: { ...one.swarms[id], verdict: "approve", failed: 1, name: "x".repeat(300) } } };
  assert.deepEqual(G.layoutTree(said).nodes, G.layoutTree(one).nodes);
  assert.match(G.frameText(said.swarms[id]), /^x+…x{6} · .* · approve$/, "only a long name is cut");
});
