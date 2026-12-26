/* graph.js: the graph of a turn, built from wire events, and its two layouts (section 16.3, front end).
   Pure code: no DOM is installed here. */

import assert from "node:assert/strict";
import test from "node:test";
import { contracts, deepFreeze, load, replay, upTo, wire } from "./common.mjs";

const G = await load("graph.js");
const R = await load("reduce.js");
const single = wire("turn-single");
const orch = wire("turn-orchestrator");
const swarm = wire("turn-swarm");
const TRANSCRIPTS = { single, orch, swarm };

const final = (events) => events.reduce((g, e) => G.reduceGraph(g, e), G.newGraph());
const turnOf = (events) => events.reduce((t, e) => R.reduce(t, e), null);
const states = (events) => replay((g, e) => G.reduceGraph(g || G.newGraph(), e), events);
const usage = (p, c) => ({ prompt_tokens: p, completion_tokens: c, cached_tokens: 0, reasoning_tokens: 0 });
const STATUS = { done: "completed", failed: "failed", cancelled: "cancelled", limit: "limit", interrupted: "interrupted" };
const by = (events, type, run) => (e) => e.type === type && (run == null || e.run_id === run);

/* A stream written by hand: every event gets the next seq and a ts one second later. */
function script(turnId = "t_d0000000000000dd") {
  const events = [];
  let ts = 1797980000;
  const push = (type, body = {}) => { ts += 1; events.push({ seq: events.length + 1, ts, turn_id: turnId, type, ...body }); };
  let message = 0;
  const s = {
    events,
    push,
    turn(mode = "orchestrator", more = {}) { push("turn.started", { mode, model: "coder", limits: { steps: 12, turn_cost_usd: 1.0, turn_wall_s: 900, delegations: 8 }, ...more }); },
    run(id, more = {}) {
      push("run.started", { run_id: id, parent_run_id: null, role: "root", model: "coder", task_type: null, goal: null, delegate_call_id: null, ...more });
    },
    worker(id, call, more = {}) {
      s.run(id, { parent_run_id: "r_d000000000000000", role: "worker", task_type: "review", goal: "do the work", delegate_call_id: call, max_steps: 12, ...more });
    },
    /* one whole model call of a run: step, model.info, a delta, the message */
    call(run, step, { model = "coder", cost = 0.01, tools = [], tps = 50.0 } = {}) {
      message += 1;
      const id = "m_" + String(message).padStart(16, "0");
      push("step.started", { run_id: run, step });
      push("model.info", { run_id: run, message_id: id, requested: model, answered: model, fallback: false });
      push("text.delta", { run_id: run, message_id: id, text: "x" });
      push("message.completed", {
        run_id: run, message_id: id, role: "assistant", text: "x", reasoning: "", tool_calls: tools, finish_reason: tools.length ? "tool_calls" : "stop",
        usage: usage(100, 20), cost_usd: cost, model, fallback_from: null, synthetic: false, replay: false,
        timing: { queue_ms: 0, ttft_ms: 100, duration_ms: 500, attempts: 1, completion_tps: tps },
      });
    },
    tool(run, id, name, more = {}) { push("tool.started", { run_id: run, tool_call_id: id, call_id: "c" + id, name, server: null, arguments: "{}", decision: "run", ...more }); },
    toolDone(run, id, more = {}) {
      push("tool.completed", { run_id: run, tool_call_id: id, status: "ok", preview: "", result_chars: 0, truncated: false, data_class: null, duration_ms: 1, error: null, child_run_id: null, ...more });
    },
    done(run, steps, more = {}) {
      push("run.completed", { run_id: run, status: "completed", reason: null, steps, usage: usage(100 * steps, 20 * steps), cost_usd: 0.01 * steps, model_answered: "coder", fallback: false, ...more });
    },
    end(status = "completed") {
      push("turn.completed", { status, reason: null, usage: usage(0, 0), cost_usd: 0, cost_known: true, fallback: false, duration_ms: 1, taint: [] });
    },
  };
  return s;
}

const ROOT = "r_d000000000000000";
const W = (n) => "r_d00000000000000" + n;

/* A draft-and-critique swarm of two rounds: the critic rejects the draft, the author revises, the critic approves. */
function refineStream() {
  const s = script();
  s.turn("swarm");
  s.run(ROOT);
  s.push("run.tools", { run_id: ROOT, offered: ["swarm"], withheld: [] });
  s.push("step.started", { run_id: ROOT, step: 1 });
  s.tool(ROOT, "k_d000000000000001", "swarm");
  s.push("swarm.started", { swarm_id: "s_d000000000000001", run_id: ROOT, tool_call_id: "k_d000000000000001", name: "draft-and-critique", pattern: "refine",
                            members: [{ name: "author", role: "code", count: 1 }, { name: "critic", role: "review", count: 1 }], rounds_max: 2, runs_max: 5 });
  const member = (id, name, round, after) => {
    s.push("swarm.progress", { swarm_id: "s_d000000000000001", run_id: ROOT, round, phase: name === "author" && after.length ? "revise" : "spawn", done: Number(id.slice(-1)) - 1, total: 5 });
    s.worker(id, "k_d000000000000001", { swarm_id: "s_d000000000000001", member: name, round, after, taint: after.length ? ["external"] : [] });
    s.push("run.tools", { run_id: id, offered: [], withheld: [] });
    s.call(id, 1);
    s.done(id, 1, { taint: ["external"] });
  };
  member(W(1), "author", 1, []);
  member(W(2), "critic", 1, [W(1)]);
  member(W(3), "author", 1, [W(2)]);
  member(W(4), "critic", 2, [W(3)]);
  s.push("swarm.completed", {
    swarm_id: "s_d000000000000001", run_id: ROOT, status: "completed", stop_reason: "approved", rounds: 2, runs: 4, verdict: "approve",
    tally: { approve: 1, reject: 1, abstain: 0, voters: [{ member: "critic", verdict: "reject", classes: ["external"] }, { member: "critic", verdict: "approve", classes: ["external"] }] },
    usage: usage(400, 80), cost_usd: 0.04, duration_ms: 1,
  });
  s.toolDone(ROOT, "k_d000000000000001", { data_class: "external" });
  s.call(ROOT, 2);
  s.done(ROOT, 2);
  s.end();
  return s.events;
}

/* An orchestrator turn of `n` delegate workers that all complete. */
function manyWorkers(n) {
  const s = script();
  s.turn();
  s.run(ROOT);
  const id = (i) => "r_e" + String(i).padStart(15, "0");
  const call = (i) => "k_e" + String(i).padStart(15, "0");
  for (let i = 1; i <= n; i++) s.tool(ROOT, call(i), "delegate");
  for (let i = 1; i <= n; i++) s.worker(id(i), call(i));
  for (let i = 1; i <= n; i++) { s.done(id(i), 0); s.toolDone(ROOT, call(i), { child_run_id: id(i) }); }
  s.done(ROOT, 1);
  s.end();
  return s.events;
}

/* ---------- nodes and edges ---------- */

test("graph: node ids are run ids in start order", () => {
  for (const events of Object.values(TRANSCRIPTS)) {
    const g = final(events);
    assert.deepEqual(g.order, events.filter((e) => e.type === "run.started").map((e) => e.run_id));
    assert.deepEqual(g.order, turnOf(events).runs.map((r) => r.id));
    assert.deepEqual(Object.keys(g.nodes).sort(), [...g.order].sort());
    assert.equal(g.nodes[g.order[0]].role, "root");
    assert.equal(g.turn.id, events[0].turn_id);
    assert.equal(g.seq, events.length);
  }
});

test("graph: one delegation edge per worker", () => {
  for (const events of [orch, swarm, refineStream()]) {
    const g = final(events);
    const workers = g.order.filter((id) => g.nodes[id].role === "worker");
    const delegate = g.edges.filter((e) => e.kind === "delegate");
    assert.deepEqual(delegate.map((e) => e.to), workers);
    for (const e of delegate) {
      assert.equal(e.from, g.nodes[e.to].parent);
      assert.equal(e.state, "done");
    }
    assert.equal(new Set(g.edges.map((e) => e.id)).size, g.edges.length, "edge ids are unique");
  }
  assert.deepEqual(final(single).edges, []);
});

test("graph: a result edge appears with the tool's tool.completed and carries its data class", () => {
  const all = states(orch);
  const before = upTo(orch, all, (e) => e.type === "run.completed" && e.run_id === "r_b000000000000001");
  assert.equal(before.edges.filter((e) => e.kind === "result").length, 0);
  const g = all[all.length - 1];
  assert.deepEqual(g.edges.filter((e) => e.kind === "result").map((e) => [e.from, e.to, e.state, e.data_class]), [
    ["r_b000000000000001", "r_b000000000000000", "done", "internal"],
    ["r_b000000000000002", "r_b000000000000000", "done", "external"],
  ]);
  const members = final(swarm).edges.filter((e) => e.kind === "result");
  assert.equal(members.length, 3, "one per member of the swarm call");
  assert.ok(members.every((e) => e.to === "r_c000000000000000" && e.data_class === "external"));
});

test("graph: handoff edges from after", () => {
  const g = final(refineStream());
  const handoff = g.edges.filter((e) => e.kind === "handoff");
  assert.deepEqual(handoff.map((e) => [e.from, e.to]), [[W(1), W(2)], [W(2), W(3)], [W(3), W(4)]]);
  assert.ok(handoff.every((e) => e.state === "done"));
  assert.ok(handoff.every((e) => e.data_class === "external"), "the report carries what its writer held");
  assert.equal(final(swarm).edges.filter((e) => e.kind === "handoff").length, 0, "a panel hands nothing on");
  // a run named in `after` that never started makes no edge
  const s = script();
  s.turn();
  s.run(ROOT);
  s.worker(W(1), null, { after: ["r_ffffffffffffffff", W(1), 7] });
  assert.equal(final(s.events).edges.filter((e) => e.kind === "handoff").length, 0);
});

test("graph: a denied delegate is an edge with state denied and no node", () => {
  const s = script();
  s.turn();
  s.run(ROOT);
  s.call(ROOT, 1);
  s.tool(ROOT, "k_d000000000000009", "delegate", { decision: "deny", rule: "limit" });
  s.toolDone(ROOT, "k_d000000000000009", { status: "denied" });
  s.tool(ROOT, "k_d00000000000000a", "swarm");
  s.toolDone(ROOT, "k_d00000000000000a", { status: "denied" });
  const g = final(s.events);
  assert.deepEqual(g.order, [ROOT]);
  assert.deepEqual(g.edges.map((e) => [e.from, e.to, e.kind, e.state]), [[ROOT, null, "delegate", "denied"], [ROOT, null, "delegate", "denied"]]);
  const layout = G.layoutTree(g);
  assert.equal(layout.edges.length, 2);
  assert.ok(layout.edges.every((e) => e.points.length === 2));
});

/* ---------- states ---------- */

test("graph: the state sequence per node at named events", () => {
  const at = (events, all, pred, run) => upTo(events, all, pred).nodes[run].state;
  // single mode, one tool call that asks
  let all = states(single), run = "r_a000000000000001";
  assert.equal(at(single, all, by(single, "run.started"), run), "queued");
  assert.equal(at(single, all, by(single, "run.tools"), run), "queued");
  assert.equal(at(single, all, by(single, "step.started"), run), "thinking");
  assert.equal(at(single, all, by(single, "reasoning.delta"), run), "writing");
  assert.equal(at(single, all, by(single, "message.completed", run), run), "queued", "the user's message changes nothing");
  assert.equal(at(single, all, (e) => e.type === "message.completed" && e.role === "assistant", run), "thinking");
  assert.equal(at(single, all, by(single, "tool.started"), run), "tool");
  assert.equal(at(single, all, by(single, "approval.requested"), run), "approval");
  assert.deepEqual(upTo(single, all, by(single, "approval.requested")).nodes[run].activity, { kind: "approval", name: "docs__search", more: 0 });
  assert.equal(at(single, all, by(single, "approval.resolved"), run), "tool");
  assert.equal(at(single, all, by(single, "tool.completed"), run), "thinking");
  assert.equal(at(single, all, by(single, "text.delta"), run), "writing");
  assert.equal(at(single, all, by(single, "run.completed"), run), "done");
  assert.equal(all[all.length - 1].nodes[run].activity, null);

  // an orchestrator waits for its workers, whatever they do meanwhile
  all = states(orch);
  const root = "r_b000000000000000", logs = "r_b000000000000001", research = "r_b000000000000002";
  assert.equal(at(orch, all, by(orch, "tool.started", root), root), "waiting_workers");
  assert.equal(at(orch, all, by(orch, "run.started", logs), logs), "queued");
  assert.equal(at(orch, all, by(orch, "tool.started", logs), logs), "tool");
  assert.equal(at(orch, all, by(orch, "tool.started", logs), root), "waiting_workers");
  assert.equal(at(orch, all, by(orch, "run.completed", logs), logs), "done");
  assert.equal(at(orch, all, by(orch, "run.completed", logs), research), "thinking");
  assert.equal(at(orch, all, by(orch, "run.completed", research), root), "waiting_workers", "until the calls themselves have ended");
  assert.equal(at(orch, all, by(orch, "taint.changed"), root), "thinking");
  assert.equal(at(orch, all, by(orch, "run.completed", root), root), "done");

  // a swarm on a one-slot model: two members wait for the slot, and say for what
  all = states(swarm);
  const r0 = "r_c000000000000000", r2 = "r_c000000000000002", r3 = "r_c000000000000003";
  const waiting = upTo(swarm, all, by(swarm, "run.waiting", r3));
  assert.equal(waiting.nodes[r2].state, "queued");
  assert.deepEqual(waiting.nodes[r2].waiting, { waiting_for: "worker_slot", model: "coder", position: 1, wait_ms: null });
  assert.deepEqual(waiting.nodes[r3].activity, { kind: "waiting", name: "worker_slot", more: 0 });
  assert.equal(waiting.nodes[r3].waiting.position, 2);
  assert.equal(at(swarm, all, by(swarm, "run.tools", r2), r2), "queued");
  assert.equal(upTo(swarm, all, by(swarm, "run.tools", r2)).nodes[r2].waiting, null, "the wait ends with the run's run.tools");
  assert.equal(at(swarm, all, by(swarm, "step.started", r2), r2), "thinking");
  assert.equal(at(swarm, all, by(swarm, "swarm.started"), r0), "waiting_workers");
  assert.deepEqual(upTo(swarm, all, by(swarm, "swarm.started")).nodes[r0].activity, { kind: "workers", name: "swarm", more: 0 });
  assert.equal(at(swarm, all, by(swarm, "artifact.written"), r0), "tool");
  assert.equal(at(swarm, all, by(swarm, "turn.completed"), r0), "done");
});

test("graph: waiting for the model, a retry, a failover and a spill", () => {
  const s = script();
  s.turn();
  s.run(ROOT, { selection: { requested: "coder-fast", chosen: "coder-fast", reason: "user_choice", candidates: [] }, model: "coder-fast" });
  s.push("run.tools", { run_id: ROOT, offered: [], withheld: [] });
  s.push("step.started", { run_id: ROOT, step: 1 });
  s.push("run.waiting", { run_id: ROOT, waiting_for: "model_slot", model: "coder-fast", position: 2, wait_ms: null });
  let g = final(s.events);
  assert.equal(g.nodes[ROOT].state, "waiting_model");
  assert.deepEqual(g.nodes[ROOT].activity, { kind: "waiting", name: "model_slot", more: 0 });
  assert.match(G.activityText(g.nodes[ROOT]), /waiting for coder-fast \(2 ahead\)/);
  assert.deepEqual(g.spans.map((x) => [x.kind, x.t1]), [["model_wait", null]], "the call has waited since its step began");

  s.push("run.waiting", { run_id: ROOT, waiting_for: "retry", model: "coder-fast", position: 1, wait_ms: 4000 });
  s.push("notice", { level: "warn", code: "gateway_retry", message: "x", run_id: ROOT });
  g = final(s.events);
  assert.equal(g.nodes[ROOT].state, "waiting_model", "a notice about the run is not the run going on");
  assert.match(G.activityText(g.nodes[ROOT]), /coder-fast is not answering; trying again in 4 s/);
  assert.deepEqual(g.nodes[ROOT].notices, ["gateway_retry"]);
  assert.deepEqual(g.spans.map((x) => x.kind), ["model_wait", "retry"]);

  s.push("model.failover", { run_id: ROOT, from: "coder-fast", to: "coder", reason: "not_answering",
                             selection: { requested: "coder-fast", chosen: "coder", reason: "failover", candidates: [] } });
  g = final(s.events);
  assert.equal(g.nodes[ROOT].model, "coder");
  assert.equal(g.nodes[ROOT].model_wanted, "coder-fast");
  assert.equal(G.reasonText(g.nodes[ROOT]), "coder-fast is not answering");
  assert.equal(g.nodes[ROOT].state, "thinking", "the wait is over");

  s.push("model.info", { run_id: ROOT, message_id: "m_1", requested: "coder", answered: "coder", fallback: false });
  g = final(s.events);
  assert.deepEqual(g.spans.map((x) => [x.kind, x.label, x.t1 == null]), [["model_wait", "coder-fast", false], ["retry", "coder-fast", false], ["model", "coder", true]]);

  // an admin's hold is a wait for the model, not a retry
  const held = script();
  held.turn();
  held.run(ROOT);
  held.push("step.started", { run_id: ROOT, step: 1 });
  held.push("run.waiting", { run_id: ROOT, waiting_for: "hold", model: "coder", position: 0, wait_ms: 300000 });
  const h = final(held.events);
  assert.equal(h.nodes[ROOT].state, "waiting_model");
  assert.equal(G.activityText(h.nodes[ROOT]), "coder is switched off by an admin; trying it again in 300 s");
  assert.deepEqual(h.spans.map((x) => x.kind), ["model_wait"]);

  // a spill: the run starts on another model than the one its task names first
  const spill = script();
  spill.turn();
  spill.run(ROOT);
  spill.worker(W(1), null, { model: "coder", selection: { requested: "coder-fast", chosen: "coder", reason: "spill_busy", candidates: [] } });
  const n = final(spill.events).nodes[W(1)];
  assert.deepEqual([n.model, n.model_wanted], ["coder", "coder-fast"]);
  assert.equal(G.reasonText(n), "coder-fast was busy");
  assert.match(G.describe(n), /on coder \(coder-fast was busy\)/);

  // the budget breaker: another model answered than the one that was asked
  const breaker = script();
  breaker.turn();
  breaker.run(ROOT, { model: "frontier/claude-fable-5-2" });
  breaker.push("step.started", { run_id: ROOT, step: 1 });
  breaker.push("model.info", { run_id: ROOT, message_id: "m_1", requested: "frontier/claude-fable-5-2", answered: "coder", fallback: true });
  const b = final(breaker.events).nodes[ROOT];
  assert.deepEqual([b.model, b.model_wanted], ["coder", "frontier/claude-fable-5-2"]);
  assert.equal(G.reasonText(b), "the budget breaker answered");
});

test("graph: the same object back for every delta after a message's first", () => {
  for (const events of Object.values(TRANSCRIPTS)) {
    let g = G.newGraph();
    const seen = new Set();
    for (const e of events) {
      const next = G.reduceGraph(g, deepFreeze(e));
      if (e.type === "reasoning.delta" || e.type === "text.delta") {
        if (seen.has(e.message_id)) assert.equal(next, g, e.type + " " + e.seq);
        else assert.notEqual(next, g);
        seen.add(e.message_id);
      }
      g = deepFreeze(next);
    }
  }
  // what an event does not touch is still the object it was
  const all = states(orch);
  const i = orch.findIndex(by(orch, "step.started", "r_b000000000000001"));
  assert.equal(all[i].nodes.r_b000000000000000, all[i - 1].nodes.r_b000000000000000);
  assert.equal(all[i].edges, all[i - 1].edges);
  assert.equal(all[i].swarms, all[i - 1].swarms);
  assert.notEqual(all[i].nodes.r_b000000000000001, all[i - 1].nodes.r_b000000000000001);
  // an event that is no event, and a delta of a run nobody started
  const g = all[all.length - 1];
  assert.equal(G.reduceGraph(g, null), g);
  assert.equal(G.reduceGraph(g, {}), g);
  assert.equal(G.reduceGraph(g, { type: "text.delta", run_id: "r_ffffffffffffffff", message_id: "m", text: "x" }), g);
});

test("graph: frozen inputs are never mutated", () => {
  for (const events of [...Object.values(TRANSCRIPTS), refineStream(), manyWorkers(70)]) {
    const all = states(events);                 // every graph and every event is frozen: a write would throw
    const g = all[all.length - 1];
    const before = JSON.stringify(g);
    G.layoutTree(g, { nodeW: 200, nodeH: 100, gapX: 20, gapY: 30 });
    G.laneLayout(g, { width: 500, now: null });
    G.totals(g, null);
    for (const id of g.order) { G.describe(g.nodes[id]); G.labels(g.nodes[id]); }
    for (const id of Object.keys(g.swarms)) G.roundVerdicts(g, id);
    assert.equal(G.closeGraph(g, "interrupted"), g, "a turn that has ended has nothing to close");
    assert.equal(JSON.stringify(g), before);
    for (const mid of all.slice(0, -1)) deepFreeze(G.closeGraph(mid, "interrupted"));
  }
  const entry = deepFreeze({ name: "t", pattern: "refine", rounds: 2, members: [{ name: "a", role: "code", count: 1, model: "coder" }, { name: "c", role: "review", count: 1, model: "coder" }] });
  assert.equal(G.fromSpec(entry, deepFreeze({ items: ["x"] })).order.length, 6);
});

/* ---------- against the Turn ---------- */

test("graph: per-run status, steps, usage and cost equal the Turn's", () => {
  for (const [name, events] of Object.entries(TRANSCRIPTS)) {
    const g = final(events), turn = turnOf(events);
    assert.equal(g.turn.status, turn.status, name);
    assert.equal(g.turn.mode, turn.mode);
    assert.equal(g.turn.t0, turn.started);
    assert.equal(g.turn.t1, turn.ended);
    for (const run of turn.runs) {
      const n = g.nodes[run.id];
      assert.equal(STATUS[n.state], run.status, name + " " + run.id);
      assert.equal(n.step, run.steps);
      assert.deepEqual(n.usage, run.usage);
      assert.equal(n.cost_usd, run.cost_usd);
      assert.equal(n.parent, run.parent_run_id);
      assert.equal(n.task_type, run.task_type);
      assert.equal(n.goal, run.goal);
      assert.equal(n.model, run.model_answered);
      assert.equal(n.swarm, run.swarm_id);
      assert.equal(n.member, run.member);
      assert.equal(n.max_steps, run.max_steps);
    }
    for (const s of turn.swarms) {
      const mine = g.swarms[s.id];
      assert.deepEqual([mine.name, mine.pattern, mine.status, mine.verdict, mine.stop_reason, mine.round, mine.done, mine.total],
        [s.name, s.pattern, s.status, s.verdict, s.stop_reason, s.rounds, s.runs, s.runs_max]);
      assert.deepEqual(mine.tally, s.tally);
    }
    assert.equal(Object.keys(g.swarms).length, turn.swarms.length);
  }
  // while it runs, a node counts the messages it has received
  const all = states(orch);
  const mid = upTo(orch, all, (e) => e.type === "tool.completed" && e.run_id === "r_b000000000000001");
  assert.equal(mid.nodes.r_b000000000000001.usage.prompt_tokens > 0, true);
  assert.equal(mid.nodes.r_b000000000000000.cost_usd, 0.0232);
});

test("graph: the timing a call reports is on its node and its span", () => {
  const g = final(swarm);
  assert.equal(g.nodes.r_c000000000000001.tps, 73.2, "the last call's completion_tps");
  assert.equal(g.nodes.r_c000000000000000.tps, 88.0);
  assert.equal(final(single).nodes.r_a000000000000001.tps, null, "a version 1 stream has no timing");
  const calls = g.spans.filter((s) => s.kind === "model" && s.lane === "r_c000000000000001");
  assert.deepEqual(calls.map((s) => s.tps), [67.8, 73.2]);
  assert.deepEqual(g.nodes.r_c000000000000000.notices, ["model_down"]);
  assert.deepEqual(g.nodes.r_c000000000000000.taint, ["external"]);
  assert.deepEqual(g.turn.taint, ["external"]);
  assert.equal(g.turn.limits.delegations, 8);
});

/* ---------- spans ---------- */

test("graph: spans closed and non-negative", () => {
  const kinds = new Set(["queue", "model_wait", "model", "tool", "approval", "retry"]);
  for (const events of [...Object.values(TRANSCRIPTS), refineStream()]) {
    const all = states(events);
    for (const g of all) {
      for (const s of g.spans) {
        assert.ok(kinds.has(s.kind), s.kind);
        assert.ok(Object.hasOwn(g.nodes, s.lane));
        assert.ok(s.t1 == null || s.t1 >= s.t0, s.id);
        assert.ok(s.t0 >= g.turn.t0);
      }
      assert.equal(new Set(g.spans.map((s) => s.id)).size, g.spans.length);
    }
    const g = all[all.length - 1];
    assert.ok(g.spans.length > 0);
    assert.ok(g.spans.every((s) => s.t1 != null && s.t1 <= g.turn.t1), "every span of an ended turn is closed");
    assert.deepEqual(g.runs, {}, "and no run is open");
  }
  // the swarm transcript: two members queued for the slot, a tool span per call, the approval inside its tool
  const g = final(swarm);
  assert.deepEqual(g.spans.filter((s) => s.kind === "queue").map((s) => [s.lane, s.label]), [["r_c000000000000002", "coder"], ["r_c000000000000003", "coder"]]);
  const queued = g.spans.find((s) => s.kind === "queue" && s.lane === "r_c000000000000003");
  assert.equal(queued.t0, g.nodes.r_c000000000000003.started, "the wait began when the run did");
  assert.equal(queued.t1, swarm.find(by(swarm, "run.tools", "r_c000000000000003")).ts);
  const one = final(single);
  const tool = one.spans.find((s) => s.kind === "tool"), ask = one.spans.find((s) => s.kind === "approval");
  assert.ok(ask.t0 >= tool.t0 && ask.t1 <= tool.t1);
  assert.deepEqual([tool.label, tool.status, ask.status], ["docs__search", "ok", "allow"]);
});

test("graph: the sum of span cost equals the turn's", () => {
  for (const [name, events] of Object.entries(TRANSCRIPTS)) {
    const g = final(events);
    const end = events[events.length - 1];
    const sum = g.spans.reduce((a, s) => a + (s.cost_usd ?? 0), 0);
    assert.ok(Math.abs(sum - end.cost_usd) < 1e-9, name + ": " + sum + " != " + end.cost_usd);
    const byRun = Object.fromEntries(g.order.map((id) => [id, 0]));
    for (const s of g.spans) byRun[s.lane] += s.cost_usd ?? 0;
    for (const id of g.order) assert.ok(Math.abs(byRun[id] - g.nodes[id].cost_usd) < 1e-9, name + " " + id);
    const t = G.totals(g, null);
    assert.ok(Math.abs(Object.values(t.cost_by_model).reduce((a, b) => a + b, 0) - end.cost_usd) < 1e-9);
    assert.ok(g.spans.filter((s) => s.kind !== "model").every((s) => s.cost_usd == null), "only a model call costs");
  }
});

test("graph: totals by kind, by model and by run", () => {
  const g = final(swarm);
  const t = G.totals(g, null);
  assert.equal(t.wall_ms, Math.round((g.turn.t1 - g.turn.t0) * 1000));
  assert.deepEqual(Object.keys(t.by_kind), ["model", "tool", "approval", "queue", "retry"]);
  assert.equal(t.by_kind.queue, 9250, "the two members that waited for the slot");
  assert.equal(t.by_kind.tool, 750, "file_read and artifact_write; the swarm call's time is its members'");
  assert.deepEqual(Object.keys(t.tps_by_model), ["coder"]);
  assert.equal(t.tps_by_model.coder, 78.1);
  assert.deepEqual(t.tokens_by_run, { r_c000000000000000: 3424, r_c000000000000001: 1420, r_c000000000000002: 412, r_c000000000000003: 398 });
  assert.deepEqual(G.totals(final(single), null).tps_by_model, {});
  // a turn that still runs: an open span ends at `now`
  const live = final(single.slice(0, single.findIndex(by(single, "model.info")) + 1));
  const t0 = live.spans[0].t0;
  assert.equal(G.totals(live, t0 + 5).by_kind.model, 5000);
  assert.equal(G.totals(live, null).by_kind.model, Math.round((live.ts - t0) * 1000));
});

/* ---------- a journal, and a turn that just ends ---------- */

/* What the journal keeps of a stream (9.13): no delta, no text, a tool name only when the run was offered it. */
function journal(events) {
  const TEXT = ["text", "reasoning", "arguments", "preview", "message", "reason", "detail"];
  return events.filter((e) => e.type !== "reasoning.delta" && e.type !== "text.delta").map((e) => {
    const out = { ...e };
    for (const k of TEXT) delete out[k];
    return out;
  });
}

test("graph: the journal of a turn gives the nodes, edges, states and swarms of its stream", () => {
  for (const events of [...Object.values(TRANSCRIPTS), refineStream()]) {
    const live = final(events), stored = final(journal(events));
    assert.deepEqual(stored.nodes, live.nodes);
    assert.deepEqual(stored.order, live.order);
    assert.deepEqual(stored.edges, live.edges);
    assert.deepEqual(stored.swarms, live.swarms);
    assert.deepEqual(stored.turn, live.turn);
    assert.deepEqual(stored.spans.map((s) => [s.lane, s.kind, s.t0, s.t1]), live.spans.map((s) => [s.lane, s.kind, s.t0, s.t1]));
  }
});

test("graph: closeGraph closes a turn whose journal just ends", () => {
  const cut = swarm.slice(0, swarm.findIndex(by(swarm, "step.started", "r_c000000000000002")) + 1);
  const open = deepFreeze(final(cut));
  assert.equal(open.turn.status, "running");
  const g = G.closeGraph(open, "interrupted");
  assert.notEqual(g, open);
  assert.equal(g.turn.status, "interrupted");
  assert.equal(g.turn.t1, cut[cut.length - 1].ts);
  assert.deepEqual(g.order.map((id) => g.nodes[id].state), ["interrupted", "done", "interrupted", "interrupted"]);
  assert.ok(g.order.every((id) => g.nodes[id].activity === null && g.nodes[id].waiting === null));
  assert.ok(g.spans.every((s) => s.t1 != null && s.t1 >= s.t0));
  assert.deepEqual(g.edges.filter((e) => e.kind === "delegate").map((e) => e.state), ["done", "failed", "failed"]);
  assert.equal(g.swarms.s_c000000000000001.status, "interrupted");
  assert.deepEqual(g.runs, {});
  assert.equal(G.closeGraph(g, "interrupted"), g, "closing twice changes nothing");
  assert.equal(G.closeGraph(open, "running"), open, "a turn that still runs is left open");
  assert.equal(G.closeGraph(open, "no such status").turn.status, "interrupted");
  assert.deepEqual(G.closeGraph(open, "cancelled").order.map((id) => G.closeGraph(open, "cancelled").nodes[id].state), ["cancelled", "done", "cancelled", "cancelled"]);
  // a stream that ends with turn.completed while a run is open (a hard cancel) closes it the same way
  const hard = [...cut, { ...swarm[swarm.length - 1], status: "cancelled", seq: cut.length + 1, ts: cut[cut.length - 1].ts + 1 }];
  const ended = final(hard);
  assert.deepEqual(ended.order.map((id) => ended.nodes[id].state), ["cancelled", "done", "cancelled", "cancelled"]);
  assert.deepEqual(ended.runs, {});
});

/* ---------- layout ---------- */

const overlap = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;

test("graph: layout boxes do not overlap and are deterministic", () => {
  const dims = { nodeW: 220, nodeH: 114, gapX: 28, gapY: 40 };
  for (const events of [...Object.values(TRANSCRIPTS), refineStream(), manyWorkers(9), manyWorkers(70)]) {
    const g = final(events);
    const layout = G.layoutTree(g, dims);
    assert.deepEqual(G.layoutTree(g, dims), layout);
    assert.deepEqual(G.layoutTree(final(events), dims), layout, "the same stream, the same picture");
    const boxes = Object.values(layout.nodes);
    for (let i = 0; i < boxes.length; i++) {
      assert.deepEqual([boxes[i].w, boxes[i].h], [220, 114]);
      assert.ok(boxes[i].x >= 0 && boxes[i].y >= 0 && boxes[i].x + boxes[i].w <= layout.width && boxes[i].y + boxes[i].h <= layout.height);
      for (let j = i + 1; j < boxes.length; j++) assert.ok(!overlap(boxes[i], boxes[j]), i + " overlaps " + j);
    }
    const root = layout.nodes[g.order[0]];
    for (const id of Object.keys(layout.nodes)) if (id !== g.order[0]) assert.ok(layout.nodes[id].y >= root.y + root.h, "top-down: the root is above");
    for (const edge of layout.edges) {
      assert.ok(edge.points.length >= 2);
      for (const [x, y] of edge.points) assert.ok(Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0 && x <= layout.width && y <= layout.height);
    }
    // a frame holds its members and no other node
    for (const group of layout.groups) {
      for (const id of Object.keys(layout.nodes)) {
        const inside = id !== G.MORE_ID && g.nodes[id].swarm === group.id;
        const b = layout.nodes[id];
        const within = b.x >= group.x && b.y >= group.y && b.x + b.w <= group.x + group.w && b.y + b.h <= group.y + group.h;
        assert.equal(within, inside, id);
        if (!inside) assert.ok(!overlap(b, group), id + " overlaps a frame");
      }
    }
  }
  assert.deepEqual(G.layoutTree(final(swarm), dims).groups.map((x) => x.id), ["s_c000000000000001"]);
  assert.deepEqual(G.layoutTree(G.newGraph()), { width: 0, height: 0, nodes: {}, edges: [], groups: [], more: 0 });
  // a size that is no size is replaced, never used
  const odd = G.layoutTree(final(orch), { nodeW: "9999", nodeH: NaN, gapX: -4, gapY: Infinity });
  assert.deepEqual(odd, G.layoutTree(final(orch)));
});

test("agent map caps its nodes", () => {
  const max = contracts().map_nodes_max;
  assert.equal(G.MAP_NODES_MAX, max);
  const exact = final(manyWorkers(max - 1));
  assert.equal(exact.order.length, max);
  const all = G.layoutTree(exact);
  assert.equal(Object.keys(all.nodes).length, max);
  assert.equal(all.more, 0);
  assert.ok(!Object.hasOwn(all.nodes, G.MORE_ID));

  const g = final(manyWorkers(99));
  assert.equal(g.order.length, 100, "the graph itself holds every run");
  const layout = G.layoutTree(g);
  assert.equal(layout.more, 37);
  assert.deepEqual(Object.keys(layout.nodes).sort(), [...g.order.slice(0, max - 1), G.MORE_ID].sort(), "the first 63 and one more");
  assert.ok(layout.edges.every((e) => !g.order.slice(max - 1).some((id) => e.id.endsWith(id))), "no edge to a run that is not drawn");
  assert.deepEqual(G.shownNodes(g), { ids: g.order.slice(0, max - 1), more: 37 });
  const lanes = G.laneLayout(g, { width: 400 });
  assert.equal(lanes.lanes.length, max - 1);
});

test("graph: the lanes of the timeline, their spans and the bands of a swarm's rounds", () => {
  const g = final(refineStream());
  const layout = G.laneLayout(g, { width: 800, now: null });
  assert.deepEqual(layout.lanes.map((l) => [l.id, l.depth, l.group]), [
    [ROOT, 0, null], [W(1), 1, "s_d000000000000001"], [W(2), 1, "s_d000000000000001"], [W(3), 1, "s_d000000000000001"], [W(4), 1, "s_d000000000000001"]]);
  assert.equal(layout.seconds, g.turn.t1 - g.turn.t0);
  assert.equal(layout.spans.length, g.spans.length);
  for (const s of layout.spans) assert.ok(s.x >= 0 && s.w >= 0 && s.x + s.w <= 800.01, JSON.stringify(s));
  assert.deepEqual(layout.bands.map((b) => [b.swarm, b.round]), [["s_d000000000000001", 1], ["s_d000000000000001", 2]]);
  assert.ok(layout.bands[0].x + layout.bands[0].w <= layout.bands[1].x + 0.01, "one round after the other");
  assert.deepEqual(G.roundVerdicts(g, "s_d000000000000001"), { 1: "reject", 2: "approve" });
  assert.deepEqual(G.roundVerdicts(final(swarm), "s_c000000000000001"), { 1: "approve" }, "a panel has one round and the swarm's verdict");
  assert.deepEqual(G.laneLayout(g, { width: 800 }), layout, "deterministic");
  // a running turn: an open span ends at `now`, and the scale follows
  const cut = swarm.slice(0, swarm.findIndex(by(swarm, "step.started", "r_c000000000000001")) + 1);
  const live = final(cut);
  const a = G.laneLayout(live, { width: 600, now: live.ts }), b = G.laneLayout(live, { width: 600, now: live.ts + 30 });
  assert.equal(b.seconds, a.seconds + 30);
  const open = live.spans.find((s) => s.t1 == null && s.kind === "queue");
  assert.ok(Math.abs(b.spans.find((s) => s.id === open.id).x + b.spans.find((s) => s.id === open.id).w - 600) < 0.01, "an open span reaches now");
  assert.deepEqual(G.laneLayout(live, { width: "wide" }).seconds, a.seconds);
  // a turn of a few milliseconds has an axis as long as the turn
  const brief = G.laneLayout({ ...g, turn: { ...g.turn, t1: g.turn.t0 + 0.0049 } }, { width: 800 });
  assert.ok(Math.abs(brief.seconds - 0.0049) < 1e-5, String(brief.seconds));
});

/* ---------- text ---------- */

test("graph: labels are clipped by character count, and describe has the full text", () => {
  assert.deepEqual(G.CLIP, { title: 22, model: 26, line: 30 });
  assert.equal(G.clip("abc", 3), "abc");
  assert.equal(G.clip("abcd", 3), "ab…");
  assert.equal(Array.from(G.clip("😀".repeat(40), 22)).length, 22, "by character, not by code unit");
  const s = script();
  s.turn();
  s.run(ROOT);
  const goal = "<script>alert(1)</script> " + "g".repeat(600);
  s.worker(W(1), null, { member: "m".repeat(80), model: "x".repeat(80), task_type: "t".repeat(80), goal });
  s.push("step.started", { run_id: W(1), step: 1 });
  s.tool(W(1), "k_1", "n".repeat(80));
  const n = final(s.events).nodes[W(1)];
  const text = G.labels(n);
  assert.equal(Array.from(text.title).length, 22);
  assert.equal(Array.from(text.model).length, 26);
  assert.equal(Array.from(text.activity).length, 30);
  assert.equal(text.wanted, "");
  const full = G.describe(n);
  assert.ok(full.includes(goal) && full.includes("m".repeat(80)) && full.includes("n".repeat(80)) && full.includes("x".repeat(80)));
  assert.equal(G.describe(null), "");
  assert.equal(G.worstClass(["internal", "hostile", "external"]), "hostile");
  assert.equal(G.worstClass(["external", "confidential"]), "confidential");
  assert.equal(G.worstClass([]), null);
  assert.equal(G.worstClass("hostile"), null);
  assert.deepEqual(contracts().data_classes, ["confidential", "private", "hostile", "external", "internal"], "the order worstClass reads");
  assert.match(G.describe(final(swarm).nodes.r_c000000000000002), /^reviewer#2 \(review\), ran on coder: done; step 1 of 12; .*74\.3 tok\/s.*holds external data/);
  assert.equal(G.swarmText(final(swarm).swarms.s_c000000000000001), "review-panel · panel · round 1 · 3 of 3 done · approve (majority)");
});

test("graph: a count that is no believable whole number is not kept", () => {
  const s = script();
  s.turn();
  s.run(ROOT, { max_steps: 1e12, round: "3" });
  s.worker(W(1), null, { max_steps: "12", round: -1 });
  s.worker(W(2), null, { max_steps: 2.5, round: 1e9 });
  s.push("run.waiting", { run_id: W(1), waiting_for: "worker_slot", model: "coder", position: 1e15, wait_ms: "soon" });
  s.push("step.started", { run_id: ROOT, step: 1e9 });
  s.push("swarm.started", { swarm_id: "s_1", run_id: ROOT, tool_call_id: "k", name: "t", pattern: "polka", members: [], rounds_max: 1e9, runs_max: "many" });
  s.push("swarm.progress", { swarm_id: "s_1", run_id: ROOT, round: 1e9, phase: "spawn", done: -5, total: 4.5 });
  s.done(W(2), 1e9);
  const g = final(s.events);
  assert.deepEqual([g.nodes[ROOT].max_steps, g.nodes[ROOT].round, g.nodes[ROOT].step], [null, null, 0]);
  assert.deepEqual([g.nodes[W(1)].max_steps, g.nodes[W(1)].round], [null, null]);
  assert.deepEqual([g.nodes[W(2)].max_steps, g.nodes[W(2)].round, g.nodes[W(2)].step], [null, null, 0]);
  assert.deepEqual(g.nodes[W(1)].waiting, { waiting_for: "worker_slot", model: "coder", position: null, wait_ms: null });
  const sw = g.swarms.s_1;
  assert.deepEqual([sw.pattern, sw.rounds_max, sw.runs_max, sw.total, sw.round, sw.done], [null, null, null, null, null, 0]);
  const layout = G.layoutTree(g);
  for (const b of Object.values(layout.nodes)) assert.ok([b.x, b.y, b.w, b.h].every((v) => Number.isFinite(v) && v >= 0 && v < 5000));
  // an event without a ts happens at the time of the one before it
  const untimed = final([...s.events, { type: "step.started", run_id: W(1), step: 1, seq: 99 }]);
  assert.equal(untimed.ts, g.ts);
  assert.ok(untimed.spans.every((x) => Number.isFinite(x.t0)));
});

/* ---------- a team before it runs ---------- */

/* The teams the model index ships (section 10), as the catalogue lists them. */
const SHIPPED = [
  { name: "review-panel", origin: "index", pattern: "panel", rounds: 1, runs_max: 3, runs_at_once: 1, members: [{ name: "reviewer", role: "review", count: 3, model: "coder" }] },
  { name: "draft-and-critique", origin: "index", pattern: "refine", rounds: 2, runs_max: 5, runs_at_once: 1,
    members: [{ name: "author", role: "code", count: 1, model: "coder" }, { name: "critic", role: "review", count: 1, model: "coder" }] },
  { name: "research-map", origin: "index", pattern: "map", rounds: 1, runs_max: null, runs_at_once: 2, members: [{ name: "researcher", role: "research", count: 1, model: "coder-fast" }] },
  { name: "incident-triage", origin: "index", pattern: "pipeline", rounds: 1, runs_max: 3, runs_at_once: 1,
    members: [{ name: "collect", role: "logs", count: 1, model: "coder" }, { name: "assess", role: "security", count: 1, model: "coder" }, { name: "summary", role: "summarise", count: 1, model: "coder" }] },
];
const planned = (g) => g.order.filter((id) => g.nodes[id].role === "worker");
const handoffs = (g) => g.edges.filter((e) => e.kind === "handoff").map((e) => [g.nodes[e.from].member, g.nodes[e.to].member]);

test("graph.fromSpec: the planned graph of each shipped team has runs_max nodes and the handoffs of its pattern", () => {
  const items = ["llama.cpp", "vllm", "ollama"];
  for (const entry of SHIPPED) {
    const g = G.fromSpec(deepFreeze(entry), { items: entry.pattern === "map" ? items : null });
    assert.equal(planned(g).length, entry.runs_max ?? items.length, entry.name);
    assert.equal(g.nodes[g.order[0]].role, "root");
    assert.ok(g.order.every((id) => g.nodes[id].state === "planned"));
    assert.deepEqual(g.edges.filter((e) => e.kind === "delegate").map((e) => e.to), planned(g), "one delegation edge per planned run");
    assert.ok(g.edges.every((e) => e.state === "pending"));
    assert.equal(g.turn.status, "planned");
    const s = g.swarms.planned;
    assert.deepEqual([s.name, s.pattern, s.status, s.total], [entry.name, entry.pattern, "planned", planned(g).length]);
    assert.ok(planned(g).every((id) => g.nodes[id].swarm === "planned" && g.nodes[id].parent === "root"));
    assert.deepEqual(G.layoutTree(g).groups.map((x) => x.id), ["planned"]);
    assert.deepEqual(g.spans, []);
  }
  const [panel, refine, map, pipeline] = SHIPPED.map((entry) => G.fromSpec(entry, { items: entry.pattern === "map" ? items : null }));
  assert.deepEqual(planned(panel).map((id) => panel.nodes[id].member), ["reviewer#1", "reviewer#2", "reviewer#3"]);
  assert.deepEqual(handoffs(panel), []);
  assert.deepEqual(planned(panel).map((id) => [panel.nodes[id].model, panel.nodes[id].task_type]), [["coder", "review"], ["coder", "review"], ["coder", "review"]]);
  assert.deepEqual(planned(refine).map((id) => [refine.nodes[id].member, refine.nodes[id].round]), [["author", 1], ["critic", 1], ["author", 1], ["critic", 2], ["author", 2]]);
  assert.deepEqual(handoffs(refine), [["author", "critic"], ["critic", "author"], ["author", "critic"], ["critic", "author"]], "author -> critic -> author per round");
  assert.deepEqual(handoffs(pipeline), [["collect", "assess"], ["assess", "summary"]], "stage k -> k + 1");
  assert.deepEqual(planned(map).map((id) => [map.nodes[id].member, map.nodes[id].goal]), [["researcher#1", "llama.cpp"], ["researcher#2", "vllm"], ["researcher#3", "ollama"]]);
  assert.deepEqual(handoffs(map), []);

  // the live graph of the same pattern later shows these handoffs: as far as it got
  const live = final(refineStream());
  assert.deepEqual(handoffs(live), handoffs(refine).slice(0, handoffs(live).length));
  assert.deepEqual(planned(live).map((id) => live.nodes[id].member), planned(refine).slice(0, planned(live).length).map((id) => refine.nodes[id].member));
  // and the panel of the third transcript the members of the planned panel
  const ran = final(swarm);
  assert.deepEqual(planned(ran).map((id) => ran.nodes[id].member), planned(panel).map((id) => panel.nodes[id].member));
  assert.deepEqual(handoffs(ran), handoffs(panel));
});

test("graph.fromSpec: a map without items, the composed form, and values that are no team", () => {
  const map = G.fromSpec(SHIPPED[2]);
  assert.deepEqual(planned(map).map((id) => map.nodes[id].member), ["researcher x n"], "one node and x n");
  assert.equal(map.swarms.planned.total, null);
  assert.equal(G.swarmText(map.swarms.planned), "research-map · one worker per item");
  assert.equal(G.swarmText(G.fromSpec(SHIPPED[0]).swarms.planned), "review-panel · panel · 3 runs");

  const composed = G.fromSpec({ pattern: "fanout", roles: ["research"], count: 3 });
  assert.deepEqual(planned(composed).map((id) => composed.nodes[id].member), ["research#1", "research#2", "research#3"]);
  assert.equal(composed.swarms.planned.name, "custom-fanout");
  const two = G.fromSpec({ pattern: "pipeline", roles: ["logs", "summarise"] });
  assert.deepEqual(handoffs(two), [["logs", "summarise"]]);
  const loop = G.fromSpec({ pattern: "refine", roles: ["code", "review"], rounds: 1 });
  assert.equal(planned(loop).length, 3, "1 + 2 x rounds");

  // counts beyond the limits of a team are not drawn as asked
  const big = G.fromSpec({ pattern: "panel", members: [{ name: "v", role: "review", count: 1e9 }], rounds: 1e9 });
  assert.equal(planned(big).length, 1);
  assert.equal(planned(G.fromSpec({ pattern: "refine", roles: ["a", "b"], rounds: 99 })).length, 3);
  assert.equal(planned(G.fromSpec({ pattern: "map", roles: ["a"] }, { items: Array.from({ length: 40 }, (_x, i) => "item " + i) })).length, 12);
  assert.equal(planned(G.fromSpec({ pattern: "fanout", roles: ["a", "b", "c", "d", "e", "f", "g", "h"] })).length, 6);
  for (const junk of [null, undefined, 7, "panel", {}, { pattern: "polka" }, { pattern: "panel", members: "x" }, { members: [null, 3] }]) {
    const g = G.fromSpec(junk);
    assert.equal(g.nodes.root.role, "root");
    assert.ok(g.order.length >= 1);
  }
});

test("graph: a team's frame counts its members' runs between two swarm.progress events, and a stopped run is not done", () => {
  // the engine says `swarm.progress` once per phase: all three reviewers end between `spawn` and `vote`
  const ended = (run) => swarm.findIndex(by(swarm, "run.completed", run)) + 1;
  const vote = swarm.findIndex((e) => e.type === "swarm.progress" && e.phase === "vote");
  assert.ok(ended("r_c000000000000002") <= vote, "the second reviewer ends before the vote is said");
  const mid = final(swarm.slice(0, ended("r_c000000000000002")));
  assert.equal(mid.nodes.r_c000000000000001.state, "done");
  assert.equal(mid.nodes.r_c000000000000002.state, "done");
  assert.equal(G.swarmText(mid.swarms.s_c000000000000001), "review-panel · panel · round 1 · 2 of 3 done");
  assert.equal(G.swarmText(final(swarm.slice(0, ended("r_c000000000000001"))).swarms.s_c000000000000001), "review-panel · panel · round 1 · 1 of 3 done");

  // the third reviewer is stopped: the engine counts three runs that ended, and two of them are done
  const stopped = swarm.filter((e) => !(e.type === "swarm.progress" && e.phase === "vote")).map((e) => {
    if (e.type === "run.completed" && e.run_id === "r_c000000000000003") return { ...e, status: "cancelled" };
    if (e.type === "swarm.completed") return { ...e, status: "cancelled", stop_reason: "cancelled", verdict: null, tally: null };
    return e;
  });
  const end = final(stopped).swarms.s_c000000000000001;
  assert.deepEqual([end.done, end.stopped, end.failed], [2, 1, 0]);
  assert.equal(G.swarmText(end), "review-panel · panel · round 1 · 2 of 3 done, 1 stopped");
  // a stream that just ends: the member that was still open is closed with the turn's status, and counted
  const cut = G.closeGraph(final(swarm.slice(0, ended("r_c000000000000002"))), "interrupted", true).swarms.s_c000000000000001;
  assert.equal(G.swarmText(cut), "review-panel · panel · round 1 · 2 of 3 done, 1 not completed");
  // a swarm whose runs the graph does not hold is said from the events' own counts
  const bare = final(swarm.filter((e) => e.type.startsWith("swarm.") || e.type === "turn.started" || e.run_id === "r_c000000000000000"));
  assert.equal(G.swarmText(bare.swarms.s_c000000000000001), "review-panel · panel · round 1 · 3 of 3 done · approve (majority)");
});

test("graph: a long name is cut in its middle, so that what tells two of them apart stays", () => {
  assert.equal(G.clipName("reviewer#2", 22), "reviewer#2");
  const cut = [1, 2, 13].map((k) => G.clipName("security-code-reviewer#" + k, 22));
  assert.equal(new Set(cut).size, 3);
  for (const text of cut) assert.equal(Array.from(text).length, 22);
  assert.match(cut[2], /^security.*….*#13$/);
  assert.equal(Array.from(G.clipName("😀".repeat(40), 22)).length, 22, "by character, not by code unit");
  assert.equal(G.clipName(null, 22), "");
});
