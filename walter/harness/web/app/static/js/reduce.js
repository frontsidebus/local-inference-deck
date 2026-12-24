/* The Turn object of the HTTP API, built from wire events. Pure: no DOM, no network, no clock.

   newTurn(turnStarted) and reduce(turn, event) never change their arguments; they return a new Turn that
   shares every part the event did not touch, so a view can skip whatever is still the same object.

   A finished turn has exactly the fields of `GET /conversations/{cid}`. While a turn streams it also holds:
   - an open message: a message item with `open: true` whose text and reasoning grow with the deltas.
     `message.completed` replaces it; a message that never completes is dropped when its run ends.
   - a pending approval: `approval` of a tool item is
     {approval_id, reason, expires, arguments, decision: null, by: null, pending: true}
     until `approval.resolved` makes it {decision, by} (or the call ends unanswered: null).

   What the events say beyond the Turn (limits, offered and withheld tools, notices, limit hits, taint) is
   kept by a second reducer, newLive() / reduceLive(live, event). It is shown while the page is open and is
   not part of what a reload returns. */

export const EVENT_TYPES = [
  "turn.started", "run.started", "run.tools", "step.started", "model.info", "reasoning.delta", "text.delta",
  "message.completed", "tool.started", "approval.requested", "approval.resolved", "tool.completed",
  "taint.changed", "limit.hit", "notice", "run.completed", "turn.completed",
];
export const USAGE_KEYS = ["prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"];

export const zeroUsage = () => ({ prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, reasoning_tokens: 0 });

function usageOf(u) {
  const out = u && typeof u === "object" ? { ...u } : {};
  for (const k of USAGE_KEYS) if (typeof out[k] !== "number") out[k] = 0;
  return out;
}

const orNull = (v) => (v === undefined ? null : v);

export function newTurn(e) {
  return {
    id: e.turn_id, status: "running", reason: null, mode: e.mode, model: e.model,
    usage: zeroUsage(), cost_usd: null, cost_known: true, fallback: false,
    started: orNull(e.ts), ended: null, user: null, runs: [],
  };
}

function newRun(e) {
  return {
    id: e.run_id, parent_run_id: orNull(e.parent_run_id), role: e.role, task_type: orNull(e.task_type),
    goal: orNull(e.goal), delegate_call_id: orNull(e.delegate_call_id),
    model_requested: e.model, model_answered: null, fallback: false,
    status: "running", reason: null, steps: 0, usage: zeroUsage(), cost_usd: null, items: [],
  };
}

function openMessage(id) {
  return {
    kind: "message", id, text: "", reasoning: "", model: null, fallback_from: null, synthetic: false,
    finish_reason: null, usage: zeroUsage(), cost_usd: null, open: true,
  };
}

/* The run `runId` replaced by fn(run); the same turn when there is no such run or fn changed nothing. */
function withRun(turn, runId, fn) {
  const i = turn.runs.findIndex((r) => r.id === runId);
  if (i < 0) return turn;
  const next = fn(turn.runs[i]);
  if (next === turn.runs[i]) return turn;
  const runs = turn.runs.slice();
  runs[i] = next;
  return { ...turn, runs };
}

/* The item `id` of `kind` replaced by fn(item). With `create`, a missing item is appended first. */
function withItem(run, kind, id, fn, create = null) {
  const i = run.items.findIndex((it) => it.kind === kind && it.id === id);
  if (i < 0) {
    if (!create) return run;
    return { ...run, items: [...run.items, fn(create())] };
  }
  const next = fn(run.items[i]);
  if (next === run.items[i]) return run;
  const items = run.items.slice();
  items[i] = next;
  return { ...run, items };
}

const isPending = (item) => item.kind === "tool" && !!(item.approval && item.approval.pending);

export function reduce(turn, e) {
  if (!e || typeof e.type !== "string") return turn;
  if (e.type === "turn.started") return newTurn(e);
  if (!turn) return turn;
  switch (e.type) {
    case "run.started":
      if (turn.runs.some((r) => r.id === e.run_id)) return turn;
      return { ...turn, runs: [...turn.runs, newRun(e)] };

    case "step.started":
      return withRun(turn, e.run_id, (run) => (e.step > run.steps ? { ...run, steps: e.step } : run));

    case "model.info":
      return withRun(turn, e.run_id, (run) => withItem(run, "message", e.message_id,
        (m) => (m.open ? { ...m, model: orNull(e.answered), fallback_from: e.fallback ? orNull(e.requested) : null } : m),
        () => openMessage(e.message_id)));

    case "reasoning.delta":
    case "text.delta": {
      const key = e.type === "text.delta" ? "text" : "reasoning";
      return withRun(turn, e.run_id, (run) => withItem(run, "message", e.message_id,
        (m) => (m.open ? { ...m, [key]: m[key] + String(e.text ?? "") } : m),
        () => openMessage(e.message_id)));
    }

    case "message.completed": {
      if (e.role === "user") return { ...turn, user: { id: e.message_id, text: e.text } };
      const done = {
        kind: "message", id: e.message_id, text: e.text, reasoning: e.reasoning, model: orNull(e.model),
        fallback_from: orNull(e.fallback_from), synthetic: !!e.synthetic, finish_reason: orNull(e.finish_reason),
        usage: usageOf(e.usage), cost_usd: orNull(e.cost_usd),
      };
      return withRun(turn, e.run_id, (run) => withItem(run, "message", e.message_id, () => done, () => done));
    }

    case "tool.started": {
      const tool = {
        kind: "tool", id: e.tool_call_id, call_id: e.call_id, name: e.name, server: orNull(e.server),
        arguments: e.arguments, decision: e.decision, status: "running", preview: "", result_chars: null,
        truncated: false, data_class: null, error: null, approval: null, child_run_id: null, duration_ms: null,
      };
      return withRun(turn, e.run_id, (run) =>
        (run.items.some((it) => it.kind === "tool" && it.id === tool.id) ? run : { ...run, items: [...run.items, tool] }));
    }

    case "approval.requested":
      return withRun(turn, e.run_id, (run) => withItem(run, "tool", e.tool_call_id, (t) => ({
        ...t,
        approval: { approval_id: e.approval_id, reason: e.reason, expires: e.expires, arguments: e.arguments,
                    decision: null, by: null, pending: true },
      })));

    case "approval.resolved":
      return withRun(turn, e.run_id, (run) => withItem(run, "tool", e.tool_call_id,
        (t) => ({ ...t, approval: { decision: e.decision, by: e.by } })));

    case "tool.completed":
      return withRun(turn, e.run_id, (run) => withItem(run, "tool", e.tool_call_id, (t) => ({
        ...t, status: e.status, preview: e.preview, result_chars: orNull(e.result_chars), truncated: !!e.truncated,
        data_class: orNull(e.data_class), error: orNull(e.error), child_run_id: orNull(e.child_run_id),
        duration_ms: orNull(e.duration_ms), approval: isPending(t) ? null : t.approval,
      })));

    case "run.completed":
      return withRun(turn, e.run_id, (run) => ({
        ...run, status: e.status, reason: orNull(e.reason), steps: e.steps, usage: usageOf(e.usage),
        cost_usd: orNull(e.cost_usd), model_answered: orNull(e.model_answered), fallback: !!e.fallback,
        items: run.items.some((it) => it.open || isPending(it))
          ? run.items.filter((it) => !it.open).map((it) => (isPending(it) ? { ...it, approval: null } : it))
          : run.items,
      }));

    case "turn.completed":
      return {
        ...turn, status: e.status, reason: orNull(e.reason), usage: usageOf(e.usage), cost_usd: orNull(e.cost_usd),
        cost_known: !!e.cost_known, fallback: !!e.fallback, ended: orNull(e.ts),
      };

    default:
      // run.tools, taint.changed, limit.hit and notice say nothing the Turn holds: see reduceLive
      return turn;
  }
}

/* ---------- what the stream says beyond the Turn ---------- */

/* Whether a turn holds data a tool returned, in any of its runs: a tool result says its data class. */
export function holdsToolData(turn) {
  return !!turn && (turn.runs || []).some((run) => (run.items || []).some((item) => item.kind === "tool" && !!item.data_class));
}

export function newLive() {
  return { seq: 0, limits: null, tools: {}, notices: [], hits: [], taint: null, done: false, duration_ms: null };
}

export function reduceLive(live, e) {
  if (!e || typeof e.type !== "string") return live;
  const base = e.type === "turn.started" ? newLive() : live;
  const seq = typeof e.seq === "number" && e.seq > base.seq ? e.seq : base.seq;
  switch (e.type) {
    case "turn.started":
      return { ...base, seq, limits: orNull(e.limits) };
    case "run.tools":
      return { ...base, seq, tools: { ...base.tools, [e.run_id]: { offered: e.offered || [], withheld: e.withheld || [] } } };
    case "notice":
      return { ...base, seq, notices: [...base.notices, { level: e.level, code: e.code, message: e.message, run_id: orNull(e.run_id) }] };
    case "limit.hit":
      return { ...base, seq, hits: [...base.hits, { scope: e.scope, run_id: orNull(e.run_id), limit: e.limit, value: e.value, max: e.max }] };
    case "taint.changed":
      return { ...base, seq, taint: e.taint || [] };
    case "turn.completed":
      return { ...base, seq, done: true, duration_ms: orNull(e.duration_ms), taint: e.taint || base.taint };
    default:
      return seq === base.seq ? base : { ...base, seq };
  }
}

/* ---------- reading a Turn ---------- */

export const rootRun = (turn) => turn.runs.find((r) => r.role === "root") || null;

/* The worker run a delegate call started. The run names its call from its first event on, so the nesting
   is known before the call has ended. */
export function childRun(turn, tool) {
  return turn.runs.find((r) => r.delegate_call_id === tool.id || (tool.child_run_id && r.id === tool.child_run_id)) || null;
}

export function pendingApprovals(turn) {
  const out = [];
  for (const run of turn.runs) {
    for (const it of run.items) {
      if (isPending(it)) out.push({ run_id: run.id, tool_call_id: it.id, name: it.name, server: it.server, ...it.approval });
    }
  }
  return out;
}

/* The estimate so far: the turn's own figure once it has one, else the sum over the messages received. */
export function costSoFar(turn) {
  if (turn.status !== "running" || turn.cost_usd != null) return turn.cost_usd;
  let sum = 0, any = false;
  for (const run of turn.runs) {
    for (const it of run.items) {
      if (it.kind === "message" && typeof it.cost_usd === "number") { sum += it.cost_usd; any = true; }
    }
  }
  return any ? sum : null;
}

/* The answering model and the frontier model it stood in for, when the budget breaker answered. */
export function fallbackOf(turn) {
  for (const run of turn.runs) {
    for (const it of run.items) {
      if (it.kind === "message" && it.fallback_from) return { from: it.fallback_from, model: it.model };
    }
  }
  if (!turn.fallback) return null;
  const root = rootRun(turn);
  return { from: root ? root.model_requested : turn.model, model: root ? root.model_answered : null };
}
