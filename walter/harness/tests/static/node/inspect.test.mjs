/* The agent map, the timeline and the inspector panel against the stand-in DOM (section 16.3, front end):
   the pictures, not only the data. */

import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import path from "node:path";
import { load, wire } from "./common.mjs";
import { SVG_NS, byAttr, byClass, byTag, fakeFetch, findAll, install, settle, shownText, writes } from "./fakedom.mjs";

install();
const G = await load("graph.js");
const api = await load("api.js");
const { createAgentMap } = await load("views/agentmap.js");
const { createTimeline } = await load("views/timeline.js");
const { createInspector } = await load("views/inspector.js");
const state = await load("state.js");

const single = wire("turn-single");
const orch = wire("turn-orchestrator");
const swarm = wire("turn-swarm");
const final = (events) => events.reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
const usage = (p, c) => ({ prompt_tokens: p, completion_tokens: c, cached_tokens: 0, reasoning_tokens: 0 });
const classOf = (node) => node.getAttribute("class") || "";
const box = (view, id) => byAttr(byClass(view.node, "amap-svg")[0], "data-run-id", id)[0];
const item = (view, id) => byAttr(byClass(view.node, "amap-tree")[0], "data-run-id", id)[0];
const texts = (node, cls) => byClass(node, cls).map((n) => n.textContent);

const ROOT = "r_d000000000000000";
const W = (n) => "r_d00000000000000" + n;
const SWARM = "s_d000000000000001";

/* A stream written by hand: every event gets the next seq and a ts one second later. */
function script(turnId = "t_d0000000000000dd") {
  const events = [];
  let ts = 1797980000, message = 0;
  const push = (type, body = {}) => { ts += 1; events.push({ seq: events.length + 1, ts, turn_id: turnId, type, ...body }); };
  const s = {
    events,
    push,
    turn(mode = "orchestrator", more = {}) { push("turn.started", { mode, model: "coder", limits: { steps: 12, turn_cost_usd: 1.0, turn_wall_s: 900, delegations: 8 }, ...more }); },
    run(id, more = {}) { push("run.started", { run_id: id, parent_run_id: null, role: "root", model: "coder", task_type: null, goal: null, delegate_call_id: null, ...more }); },
    worker(id, call, more = {}) { s.run(id, { parent_run_id: ROOT, role: "worker", task_type: "review", goal: "do the work", delegate_call_id: call, max_steps: 12, ...more }); },
    call(run, step, { model = "coder", cost = 0.01 } = {}) {
      message += 1;
      const id = "m_" + String(message).padStart(16, "0");
      push("step.started", { run_id: run, step });
      push("model.info", { run_id: run, message_id: id, requested: model, answered: model, fallback: false });
      push("message.completed", {
        run_id: run, message_id: id, role: "assistant", text: "x", reasoning: "", tool_calls: [], finish_reason: "stop", usage: usage(100, 20), cost_usd: cost,
        model, fallback_from: null, synthetic: false, replay: false, timing: { queue_ms: 0, ttft_ms: 100, duration_ms: 500, attempts: 1, completion_tps: 50.0 },
      });
    },
    tool(run, id, name, more = {}) { push("tool.started", { run_id: run, tool_call_id: id, call_id: "c" + id, name, server: null, arguments: "{}", decision: "run", ...more }); },
    toolDone(run, id, more = {}) {
      push("tool.completed", { run_id: run, tool_call_id: id, status: "ok", preview: "", result_chars: 0, truncated: false, data_class: null, duration_ms: 1, error: null, child_run_id: null, ...more });
    },
    done(run, steps, more = {}) {
      push("run.completed", { run_id: run, status: "completed", reason: null, steps, usage: usage(100 * steps, 20 * steps), cost_usd: 0.01 * steps, model_answered: "coder", fallback: false, ...more });
    },
    end(status = "completed") { push("turn.completed", { status, reason: null, usage: usage(0, 0), cost_usd: 0, cost_known: true, fallback: false, duration_ms: 1, taint: [] }); },
  };
  return s;
}

/* A draft-and-critique swarm of two rounds: the critic rejects, the author revises, the critic approves. */
function refineStream() {
  const s = script();
  s.turn("swarm", { trace_id: "0123456789abcdef0123456789abcdef" });
  s.run(ROOT);
  s.push("step.started", { run_id: ROOT, step: 1 });
  s.tool(ROOT, "k_d000000000000001", "swarm");
  s.push("swarm.started", { swarm_id: SWARM, run_id: ROOT, tool_call_id: "k_d000000000000001", name: "draft-and-critique", pattern: "refine",
                            members: [{ name: "author", role: "code", count: 1 }, { name: "critic", role: "review", count: 1 }], rounds_max: 2, runs_max: 5 });
  const member = (id, name, round, after) => {
    s.worker(id, "k_d000000000000001", { swarm_id: SWARM, member: name, round, after });
    s.push("run.tools", { run_id: id, offered: [], withheld: [] });
    s.call(id, 1);
    s.done(id, 1);
  };
  member(W(1), "author", 1, []);
  member(W(2), "critic", 1, [W(1)]);
  member(W(3), "author", 1, [W(2)]);
  member(W(4), "critic", 2, [W(3)]);
  s.push("swarm.completed", {
    swarm_id: SWARM, run_id: ROOT, status: "completed", stop_reason: "approved", rounds: 2, runs: 4, verdict: "approve",
    tally: { approve: 1, reject: 1, abstain: 0, voters: [{ member: "critic", verdict: "reject", classes: [] }, { member: "critic", verdict: "approve", classes: [] }] },
    usage: usage(400, 80), cost_usd: 0.04, duration_ms: 1,
  });
  s.toolDone(ROOT, "k_d000000000000001");
  s.call(ROOT, 2);
  s.done(ROOT, 2);
  s.end();
  return s.events;
}

function manyWorkers(n) {
  const s = script();
  s.turn();
  s.run(ROOT);
  for (let i = 1; i <= n; i++) s.worker("r_e" + String(i).padStart(15, "0"), null);
  return s.events;
}

/* every element of a drawing was made by the SVG factory: its namespace, and nothing that loads, links or styles */
function assertDrawing(svgNode) {
  const TAGS = new Set(["svg", "g", "path", "rect", "circle", "line", "polyline", "polygon", "text", "tspan", "title", "desc"]);
  const ATTR = /^(?:viewBox|preserveAspectRatio|x|y|x1|y1|x2|y2|cx|cy|r|rx|ry|width|height|d|points|transform|dx|dy|text-anchor|role|tabindex|focusable|id|class|(?:aria|data)-[a-z0-9-]+)$/;
  for (const n of [svgNode, ...findAll(svgNode, () => true)]) {
    assert.equal(n.namespaceURI, SVG_NS, n.tagName);
    assert.ok(TAGS.has(n.tagName), n.tagName);
    for (const name of n.attributes.keys()) assert.match(name, ATTR);
  }
}

/* every number of a drawing's geometry is finite and of a size a layout would give */
function assertGeometry(svgNode) {
  for (const n of [svgNode, ...findAll(svgNode, () => true)]) {
    for (const name of ["x", "y", "width", "height", "dx"]) {
      if (!n.hasAttribute(name)) continue;
      const v = Number(n.getAttribute(name));
      assert.ok(Number.isFinite(v) && v >= 0 && v < 20000, n.tagName + " " + name + "=" + n.getAttribute(name));
    }
    for (const name of ["points", "viewBox", "transform"]) {
      if (n.hasAttribute(name)) assert.match(n.getAttribute(name), /^[a-z0-9 .,()-]*$/, name);
    }
  }
}

/* ---------- the agent map ---------- */

test("agent map: a top-down tree with a framed swarm, one box and one tree item per run", () => {
  const view = createAgentMap();
  const g = final(swarm);
  view.render(g);
  const picture = byClass(view.node, "amap-svg")[0];
  assert.equal(picture.getAttribute("aria-hidden"), "true", "the picture is not the interface");
  assertDrawing(picture);
  assertGeometry(picture);
  assert.deepEqual(byClass(picture, "gn").map((n) => n.getAttribute("data-run-id")), g.order);
  assert.equal(byClass(picture, "gg").length, 1);
  assert.equal(byClass(picture, "gg-label")[0].textContent, "review-panel · panel · round 1 · 3 of 3 done · approve (majority)");
  // delegation and result edges, each with an arrow head
  assert.equal(byAttr(picture, "data-kind", "delegate").length, 3);
  assert.equal(byAttr(picture, "data-kind", "result").length, 3);
  for (const edge of byClass(picture, "ge")) {
    assert.ok(byTag(edge, "polyline")[0].getAttribute("points").split(" ").length >= 2);
    assert.equal(byTag(edge, "polygon")[0].getAttribute("points").split(" ").length, 3);
  }
  // a box: member, model, steps, tokens, tokens per second of the last call, estimated cost, the worst class
  const b = box(view, "r_c000000000000001");
  assert.equal(byClass(b, "gn-name")[0].textContent, "reviewer#1");
  assert.equal(byClass(b, "gn-now")[0].textContent, "coder");
  assert.equal(byClass(b, "gn-struck")[0].textContent, "");
  assert.equal(byClass(b, "gn-tick").length, 12, "one tick per step it may take");
  assert.equal(findAll(b, (n) => classOf(n) === "gn-tick is-done").length, 2);
  assert.deepEqual(texts(b, "gn-stats"), ["1,320 in · 100 out", "73.2 tok/s · est. $0"]);
  assert.equal(byClass(b, "gn-chip")[0].textContent, "external");
  assert.match(classOf(byClass(b, "gn-chip")[0]), /gn-chip-external/);
  assert.equal(byTag(b, "title")[0].textContent, G.describe(g.nodes.r_c000000000000001));
  // state by a glyph and a class
  assert.equal(classOf(b), "gn gn-done");
  assert.equal(byClass(b, "gn-glyph")[0].textContent, "✓");
  // the tree list says the same, as text
  const tree = byClass(view.node, "amap-tree")[0];
  assert.equal(byAttr(tree, "role", "treeitem").length, 4);
  assert.equal(byClass(item(view, "r_c000000000000002"), "gt-text")[0].textContent, G.describe(g.nodes.r_c000000000000002));
  assert.equal(byClass(view.node, "amap-denied")[0].hidden, true);
});

test("agent map shows a goal with markup as text", () => {
  const hostile = '<img src=x onerror=alert(1)><script>alert(2)</script><a href="https://attacker.example/">x</a>';
  const s = script();
  s.turn();
  s.run(ROOT);
  s.tool(ROOT, "k_1", "delegate");
  s.worker(W(1), "k_1", { goal: hostile, member: "<b>bold</b>", model: "<svg onload=x>", task_type: "<i>t</i>" });
  s.push("step.started", { run_id: W(1), step: 1 });
  s.tool(W(1), "k_2", "<script>tool</script>");
  s.push("swarm.started", { swarm_id: "s_1", run_id: ROOT, tool_call_id: "k_1", name: "<u>team</u>", pattern: "panel", members: [], rounds_max: 1, runs_max: 1 });
  const view = createAgentMap();
  view.render(final(s.events), { selected: W(1) });
  const all = [view.node, ...findAll(view.node, () => true)];
  const tags = new Set(all.map((n) => n.tagName.toLowerCase()));
  for (const bad of ["img", "script", "a", "b", "i", "u", "iframe"]) assert.ok(!tags.has(bad), bad);
  for (const n of all) {
    for (const name of n.attributes.keys()) assert.ok(!/^on|href|src|style/.test(name), name);
  }
  assertDrawing(byClass(view.node, "amap-svg")[0]);
  // the text is there, as text: whole in the tree item and the title, clipped in the box
  const line = byClass(item(view, W(1)), "gt-text")[0];
  assert.ok(line.textContent.includes(hostile));
  assert.ok(line.textContent.includes("<b>bold</b>") && line.textContent.includes("<script>tool</script>"));
  assert.ok(line.childNodes.every((n) => n.nodeType === 3), "text nodes only");
  assert.ok(byTag(box(view, W(1)), "title")[0].textContent.includes(hostile));
  assert.equal(byClass(box(view, W(1)), "gn-name")[0].textContent, "<b>bold</b>");
  assert.equal(byClass(box(view, W(1)), "gn-act")[0].textContent, G.clip("running <script>tool</script>", 30));
  // a class is looked up in a table, never built from a value of an event
  for (const n of all) assert.ok(!/[<>"=]/.test(classOf(n)), classOf(n));
  assert.equal(box(view, W(1)).getAttribute("data-run-id"), W(1));
});

test("agent map ignores non-numeric and huge counts", () => {
  const s = script();
  s.turn();
  s.run(ROOT, { max_steps: 1e9 });
  s.tool(ROOT, "k_1", "swarm");
  s.push("swarm.started", { swarm_id: "s_1", run_id: ROOT, tool_call_id: "k_1", name: "t", pattern: "panel", members: [{ name: "v", role: "review", count: 1e9 }], rounds_max: 1e9, runs_max: 1e9 });
  s.push("swarm.progress", { swarm_id: "s_1", run_id: ROOT, round: "<b>", phase: "spawn", done: 1e12, total: "999999" });
  s.worker(W(1), "k_1", { swarm_id: "s_1", member: "v#1", max_steps: "12", round: 1e9 });
  s.worker(W(2), "k_1", { swarm_id: "s_1", member: "v#2", max_steps: 500, round: 1 });
  s.worker(W(3), "k_1", { swarm_id: "s_1", member: "v#3", max_steps: 12, round: 1 });
  s.push("run.waiting", { run_id: W(1), waiting_for: "worker_slot", model: "coder", position: 1e15, wait_ms: { a: 1 } });
  s.push("step.started", { run_id: W(3), step: 1e9 });
  s.push("step.started", { run_id: W(2), step: 3 });
  const view = createAgentMap();
  view.render(final(s.events));
  const picture = byClass(view.node, "amap-svg")[0];
  assertGeometry(picture);
  assert.equal(byClass(box(view, ROOT), "gn-tick").length, 0, "a billion steps draw no tick");
  assert.equal(byClass(box(view, W(1)), "gn-tick").length, 0, "a count that is a string draws none");
  assert.equal(byClass(box(view, W(2)), "gn-tick").length, 0, "more ticks than a box holds draw none");
  assert.equal(byClass(box(view, W(3)), "gn-tick").length, 12);
  assert.equal(findAll(box(view, W(3)), (n) => classOf(n) === "gn-tick is-done").length, 0, "a step count that is no step is not shown");
  assert.equal(byClass(picture, "gg-label")[0].textContent, "t · panel", "no round and no total that was not a count");
  assert.equal(byClass(box(view, W(1)), "gn-act")[0].textContent, G.clip("waiting for a free worker slot on coder", 30));
  assert.equal(findAll(picture, () => true).length < 200, true, "the picture stays small");
  const [, , width, height] = picture.getAttribute("viewBox").split(" ").map(Number);
  assert.ok(width > 0 && width < 2000 && height > 0 && height < 2000);
});

test("agent map caps its nodes in the picture and in the tree", () => {
  const view = createAgentMap();
  view.render(final(manyWorkers(99)));
  const picture = byClass(view.node, "amap-svg")[0];
  assert.equal(byAttr(picture, "data-run-id").length, 63);
  const more = byClass(picture, "gn-more");
  assert.equal(more.length, 1);
  assert.equal(byClass(more[0], "gn-name")[0].textContent, "+37 more");
  const tree = byClass(view.node, "amap-tree")[0];
  assert.equal(byAttr(tree, "role", "treeitem").length, 64);
  assert.equal(byClass(tree, "gt-more")[0].textContent, "+37 more runs are not drawn");
  assertGeometry(picture);
});

test("a second render of the same graph writes nothing", () => {
  for (const events of [single, orch, swarm, refineStream()]) {
    const g = final(events);
    const again = JSON.parse(JSON.stringify(g));            // the same graph, another object
    const map = createAgentMap();
    map.render(g, { selected: g.order[0] });
    writes.reset();
    map.render(again, { selected: g.order[0] });
    map.render(g, { selected: g.order[0] });
    assert.equal(writes.count, 0, "the map wrote " + writes.count);

    const line = createTimeline();
    line.render(g, { now: null, width: 700 });
    writes.reset();
    line.render(again, { now: null, width: 700 });
    line.tick(g.turn.t1 + 5);
    assert.equal(writes.count, 0, "the timeline wrote " + writes.count);
  }
  // a planned graph too
  const entry = { name: "review-panel", pattern: "panel", members: [{ name: "reviewer", role: "review", count: 3, model: "coder" }] };
  const map = createAgentMap();
  map.render(G.fromSpec(entry), { planned: true });
  writes.reset();
  map.render(G.fromSpec(entry), { planned: true });
  assert.equal(writes.count, 0);
  // and one event later only what the event is about is written
  const live = createAgentMap();
  const cut = orch.slice(0, orch.findIndex((e) => e.type === "step.started" && e.run_id === "r_b000000000000001"));
  live.render(final(cut));
  writes.reset();
  live.render(final(orch.slice(0, cut.length + 1)));
  assert.ok(writes.count > 0 && writes.count < 20, "one node changed: " + writes.count);
});

test("the tree roles and arrow keys", () => {
  const chosen = [];
  const view = createAgentMap({ onSelect: (id) => chosen.push(id) });
  const g = final(orch);
  view.render(g);
  const tree = byClass(view.node, "amap-tree")[0];
  const [root, logs, research] = g.order;
  assert.equal(tree.tagName, "UL");
  assert.equal(tree.getAttribute("role"), "tree");
  assert.ok(tree.getAttribute("aria-label"));
  const items = byAttr(tree, "role", "treeitem");
  assert.deepEqual(items.map((n) => n.getAttribute("data-run-id")), g.order);
  assert.deepEqual(items.map((n) => n.getAttribute("aria-level")), ["1", "2", "2"]);
  assert.equal(item(view, root).getAttribute("aria-expanded"), "true");
  assert.equal(item(view, logs).getAttribute("aria-expanded"), null, "a leaf is neither open nor closed");
  const group = byAttr(item(view, root), "role", "group")[0];
  assert.deepEqual(group.children.map((n) => n.getAttribute("data-run-id")), [logs, research], "the workers are inside their parent's group");
  // one item is in the tab order: the roving tabindex
  const tabbable = () => items.filter((n) => n.getAttribute("tabindex") === "0").map((n) => n.getAttribute("data-run-id"));
  assert.deepEqual(tabbable(), [root]);
  assert.ok(items.every((n) => n.getAttribute("aria-selected") === "false"));

  const key = (k) => tree.dispatch("keydown", { key: k });
  assert.equal(key("ArrowDown").defaultPrevented, true);
  assert.deepEqual(tabbable(), [logs]);
  assert.equal(document.activeElement, item(view, logs), "focus follows the arrow keys");
  key("ArrowDown");
  assert.deepEqual(tabbable(), [research]);
  key("ArrowDown");
  assert.deepEqual(tabbable(), [research], "the last item stays");
  key("ArrowUp");
  assert.deepEqual(tabbable(), [logs]);
  key("ArrowLeft");
  assert.deepEqual(tabbable(), [root], "left goes to the parent");
  key("ArrowLeft");
  assert.equal(item(view, root).getAttribute("aria-expanded"), "false", "left on an open item closes it");
  assert.equal(group.hidden, true);
  key("ArrowDown");
  assert.deepEqual(tabbable(), [root], "what is closed cannot be reached");
  key("ArrowRight");
  assert.equal(item(view, root).getAttribute("aria-expanded"), "true");
  assert.equal(group.hidden, false);
  key("ArrowRight");
  assert.deepEqual(tabbable(), [logs], "right on an open item goes to its first child");
  key("End");
  assert.deepEqual(tabbable(), [research]);
  key("Home");
  assert.deepEqual(tabbable(), [root]);
  assert.equal(key("a").defaultPrevented, undefined, "other keys are left alone");
  assert.deepEqual(chosen, [], "moving selects nothing");

  key("End");
  key("Enter");
  assert.deepEqual(chosen, [research], "Enter selects");
  assert.equal(item(view, research).getAttribute("aria-selected"), "true");
  assert.match(classOf(item(view, research)), /is-selected/);
  assert.match(classOf(box(view, research)), /is-selected/);
  key("Home");
  key(" ");
  assert.deepEqual(chosen, [research, root]);
  // a click on a row or on a box selects as well; a render from outside sets the selection without a callback
  byClass(item(view, logs), "gt-row")[0].click();
  box(view, research).dispatch("click");
  assert.deepEqual(chosen, [research, root, logs, research]);
  view.render(g, { selected: logs });
  assert.equal(item(view, logs).getAttribute("aria-selected"), "true");
  assert.equal(item(view, research).getAttribute("aria-selected"), "false");
  assert.equal(chosen.length, 4);
});

test("agent map draws a handoff edge", () => {
  const view = createAgentMap();
  const g = final(refineStream());
  view.render(g);
  const picture = byClass(view.node, "amap-svg")[0];
  const handoff = byAttr(picture, "data-kind", "handoff");
  assert.equal(handoff.length, 3, "author -> critic -> author -> critic");
  for (const edge of handoff) {
    assert.match(classOf(edge), /^ge ge-handoff is-done$/);
    const points = byTag(edge, "polyline")[0].getAttribute("points").split(" ");
    assert.ok(points.length >= 2);
    assert.equal(byTag(edge, "polygon")[0].getAttribute("points").split(" ").length, 3, "an arrow head");
  }
  assert.deepEqual(handoff.map((edge) => byTag(edge, "title")[0].textContent),
    ["author hands its report to critic", "critic hands its report to author", "author hands its report to critic"]);
  // the first one runs from the right edge of the draft's box to the left edge of the critic's
  const layout = G.layoutTree(g, { nodeW: 220, nodeH: 114, gapX: 28, gapY: 40 });
  const a = layout.nodes[W(1)], b = layout.nodes[W(2)];
  assert.equal(byTag(handoff[0], "polyline")[0].getAttribute("points"), (a.x + a.w) + "," + (a.y + a.h / 2) + " " + b.x + "," + (b.y + b.h / 2));
  // delegation edges are another kind, with another class
  assert.equal(byAttr(picture, "data-kind", "delegate").length, 4);
  assert.ok(byAttr(picture, "data-kind", "delegate").every((edge) => /ge-delegate/.test(classOf(edge))));
  // the members sit inside the frame of their swarm, which says pattern, round and how many are done
  assert.equal(byClass(picture, "gg-label")[0].textContent, "draft-and-critique · draft and critique · round 2 · 4 of 5 done · approve");
});

test("agent map draws a denied delegation as a stub and says so", () => {
  const s = script();
  s.turn();
  s.run(ROOT);
  s.tool(ROOT, "k_1", "delegate", { decision: "deny" });
  s.toolDone(ROOT, "k_1", { status: "denied" });
  const view = createAgentMap();
  view.render(final(s.events));
  const edge = byClass(view.node, "ge")[0];
  assert.match(classOf(edge), /is-denied/);
  assert.equal(byClass(edge, "ge-cross")[0].textContent, "✕");
  assert.equal(byTag(edge, "polygon")[0].hasAttribute("points"), false, "no arrow: it leads nowhere");
  assert.equal(byClass(view.node, "amap-denied")[0].textContent, "1 delegation was denied.");
  assert.equal(byAttr(view.node, "role", "treeitem").length, 1, "and no node");
});

test("agent map strikes through the wanted model after a fallback and says why", () => {
  const s = script();
  s.turn();
  s.run(ROOT);
  s.worker(W(1), null, { task_type: "research", model: "coder", selection: { requested: "coder-fast", chosen: "coder", reason: "fallback_down",
    candidates: [{ model: "coder-fast", verdict: "skipped", why: "breaker_open" }, { model: "coder", verdict: "chosen", why: "ok" }] } });
  s.worker(W(2), null, { task_type: "research", model: "coder", selection: { requested: "coder-fast", chosen: "coder", reason: "spill_busy", candidates: [] } });
  s.worker(W(3), null, { task_type: "research", model: "coder-fast", selection: { requested: "coder-fast", chosen: "coder-fast", reason: "first_choice", candidates: [] } });
  s.worker(W(4), null, { model: "coder-fast", selection: { requested: "coder-fast", chosen: "coder-fast", reason: "first_choice", candidates: [] } });
  s.push("step.started", { run_id: W(4), step: 1 });
  s.push("model.failover", { run_id: W(4), from: "coder-fast", to: "coder", reason: "not_answering", selection: { requested: "coder-fast", chosen: "coder", reason: "failover", candidates: [] } });
  const view = createAgentMap();
  const g = final(s.events);
  view.render(g);
  const struck = (id) => byClass(box(view, id), "gn-struck")[0];
  const now = (id) => byClass(box(view, id), "gn-now")[0];
  const why = (id) => byClass(box(view, id), "gn-reason")[0].textContent;
  // a fallback: the model that was wanted, struck through, then the one that runs, and the reason in words below
  assert.equal(struck(W(1)).textContent, "coder-fast");
  assert.equal(struck(W(1)).tagName, "tspan");
  assert.equal(classOf(struck(W(1))), "gn-struck", "the class that strikes it through (inspect.css)");
  assert.equal(now(W(1)).textContent, "coder");
  assert.equal(why(W(1)), "coder-fast is not answering");
  assert.equal(struck(W(1)).parentNode, now(W(1)).parentNode, "on one line");
  assert.ok(Number(byClass(box(view, W(1)), "gn-reason")[0].getAttribute("y")) > Number(struck(W(1)).parentNode.getAttribute("y")), "the reason is below it");
  // a spill and a failover read the same way, each with its own reason
  assert.deepEqual([struck(W(2)).textContent, now(W(2)).textContent, why(W(2))], ["coder-fast", "coder", "coder-fast was busy"]);
  assert.deepEqual([struck(W(4)).textContent, now(W(4)).textContent, why(W(4))], ["coder-fast", "coder", "coder-fast is not answering"]);
  // a run on the model it asked for strikes nothing
  assert.deepEqual([struck(W(3)).textContent, now(W(3)).textContent, why(W(3))], ["", "coder-fast", ""]);
  assert.equal(now(W(3)).hasAttribute("dx"), false);
  // the tree item says it in one sentence
  assert.match(byClass(item(view, W(1)), "gt-text")[0].textContent, /^research on coder \(coder-fast is not answering\): /);
  // after it has ended: "ran on coder (coder-fast is not answering)"
  s.done(W(1), 1);
  view.render(final(s.events));
  assert.match(byClass(item(view, W(1)), "gt-text")[0].textContent, /^research, ran on coder \(coder-fast is not answering\): done/);
  assert.equal(struck(W(1)).textContent, "coder-fast", "and the box still shows both");
});

test("agent map shows a queued node with what it waits for", () => {
  const cut = swarm.slice(0, swarm.findIndex((e) => e.type === "run.tools" && e.run_id === "r_c000000000000001") + 1);
  const view = createAgentMap();
  const g = final(cut);
  view.render(g);
  const second = box(view, "r_c000000000000002"), third = box(view, "r_c000000000000003");
  assert.equal(classOf(second), "gn gn-queued");
  assert.equal(byClass(second, "gn-glyph")[0].textContent, "…");
  assert.equal(byTag(second, "title")[0].textContent.includes("waiting for a free worker slot on coder (1 ahead)"), true);
  assert.equal(byClass(second, "gn-act")[0].textContent, G.clip("waiting for a free worker slot on coder (1 ahead)", 30));
  assert.match(byClass(item(view, "r_c000000000000002"), "gt-text")[0].textContent, /reviewer#2 \(review\) on coder: waiting for a free worker slot on coder \(1 ahead\)/);
  assert.match(byClass(item(view, "r_c000000000000003"), "gt-text")[0].textContent, /waiting for a free worker slot on coder \(2 ahead\)/);
  assert.equal(classOf(item(view, "r_c000000000000003")), "gt gt-queued");
  assert.equal(classOf(third), "gn gn-queued");
  assert.equal(byClass(box(view, "r_c000000000000001"), "gn-now")[0].textContent, "coder", "the model of each");
  assert.equal(byClass(third, "gn-chip")[0].textContent, "external", "and the class chip");
  // the frame counts: three planned, none done
  assert.equal(byClass(view.node, "gg-label")[0].textContent, "review-panel · panel · round 1 · 0 of 3 done");
  // a run that waits for its model, and one that tries again
  const s = script();
  s.turn();
  s.run(ROOT);
  s.push("step.started", { run_id: ROOT, step: 1 });
  s.push("run.waiting", { run_id: ROOT, waiting_for: "retry", model: "coder", position: 1, wait_ms: 21000 });
  const retry = createAgentMap();
  retry.render(final(s.events));
  assert.equal(classOf(box(retry, ROOT)), "gn gn-waiting");
  assert.equal(byClass(box(retry, ROOT), "gn-glyph")[0].textContent, "⧖");
  assert.match(byClass(item(retry, ROOT), "gt-text")[0].textContent, /coder is not answering; trying again in 21 s/);
});

test("agent map renders a planned team dashed", () => {
  const entry = { name: "draft-and-critique", origin: "index", pattern: "refine", rounds: 2, runs_max: 5,
                  members: [{ name: "author", role: "code", count: 1, model: "coder" }, { name: "critic", role: "review", count: 1, model: "coder-fast" }] };
  const view = createAgentMap();
  view.render(G.fromSpec(entry), { planned: true });
  const picture = byClass(view.node, "amap-svg")[0];
  assertDrawing(picture);
  assert.match(classOf(picture), /is-planned/);
  const boxes = byClass(picture, "gn");
  assert.equal(boxes.length, 6, "the root and the five planned runs");
  for (const b of boxes) {
    assert.equal(classOf(b), "gn gn-planned", "the class that draws the box dashed (inspect.css)");
    assert.equal(byClass(b, "gn-glyph")[0].textContent, "○");
    assert.equal(byClass(b, "gn-tick").length, 0);
    assert.deepEqual(texts(b, "gn-stats"), ["", ""], "nothing has run");
  }
  // no activity: the line under the model says the role, not what the run does
  assert.deepEqual(boxes.slice(1).map((b) => [byClass(b, "gn-name")[0].textContent, byClass(b, "gn-now")[0].textContent, byClass(b, "gn-act")[0].textContent]), [
    ["author", "coder", "code"], ["critic", "coder-fast", "review"], ["author", "coder", "code"], ["critic", "coder-fast", "review"], ["author", "coder", "code"]]);
  assert.equal(byAttr(picture, "data-kind", "handoff").length, 4, "the loop is visible before anything is sent");
  assert.ok(byClass(picture, "ge").every((edge) => /is-pending/.test(classOf(edge))));
  assert.equal(byClass(picture, "gg-label")[0].textContent, "draft-and-critique · draft and critique · 5 runs");
  assert.equal(byClass(view.node, "amap-status")[0].hidden, true, "a plan announces nothing");
  assert.equal(byClass(view.node, "amap-status")[0].textContent, "");
  // a panel and a pipeline do not look alike
  const panel = createAgentMap(), pipe = createAgentMap();
  panel.render(G.fromSpec({ name: "p", pattern: "panel", members: [{ name: "reviewer", role: "review", count: 3, model: "coder" }] }), { planned: true });
  pipe.render(G.fromSpec({ name: "q", pattern: "pipeline", members: [{ name: "a", role: "logs", count: 1 }, { name: "b", role: "security", count: 1 }, { name: "c", role: "summarise", count: 1 }] }), { planned: true });
  assert.equal(byAttr(panel.node, "data-kind", "handoff").length, 0);
  assert.equal(byAttr(pipe.node, "data-kind", "handoff").length, 2);
  // the style sheet draws a planned box dashed and strikes the wanted model through
  // (read here because the stand-in DOM lays nothing out)
});

test("agent map: one status line, at most one message every 2 seconds", () => {
  const view = createAgentMap();
  const status = byClass(view.node, "amap-status")[0];
  assert.equal(status.getAttribute("role"), "status");
  assert.equal(byAttr(view.node, "role", "status").length, 1);
  let g = G.newGraph();
  const feed = (events) => { for (const e of events) g = G.reduceGraph(g, e); view.render(g); };
  const at = (type, run) => orch.findIndex((e) => e.type === type && e.run_id === run) + 1;
  view.tick(100);
  feed(orch.slice(0, at("run.tools", "r_b000000000000000")));
  assert.equal(status.textContent, "", "a picture drawn for the first time announces nothing");
  feed(orch.slice(at("run.tools", "r_b000000000000000"), at("step.started", "r_b000000000000000")));
  assert.equal(status.textContent, "root: thinking");
  feed(orch.slice(at("step.started", "r_b000000000000000"), at("text.delta", "r_b000000000000000")));
  feed(orch.slice(at("text.delta", "r_b000000000000000"), at("tool.started", "r_b000000000000000")));
  assert.equal(status.textContent, "root: thinking", "less than 2 seconds later: not yet");
  view.tick(101.9);
  assert.equal(status.textContent, "root: thinking");
  view.tick(102);
  assert.equal(status.textContent, "root: waiting for its worker (and 1 more changes)", "the latest, and how many were passed over");
  const said = status.textContent;
  view.tick(110);
  assert.equal(status.textContent, said, "nothing new, nothing said");
  feed(orch.slice(at("tool.started", "r_b000000000000000"), at("run.completed", "r_b000000000000001")));
  assert.equal(status.textContent, "research: thinking (and 1 more changes)");
});

test("the style sheet draws what the classes say: dashed, struck through, and no drawing at phone width", () => {
  const css = readFileSync(path.join(path.dirname(process.env.HARNESS_INDEX), "css", "inspect.css"), "utf8");
  const rule = (selector) => {
    const at = css.indexOf("\n" + selector + " {");
    assert.ok(at >= 0, "no rule for " + selector);
    return css.slice(at, css.indexOf("}", at));
  };
  assert.match(rule(".gn-planned .gn-box"), /stroke-dasharray:/);
  assert.match(rule(".amap-svg.is-planned .gn-box"), /stroke-dasharray:/);
  assert.match(rule(".gn-struck"), /text-decoration: line-through/);
  assert.match(rule(".ge.is-pending .ge-line"), /stroke-dasharray:/);
  // a state has a line style of its own, not only a colour
  for (const state of ["queued", "waiting", "workers", "cancelled", "limit"]) assert.match(css, new RegExp("\\.gn-" + state + " \\.gn-box[^}]*stroke-dasharray"), state);
  for (const state of ["approval", "failed"]) assert.match(css, new RegExp("\\.gn-" + state + " \\.gn-box[^}]*stroke-width"), state);
  const phone = css.slice(css.indexOf("@media (max-width: 719px)"));
  assert.match(phone.slice(0, phone.indexOf("@media", 10)), /\.amap-scroll \{ display: none; \}/, "below 720 px the tree list is the map");
  assert.ok(!/#[0-9a-fA-F]{3,8}\b|rgb\(/.test(css), "colour is a token of app.css or a mix of tokens");
});

/* ---------- the timeline ---------- */

test("timeline: one lane per run in run order, spans by kind, a summary strip", () => {
  const picked = [];
  const view = createTimeline({ onSelect: (id) => picked.push(id) });
  const g = final(swarm);
  view.render(g, { now: null, width: 900 });
  const picture = byClass(view.node, "tl-svg")[0];
  assertDrawing(picture);
  assertGeometry(picture);
  assert.equal(picture.getAttribute("viewBox").split(" ")[2], "900");
  const rows = byClass(picture, "tl-row");
  assert.deepEqual(rows.map((r) => r.getAttribute("data-run-id")), g.order);
  assert.deepEqual(rows.map((r) => byClass(r, "tl-label")[0].textContent), ["root", "reviewer#1", "reviewer#2", "reviewer#3"]);
  const ys = rows.map((r) => Number(byClass(r, "tl-lane")[0].getAttribute("y")));
  assert.deepEqual([...ys].sort((a, b) => a - b), ys, "top to bottom");
  const spans = byClass(picture, "tl-span");
  assert.equal(spans.length, g.spans.length);
  const kinds = spans.map((s) => s.getAttribute("data-kind"));
  assert.deepEqual([...new Set(kinds)].sort(), ["model", "queue", "tool"]);
  assert.equal(byClass(picture, "tl-queue").length, 2, "the two members that waited for the slot");
  for (const s of spans) {
    const x = Number(s.getAttribute("x")), w = Number(s.getAttribute("width"));
    assert.ok(x >= 136 && w > 0 && x + w <= 900, x + "+" + w);
    assert.ok(byTag(s, "title")[0].textContent.length > 0);
  }
  // the three reviewers ran one after the other on the one-slot model
  const calls = (id) => spans.filter((s) => s.getAttribute("data-run-id") === id && s.getAttribute("data-kind") === "model").map((s) => Number(s.getAttribute("x")));
  assert.ok(Math.max(...calls("r_c000000000000001")) < Math.min(...calls("r_c000000000000002")));
  assert.ok(Math.max(...calls("r_c000000000000002")) < Math.min(...calls("r_c000000000000003")));
  rows[2].dispatch("click");
  assert.deepEqual(picked, ["r_c000000000000002"]);

  const strip = byClass(view.node, "tl-sum")[0];
  const bits = byClass(strip, "chip").map((c) => c.textContent);
  assert.ok(bits.some((b) => /^wall 14\.\d s$/.test(b)), bits.join(" | "));
  assert.ok(bits.some((b) => /^model \d/.test(b)) && bits.some((b) => /^tools \d/.test(b)) && bits.some((b) => /^queued \d/.test(b)), "agent time by kind");
  assert.ok(bits.includes("coder: est. $0 · 78.1 tok/s"), "cost and tokens per second by model");
  assert.ok(bits.includes("steps 3 of 12") && bits.includes("delegations 3 of 8") && bits.includes("cost est. $0 of $1.00"), bits.join(" | "));
  // the verdict of the panel, in the picture and in words under it
  assert.deepEqual(texts(picture, "tl-verdict"), ["approve · every planned run has reported"]);
  assert.equal(byClass(view.node, "tl-verdicts")[0].textContent, "review-panel (panel): approve; stopped because every planned run has reported");
});

test("timeline: a call that failed is drawn as one, and a key names the colours that are drawn", () => {
  const s = script();
  s.turn();
  s.run(ROOT, { model: "coder-fast" });
  s.push("step.started", { run_id: ROOT, step: 1 });
  const legend = (view) => byClass(view.node, "tl-legend")[0].children.filter((li) => !li.hidden).map((li) => li.textContent);
  const early = createTimeline();
  early.render(final(s.events), { now: null, width: 900 });
  assert.deepEqual(legend(early), ["model call"]);
  s.push("model.failover", { run_id: ROOT, from: "coder-fast", to: "coder", reason: "not_answering",
                             selection: { requested: "coder-fast", chosen: "coder", reason: "failover", candidates: [] } });
  s.push("model.info", { run_id: ROOT, message_id: "m_1", requested: "coder", answered: "coder", fallback: false });
  const view = createTimeline();
  view.render(final(s.events), { now: null, width: 900 });
  const spans = byClass(view.node, "tl-span");
  assert.deepEqual(spans.map(classOf), ["tl-span tl-model is-failed", "tl-span tl-model is-running"]);
  assert.match(byTag(spans[0], "title")[0].textContent, /^model call on coder-fast · .* · failed$/);
  assert.deepEqual(legend(view), ["model call", "did not succeed"]);
});

test("timeline: a stopped team does not end 'because stopped'", () => {
  const events = refineStream().map((e) => (e.type === "swarm.completed" ? { ...e, status: "cancelled", stop_reason: "cancelled", verdict: null } : e));
  const view = createTimeline();
  view.render(final(events), { now: null, width: 900 });
  assert.match(byClass(view.node, "tl-verdicts")[0].textContent, /; stopped before it was done$/);
});

test("timeline renders one band per refine round with its verdict", () => {
  const view = createTimeline();
  const g = final(refineStream());
  view.render(g, { now: null, width: 900 });
  const picture = byClass(view.node, "tl-svg")[0];
  const bands = byClass(picture, "tl-band");
  assert.equal(bands.length, 2, "two rounds, two bands");
  assert.deepEqual(bands.map((b) => b.getAttribute("data-round")), [SWARM + "/1", SWARM + "/2"]);
  assert.deepEqual(bands.map(classOf), ["tl-band tl-band-a", "tl-band tl-band-b"], "alternating");
  const x = bands.map((b) => Number(b.getAttribute("x"))), w = bands.map((b) => Number(b.getAttribute("width")));
  assert.ok(x[0] + w[0] <= x[1] + 0.01, "the second round begins where the first ended, or later");
  // behind the lanes of the members, not behind the root's
  const lanes = byClass(picture, "tl-lane").map((l) => Number(l.getAttribute("y")));
  const top = Number(bands[0].getAttribute("y")), bottom = top + Number(bands[0].getAttribute("height"));
  assert.ok(lanes[0] < top && lanes[1] >= top && lanes[4] + 20 <= bottom);
  // each round's verdict at the end of its band; after the last, why the swarm stopped, in words
  // (the last round is short here: the reason would lie over the first round's band and read as what that
  // round came to, so only the sentence under the picture has it)
  const words = byClass(picture, "tl-verdict");
  assert.deepEqual(words.map((t) => t.textContent), ["reject", "approve"]);
  words.forEach((t, i) => {
    const band = i;
    assert.equal(t.getAttribute("text-anchor"), "end");
    assert.ok(Math.abs(Number(t.getAttribute("x")) - (x[band] + w[band] - 4)) < 0.01, "at the end of its band");
  });
  assert.equal(words[0].getAttribute("y"), words[1].getAttribute("y"));
  assert.ok(Number(words[0].getAttribute("y")) - 9 >= top);
  assert.equal(byClass(view.node, "tl-verdicts")[0].textContent,
    "draft-and-critique (draft and critique): round 1: reject; round 2: approve; stopped because the critic approved the draft");
  // while the first round still runs there is one band and no verdict yet
  const events = refineStream();
  const early = createTimeline();
  const cut = final(events.slice(0, events.findIndex((e) => e.type === "step.started" && e.run_id === W(2)) + 1));
  early.render(cut, { now: cut.ts + 3, width: 900 });
  assert.equal(byClass(early.node, "tl-band").length, 1);
  assert.deepEqual(texts(early.node, "tl-verdict"), [""]);
  assert.equal(byClass(early.node, "tl-verdicts")[0].hidden, true);
  // a tally that names no voter per round: the last round has the swarm's verdict, an earlier one was not approved
  const bare = events.map((e) => (e.type === "swarm.completed" ? { ...e, tally: null } : e));
  const plain = createTimeline();
  plain.render(final(bare), { now: null, width: 900 });
  assert.deepEqual(texts(plain.node, "tl-verdict"), ["not approved", "approve"]);
});

test("timeline: a running span ends at the turn's own time, and Show as table says the same in rows", () => {
  const cut = swarm.slice(0, swarm.findIndex((e) => e.type === "model.info" && e.run_id === "r_c000000000000001") + 1);
  const g = final(cut);
  const view = createTimeline();
  view.render(g, { now: g.ts, width: 836 });
  const picture = byClass(view.node, "tl-svg")[0];
  const running = () => findAll(picture, (n) => /is-running/.test(classOf(n)));
  assert.ok(running().length >= 3, "the root's swarm call, a member's model call, two members in the queue");
  const right = (s) => Number(s.getAttribute("x")) + Number(s.getAttribute("width"));
  for (const s of running()) assert.ok(Math.abs(right(s) - (836 - 8)) < 0.03, "an open span reaches now");
  const model = running().find((s) => s.getAttribute("data-kind") === "model");
  const before = Number(model.getAttribute("width"));
  view.tick(g.ts + 10);
  assert.ok(Number(model.getAttribute("width")) > before, "ten seconds later it is longer");
  assert.ok(Math.abs(right(model) - (836 - 8)) < 0.03);
  writes.reset();
  view.tick(g.ts + 10);
  view.tick("soon");
  assert.equal(writes.count, 0, "the same time again draws nothing");

  // the table: hidden until asked for
  const toggle = byTag(view.node, "button").find((b) => b.textContent === "Show as table");
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  const holder = byClass(view.node, "tl-table")[0];
  assert.equal(holder.hidden, true);
  assert.equal(byTag(holder, "table").length, 0);
  toggle.click();
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  assert.equal(toggle.textContent, "Hide the table");
  assert.equal(holder.hidden, false);
  assert.deepEqual(byTag(holder, "th").map((th) => th.textContent), ["Run", "Step", "Kind", "What", "Start", "Duration", "Status", "Tok/s"]);
  assert.equal(byTag(byTag(holder, "tbody")[0], "tr").length, g.spans.length, "a row per span");

  const done = createTimeline();
  const whole = final(swarm);
  done.render(whole, { now: null, width: 836 });
  byTag(done.node, "button").find((b) => b.textContent === "Show as table").click();
  const rows = byTag(byTag(done.node, "tbody")[0], "tr").map((tr) => byTag(tr, "td").map((td) => td.textContent));
  assert.equal(rows.length, whole.spans.length);
  assert.deepEqual(rows.find((r) => r[0] === "reviewer#1" && r[2] === "model"), ["reviewer#1", "1", "model", "coder", "4.25 s", "750 ms", "ok", "67.8 tok/s"]);
  assert.deepEqual(rows.find((r) => r[2] === "queued").slice(0, 4), ["reviewer#2", "0", "queued", "coder"]);
  assert.ok(rows.some((r) => r[2] === "tool" && r[3] === "artifact_write" && r[7] === "—"));
  assert.equal(running().length > 0, true);
  assert.equal(findAll(byClass(done.node, "tl-svg")[0], (n) => /is-running/.test(classOf(n))).length, 0, "nothing runs in a turn that has ended");
});

test("timeline: the axis of a turn of a few milliseconds is as long as the turn", () => {
  const g = final(swarm);
  const axis = (seconds) => {
    const view = createTimeline();
    view.render({ ...g, turn: { ...g.turn, t0: 100, t1: 100 + seconds } }, { now: null, width: 836 });
    return texts(view.node, "tl-tick");
  };
  assert.deepEqual(axis(0.005), ["0 ms", "2.5 ms", "5 ms"]);
  assert.deepEqual(axis(0.0192), ["0 ms", "10 ms", "19 ms"]);
});

test("timeline: a width that is no width, and a turn with nothing in it", () => {
  const view = createTimeline();
  view.render(G.newGraph(), { now: null, width: 700 });
  assert.equal(byClass(view.node, "tl-empty")[0].hidden, false);
  assert.equal(byClass(view.node, "tl-scroll")[0].hidden, true);
  const g = final(single);
  for (const width of ["100%", NaN, -5, 1e9, null]) {
    const odd = createTimeline();
    odd.render(g, { now: null, width });
    assert.equal(byClass(odd.node, "tl-svg")[0].getAttribute("viewBox").split(" ")[2], "640", String(width));
    assertGeometry(byClass(odd.node, "tl-svg")[0]);
  }
  view.render(g, { now: null, width: 700 });
  assert.equal(byClass(view.node, "tl-empty")[0].hidden, true);
  assert.deepEqual(byClass(view.node, "tl-span").map((s) => s.getAttribute("data-kind")), ["model", "tool", "approval", "model"]);
  assert.equal(byClass(view.node, "tl-band").length, 0);
});

/* ---------- the inspector ---------- */

const TID = "t_c0000000000000cc";
const TRACE = "c0ffee00c0ffee00c0ffee00c0ffee00";

/* an inspector whose api answers from `routes`, with the requests it made */
function inspector(routes = {}, more = {}) {
  const log = [];
  globalThis.fetch = fakeFetch(routes, log);
  const copied = [], selected = [], changes = [];
  let clock = 1000;
  const view = createInspector({
    api, onSelectRun: (id) => selected.push(id), onChange: (c) => changes.push(c), now: () => clock,
    copy: async (text) => { copied.push(text); }, ...more,
  });
  return { view, log, copied, selected, changes, at: (t) => { clock = t; } };
}
const journalOf = (events) => events.filter((e) => e.type !== "reasoning.delta" && e.type !== "text.delta").map((e) => {
  const { text: _t, reasoning: _r, arguments: _a, preview: _p, message: _m, ...rest } = e;
  return rest;
});
const tabsOf = (view) => byAttr(view.node, "role", "tab");

test("the inspector shows the trace id and copies it", async () => {
  const { view, copied, log } = inspector();
  view.setTurns([{ id: TID, status: "running" }]);
  for (const e of swarm) view.feed(TID, e);
  view.open("map");
  const id = byClass(view.node, "insp-trace-id")[0];
  assert.equal(id.textContent, TRACE);
  assert.equal(id.tagName, "CODE", "text that can be selected");
  assert.equal(byClass(view.node, "insp-trace")[0].getAttribute("title"), "find this turn in the trace store by trace=<id>");
  const copy = byTag(view.node, "button").find((b) => b.textContent === "Copy");
  assert.equal(copy.disabled, false);
  copy.click();
  await settle();
  assert.deepEqual(copied, [TRACE]);
  assert.equal(byClass(view.node, "insp-copied")[0].textContent, "copied");
  assert.equal(log.length, 0, "a turn that was fed asks the server nothing");
  // the id is in the header, not in an address: nothing on the page links anywhere
  assert.equal(byTag(view.node, "a").length, 0);

  // a clipboard that refuses says so; a turn without a trace id has nothing to copy
  const refused = inspector({}, { copy: async () => { throw new Error("denied"); } });
  refused.view.setTurns([{ id: TID, status: "running" }]);
  for (const e of swarm) refused.view.feed(TID, e);
  refused.view.open();
  byTag(refused.view.node, "button").find((b) => b.textContent === "Copy").click();
  await settle();
  assert.equal(byClass(refused.view.node, "insp-copied")[0].textContent, "could not copy: select the text instead");

  const old = inspector();
  old.view.setTurns([{ id: "t_a0000000000000aa", status: "running" }]);
  for (const e of single) old.view.feed("t_a0000000000000aa", e);
  old.view.open();
  assert.equal(byClass(old.view.node, "insp-trace-id")[0].textContent, "none");
  const button = byTag(old.view.node, "button").find((b) => b.textContent === "Copy");
  assert.equal(button.disabled, true);
  // a trace id that is not 32 hex characters is not shown as one
  const odd = inspector();
  odd.view.feed(TID, { ...swarm[0], trace_id: "<b>not an id</b>" });
  odd.view.open();
  assert.equal(byClass(odd.view.node, "insp-trace-id")[0].textContent, "none");
});

test("inspector: closed until opened, two tabs, a turn picker", () => {
  const { view, changes } = inspector();
  assert.equal(view.node.hidden, true);
  assert.equal(view.isOpen(), false);
  view.setTurns([{ id: "t_b0000000000000bb", status: "completed" }, { id: TID, status: "running" }]);
  for (const e of orch) view.feed("t_b0000000000000bb", e);
  for (const e of swarm.slice(0, 30)) view.feed(TID, e);
  assert.equal(view.node.hidden, true, "feeding opens nothing");

  view.open("map");
  assert.equal(view.isOpen(), true);
  assert.equal(view.node.hidden, false);
  assert.equal(view.node.tagName, "ASIDE");
  const tabs = tabsOf(view);
  assert.deepEqual(tabs.map((t) => t.textContent), ["Map", "Timeline"]);
  assert.deepEqual(tabs.map((t) => t.getAttribute("aria-selected")), ["true", "false"]);
  assert.equal(byAttr(view.node, "role", "tablist").length, 1);
  const panes = byAttr(view.node, "role", "tabpanel");
  assert.deepEqual(panes.map((p) => p.hidden), [false, true]);
  assert.equal(byClass(panes[0], "amap").length, 1);
  assert.equal(byAttr(panes[0], "role", "treeitem").length, 4, "the live turn: the root and three members so far");

  tabs[1].click();
  assert.deepEqual(tabs.map((t) => t.getAttribute("aria-selected")), ["false", "true"]);
  assert.deepEqual(panes.map((p) => p.hidden), [true, false]);
  assert.equal(byClass(panes[1], "tl-row").length, 4);
  view.open("no such tab");
  assert.deepEqual(tabs.map((t) => t.getAttribute("aria-selected")), ["false", "true"], "an unknown tab keeps the one that is open");

  // the picker lists the turns of the conversation and shows the one that was chosen
  const picker = byTag(view.node, "select")[0];
  assert.deepEqual(byTag(picker, "option").map((o) => o.textContent), ["Turn 1 · completed", "Turn 2 · running"]);
  assert.equal(picker.value, TID, "the live turn is the one shown");
  picker.value = "t_b0000000000000bb";
  picker.dispatch("change");
  assert.equal(byClass(panes[1], "tl-row").length, 3, "the orchestrator turn: a root and two workers");
  view.show("not a turn id");
  assert.equal(picker.value, "t_b0000000000000bb");

  view.close();
  assert.equal(view.node.hidden, true);
  assert.equal(view.isOpen(), false);
  // what the chat view is told, for the hash query: p=map|time and t=<turn>
  assert.deepEqual(changes, [
    { open: true, tab: "map", turn: TID }, { open: true, tab: "time", turn: TID },
    { open: true, tab: "time", turn: "t_b0000000000000bb" }, { open: false, tab: "time", turn: "t_b0000000000000bb" }]);
  for (const c of changes.filter((x) => x.open)) {
    const hash = state.buildHash({ view: "chat", id: "c_0000000000000001", query: { p: c.tab, t: c.turn } });
    assert.deepEqual(state.parseHash(hash).query, { p: c.tab, t: c.turn }, "the hash round trip");
  }
});

test("inspector: a live turn is drawn as it is fed, and the map follows it", () => {
  const { view, selected } = inspector();
  view.setTurns([{ id: "t_b0000000000000bb", status: "completed" }]);
  for (const e of orch) view.feed("t_b0000000000000bb", e);
  view.open("map");
  assert.equal(byAttr(view.node, "role", "treeitem").length, 3);
  // a new turn starts: it is listed, shown, and drawn event by event
  view.feed(TID, swarm[0]);
  const picker = byTag(view.node, "select")[0];
  assert.deepEqual(byTag(picker, "option").map((o) => o.textContent), ["Turn 1 · completed", "Turn 2 · running"]);
  assert.equal(picker.value, TID);
  assert.equal(byAttr(view.node, "role", "treeitem").length, 0);
  assert.equal(byClass(view.node, "amap-empty")[0].hidden, false);
  let seen = 0;
  for (const e of swarm.slice(1)) {
    view.feed(TID, e);
    const now = byAttr(view.node, "role", "treeitem").length;
    assert.ok(now >= seen);
    seen = now;
  }
  assert.equal(seen, 4);
  assert.deepEqual(byTag(picker, "option").map((o) => o.textContent), ["Turn 1 · completed", "Turn 2 · completed"], "the status the stream ended with");
  // a delta that changes nothing draws nothing
  const again = inspector().view;
  again.open("map");
  const upTo = swarm.findIndex((e) => e.type === "text.delta");
  for (const e of swarm.slice(0, upTo + 1)) again.feed(TID, e);
  writes.reset();
  again.feed(TID, { ...swarm[upTo], seq: 900, text: "more" });
  again.feed(TID, { ...swarm[upTo], seq: 901, text: "and more" });
  assert.equal(writes.count, 0);

  // selecting in the map tells the chat view; select() from the chat view tells nobody
  const tree = byClass(view.node, "amap-tree")[0];
  byClass(byAttr(tree, "data-run-id", "r_c000000000000002")[0], "gt-row")[0].click();
  assert.deepEqual(selected, ["r_c000000000000002"]);
  const detail = byClass(view.node, "insp-detail")[0];
  assert.equal(detail.hidden, false);
  assert.equal(detail.getAttribute("data-run-id"), "r_c000000000000002");
  assert.match(shownText(detail), /reviewer#2 \(review\), ran on coder: done/);
  assert.match(shownText(detail), /coder: chosen/);
  assert.match(shownText(detail), /external: third-party content/);
  view.select("r_c000000000000000");
  assert.deepEqual(selected, ["r_c000000000000002"]);
  assert.equal(detail.getAttribute("data-run-id"), "r_c000000000000000");
  assert.match(shownText(detail), /coder-fast: passed over \(coder-fast did not answer\)/);
  assert.match(shownText(detail), /A model was skipped; the turn continues on another one/);
  byTag(detail, "button").find((b) => b.textContent === "Show in the transcript").click();
  assert.deepEqual(selected, ["r_c000000000000002", "r_c000000000000000"]);
  // a run of another turn that is held: the panel goes to that turn
  view.select("r_b000000000000001");
  assert.equal(picker.value, "t_b0000000000000bb");
  assert.equal(detail.getAttribute("data-run-id"), "r_b000000000000001");
});

test("inspector: a turn it was not fed is read once from the trace route, when shown", async () => {
  // what a live turn draws, to hold the stored one against (made first: each inspector() installs its own fetch)
  const live = inspector().view;
  live.open("map");
  for (const e of swarm) live.feed(TID, e);
  const calls = [];
  const { view, log } = inspector({
    ["GET /api/v1/turns/" + TID + "/trace"]: () => { calls.push(1); return { turn_id: TID, trace_id: TRACE, complete: true, events: journalOf(swarm) }; },
  });
  view.setTurns([{ id: "t_b0000000000000bb", status: "completed" }, { id: TID, status: "completed" }]);
  await settle();
  assert.equal(log.length, 0, "nothing is read while the panel is closed");
  view.open("map");
  await settle();
  assert.deepEqual(log.map((r) => r.method + " " + r.path), ["GET /api/v1/turns/" + TID + "/trace"], "the last turn, once");
  assert.equal(byClass(view.node, "insp-trace-id")[0].textContent, TRACE);
  const stored = byAttr(byClass(view.node, "amap-tree")[0], "role", "treeitem").map((n) => byClass(n, "gt-text")[0].textContent);
  // the same picture a live turn gives
  assert.deepEqual(stored, byAttr(byClass(live.node, "amap-tree")[0], "role", "treeitem").map((n) => byClass(n, "gt-text")[0].textContent));
  assert.equal(stored.length, 4);
  assert.equal(byClass(view.node, "gg-label")[0].textContent, byClass(live.node, "gg-label")[0].textContent);
  // shown again, opened again, another tab: not read again
  view.show(TID);
  view.close();
  view.open("time");
  view.show(TID);
  await settle();
  assert.equal(calls.length, 1);
  assert.equal(byClass(view.node, "tl-row").length, 4);
  assert.equal(byClass(view.node, "insp-note")[0].textContent, "");

  // a turn that cannot be read says so, and is not asked for again
  view.show("t_b0000000000000bb");
  await settle();
  assert.match(byClass(view.node, "insp-note")[0].textContent, /could not be read: not found/);
  view.show(TID);
  view.show("t_b0000000000000bb");
  await settle();
  assert.equal(log.filter((r) => r.path.includes("t_b0000000000000bb")).length, 1);
  assert.deepEqual(byAttr(view.node, "role", "tabpanel").map((p) => p.hidden), [true, true], "nothing to draw");
});

test("inspector: a journal that just ends is closed with the turn's stored status", async () => {
  const cut = journalOf(swarm).slice(0, 24);
  const { view } = inspector({
    ["GET /api/v1/turns/" + TID + "/trace"]: () => ({ turn_id: TID, trace_id: TRACE, complete: false, events: cut }),
    "GET /api/v1/turns/t_a0000000000000aa/trace": () => ({ turn_id: "t_a0000000000000aa", trace_id: null, complete: true, events: [] }),
  });
  view.setTurns([{ id: "t_a0000000000000aa", status: "completed" }, { id: TID, status: "interrupted" }]);
  view.open("map");
  await settle();
  const lines = byAttr(byClass(view.node, "amap-tree")[0], "role", "treeitem").map((n) => byClass(n, "gt-text")[0].textContent);
  assert.equal(lines.length, 4);
  assert.ok(lines.every((line) => / (interrupted|done)(;|$)/.test(line)), lines.join("\n"));
  assert.ok(lines.some((line) => /: interrupted/.test(line)));
  assert.match(byClass(view.node, "insp-note")[0].textContent, /not complete/);
  assert.equal(findAll(view.node, (n) => /gn-(thinking|queued|writing|tool)/.test(classOf(n))).length, 0, "no node is left running");
  // a turn of version 1 has no journal
  view.show("t_a0000000000000aa");
  await settle();
  assert.match(byClass(view.node, "insp-note")[0].textContent, /has no journal/);
  assert.equal(byClass(view.node, "insp-trace-id")[0].textContent, "none");
});

test("inspector: a turn whose first events were missed is read from the journal, and the stream goes on top", async () => {
  // the panel is loaded when it is first opened: the turn has been running for a while
  const missed = 20;
  const { view, log } = inspector({
    ["GET /api/v1/turns/" + TID + "/trace"]: () => ({ turn_id: TID, trace_id: TRACE, complete: true, events: journalOf(swarm.slice(0, missed + 4)) }),
  });
  view.setTurns([{ id: TID, status: "running" }]);
  view.open("map");
  for (const e of swarm.slice(missed, missed + 8)) view.feed(TID, e);        // some of these are in the journal as well
  await settle();
  for (const e of swarm.slice(missed + 8)) view.feed(TID, e);
  assert.equal(log.length, 1);
  const got = byAttr(byClass(view.node, "amap-tree")[0], "role", "treeitem").map((n) => byClass(n, "gt-text")[0].textContent);
  const whole = final(swarm);
  assert.deepEqual(got, whole.order.map((id) => G.describe(whole.nodes[id], whole)), "as if it had been fed from the first event");
  assert.equal(byClass(view.node, "insp-trace-id")[0].textContent, TRACE);
});

test("inspector: the timeline's clock is the last event's ts plus the local time since it arrived", () => {
  const { view, at } = inspector();
  const cut = swarm.slice(0, swarm.findIndex((e) => e.type === "model.info" && e.run_id === "r_c000000000000001") + 1);
  at(5000);                                     // the browser's clock, far from the server's
  for (const e of cut) view.feed(TID, e);
  view.open("time");
  const model = () => findAll(view.node, (n) => /is-running/.test(classOf(n)) && n.getAttribute("data-kind") === "model")[0];
  const axis = () => byClass(view.node, "tl-tick").map((t) => t.textContent);
  const g = final(cut);
  assert.equal(axis()[2], (g.ts - g.turn.t0).toFixed(2) + " s", "no time has passed here: the turn is as long as its events say");
  const before = Number(model().getAttribute("x"));
  view.tick(5012);                              // twelve local seconds later
  assert.equal(axis()[2], (g.ts - g.turn.t0 + 12).toFixed(1) + " s", "the last ts plus twelve seconds, whatever the two clocks say");
  assert.ok(Number(model().getAttribute("x")) < before, "the scale follows");
  view.tick(5012);
  view.tick(NaN);
  assert.equal(axis()[2], (g.ts - g.turn.t0 + 12).toFixed(1) + " s");
  // a turn that has ended does not grow
  for (const e of swarm.slice(cut.length)) view.feed(TID, e);
  view.tick(9000);
  const whole = final(swarm);
  assert.equal(axis()[2], (whole.turn.t1 - whole.turn.t0).toFixed(1) + " s");
});

test("inspector: setTurns for another conversation forgets what it held", async () => {
  const { view, log } = inspector();
  view.setTurns([{ id: TID, status: "running" }]);
  for (const e of swarm) view.feed(TID, e);
  view.open("map");
  assert.equal(byAttr(view.node, "role", "treeitem").length, 4);
  view.setTurns([]);
  assert.equal(byAttr(view.node, "role", "tabpanel").every((p) => p.hidden), true);
  assert.equal(byClass(view.node, "insp-note")[0].textContent, "This conversation has no turn yet.");
  assert.equal(byTag(view.node, "select")[0].hidden, true);
  assert.equal(byClass(view.node, "insp-trace-id")[0].textContent, "none");
  // values that are no turns are left out
  view.setTurns([null, { id: "x" }, { id: "t_zzzzzzzzzzzzzzzz", status: "completed" }, "t_c0000000000000cc"]);
  assert.equal(byTag(byTag(view.node, "select")[0], "option").length, 0);
  view.feed("not a turn", swarm[0]);
  view.feed(TID, null);
  await settle();
  assert.equal(log.length, 0);
});

test("agent map: a run that is chosen is brought into view, in the picture and in the panel; a redraw leaves the scroll alone", () => {
  const graph = final(manyWorkers(7));
  const covered = [];
  const view = createAgentMap({ uncover: (n) => covered.push(n) });
  const scroll = byClass(view.node, "amap-scroll")[0];
  Object.assign(scroll, { clientWidth: 600, clientHeight: 200, scrollLeft: 0, scrollTop: 0, offsetParent: {} });
  view.render(graph);
  assert.deepEqual([scroll.scrollLeft, scroll.scrollTop], [0, 0]);
  const inPort = (id) => {
    const [x, y] = box(view, id).getAttribute("transform").match(/[\d.]+/g).map(Number);
    const rect = byClass(box(view, id), "gn-box")[0];
    return x >= scroll.scrollLeft && x + Number(rect.getAttribute("width")) <= scroll.scrollLeft + 600 &&
      y >= scroll.scrollTop && y + Number(rect.getAttribute("height")) <= scroll.scrollTop + 200;
  };
  const fourth = "r_e" + String(4).padStart(15, "0"), last = "r_e" + String(7).padStart(15, "0");
  assert.equal(inPort(fourth), false, "the fourth worker is outside the port to begin with");
  view.render(graph, { selected: fourth });
  assert.equal(inPort(fourth), true);
  const rect = byClass(box(view, fourth), "gn-box")[0];
  assert.equal(rect.scrolledIntoView, 1, "and the panel is scrolled to it");
  assert.deepEqual(covered, [rect]);
  view.render(graph, { selected: last });
  assert.equal(inPort(last), true);
  // the reader scrolls away, and the picture is drawn again for the same selection
  Object.assign(scroll, { scrollLeft: 0, scrollTop: 0 });
  view.render(final(manyWorkers(7)), { selected: last });
  assert.deepEqual([scroll.scrollLeft, scroll.scrollTop], [0, 0]);
  // an item of the tree brings its box into the picture; the page stays where the reader pressed
  byClass(item(view, fourth), "gt-row")[0].click();
  assert.equal(inPort(fourth), true);
  assert.equal(rect.scrolledIntoView, 1);
  // at phone width there is no picture: the tree item is what is shown
  scroll.offsetParent = null;
  view.render(graph, { selected: last });
  assert.equal(byClass(item(view, last), "gt-row")[0].scrolledIntoView, 1);
});

test("inspector: the detail pane does not cover the run it is about", () => {
  const view = createInspector({ api: { get: async () => ({ events: [] }), seg: encodeURIComponent } });
  const port = document.createElement("div");
  port.append(view.node);
  const events = manyWorkers(4), turn = events[0].turn_id;
  view.open("map");
  for (const e of events) view.feed(turn, e);
  const id = "r_e" + String(2).padStart(15, "0");
  const at = (n, top, bottom) => { n.getBoundingClientRect = () => ({ top, bottom }); };
  const detail = byClass(view.node, "insp-detail")[0], rect = byClass(box(view, id), "gn-box")[0];
  at(port, 40, 560); at(detail, 450, 550); at(rect, 350, 464);
  view.select(id);
  assert.equal(detail.hidden, false);
  assert.equal(port.scrollTop, 22, "464 + 8 - 450");
  port.scrollTop = 0;
  const other = "r_e" + String(3).padStart(15, "0");
  at(byClass(box(view, other), "gn-box")[0], 100, 214);
  view.select(other);
  assert.equal(port.scrollTop, 0, "what is not covered moves nothing");
});

test("timeline: the lanes of one member with a long name are told apart", () => {
  const s = script();
  s.turn();
  s.run(ROOT);
  for (const n of [1, 2, 3]) s.worker(W(n), null, { member: "security-code-reviewer#" + n });
  const graph = final(s.events);
  const view = createTimeline({});
  view.render(graph, { now: s.events.at(-1).ts, width: 640 });
  const lanes = texts(view.node, "tl-label").filter((x) => x.includes("security"));
  assert.equal(new Set(lanes).size, 3);
  for (const n of [1, 2, 3]) assert.ok(lanes[n - 1].endsWith("#" + n), lanes[n - 1]);
  const map = createAgentMap();
  map.render(graph);
  assert.deepEqual(texts(map.node, "gn-name").filter((x) => x.includes("security")), lanes);
});

test("agent map: the tree says of a team what its frame says, and tells the runs of a loop apart", () => {
  const g = G.fromSpec({ name: "draft-and-critique", pattern: "refine", rounds: 2, members: [{ name: "author", role: "code", count: 1, model: "coder" }, { name: "critic", role: "review", count: 1, model: "coder" }] });
  const view = createAgentMap();
  view.render(g, { planned: true });
  const lines = byClass(view.node, "gt-text").map((n) => n.textContent);
  assert.equal(new Set(lines).size, lines.length, "no two lines are the same: " + lines.join(" | "));
  assert.match(lines[0], /its team: draft-and-critique · .* · 5 runs/);
  assert.match(lines[2], /^critic \(review\), round 1 .*works from the report of author in round 1/);
  assert.match(lines[5], /^author \(code\), round 2 .*works from the report of critic in round 2/);
  // of a team that ran, how many are done and the verdict; the members of a panel have no round to tell
  const done = createAgentMap();
  done.render(final(swarm));
  const said = byClass(done.node, "gt-text").map((n) => n.textContent);
  assert.match(said[0], /its team: review-panel · panel · round 1 · 3 of 3 done · approve \(majority\)/);
  assert.match(said[1], /^reviewer#1 \(review\), ran on coder/);
});

test("agent map: a run that is chosen from outside is not left under an item that was folded", () => {
  const graph = final(manyWorkers(3));
  const view = createAgentMap();
  byClass(view.node, "amap-scroll")[0].offsetParent = null;        // phone width: the tree is the map
  view.render(graph);
  const tree = byClass(view.node, "amap-tree")[0], [root, one, two] = graph.order;
  const fold = () => { tree.dispatch("keydown", { key: "Home" }); tree.dispatch("keydown", { key: "ArrowLeft" }); };
  const open = () => item(view, root).getAttribute("aria-expanded");
  fold();
  assert.equal(open(), "false");
  view.render(graph, { selected: one });
  assert.equal(open(), "true");
  assert.equal(byClass(item(view, one), "gt-row")[0].scrolledIntoView, 1);
  // a redraw leaves the fold to the reader; asking for the same run again opens it
  fold();
  view.render(final(manyWorkers(3)), { selected: one });
  assert.equal(open(), "false");
  view.reveal(one);
  assert.equal(open(), "true");
  assert.equal(byClass(item(view, one), "gt-row")[0].scrolledIntoView, 2);
  fold();
  view.render(graph, { selected: two });
  assert.equal(open(), "true");
});

test("agent map: the boxes stand in as many columns as the panel has room for, and no picture is squeezed below 0.8", () => {
  const graph = final(manyWorkers(7));
  const view = createAgentMap();
  const picture = byClass(view.node, "amap-svg")[0];
  const at = (width) => {
    view.render(graph, { width });
    const [, , w] = picture.getAttribute("viewBox").split(" ").map(Number);
    const xs = new Set(byAttr(picture, "data-run-id").filter((n) => n.getAttribute("data-run-id") !== ROOT).map((n) => n.getAttribute("transform").match(/[\d.]+/)[0]));
    assertGeometry(picture);
    return { columns: xs.size, drawn: Number(picture.getAttribute("width")), scale: Number(picture.getAttribute("width")) / w };
  };
  for (const [width, columns] of [[1200, 4], [860, 4], [700, 3], [510, 2], [430, 2], [400, 1], [230, 1]]) {
    const got = at(width);
    assert.equal(got.columns, columns, width + " px");
    assert.ok(got.drawn <= width, "seen whole across at " + width + " px");
    assert.ok(got.scale >= 0.79 && got.scale <= 1.001);
  }
  assert.ok(at(100).scale >= 0.79, "narrower than one box: scrolled, not squeezed");
  // without a width, or with one that is none, the picture has its own
  for (const width of [null, 0, -5, NaN, "500"]) assert.deepEqual(at(width).columns, 4);
});
