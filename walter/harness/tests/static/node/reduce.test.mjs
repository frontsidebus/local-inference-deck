import assert from "node:assert/strict";
import test from "node:test";
import { contracts, deepFreeze, load, replay, upTo, wire } from "./common.mjs";

const R = await load("reduce.js");
const W = await load("words.js");
const S = await load("state.js");
const single = wire("turn-single");
const orch = wire("turn-orchestrator");
const swarm = wire("turn-swarm");

// section 7.4: the fields of a Turn, a run, a message item, a tool item and a swarm; the version 2 ones apart
const V2 = {
  turn: ["trace_id", "swarm", "swarms", "notices", "hits"],
  run: ["selection", "timing", "swarm_id", "member", "round", "after", "max_steps"],
  message: ["timing"],
  tool: ["rule", "timing", "artifact"],
};
const TURN_KEYS = ["id", "status", "reason", "mode", "model", "usage", "cost_usd", "cost_known", "fallback", "started", "ended", "user", "runs", ...V2.turn];
const RUN_KEYS = ["id", "parent_run_id", "role", "task_type", "goal", "delegate_call_id", "model_requested", "model_answered", "fallback", "status", "reason", "steps", "usage", "cost_usd", "items", ...V2.run];
const MESSAGE_KEYS = ["kind", "id", "text", "reasoning", "model", "fallback_from", "synthetic", "finish_reason", "usage", "cost_usd", ...V2.message];
const TOOL_KEYS = ["kind", "id", "call_id", "name", "server", "arguments", "decision", "status", "preview", "result_chars", "truncated", "data_class", "error", "approval", "child_run_id", "duration_ms", ...V2.tool];
const SWARM_KEYS = ["id", "run_id", "tool_call_id", "name", "pattern", "members", "rounds_max", "runs_max", "status", "stop_reason", "rounds", "runs", "verdict", "tally", "usage", "cost_usd"];
const ATTACHMENT_KEYS = ["file_id", "name", "version", "chars", "lines", "classes", "inline"];
const sorted = (a) => [...a].sort();
const usage = (p, c, k, r) => ({ prompt_tokens: p, completion_tokens: c, cached_tokens: k, reasoning_tokens: r });

function assertShape(turn) {
  assert.deepEqual(sorted(Object.keys(turn)), sorted(TURN_KEYS));
  assert.deepEqual(sorted(Object.keys(turn.user)), ["attachments", "id", "text"]);
  for (const file of turn.user.attachments) assert.deepEqual(sorted(Object.keys(file)), sorted(ATTACHMENT_KEYS));
  for (const s of turn.swarms) assert.deepEqual(sorted(Object.keys(s)), sorted(SWARM_KEYS), s.id);
  for (const run of turn.runs) {
    assert.deepEqual(sorted(Object.keys(run)), sorted(RUN_KEYS));
    for (const item of run.items) {
      assert.deepEqual(sorted(Object.keys(item)), sorted(item.kind === "tool" ? TOOL_KEYS : MESSAGE_KEYS), item.id);
    }
  }
}

/* What the transcript states, read straight off its events without the reducer's bookkeeping. */
function stated(events) {
  const runs = new Map();
  for (const e of events) {
    if (e.type === "run.started") runs.set(e.run_id, { order: [], messages: new Map(), tools: new Map(), started: e, completed: null });
    const run = e.run_id ? runs.get(e.run_id) : null;
    if (e.type === "message.completed" && e.role === "assistant") { run.order.push("message:" + e.message_id); run.messages.set(e.message_id, e); }
    if (e.type === "tool.started") { run.order.push("tool:" + e.tool_call_id); run.tools.set(e.tool_call_id, { started: e }); }
    if (e.type === "tool.completed") run.tools.get(e.tool_call_id).completed = e;
    if (e.type === "approval.resolved") run.tools.get(e.tool_call_id).approval = e;
    if (e.type === "run.completed") run.completed = e;
    if (e.type === "model.failover") run.failover = e;
  }
  return runs;
}

function assertStated(turn, events) {
  const runs = stated(events);
  assert.deepEqual(turn.runs.map((r) => r.id), [...runs.keys()], "runs in the order of run.started");
  for (const run of turn.runs) {
    const want = runs.get(run.id);
    assert.deepEqual(run.items.map((i) => i.kind + ":" + i.id), want.order, "items in the order they arrived");
    assert.equal(run.model_requested, want.failover ? want.failover.to : want.started.model);
    assert.deepEqual(run.selection, (want.failover ? want.failover.selection : want.started.selection) ?? null);
    for (const k of ["swarm_id", "member", "round", "after", "max_steps"]) assert.deepEqual(run[k], want.started[k] ?? null, run.id + "." + k);
    assert.deepEqual(run.timing, want.completed.timing ?? null);
    assert.equal(run.role, want.started.role);
    assert.equal(run.parent_run_id, want.started.parent_run_id);
    assert.equal(run.delegate_call_id, want.started.delegate_call_id);
    assert.equal(run.task_type, want.started.task_type);
    assert.equal(run.goal, want.started.goal);
    for (const k of ["status", "reason", "steps", "cost_usd", "model_answered", "fallback"]) assert.equal(run[k], want.completed[k], run.id + "." + k);
    assert.deepEqual(run.usage, want.completed.usage);
    for (const item of run.items) {
      if (item.kind === "message") {
        const m = want.messages.get(item.id);
        for (const k of ["text", "reasoning", "model", "fallback_from", "synthetic", "finish_reason", "cost_usd"]) assert.equal(item[k], m[k], item.id + "." + k);
        assert.deepEqual(item.usage, m.usage);
        assert.deepEqual(item.timing, m.timing ?? null);
      } else {
        const t = want.tools.get(item.id);
        for (const k of ["call_id", "name", "server", "arguments", "decision"]) assert.equal(item[k], t.started[k], item.id + "." + k);
        for (const k of ["status", "preview", "result_chars", "truncated", "data_class", "error", "child_run_id", "duration_ms"]) assert.equal(item[k], t.completed[k], item.id + "." + k);
        assert.deepEqual(item.approval, t.approval ? { decision: t.approval.decision, by: t.approval.by } : null);
        assert.equal(item.rule, t.started.rule ?? null);
        assert.deepEqual(item.timing, t.completed.timing ?? null);
        assert.deepEqual(item.artifact, t.completed.artifact ?? null);
      }
    }
  }
  const done = events[events.length - 1];
  for (const k of ["status", "reason", "cost_usd", "cost_known", "fallback"]) assert.equal(turn[k], done[k], "turn." + k);
  assert.deepEqual(turn.usage, done.usage);
}

test("the event names are the contract's", () => {
  assert.deepEqual(R.EVENT_TYPES, contracts().event_types);
  assert.deepEqual(R.USAGE_KEYS, contracts().usage_keys);
});

test("single transcript: the Turn the transcript states", () => {
  const states = replay(R.reduce, single);
  const turn = states[states.length - 1];
  assertShape(turn);
  assertStated(turn, single);

  assert.equal(turn.id, single[0].turn_id);
  assert.equal(turn.mode, "single");
  assert.equal(turn.model, "coder");
  assert.equal(turn.status, "completed");
  assert.equal(turn.cost_usd, 0);
  assert.equal(turn.cost_known, true);
  assert.equal(turn.fallback, false);
  assert.deepEqual(turn.usage, usage(918, 82, 0, 31));
  assert.equal(turn.started, single[0].ts);
  assert.equal(turn.ended, single[single.length - 1].ts);
  assert.deepEqual(turn.user, { id: "m_a000000000000001", text: "What does the handbook say about log retention?", attachments: [] });

  assert.equal(turn.runs.length, 1);
  const root = turn.runs[0];
  assert.equal(root, R.rootRun(turn));
  assert.deepEqual([root.role, root.parent_run_id, root.model_requested, root.model_answered, root.steps, root.status],
    ["root", null, "coder", "coder", 2, "completed"]);
  assert.equal(root.items.length, 3, "the user's message is not an item of the run");
  const [thought, call, answer] = root.items;
  assert.deepEqual(thought, {
    kind: "message", id: "m_a000000000000002", text: "", reasoning: "The handbook is on the docs server. I will search it.",
    model: "coder", fallback_from: null, synthetic: false, finish_reason: "tool_calls", usage: usage(412, 58, 0, 31), cost_usd: 0,
    timing: null,
  });
  assert.deepEqual(call, {
    kind: "tool", id: "k_a000000000000001", call_id: "call_0001", name: "docs__search", server: "docs",
    arguments: "{\"query\": \"log retention\"}", decision: "ask", status: "ok",
    preview: "Handbook, section 4: container logs are kept for 14 days, traces for 90 days.", result_chars: 77, truncated: false,
    data_class: "external", error: null, approval: { decision: "allow", by: "alice" }, child_run_id: null, duration_ms: 184,
    rule: null, timing: null, artifact: null,
  });
  assert.equal(answer.text, "The handbook says container logs are kept for 14 days and traces for 90 days.");
  assert.equal(answer.finish_reason, "stop");
  assert.deepEqual(R.pendingApprovals(turn), []);
  assert.equal(R.fallbackOf(turn), null);
});

test("single transcript: what the page holds while the turn streams", () => {
  const states = replay(R.reduce, single);

  const first = upTo(single, states, (e) => e.type === "reasoning.delta");
  const open = first.runs[0].items[0];
  assert.equal(open.open, true);
  assert.equal(open.reasoning, "The handbook is on the docs server. ");
  assert.equal(open.model, "coder", "model.info names the answering model before any text");
  assert.equal(first.status, "running");

  const asked = upTo(single, states, (e) => e.type === "approval.requested");
  const pending = R.pendingApprovals(asked);
  assert.equal(pending.length, 1);
  assert.deepEqual(
    { ...pending[0] },
    { run_id: "r_a000000000000001", tool_call_id: "k_a000000000000001", name: "docs__search", server: "docs",
      approval_id: "a_a000000000000001", reason: "docs__search belongs to an onboarded server and needs your approval",
      expires: 1797976920.0, arguments: "{\"query\": \"log retention\"}", decision: null, by: null, pending: true });
  assert.equal(asked.runs[0].items[1].status, "running");

  const answered = upTo(single, states, (e) => e.type === "approval.resolved");
  assert.deepEqual(R.pendingApprovals(answered), []);
  assert.deepEqual(answered.runs[0].items[1].approval, { decision: "allow", by: "alice" });

  const i = single.findLastIndex((e) => e.type === "text.delta");
  const writing = states[i].runs[0].items[2];
  assert.equal(writing.open, true);
  assert.equal(writing.text, "The handbook says container logs are kept for 14 days and traces for 90 days.");
  assert.equal(states[i + 1].runs[0].items[2].open, undefined, "message.completed closes the message");
  assert.equal(states[i + 1].runs[0].items.length, 3, "the open message is replaced, not doubled");
});

test("orchestrator transcript: runs, nesting, texts, statuses and costs", () => {
  const states = replay(R.reduce, orch);
  const turn = states[states.length - 1];
  assertShape(turn);
  assertStated(turn, orch);

  assert.equal(turn.mode, "orchestrator");
  assert.equal(turn.model, "frontier/claude-fable-5-2");
  assert.equal(turn.cost_usd, 0.04512);
  assert.deepEqual(turn.usage, usage(6750, 446, 0, 22));
  assert.deepEqual(turn.runs.map((r) => [r.id, r.role, r.parent_run_id, r.task_type, r.model_requested, r.delegate_call_id, r.status, r.cost_usd]), [
    ["r_b000000000000000", "root", null, null, "frontier/claude-fable-5-2", null, "completed", 0.04512],
    ["r_b000000000000001", "worker", "r_b000000000000000", "logs", "coder", "k_b000000000000001", "completed", 0],
    ["r_b000000000000002", "worker", "r_b000000000000000", "research", "coder-fast", "k_b000000000000002", "completed", 0],
  ]);
  const [root, logs, research] = turn.runs;
  assert.deepEqual(root.items.map((i) => i.id), ["m_b000000000000002", "k_b000000000000001", "k_b000000000000002", "m_b000000000000007"]);
  assert.deepEqual(logs.items.map((i) => i.id), ["m_b000000000000003", "k_b000000000000003", "m_b000000000000004"]);
  assert.deepEqual(research.items.map((i) => i.id), ["m_b000000000000005", "k_b000000000000004", "m_b000000000000006"]);
  assert.deepEqual(root.items.map((i) => i.cost_usd ?? null), [0.0232, null, null, 0.02192]);

  // each delegate card carries the worker it started
  assert.equal(root.items[1].child_run_id, "r_b000000000000001");
  assert.equal(root.items[2].child_run_id, "r_b000000000000002");
  assert.equal(R.childRun(turn, root.items[1]), logs);
  assert.equal(R.childRun(turn, root.items[2]), research);
  assert.equal(R.childRun(turn, logs.items[1]), null);
  assert.equal(logs.goal, "Report the current health of the stack: firing alerts, GPU state, loaded models.");
  assert.equal(logs.items[2].text, "No alerts are firing. GPU 0 is at 41 % and coder is loaded.");
  assert.equal(research.items[1].name, "web_search");
  assert.equal(research.items[1].data_class, "external");
  assert.equal(root.items[3].text, "The stack is healthy: no alerts, GPU 0 at 41 %, coder loaded. The newest llama.cpp release is b9999 from 2026-12-20.");
});

test("orchestrator transcript: nesting and cost are known while the workers still run", () => {
  const states = replay(R.reduce, orch);
  const started = upTo(orch, states, (e) => e.type === "run.started" && e.run_id === "r_b000000000000002");
  const delegate = started.runs[0].items[2];
  assert.equal(delegate.status, "running");
  assert.equal(delegate.child_run_id, null, "the tool item holds only what its own events said");
  assert.equal(R.childRun(started, delegate).id, "r_b000000000000002", "the run names its delegate call from the start");
  assert.equal(started.cost_usd, null);
  assert.equal(R.costSoFar(started), 0.0232);
  assert.equal(R.costSoFar(states[states.length - 1]), 0.04512);
});

test("an event changes only what it is about", () => {
  const states = replay(R.reduce, orch);
  const i = orch.findIndex((e) => e.type === "text.delta" && e.run_id === "r_b000000000000002");
  const before = states[i - 1], after = states[i];
  assert.notEqual(after, before);
  assert.equal(after.runs[0], before.runs[0], "the root run is the same object");
  assert.equal(after.runs[1], before.runs[1], "the other worker is the same object");
  assert.notEqual(after.runs[2], before.runs[2]);
  assert.equal(after.runs[2].items[0], before.runs[2].items[0], "its earlier items are the same objects");
  for (const type of ["run.tools", "taint.changed", "run.waiting", "something.new"]) {
    assert.equal(R.reduce(after, { type, run_id: "r_b000000000000002", taint: ["external"] }), after, type);
  }
  // what a notice and a limit said is the turn's: a reload shows it too; its runs are the same objects
  const noticed = R.reduce(after, { type: "notice", level: "warn", code: "upload_head_only", message: "only the beginning of app.log", run_id: null });
  assert.deepEqual(noticed.notices, [{ level: "warn", code: "upload_head_only", message: "only the beginning of app.log", run_id: null }]);
  const hit = R.reduce(noticed, { type: "limit.hit", scope: "turn", run_id: null, limit: "cost", value: 2, max: 1 });
  assert.deepEqual(hit.hits, [{ scope: "turn", run_id: null, limit: "cost", value: 2, max: 1 }]);
  assert.equal(hit.runs, after.runs);
  assert.equal(hit.notices, noticed.notices);
  assert.equal(R.reduce(after, null), after);
  assert.equal(R.reduce(null, { type: "text.delta", run_id: "r_x", message_id: "m_x", text: "x" }), null);
});

test("events that repeat or name an unknown run are ignored", () => {
  const states = replay(R.reduce, single);
  const mid = upTo(single, states, (e) => e.type === "tool.started");
  assert.equal(R.reduce(mid, single.find((e) => e.type === "run.started")), mid);
  assert.equal(R.reduce(mid, single.find((e) => e.type === "tool.started")), mid);
  assert.equal(R.reduce(mid, { type: "text.delta", run_id: "r_ffffffffffffffff", message_id: "m_x", text: "x" }), mid);
  assert.equal(R.reduce(mid, { type: "tool.completed", run_id: "r_a000000000000001", tool_call_id: "k_ffffffffffffffff", status: "ok" }), mid);
  // a late delta never reopens a finished message
  const done = states[states.length - 1];
  assert.equal(R.reduce(done, single.findLast((e) => e.type === "text.delta")), done);
});

test("a turn that is stopped leaves no open message and no pending approval", () => {
  const events = single.slice(0, single.findIndex((e) => e.type === "approval.requested") + 1);
  let turn = replay(R.reduce, events).at(-1);
  // the model had begun another message when the stop arrived
  turn = R.reduce(turn, { type: "model.info", run_id: "r_a000000000000001", message_id: "m_a0000000000000ff", requested: "coder", answered: "coder", fallback: false });
  turn = R.reduce(turn, { type: "text.delta", run_id: "r_a000000000000001", message_id: "m_a0000000000000ff", text: "partial" });
  assert.equal(turn.runs[0].items.at(-1).open, true);
  const cancelled = R.reduce(turn, {
    type: "tool.completed", run_id: "r_a000000000000001", tool_call_id: "k_a000000000000001", status: "cancelled", preview: "", result_chars: 0,
    truncated: false, data_class: null, duration_ms: 12, error: { code: "cancelled", message: "stopped" }, child_run_id: null });
  assert.equal(cancelled.runs[0].items[1].approval, null, "an approval nobody answered is not recorded");
  assert.equal(cancelled.runs[0].items[1].status, "cancelled");

  const closing = R.reduce(turn, {
    type: "run.completed", run_id: "r_a000000000000001", status: "cancelled", reason: "stopped by the user", steps: 1,
    usage: { prompt_tokens: 412 }, cost_usd: null, model_answered: "coder", fallback: false });
  const run = closing.runs[0];
  assert.deepEqual(run.items.map((i) => i.id), ["m_a000000000000002", "k_a000000000000001"], "the message that never completed is gone");
  assert.equal(run.items[1].approval, null);
  assert.deepEqual(run.usage, { prompt_tokens: 412, completion_tokens: 0, cached_tokens: 0, reasoning_tokens: 0 }, "missing counts are 0");
  assert.equal(run.cost_usd, null);
  assert.deepEqual(R.pendingApprovals(closing), []);

  const ended = R.reduce(closing, { type: "turn.completed", ts: 5, status: "cancelled", reason: "stopped by the user", usage: {}, cost_usd: null, cost_known: false, fallback: false, duration_ms: 10, taint: [] });
  assert.deepEqual([ended.status, ended.reason, ended.cost_usd, ended.cost_known, ended.ended], ["cancelled", "stopped by the user", null, false, 5]);
});

test("the breaker's fallback is on the message from the first event", () => {
  const head = orch.slice(0, 5);
  let turn = replay(R.reduce, head).at(-1);
  turn = R.reduce(turn, { type: "model.info", run_id: "r_b000000000000000", message_id: "m_b0000000000000aa", requested: "frontier/claude-fable-5-2", answered: "coder", fallback: true });
  const m = turn.runs[0].items[0];
  assert.deepEqual([m.model, m.fallback_from, m.open], ["coder", "frontier/claude-fable-5-2", true]);
  assert.deepEqual(R.fallbackOf(turn), { from: "frontier/claude-fable-5-2", model: "coder" });
  turn = R.reduce(turn, { type: "run.completed", run_id: "r_b000000000000000", status: "completed", reason: null, steps: 1, usage: {}, cost_usd: 0, model_answered: "coder", fallback: true });
  turn = R.reduce(turn, { type: "turn.completed", status: "completed", reason: null, usage: {}, cost_usd: 0, cost_known: true, fallback: true, duration_ms: 1, taint: [] });
  assert.deepEqual(R.fallbackOf(turn), { from: "frontier/claude-fable-5-2", model: "coder" }, "after a reload the turn and its run still say so");
});

test("newTurn is the turn of turn.started", () => {
  const t = R.newTurn(deepFreeze({ ...single[0] }));
  assert.deepEqual(t, {
    id: single[0].turn_id, status: "running", reason: null, mode: "single", model: "coder",
    usage: usage(0, 0, 0, 0), cost_usd: null, cost_known: true, fallback: false, started: single[0].ts, ended: null, user: null, runs: [],
    trace_id: null, swarm: null, swarms: [], notices: [], hits: [],
  });
  assert.deepEqual(R.reduce({ junk: true }, single[0]), t, "turn.started always starts over");
});

test("reduceLive keeps what the Turn does not hold", () => {
  let live = R.newLive();
  for (const e of single) live = deepFreeze(R.reduceLive(live, deepFreeze(e)));
  assert.equal(live.seq, single.length);
  assert.deepEqual(live.limits, { steps: 12, turn_cost_usd: 1.0, turn_wall_s: 900 });
  assert.deepEqual(live.tools["r_a000000000000001"].withheld, [{ name: "traces__traces_search", reason: "admin_only" }]);
  assert.equal(live.tools["r_a000000000000001"].offered.length, 4);
  assert.deepEqual(live.taint, ["external"]);
  assert.deepEqual([live.done, live.duration_ms], [true, 4210]);

  let o = R.newLive();
  for (const e of orch) o = R.reduceLive(o, e);
  assert.deepEqual(Object.keys(o.tools).sort(), ["r_b000000000000000", "r_b000000000000001", "r_b000000000000002"]);
  assert.deepEqual(o.taint, ["external", "internal"]);

  const noticed = R.reduceLive(o, { type: "notice", seq: 99, level: "warn", code: "frontier_fallback", message: "the budget breaker answered", run_id: null });
  assert.deepEqual(noticed.notices, [{ level: "warn", code: "frontier_fallback", message: "the budget breaker answered", run_id: null }]);
  const hit = R.reduceLive(noticed, { type: "limit.hit", seq: 100, scope: "turn", run_id: null, limit: "cost", value: 0.02, max: 0.01 });
  assert.deepEqual(hit.hits, [{ scope: "turn", run_id: null, limit: "cost", value: 0.02, max: 0.01 }]);
  assert.equal(hit.seq, 100);
  assert.equal(R.reduceLive(hit, { type: "text.delta", seq: 50 }), hit, "an older event changes nothing");
});

/* ---------- version 2 ---------- */

test("a version 1 stream yields null for every new field", () => {
  for (const events of [single, orch]) {
    const turn = replay(R.reduce, events).at(-1);
    assert.equal(turn.trace_id, null);
    assert.equal(turn.swarm, null);
    assert.deepEqual(turn.swarms, [], "a list, as a version 1 row is read");
    assert.deepEqual(turn.user.attachments, []);
    for (const run of turn.runs) {
      for (const k of V2.run) assert.equal(run[k], null, run.id + "." + k);
      for (const item of run.items) {
        for (const k of V2[item.kind]) assert.equal(item[k], null, item.id + "." + k);
      }
    }
    let live = R.newLive();
    for (const e of events) live = R.reduceLive(live, e);
    assert.deepEqual(live.waiting, {});
    assert.deepEqual(live.artifacts, {});
    for (const run of turn.runs) assert.deepEqual(live.taints[run.id], { start: null, end: null });
  }
});

test("swarm transcript: the Turn the transcript states, field by field", () => {
  const states = replay(R.reduce, swarm);
  const turn = states.at(-1);
  assertShape(turn);
  assertStated(turn, swarm);

  assert.deepEqual([turn.id, turn.mode, turn.model, turn.status, turn.cost_usd, turn.cost_known], [swarm[0].turn_id, "swarm", "coder-fast", "completed", 0, true]);
  assert.equal(turn.trace_id, "c0ffee00c0ffee00c0ffee00c0ffee00");
  assert.deepEqual(turn.swarm, { team: "review-panel" });
  assert.deepEqual(turn.usage, usage(5220, 434, 0, 38));
  assert.deepEqual(turn.user, {
    id: "m_c000000000000001", text: "Review the attached design note. End with a line VERDICT: approve, reject or abstain.",
    attachments: [{ file_id: "f_c000000000000001", name: "design.md", version: 1, chars: 1840, lines: 52, classes: ["external"], inline: "full" }],
  });

  assert.deepEqual(turn.swarms, [{
    id: "s_c000000000000001", run_id: "r_c000000000000000", tool_call_id: "k_c000000000000001", name: "review-panel", pattern: "panel",
    members: [{ name: "reviewer", role: "review", count: 3 }], rounds_max: 1, runs_max: 3,
    status: "completed", stop_reason: "done", rounds: 1, runs: 3, verdict: "approve",
    tally: { approve: 2, reject: 1, abstain: 0, voters: [
      { member: "reviewer#1", verdict: "approve", classes: ["external"] },
      { member: "reviewer#2", verdict: "reject", classes: ["external"] },
      { member: "reviewer#3", verdict: "approve", classes: ["external"] }], quorum: "majority" },
    usage: usage(2030, 200, 0, 18), cost_usd: 0,
  }]);

  assert.deepEqual(turn.runs.map((r) => [r.id, r.role, r.member, r.round, r.swarm_id, r.delegate_call_id, r.model_requested, r.model_answered, r.steps, r.max_steps]), [
    ["r_c000000000000000", "root", null, null, null, null, "coder", "coder", 3, 12],
    ["r_c000000000000001", "worker", "reviewer#1", 1, "s_c000000000000001", "k_c000000000000001", "coder", "coder", 2, 12],
    ["r_c000000000000002", "worker", "reviewer#2", 1, "s_c000000000000001", "k_c000000000000001", "coder", "coder", 1, 12],
    ["r_c000000000000003", "worker", "reviewer#3", 1, "s_c000000000000001", "k_c000000000000001", "coder", "coder", 1, 12],
  ]);
  const [root, first, second] = turn.runs;
  assert.deepEqual(first.after, []);
  assert.deepEqual(first.timing, { queue_ms: 0, model_ms: 2000, tool_ms: 12, duration_ms: 2050 });
  assert.deepEqual(second.timing, { queue_ms: 2050, model_ms: 1000, tool_ms: 0, duration_ms: 3080 });
  assert.equal(first.selection.reason, "first_choice");

  // the root asked for coder-fast and was moved: the run says the model it runs on, and the new record
  assert.equal(root.model_requested, "coder");
  assert.deepEqual([root.selection.requested, root.selection.chosen, root.selection.reason], ["coder-fast", "coder", "failover"]);
  assert.deepEqual(root.selection.candidates, [{ model: "coder-fast", verdict: "skipped", why: "excluded" }, { model: "coder", verdict: "chosen", why: "ok" }]);

  assert.deepEqual(root.items.map((i) => i.id), ["m_c000000000000002", "k_c000000000000001", "m_c000000000000007", "k_c000000000000003", "m_c000000000000008"]);
  const [forced, call, , write, answer] = root.items;
  assert.deepEqual([forced.synthetic, forced.timing, forced.model], [true, null, null], "the forced step is a synthetic message without a gateway call");
  assert.deepEqual([call.name, call.rule, call.status, call.data_class, call.child_run_id, call.artifact], ["swarm", "none", "ok", "external", null, null]);
  assert.deepEqual(call.timing, { queue_ms: 0, approval_ms: 0, exec_ms: 4120 });
  assert.deepEqual(write.artifact, { file_id: "f_c000000000000002", name: "review.md", version: 1 });
  assert.equal(write.arguments, "{\"name\": \"review.md\", \"content\": \"<103 chars>\", \"title\": \"Review of the design note\"}", "the display form: the content is not stored twice");
  assert.deepEqual(answer.timing, { queue_ms: 0, ttft_ms: 300, duration_ms: 800, attempts: 1, completion_tps: 88.0 });
  assert.deepEqual(first.items[1].timing, { queue_ms: 0, approval_ms: 0, exec_ms: 12 });
  assert.equal(first.items[1].name, "file_read");

  // one call, three runs
  assert.deepEqual(R.childRuns(turn, call).map((r) => r.id), ["r_c000000000000001", "r_c000000000000002", "r_c000000000000003"]);
  assert.equal(R.childRun(turn, call), first, "childRun stays, and is the first");
  assert.deepEqual(R.childRuns(turn, write), []);
  assert.equal(R.swarmOf(turn, call), turn.swarms[0]);
  assert.equal(R.swarmOf(turn, write), null);
  assert.equal(R.swarmOf(replay(R.reduce, single).at(-1), { id: "k_a000000000000001" }), null);
  assert.equal(R.rootRun(turn), root);
});

test("swarm transcript: what the page holds while the swarm runs", () => {
  const states = replay(R.reduce, swarm);
  const at = (pred) => upTo(swarm, states, pred);

  const attached = at((e) => e.type === "files.attached");
  assert.equal(attached.user.attachments.length, 1);
  assert.equal(attached.user.text, swarm[2].text, "the attachments join the user's message, they do not replace it");

  const begun = at((e) => e.type === "swarm.started");
  assert.deepEqual(begun.swarms.map((s) => [s.id, s.status, s.rounds, s.runs, s.verdict, s.tally, s.stop_reason, s.cost_usd]), [["s_c000000000000001", "running", 0, 0, null, null, null, null]]);
  assert.deepEqual(begun.swarms[0].usage, usage(0, 0, 0, 0));
  assert.ok(!("progress" in begun.swarms[0]));

  const spawning = at((e) => e.type === "swarm.progress");
  assert.deepEqual(spawning.swarms[0].progress, { round: 1, phase: "spawn", done: 0, total: 3 });
  const voting = at((e) => e.type === "swarm.progress" && e.phase === "vote");
  assert.deepEqual(voting.swarms[0].progress, { round: 1, phase: "vote", done: 3, total: 3 });
  assert.equal(voting.swarms[0].status, "running");
  const closed = at((e) => e.type === "swarm.completed");
  assert.ok(!("progress" in closed.swarms[0]), "a finished swarm has exactly the fields a reload returns");

  // the members are nested under the call from their first event, before it has a result
  const queued = at((e) => e.type === "run.started" && e.run_id === "r_c000000000000003");
  const call = queued.runs[0].items[1];
  assert.equal(call.status, "running");
  assert.equal(R.childRuns(queued, call).length, 3);
  assert.equal(R.swarmOf(queued, call).status, "running");

  // the card of a written file is there before the call has ended
  const written = at((e) => e.type === "artifact.written");
  const write = written.runs[0].items.find((i) => i.id === "k_c000000000000003");
  assert.deepEqual([write.status, write.artifact], ["running", { file_id: "f_c000000000000002", name: "review.md", version: 1 }]);

  // the failover is on the run before the answering model is known
  const moved = at((e) => e.type === "model.failover");
  assert.deepEqual([moved.runs[0].model_requested, moved.runs[0].selection.reason, moved.runs[0].model_answered], ["coder", "failover", null]);
  const before = states[swarm.findIndex((e) => e.type === "model.failover") - 1];
  assert.deepEqual([before.runs[0].model_requested, before.runs[0].selection.reason], ["coder-fast", "user_choice"]);
  assert.equal(moved.runs[1], before.runs[1], "the other runs are the same objects");
  assert.equal(moved.swarms, before.swarms);
});

test("every prefix of the three transcripts is a well-formed Turn", () => {
  for (const events of [single, orch, swarm]) {
    const states = replay(R.reduce, events);
    let live = R.newLive();
    events.forEach((e, i) => {
      const turn = states[i];
      live = deepFreeze(R.reduceLive(live, e));
      assert.equal(live.seq, e.seq);
      assert.deepEqual(sorted(Object.keys(turn)), sorted(TURN_KEYS), "after " + e.type);
      assert.equal(turn.status, i === events.length - 1 ? "completed" : "running");
      assert.ok(Array.isArray(turn.swarms));
      if (turn.user) assert.deepEqual(sorted(Object.keys(turn.user)), ["attachments", "id", "text"]);
      for (const s of turn.swarms) {
        const extra = s.status === "running" && "progress" in s ? ["progress"] : [];
        assert.deepEqual(sorted(Object.keys(s)), sorted([...SWARM_KEYS, ...extra]));
      }
      for (const run of turn.runs) {
        assert.deepEqual(sorted(Object.keys(run)), sorted(RUN_KEYS), run.id + " after " + e.type);
        for (const item of run.items) {
          const want = item.kind === "tool" ? TOOL_KEYS : item.open ? [...MESSAGE_KEYS, "open"] : MESSAGE_KEYS;
          assert.deepEqual(sorted(Object.keys(item)), sorted(want), item.id + " after " + e.type);
        }
        // every run of a call is found from the call, whichever kind it is
        if (run.delegate_call_id) {
          const parent = turn.runs.find((r) => r.id === run.parent_run_id);
          const call = parent.items.find((it) => it.kind === "tool" && it.id === run.delegate_call_id);
          assert.ok(R.childRuns(turn, call).includes(run));
        }
      }
      // the same prefix, reduced again from nothing, is the same Turn: the reducer keeps no state of its own
      if (i % 7 === 0 || i === events.length - 1) assert.deepEqual(events.slice(0, i + 1).reduce((t, ev) => R.reduce(t, ev), null), turn);
      assert.equal(typeof R.holdsToolData(turn, live), "boolean");
      assert.ok(R.costSoFar(turn) === null || typeof R.costSoFar(turn) === "number");
    });
    assert.deepEqual(live.waiting, {}, "nothing waits in a finished turn");
    assertShape(states.at(-1));
  }
});

test("the reducer reads every key the contract makes optional, with null for a missing one", () => {
  const c = contracts();
  // an event with only its required keys is reduced without a throw, and every Turn field is defined
  const required = (type, body) => {
    const e = { type, seq: 1, ts: 1, turn_id: "t_d0000000000000dd" };
    for (const k of c.event_keys[type]) e[k] = k in body ? body[k] : null;
    return e;
  };
  let turn = R.reduce(null, required("turn.started", { mode: "single", model: "coder", limits: {} }));
  turn = R.reduce(turn, required("run.started", { run_id: "r_d000000000000001", role: "root", model: "coder" }));
  turn = R.reduce(turn, required("message.completed", { run_id: "r_d000000000000001", message_id: "m_d000000000000001", role: "user", text: "hi" }));
  turn = R.reduce(turn, required("tool.started", { run_id: "r_d000000000000001", tool_call_id: "k_d000000000000001", name: "x" }));
  turn = R.reduce(turn, required("tool.completed", { run_id: "r_d000000000000001", tool_call_id: "k_d000000000000001", status: "ok" }));
  turn = R.reduce(turn, required("message.completed", { run_id: "r_d000000000000001", message_id: "m_d000000000000002", role: "assistant", text: "yo" }));
  turn = R.reduce(turn, required("run.completed", { run_id: "r_d000000000000001", status: "completed", steps: 1 }));
  turn = R.reduce(turn, required("turn.completed", { status: "completed" }));
  const walk = (v, path) => {
    assert.notEqual(v, undefined, path);
    if (v && typeof v === "object") for (const [k, x] of Object.entries(v)) walk(x, path + "." + k);
  };
  walk(turn, "turn");
  assertShape(turn);
  for (const k of V2.run) assert.equal(turn.runs[0][k], null, k);
  // and every optional key of the contract is one the Turn or the live state has a place for
  const placed = { "turn.started": ["trace_id", "taint", "swarm"], "run.started": [...V2.run.filter((k) => k !== "timing"), "taint"],
                   "model.info": ["queue_ms", "attempts"], "message.completed": ["timing"], "tool.started": ["rule", "step"],
                   "tool.completed": ["timing", "artifact"], "run.completed": ["timing", "taint"] };
  for (const [type, keys] of Object.entries(c.event_optional)) assert.deepEqual(sorted(keys), sorted(placed[type]), type);
});

test("a failover replaces the requested model and the selection record, once the run exists", () => {
  const head = replay(R.reduce, orch.slice(0, 5)).at(-1);
  const selection = { policy: "chain", index_version: 2, requested: "frontier/claude-fable-5-2", chosen: "coder", reason: "failover", needs: [], candidates: [] };
  const moved = R.reduce(head, { type: "model.failover", run_id: "r_b000000000000000", from: "frontier/claude-fable-5-2", to: "coder", reason: "breaker_open", selection });
  assert.equal(moved.runs[0].model_requested, "coder");
  assert.equal(moved.runs[0].selection, selection);
  assert.equal(moved.model, "frontier/claude-fable-5-2", "the turn keeps the conversation's model");
  assert.equal(R.reduce(head, { type: "model.failover", run_id: "r_ffffffffffffffff", from: "a", to: "b", reason: "held", selection }), head);
});

test("artifacts, attachments and swarms that repeat or come out of order", () => {
  const states = replay(R.reduce, swarm);
  const done = states.at(-1);
  assert.equal(R.reduce(done, swarm.find((e) => e.type === "swarm.started")), done, "a swarm is started once");
  assert.equal(R.reduce(done, swarm.find((e) => e.type === "swarm.progress")), done, "progress after the end changes nothing");
  assert.equal(R.reduce(done, { type: "swarm.completed", swarm_id: "s_ffffffffffffffff", status: "failed" }), done);
  assert.equal(R.reduce(done, { type: "artifact.written", run_id: "r_c000000000000000", tool_call_id: "k_ffffffffffffffff", file_id: "f_c000000000000009", name: "x.md", version: 1 }), done);

  // a tool.completed without the optional key keeps what artifact.written said; one with it wins
  const written = upTo(swarm, states, (e) => e.type === "artifact.written");
  const end = { type: "tool.completed", run_id: "r_c000000000000000", tool_call_id: "k_c000000000000003", status: "ok", preview: "", result_chars: 0, truncated: false, data_class: null, duration_ms: 1, error: null, child_run_id: null };
  const item = (t) => t.runs[0].items.find((i) => i.id === "k_c000000000000003");
  assert.deepEqual(item(R.reduce(written, end)).artifact, { file_id: "f_c000000000000002", name: "review.md", version: 1 });
  assert.deepEqual(item(R.reduce(written, { ...end, artifact: { file_id: "f_c000000000000002", name: "review.md", version: 2, more: "ignored" } })).artifact,
    { file_id: "f_c000000000000002", name: "review.md", version: 2 });

  // attachments that arrive before the user's message are kept when it comes
  let turn = R.reduce(null, swarm[0]);
  turn = R.reduce(turn, swarm.find((e) => e.type === "files.attached"));
  assert.equal(turn.user.attachments.length, 1);
  turn = R.reduce(turn, swarm[2]);
  assert.deepEqual([turn.user.id, turn.user.attachments.length], ["m_c000000000000001", 1]);

  // a turn that ends while a swarm is still open leaves no progress behind
  const open = upTo(swarm, states, (e) => e.type === "swarm.progress");
  const ended = R.reduce(open, { type: "turn.completed", ts: 9, status: "cancelled", reason: "stopped by the user", usage: {}, cost_usd: null, cost_known: false, fallback: false, duration_ms: 1, taint: [] });
  assert.deepEqual(sorted(Object.keys(ended.swarms[0])), sorted(SWARM_KEYS));
  assert.equal(ended.swarms[0].status, "running");
});

test("reduceLive: what a run waits for, its taint at both ends, and what was written", () => {
  let live = R.newLive();
  const at = {};
  for (const e of swarm) {
    live = deepFreeze(R.reduceLive(live, deepFreeze(e)));
    at[e.seq] = live;
  }
  const seqOf = (pred) => swarm.find(pred).seq;
  assert.deepEqual(at[1].taint, ["external"], "the set the turn starts with");
  assert.deepEqual(at[1].limits.workers_parallel, 4);

  const queued = at[seqOf((e) => e.type === "run.waiting" && e.run_id === "r_c000000000000003")];
  assert.deepEqual(queued.waiting, {
    r_c000000000000002: { waiting_for: "worker_slot", model: "coder", position: 1, wait_ms: null },
    r_c000000000000003: { waiting_for: "worker_slot", model: "coder", position: 2, wait_ms: null },
  });
  // the first reviewer's events do not end the wait of the others; a run's own next event does
  const firstDone = at[seqOf((e) => e.type === "run.completed" && e.run_id === "r_c000000000000001")];
  assert.deepEqual(Object.keys(firstDone.waiting).sort(), ["r_c000000000000002", "r_c000000000000003"]);
  const secondGoes = at[seqOf((e) => e.type === "run.tools" && e.run_id === "r_c000000000000002")];
  assert.deepEqual(Object.keys(secondGoes.waiting), ["r_c000000000000003"]);
  const thirdGoes = at[seqOf((e) => e.type === "run.tools" && e.run_id === "r_c000000000000003")];
  assert.deepEqual(thirdGoes.waiting, {});

  assert.deepEqual(live.taints.r_c000000000000001, { start: ["external"], end: ["external"] });
  assert.deepEqual(at[seqOf((e) => e.type === "run.started" && e.run_id === "r_c000000000000002")].taints.r_c000000000000002, { start: ["external"], end: null });
  assert.deepEqual(Object.keys(live.taints).length, 4);

  assert.deepEqual(live.artifacts, { k_c000000000000003: {
    file_id: "f_c000000000000002", name: "review.md", kind: "markdown", version: 1, bytes: 103, chars: 103, lines: 5,
    classes: ["external"], created: true, meta: { hidden_chars: 0, defanged: 0, title: "Review of the design note" } } });
  assert.deepEqual(live.notices.map((n) => n.code), ["model_down"]);
  assert.equal(live.notices[0].message, "coder-fast is not answering; this turn continues on coder");
  assert.deepEqual([live.done, live.duration_ms, live.seq], [true, 7800, swarm.length]);

  // a retry wait: replaced by the next wait of the run, kept through a notice about it, ended by model.info
  let w = R.reduceLive(R.newLive(), { type: "run.waiting", seq: 1, run_id: "r_x", waiting_for: "model_slot", model: "coder", position: 2, wait_ms: null });
  w = R.reduceLive(w, { type: "run.waiting", seq: 2, run_id: "r_x", waiting_for: "retry", model: "coder", position: 1, wait_ms: 21000 });
  assert.deepEqual(w.waiting, { r_x: { waiting_for: "retry", model: "coder", position: 1, wait_ms: 21000 } });
  const noticed = R.reduceLive(w, { type: "notice", seq: 3, level: "warn", code: "gateway_retry", message: "m", run_id: "r_x" });
  assert.equal(noticed.waiting, w.waiting, "a notice about the run is not the run going on");
  const answered = R.reduceLive(noticed, { type: "model.info", seq: 4, run_id: "r_x", message_id: "m_x", requested: "coder", answered: "coder", fallback: false });
  assert.deepEqual(answered.waiting, {});
  const stopped = R.reduceLive(w, { type: "turn.completed", seq: 9, status: "cancelled", duration_ms: 5, taint: [] });
  assert.deepEqual(stopped.waiting, {});
  assert.equal(R.reduceLive(answered, { type: "text.delta", seq: 4, run_id: "r_x" }), answered, "a delta of a run that waits for nothing changes nothing");
});

test("holdsToolData counts tool results, classed attachments and classed artifacts", () => {
  const v1 = replay(R.reduce, single);
  assert.equal(R.holdsToolData(null), false);
  assert.equal(R.holdsToolData(v1[1]), false);
  assert.equal(R.holdsToolData(v1.at(-1)), true);

  const states = replay(R.reduce, swarm);
  const before = upTo(swarm, states, (e) => e.type === "message.completed");
  assert.equal(R.holdsToolData(before), false);
  const attached = upTo(swarm, states, (e) => e.type === "files.attached");
  assert.equal(R.holdsToolData(attached), true, "an attachment with a class, before any tool has run");
  const plain = { ...attached, user: { ...attached.user, attachments: [{ ...attached.user.attachments[0], classes: [] }] } };
  assert.equal(R.holdsToolData(plain), false, "a file without a class is the user's own text");

  let live = R.newLive();
  assert.equal(R.holdsToolData(plain, live), false);
  live = R.reduceLive(live, swarm.find((e) => e.type === "artifact.written"));
  assert.equal(R.holdsToolData(plain, live), true, "a written file with a class");
  live = R.reduceLive(R.newLive(), { ...swarm.find((e) => e.type === "artifact.written"), classes: [] });
  assert.equal(R.holdsToolData(plain, live), false);
});

test("modelsOff: the models that are held or down, and what workers get instead", async () => {
  const { catalogue, catalogueWithOff } = await import("./catalogue.mjs");
  assert.deepEqual(R.modelsOff(null), []);
  assert.deepEqual(R.modelsOff({}), []);
  assert.deepEqual(R.modelsOff(catalogue()), [], "an unpriced or missing model is not off: only a hold or a breaker is");

  const held = R.modelsOff(deepFreeze(catalogueWithOff("coder-fast", "down")));
  assert.deepEqual(held, [{ id: "coder-fast", label: "coder-fast (local)", hold: "down", state: "down", retry_in_s: null, instead: "coder" }]);
  assert.equal(W.modelsOffText(held), "coder-fast is off; workers use coder");

  const silent = R.modelsOff(catalogueWithOff("coder-fast", null));
  assert.deepEqual([silent[0].hold, silent[0].state, silent[0].retry_in_s], [null, "down", 240]);
  assert.equal(W.modelsOffText(silent), "coder-fast is off; workers use coder");

  // a probe hold is a hold, whatever the breaker says; a model that is being tried again is not off
  const probe = catalogue();
  probe.models[3].health = { state: "up", retry_in_s: null, hold: "probe" };
  assert.deepEqual(R.modelsOff(probe).map((m) => [m.id, m.hold, m.instead]), [["coder-fast", "probe", null]]);
  assert.equal(W.modelsOffText(R.modelsOff(probe)), "coder-fast is off");
  const trying = catalogue();
  trying.models[3].health = { state: "probing", retry_in_s: 0, hold: null };
  assert.deepEqual(R.modelsOff(trying), []);

  // a version 1 catalogue has no health: `down` as the reason still counts
  const old = catalogue();
  for (const m of old.models) delete m.health;
  old.models[2].available = false; old.models[2].reason = "down";
  assert.deepEqual(R.modelsOff(old).map((m) => m.id), ["coder"]);

  const both = catalogueWithOff("coder-fast", "down");
  both.models[2].health = { state: "down", retry_in_s: 30, hold: null };
  assert.equal(W.modelsOffText(R.modelsOff(both)), "coder and coder-fast are off", "a model that is off itself is not what workers use");
  assert.equal(W.modelsOffText([]), "");
});

/* ---------- words.js ---------- */

test("words: every code version 2 adds has words", () => {
  const c = contracts();
  const worded = (list, fn, name) => { for (const code of list) assert.notEqual(fn(code), code, name + ": " + code); };
  for (const code of c.notice_codes) assert.notEqual(W.noticeText({ code, message: "RAW" }), "RAW", code);
  worded(c.withheld_reasons, W.withheldText, "withheld");
  worded(c.select_reasons, W.selectReasonText, "select reason");
  worded(c.select_why, W.selectWhyText, "select why");
  worded(c.select_verdicts.filter((v) => v !== "chosen"), W.selectVerdictText, "verdict of a candidate");
  worded(c.swarm_stop_reasons.filter((r) => r !== "cancelled"), W.stopReasonText, "stop reason");
  worded(c.swarm_patterns.filter((p) => p !== "panel" && p !== "pipeline"), W.patternText, "pattern");
  worded(c.swarm_phases, W.phaseText, "phase");
  worded(c.hold_kinds, W.holdText, "hold");
  worded(c.rules.filter((r) => r !== "denied"), W.ruleText, "rule");
  worded(c.inline_modes, W.inlineText, "inline");
  worded(c.file_origins, W.originText, "origin");
  worded(c.swarm_quorums, W.quorumText, "quorum");
  worded(c.model_states.filter((s) => s !== "up" && s !== "down"), W.modelStateText, "model state");
  worded(c.data_classes, W.classText, "class");
  for (const list of [c.swarm_stop_reasons, c.swarm_patterns, c.verdicts, c.model_states, c.rules, c.select_verdicts]) {
    for (const code of list) {
      for (const fn of [W.stopReasonText, W.patternText, W.verdictText, W.modelStateText, W.ruleText, W.selectVerdictText]) assert.equal(typeof fn(code), "string");
    }
  }
  for (const s of c.swarm_statuses) assert.ok(W.statusClass(s).startsWith("chip-st "), s);
  for (const s of c.swarm_statuses) assert.equal(typeof W.statusText(s), "string");
  for (const w of c.waiting_for) {
    assert.notEqual(W.waitingText({ waiting_for: w, model: null, position: null, wait_ms: null }), w, w);
    assert.match(W.waitingText({ waiting_for: w, model: "coder", position: 2, wait_ms: 1500 }), /coder/, w);
  }
  for (const r of c.failover_reasons) assert.match(W.failoverText({ from: "coder-fast", to: "coder", reason: r }), /^coder-fast is .*; the run continues on coder$/, r);

  assert.equal(W.classText("confidential"), "local-only");
  assert.match(W.withheldText("frontier_confidential"), /local-only/);
  assert.equal(W.holdText("down"), "Off until I switch it back on");
  assert.equal(W.holdText("probe"), "Off, but try it every 5 minutes");
  assert.equal(W.errorText("swarm_unavailable"), "this team cannot run right now");
  assert.equal(W.errorText("swarm_unavailable", "review-panel has no model"), "review-panel has no model", "the server's words say which");
  assert.equal(W.swarmReasonText("local_root_only"), "this team reads sources that stay on the deck");
  assert.notEqual(W.swarmReasonText("no_model"), "no_model");
  assert.notEqual(W.swarmReasonText("invalid"), "invalid");
  assert.equal(W.modelReasonText("down"), "switched off or not answering");
  assert.equal(W.stopReasonText(null), "");
  assert.equal(W.patternText("constructor"), "constructor", "an unknown code is shown as it is");
  assert.equal(W.selectWhyText("toString"), "toString");
});

test("words: the fallback notice names no model, the event's message does", () => {
  const said = W.noticeText({ code: "frontier_fallback", message: "the budget breaker answered with coder-fast" });
  assert.match(said, /budget breaker answered with a local model/);
  assert.match(said, /\(the budget breaker answered with coder-fast\)$/);
  assert.doesNotMatch(W.noticeText({ code: "frontier_fallback" }), /coder/);
  assert.equal(W.noticeText({ code: "model_down", message: "coder-fast is not answering; this turn continues on coder" }),
    "A model was skipped; the turn continues on another one. (coder-fast is not answering; this turn continues on coder)");
  // one code stands for several causes: the words claim none, and the message says which it was
  const held = W.noticeText({ code: "model_down", message: "coder-fast is switched off by an admin; this turn runs on coder" });
  assert.match(held, /switched off by an admin/);
  assert.doesNotMatch(held, /not answer/, "nobody called the model that is held");
  const spread = W.noticeText({ code: "worker_model_fallback", level: "info", message: "coder-fast is busy; summarise runs on coder" });
  assert.match(spread, /\(coder-fast is busy; summarise runs on coder\)$/);
  assert.doesNotMatch(spread, /not available|fallback/, "a team that is spread over two models is no failure");
  const head = W.noticeText({ code: "upload_head_only", message: "only the beginning of app.log is in the prompt; the rest is read with file_read or file_search" });
  assert.match(head, /can read the rest with the file tools\. \(only the beginning of app\.log is in the prompt/, "which file, and that the rest is within reach");
  assert.match(W.noticeText({ code: "upload_head_only", message: null }), /can read the rest/, "an earlier turn's journal keeps no message");
  assert.doesNotMatch(W.noticeText({ code: "rate_limited", message: "RAW" }), /RAW/, "the other notices are their words alone");
  assert.match(W.fallbackText({ from: "frontier/claude-fable-5-2", model: "coder-fast" }), /answered with local coder-fast instead of frontier\/claude-fable-5-2/);
});

test("words: why a run is on another model than it asked for", () => {
  const record = (requested, chosen, reason, candidates) => ({ policy: "chain", index_version: 2, requested, chosen, reason, needs: [], candidates });
  const skipped = (why) => [{ model: "coder-fast", verdict: "skipped", why }, { model: "coder", verdict: "chosen", why: "ok" }];
  assert.equal(W.selectionText(null), "");
  assert.equal(W.selectionText(undefined), "");
  assert.equal(W.selectionText(record("coder", "coder", "first_choice", [{ model: "coder", verdict: "chosen", why: "ok" }])), "");
  assert.equal(W.selectionText(record("coder-fast", "coder-fast", "user_choice", [])), "");
  assert.equal(W.selectionText(record("coder-fast", "coder", "spill_busy", [{ model: "coder-fast", verdict: "skipped", why: "busy" }, { model: "coder", verdict: "chosen", why: "ok" }])), "coder-fast was busy");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_down", skipped("breaker_open"))), "coder-fast is not answering");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_down", skipped("held"))), "coder-fast is switched off by an admin");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_down", skipped("half_open_busy"))), "coder-fast is being tried again by another run");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_unavailable", skipped("wrong_role"))), "coder-fast cannot take this role");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_unavailable", skipped("not_on_key"))), "coder-fast is not on the gateway key");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_capability", skipped("missing_capability"))), "coder-fast lacks a capability this task needs");
  assert.match(W.selectionText(record("frontier/claude-fable-5-2", "coder", "fallback_taint", [{ model: "frontier/claude-fable-5-2", verdict: "skipped", why: "taint_blocks_frontier" }])), /^frontier\/claude-fable-5-2 is a frontier model/);
  assert.equal(W.selectionText(record("coder-fast", "coder", "failover", skipped("excluded"))), "coder-fast is not answering");
  assert.equal(W.selectionText(record("coder-fast", null, "none", skipped("held"))), "no model is available");
  // a record without candidates, or with a code this page does not know, still says something true
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_down", [])), "coder-fast is not answering");
  assert.equal(W.selectionText(record("coder-fast", "coder", "fallback_down", skipped("constructor"))), "coder-fast is not answering");
  assert.equal(W.selectionText(record("coder-fast", "coder", "something_new", [])), "something_new");
  // the transcript's own records
  const turn = replay(R.reduce, swarm).at(-1);
  assert.equal(W.selectionText(turn.runs[0].selection), "coder-fast is not answering");
  assert.equal(W.selectionText(turn.runs[1].selection), "");
});

test("words: what a run waits for", () => {
  assert.equal(W.waitingText({ waiting_for: "worker_slot", model: "coder", position: 1, wait_ms: null }), "waiting for a free worker slot on coder (1 ahead)");
  assert.equal(W.waitingText({ waiting_for: "worker_slot", model: null, position: 0, wait_ms: null }), "waiting for a free worker slot");
  assert.equal(W.waitingText({ waiting_for: "model_slot", model: "coder", position: 2, wait_ms: null }), "waiting for coder (2 ahead)");
  assert.equal(W.waitingText({ waiting_for: "retry", model: "coder", position: 1, wait_ms: 21000 }), "coder is not answering; trying again in 21 s");
  assert.equal(W.waitingText({ waiting_for: "hold", model: "coder", position: 0, wait_ms: 300000 }), "coder is switched off by an admin; trying it again in 300 s");
  assert.equal(W.waitingText({ waiting_for: "retry", model: "coder", position: 1, wait_ms: 200 }), "coder is not answering; trying again in 1 s");
  assert.equal(W.waitingText({ waiting_for: "retry", model: null, position: null, wait_ms: null }), "the model is not answering; trying again");
  assert.equal(W.waitingText({ waiting_for: "something_new" }), "something_new");
  assert.equal(W.waitingText(null), "");
  assert.equal(W.waitingText({ waiting_for: "worker_slot", model: "coder", position: "<b>", wait_ms: "x" }), "waiting for a free worker slot on coder");
});

/* ---------- state.js ---------- */

test("state: the hash query of a conversation route, and its round trip", () => {
  const none = { p: null, t: null };
  assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef"), { view: "chat", id: "c_0123456789abcdef", tab: null, query: none });
  assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef?p=map&t=t_0123456789abcdef"),
    { view: "chat", id: "c_0123456789abcdef", tab: null, query: { p: "map", t: "t_0123456789abcdef" } });
  assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef?t=t_0123456789abcdef&p=time").query, { p: "time", t: "t_0123456789abcdef" });
  assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef?p=time").query, { p: "time", t: null });
  for (const bad of ["p=files", "p=", "p", "t=t_0123", "t=c_0123456789abcdef", "t=t_0123456789ABCDEF", "t=t_0123456789abcdef0", "t=%E0%A4%A", "x=1&&=", "p=map%00",
                     "t=..%2F..%2Fadmin", "p=constructor", "t=__proto__"]) {
    assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef?" + bad).query, none, bad);
  }
  assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef?p=map&p=time&t=t_0123456789abcdef&t=t_ffffffffffffffff").query, { p: "map", t: "t_0123456789abcdef" }, "the first of a kind");
  assert.deepEqual(S.parseHash("#/c/c_0123456789abcdef?p=nope&p=time").query, { p: "time", t: null });
  assert.deepEqual(S.parseHash("#/c/nope?p=map"), { view: "chat", id: null, tab: null, query: none }, "no conversation, no panel");
  assert.deepEqual(S.parseHash("#/?p=map").query, none);
  assert.deepEqual(S.parseHash("#/admin/audit?p=map"), { view: "admin", id: null, tab: "audit", query: none });
  assert.deepEqual(S.parseHash(""), { view: "chat", id: null, tab: null, query: none });

  for (const hash of ["#/", "#/c/c_0123456789abcdef", "#/c/c_0123456789abcdef?p=map", "#/c/c_0123456789abcdef?p=time&t=t_0123456789abcdef",
                      "#/c/c_0123456789abcdef?t=t_0123456789abcdef", "#/admin/limits", "#/admin/routing"]) {
    assert.equal(S.buildHash(S.parseHash(hash)), hash, hash);
  }
  assert.equal(S.buildHash({ view: "chat", id: "c_0123456789abcdef" }), "#/c/c_0123456789abcdef", "a route without a query, as before");
  assert.equal(S.buildHash({ view: "chat", id: "c_0123456789abcdef", query: { p: "x", t: "t_1" } }), "#/c/c_0123456789abcdef", "only known values are written");
  assert.equal(S.buildHash({ view: "chat", id: null, query: { p: "map", t: null } }), "#/");
  assert.equal(S.buildHash(S.parseHash("#/c/c_0123456789abcdef?t=t_0123456789abcdef&p=map&x=y")), "#/c/c_0123456789abcdef?p=map&t=t_0123456789abcdef");
});

test("state: the routing page is an admin route; the listed tabs are the pages the admin view has", () => {
  assert.equal(S.parseHash("#/admin/routing").tab, "routing");
  assert.equal(S.parseHash("#/admin/nope").tab, "connections");
  assert.deepEqual(S.ADMIN_ROUTES, [...S.ADMIN_TABS, "routing"]);
  assert.deepEqual(S.PANELS, ["map", "time"]);
});

/* ---------- fmt.js ---------- */

test("fmt: a file's size and a call's speed", async () => {
  const F = await load("fmt.js");
  assert.deepEqual([0, 103, 999, 1000, 1840, 400000, 1048576].map(F.bytes), ["0 B", "103 B", "999 B", "1.0 kB", "1.8 kB", "400.0 kB", "1.0 MB"]);
  for (const bad of [null, undefined, "12", NaN, Infinity, -1, {}]) assert.equal(F.bytes(bad), "—");
  assert.equal(F.tps(73.2), "73.2 tok/s");
  assert.equal(F.tps(88), "88.0 tok/s");
  for (const none of [null, undefined, 0, -3, NaN, "9", Infinity]) assert.equal(F.tps(none), "", "not measured: nothing is said");
  const turn = replay(R.reduce, swarm).at(-1);
  assert.equal(F.tps(turn.runs[1].items[0].timing.completion_tps), "67.8 tok/s");
  assert.equal(F.ms(turn.runs[1].timing.duration_ms), "2.05 s");
});
