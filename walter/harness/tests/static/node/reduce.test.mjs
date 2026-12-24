import assert from "node:assert/strict";
import test from "node:test";
import { contracts, deepFreeze, load, replay, upTo, wire } from "./common.mjs";

const R = await load("reduce.js");
const single = wire("turn-single");
const orch = wire("turn-orchestrator");

// section 7.4: the fields of a Turn, a run, a message item and a tool item
const TURN_KEYS = ["id", "status", "reason", "mode", "model", "usage", "cost_usd", "cost_known", "fallback", "started", "ended", "user", "runs"];
const RUN_KEYS = ["id", "parent_run_id", "role", "task_type", "goal", "delegate_call_id", "model_requested", "model_answered", "fallback", "status", "reason", "steps", "usage", "cost_usd", "items"];
const MESSAGE_KEYS = ["kind", "id", "text", "reasoning", "model", "fallback_from", "synthetic", "finish_reason", "usage", "cost_usd"];
const TOOL_KEYS = ["kind", "id", "call_id", "name", "server", "arguments", "decision", "status", "preview", "result_chars", "truncated", "data_class", "error", "approval", "child_run_id", "duration_ms"];
const sorted = (a) => [...a].sort();
const usage = (p, c, k, r) => ({ prompt_tokens: p, completion_tokens: c, cached_tokens: k, reasoning_tokens: r });

function assertShape(turn) {
  assert.deepEqual(sorted(Object.keys(turn)), sorted(TURN_KEYS));
  assert.deepEqual(sorted(Object.keys(turn.user)), ["id", "text"]);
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
  }
  return runs;
}

function assertStated(turn, events) {
  const runs = stated(events);
  assert.deepEqual(turn.runs.map((r) => r.id), [...runs.keys()], "runs in the order of run.started");
  for (const run of turn.runs) {
    const want = runs.get(run.id);
    assert.deepEqual(run.items.map((i) => i.kind + ":" + i.id), want.order, "items in the order they arrived");
    assert.equal(run.model_requested, want.started.model);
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
      } else {
        const t = want.tools.get(item.id);
        for (const k of ["call_id", "name", "server", "arguments", "decision"]) assert.equal(item[k], t.started[k], item.id + "." + k);
        for (const k of ["status", "preview", "result_chars", "truncated", "data_class", "error", "child_run_id", "duration_ms"]) assert.equal(item[k], t.completed[k], item.id + "." + k);
        assert.deepEqual(item.approval, t.approval ? { decision: t.approval.decision, by: t.approval.by } : null);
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
  assert.deepEqual(turn.user, { id: "m_a000000000000001", text: "What does the handbook say about log retention?" });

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
  });
  assert.deepEqual(call, {
    kind: "tool", id: "k_a000000000000001", call_id: "call_0001", name: "docs__search", server: "docs",
    arguments: "{\"query\": \"log retention\"}", decision: "ask", status: "ok",
    preview: "Handbook, section 4: container logs are kept for 14 days, traces for 90 days.", result_chars: 77, truncated: false,
    data_class: "external", error: null, approval: { decision: "allow", by: "alice" }, child_run_id: null, duration_ms: 184,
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
  for (const type of ["run.tools", "taint.changed", "notice", "limit.hit", "something.new"]) {
    assert.equal(R.reduce(after, { type, run_id: "r_b000000000000002", taint: ["external"] }), after, type);
  }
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
