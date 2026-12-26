/* The Turn object of the HTTP API, built from wire events. Pure: no DOM, no network, no clock.

   newTurn(turnStarted) and reduce(turn, event) never change their arguments; they return a new Turn that
   shares every part the event did not touch, so a view can skip whatever is still the same object.

   A finished turn has exactly the fields of `GET /conversations/{cid}`. While a turn streams it also holds:
   - an open message: a message item with `open: true` whose text and reasoning grow with the deltas.
     `message.completed` replaces it; a message that never completes is dropped when its run ends.
   - a pending approval: `approval` of a tool item is
     {approval_id, reason, expires, arguments, decision: null, by: null, pending: true}
     until `approval.resolved` makes it {decision, by} (or the call ends unanswered: null).

   - a swarm in progress: a swarm of `swarms` has `progress: {round, phase, done, total}` from its
     `swarm.progress` events; `swarm.completed` (or the end of the turn) takes it away again.

   Version 2 keys are optional on the wire: a missing one is null here (`swarms`, `notices`, `hits` and
   `user.attachments` are [] instead), so a version 1 stream builds the Turn a version 1 row is read as.

   What the events say beyond the Turn (limits, offered and withheld tools, taint, what a run waits for,
   the taint a run started and ended with, what an artifact_write wrote) is kept by a second
   reducer, newLive() / reduceLive(live, event). It is shown while the page is open and is not part of what a
   reload returns. */

export const EVENT_TYPES = [
  "turn.started", "run.started", "run.tools", "step.started", "model.info", "reasoning.delta", "text.delta",
  "message.completed", "tool.started", "approval.requested", "approval.resolved", "tool.completed",
  "taint.changed", "limit.hit", "notice", "run.completed", "turn.completed",
  "run.waiting", "model.failover", "swarm.started", "swarm.progress", "swarm.completed", "files.attached",
  "artifact.written",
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
    trace_id: orNull(e.trace_id), swarm: orNull(e.swarm), swarms: [], notices: [], hits: [],
  };
}

function newRun(e) {
  return {
    id: e.run_id, parent_run_id: orNull(e.parent_run_id), role: e.role, task_type: orNull(e.task_type),
    goal: orNull(e.goal), delegate_call_id: orNull(e.delegate_call_id),
    model_requested: e.model, model_answered: null, fallback: false,
    status: "running", reason: null, steps: 0, usage: zeroUsage(), cost_usd: null, items: [],
    selection: orNull(e.selection), timing: null, swarm_id: orNull(e.swarm_id), member: orNull(e.member),
    round: orNull(e.round), after: orNull(e.after), max_steps: orNull(e.max_steps),
  };
}

function newSwarm(e) {
  return {
    id: e.swarm_id, run_id: e.run_id, tool_call_id: e.tool_call_id, name: e.name, pattern: e.pattern,
    members: e.members, rounds_max: orNull(e.rounds_max), runs_max: orNull(e.runs_max),
    status: "running", stop_reason: null, rounds: 0, runs: 0, verdict: null, tally: null,
    usage: zeroUsage(), cost_usd: null,
  };
}

/* The swarm `id` replaced by fn(swarm); the same turn when there is none. */
function withSwarm(turn, id, fn) {
  const i = turn.swarms.findIndex((s) => s.id === id);
  if (i < 0) return turn;
  const next = fn(turn.swarms[i]);
  if (next === turn.swarms[i]) return turn;
  const swarms = turn.swarms.slice();
  swarms[i] = next;
  return { ...turn, swarms };
}

function withoutProgress(swarm) {
  if (!("progress" in swarm)) return swarm;
  const { progress: _gone, ...rest } = swarm;
  return rest;
}

function openMessage(id) {
  return {
    kind: "message", id, text: "", reasoning: "", model: null, fallback_from: null, synthetic: false,
    finish_reason: null, usage: zeroUsage(), cost_usd: null, timing: null, open: true,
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

/* What the Turn keeps of a written file: the three fields of tool.completed.artifact. */
const artifactOf = (a) => ({ file_id: a.file_id, name: a.name, version: a.version });

const noticeOf = (e) => ({ level: orNull(e.level), code: orNull(e.code), message: orNull(e.message), run_id: orNull(e.run_id) });
const hitOf = (e) => ({ scope: orNull(e.scope), run_id: orNull(e.run_id), limit: orNull(e.limit), value: orNull(e.value), max: orNull(e.max) });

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
      if (e.role === "user") {
        return { ...turn, user: { id: e.message_id, text: e.text, attachments: turn.user ? turn.user.attachments : [] } };
      }
      const done = {
        kind: "message", id: e.message_id, text: e.text, reasoning: e.reasoning, model: orNull(e.model),
        fallback_from: orNull(e.fallback_from), synthetic: !!e.synthetic, finish_reason: orNull(e.finish_reason),
        usage: usageOf(e.usage), cost_usd: orNull(e.cost_usd), timing: orNull(e.timing),
      };
      return withRun(turn, e.run_id, (run) => withItem(run, "message", e.message_id, () => done, () => done));
    }

    case "tool.started": {
      const tool = {
        kind: "tool", id: e.tool_call_id, call_id: e.call_id, name: e.name, server: orNull(e.server),
        arguments: e.arguments, decision: e.decision, status: "running", preview: "", result_chars: null,
        truncated: false, data_class: null, error: null, approval: null, child_run_id: null, duration_ms: null,
        rule: orNull(e.rule), timing: null, artifact: null,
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
        timing: orNull(e.timing), artifact: e.artifact == null ? t.artifact : artifactOf(e.artifact),
      })));

    case "artifact.written":
      // the card is there before the call has ended; tool.completed says the same three fields again
      return withRun(turn, e.run_id, (run) => withItem(run, "tool", e.tool_call_id, (t) => ({ ...t, artifact: artifactOf(e) })));

    case "files.attached":
      return { ...turn, user: { ...(turn.user || { id: null, text: "" }), attachments: Array.isArray(e.files) ? e.files : [] } };

    case "notice":
      return { ...turn, notices: [...turn.notices, noticeOf(e)] };

    case "limit.hit":
      return { ...turn, hits: [...turn.hits, hitOf(e)] };

    case "model.failover":
      return withRun(turn, e.run_id, (run) => ({ ...run, model_requested: e.to, selection: orNull(e.selection) }));

    case "swarm.started":
      if (turn.swarms.some((s) => s.id === e.swarm_id)) return turn;
      return { ...turn, swarms: [...turn.swarms, newSwarm(e)] };

    case "swarm.progress":
      return withSwarm(turn, e.swarm_id, (s) => (s.status === "running"
        ? { ...s, progress: { round: orNull(e.round), phase: orNull(e.phase), done: orNull(e.done), total: orNull(e.total) } }
        : s));

    case "swarm.completed":
      return withSwarm(turn, e.swarm_id, (s) => ({
        ...withoutProgress(s), status: e.status, stop_reason: orNull(e.stop_reason), rounds: e.rounds, runs: e.runs,
        verdict: orNull(e.verdict), tally: orNull(e.tally), usage: usageOf(e.usage), cost_usd: orNull(e.cost_usd),
      }));

    case "run.completed":
      return withRun(turn, e.run_id, (run) => ({
        ...run, status: e.status, reason: orNull(e.reason), steps: e.steps, usage: usageOf(e.usage),
        cost_usd: orNull(e.cost_usd), model_answered: orNull(e.model_answered), fallback: !!e.fallback,
        timing: orNull(e.timing),
        items: run.items.some((it) => it.open || isPending(it))
          ? run.items.filter((it) => !it.open).map((it) => (isPending(it) ? { ...it, approval: null } : it))
          : run.items,
      }));

    case "turn.completed":
      return {
        ...turn, status: e.status, reason: orNull(e.reason), usage: usageOf(e.usage), cost_usd: orNull(e.cost_usd),
        cost_known: !!e.cost_known, fallback: !!e.fallback, ended: orNull(e.ts),
        swarms: turn.swarms.some((s) => "progress" in s) ? turn.swarms.map(withoutProgress) : turn.swarms,
      };

    default:
      // run.tools, taint.changed and run.waiting say nothing the Turn holds: see reduceLive
      return turn;
  }
}

/* ---------- what the stream says beyond the Turn ---------- */

const classed = (list) => Array.isArray(list) && list.length > 0;

/* Whether a turn holds data that did not come from the user's own typing or the model, in any of its runs:
   a tool result says its data class, an attached file its classes, and so does a file a run wrote (the
   classes of a written file are only on the stream: pass the turn's `live` to count them). */
export function holdsToolData(turn, live = null) {
  if (!turn) return false;
  if ((turn.runs || []).some((run) => (run.items || []).some((item) => item.kind === "tool" && !!item.data_class))) return true;
  if (((turn.user && turn.user.attachments) || []).some((file) => classed(file.classes))) return true;
  return !!live && Object.values(live.artifacts || {}).some((file) => classed(file.classes));
}

export function newLive() {
  return {
    seq: 0, limits: null, tools: {}, notices: [], hits: [], taint: null, done: false, duration_ms: null,
    waiting: {}, taints: {}, artifacts: {},
    // not for a view: the unfinished workers and their models, and behind which of them each queued run waits
    queue: { workers: {}, ahead: {} },
  };
}

/* `run.waiting` (worker_slot) is sent once, with how many workers of the turn are served before the run on
   what it waits for: a slot of its model, or a place in the turn when that already runs as many workers as
   it may. The number says which: it counts the unfinished workers on that model, or all of them. Each of
   those that ends is one fewer ahead, so `position` counts down while the run waits (graph.js does the
   same for the map). */
function queuedBehind(live, e) {
  if (e.waiting_for !== "worker_slot" || typeof e.position !== "number") return live.queue;
  const others = Object.keys(live.queue.workers).filter((id) => id !== e.run_id);
  const same = others.filter((id) => live.queue.workers[id] === orNull(e.model));
  const ahead = e.position === others.length && e.position !== same.length ? others : same;
  return { ...live.queue, ahead: { ...live.queue.ahead, [e.run_id]: ahead } };
}

/* A run has ended: it is no longer a worker at work, and whoever was queued behind it moves up. */
function moveUp(live, runId) {
  const { workers, ahead } = live.queue;
  if (!Object.hasOwn(workers, runId) && !Object.hasOwn(ahead, runId)) return live;
  const { [runId]: _done, ...left } = workers;
  const { [runId]: _own, ...behind } = ahead;
  let waiting = live.waiting;
  for (const id of Object.keys(behind)) {
    if (!behind[id].includes(runId)) continue;
    behind[id] = behind[id].filter((x) => x !== runId);
    const w = waiting[id];
    if (w && w.waiting_for === "worker_slot" && typeof w.position === "number" && w.position > 0) {
      waiting = { ...waiting, [id]: { ...w, position: w.position - 1 } };
    }
  }
  return { ...live, waiting, queue: { workers: left, ahead: behind } };
}

/* live.waiting without the entry of `runId`: a run that sends anything else is no longer waiting. */
function stopWaiting(live, runId) {
  if (runId == null || !Object.hasOwn(live.waiting, runId)) return live;
  const { [runId]: _gone, ...waiting } = live.waiting;
  return { ...live, waiting };
}

const runTaint = (live, runId, part, taint) =>
  ({ ...live.taints, [runId]: { start: null, end: null, ...live.taints[runId], [part]: Array.isArray(taint) ? taint : null } });

export function reduceLive(live, e) {
  if (!e || typeof e.type !== "string") return live;
  let base = e.type === "turn.started" ? newLive() : live;
  // a notice about a run is not the run going on: what it waits for stays on the page
  if (!base.queue) base = { ...base, queue: { workers: {}, ahead: {} } };   // a `live` that was not made by newLive
  if (e.type !== "run.waiting" && e.type !== "notice") base = stopWaiting(base, e.run_id);
  const seq = typeof e.seq === "number" && e.seq > base.seq ? e.seq : base.seq;
  switch (e.type) {
    case "turn.started":
      return { ...base, seq, limits: orNull(e.limits), taint: Array.isArray(e.taint) ? e.taint : null };
    case "run.started":
      return { ...base, seq, taints: runTaint(base, e.run_id, "start", e.taint),
               queue: e.role === "worker" && typeof e.run_id === "string"
                 ? { ...base.queue, workers: { ...base.queue.workers, [e.run_id]: orNull(e.model) } } : base.queue };
    case "run.completed":
      return { ...moveUp(base, e.run_id), seq, taints: runTaint(base, e.run_id, "end", e.taint) };
    case "run.waiting":
      return { ...base, seq, queue: queuedBehind(base, e), waiting: { ...base.waiting, [e.run_id]: {
        waiting_for: e.waiting_for, model: orNull(e.model), position: orNull(e.position), wait_ms: orNull(e.wait_ms) } } };
    case "artifact.written":
      return { ...base, seq, artifacts: { ...base.artifacts, [e.tool_call_id]: {
        file_id: e.file_id, name: e.name, kind: orNull(e.kind), version: e.version, bytes: orNull(e.bytes), chars: orNull(e.chars),
        lines: orNull(e.lines), classes: Array.isArray(e.classes) ? e.classes : [], created: !!e.created, meta: orNull(e.meta) } } };
    case "run.tools":
      return { ...base, seq, tools: { ...base.tools, [e.run_id]: { offered: e.offered || [], withheld: e.withheld || [] } } };
    case "notice":
      return { ...base, seq, notices: [...base.notices, noticeOf(e)] };
    case "limit.hit":
      return { ...base, seq, hits: [...base.hits, hitOf(e)] };
    case "taint.changed":
      return { ...base, seq, taint: e.taint || [] };
    case "turn.completed":
      return { ...base, seq, done: true, duration_ms: orNull(e.duration_ms), taint: e.taint || base.taint,
               waiting: Object.keys(base.waiting).length ? {} : base.waiting };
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

/* Every run a call started, in the order they started: one for a delegate call, the members for a swarm call. */
export function childRuns(turn, tool) {
  return turn.runs.filter((r) => r.delegate_call_id === tool.id);
}

/* The swarm a `swarm` tool call ran, or null. */
export function swarmOf(turn, tool) {
  return (turn.swarms || []).find((s) => s.tool_call_id === tool.id) || null;
}

/* The models of the index that are switched off by an admin or do not answer, for the header pill: each
   with the model the workers that would have had it get instead (the tasks whose first choice it is say so). */
export function modelsOff(catalogue) {
  const models = (catalogue && catalogue.models) || [];
  const tasks = (catalogue && catalogue.tasks) || [];
  const out = [];
  for (const m of models) {
    const h = m.health || null;
    const off = h ? !!h.hold || h.state === "down" : m.available === false && m.reason === "down";
    if (!off) continue;
    const instead = tasks.filter((t) => t.model === m.id && typeof t.effective === "string" && t.effective !== m.id).map((t) => t.effective);
    out.push({
      id: m.id, label: m.label ?? m.id, hold: h ? orNull(h.hold) : null, state: h ? orNull(h.state) : "down",
      retry_in_s: h ? orNull(h.retry_in_s) : null, instead: instead.length ? instead[0] : null,
    });
  }
  return out;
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

/* ---------- a conversation that is read again ---------- */

/* `next` with every part that says the same as in `held` replaced by the held part, and `held` itself when
   all of it does: a view draws again only what is another object. */
export function share(held, next) {
  if (Object.is(held, next)) return held;
  if (!held || !next || typeof held !== "object" || typeof next !== "object" || Array.isArray(held) !== Array.isArray(next)) return next;
  if (Array.isArray(next)) {
    const out = next.map((v, i) => (i < held.length ? share(held[i], v) : v));
    return out.length === held.length && out.every((v, i) => v === held[i]) ? held : out;
  }
  const keys = Object.keys(next), out = {};
  let same = keys.length === Object.keys(held).length;
  for (const k of keys) {
    out[k] = Object.hasOwn(held, k) ? share(held[k], next[k]) : next[k];
    if (!Object.hasOwn(held, k) || out[k] !== held[k]) same = false;
  }
  return same ? held : out;
}

/* The turns of a conversation the page holds, brought up to what the server lists: [Turn], or `held` itself
   when nothing changed. The order is the server's. `live`: the id of the turn whose stream is followed, which
   says more than the stored turn does; and a turn that ended here is not running again because the answer is
   from before its end. A turn the answer does not have yet (it was sent since) stays, at the end. */
export function mergeTurns(held, listed, live = null) {
  const mine = new Map(held.map((t) => [t.id, t]));
  const ids = new Set(listed.map((t) => t.id));
  const out = listed.map((t) => {
    const have = mine.get(t.id);
    if (!have) return t;
    if (t.id === live || (t.status === "running" && have.status !== "running")) return have;
    // the times are the stream's: the server's are of the same moments, a little apart
    return share(have, { ...t, started: have.started ?? t.started, ended: have.ended ?? t.ended });
  });
  out.push(...held.filter((t) => !ids.has(t.id)));
  return out.length === held.length && out.every((t, i) => t === held[i]) ? held : out;
}
