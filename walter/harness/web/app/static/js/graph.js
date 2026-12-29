/* The graph of a turn: who works for whom, on which model, doing what, holding which data, and when.
   Pure: no DOM, no clock, no network. Built from wire events (a live stream, or the journal of a stored
   turn, which holds the same events without their text), or from a team's catalogue entry before
   anything has run (`fromSpec`).

   reduceGraph(graph, event) never changes its arguments: it returns a new Graph that shares every part the
   event did not touch, and the same object for every delta of a message after its first.

   Graph = {turn: {id, mode, status, limits, taint, t0, t1}, nodes: {id: Node}, order: [id], edges: [Edge],
            swarms: {id: Swarm}, spans: [Span], seq}
   Node  = {id, role, parent, swarm, member, round, task_type, goal, model, model_wanted, selection, state,
            activity: {kind, name, more} | null, waiting, step, max_steps, usage, cost_usd, tps, taint,
            started, ended, hits, notices}
   Edge  = {id, from, to, kind: delegate|result|handoff, state: pending|active|done|failed|denied, data_class}
   Span  = {id, lane, kind: queue|model_wait|model|tool|approval|retry, t0, t1 | null, step, label, status,
            cost_usd, usage, tps}        (the last three on a model span whose message has completed)

   Beside these the graph keeps what it needs to go on reducing: `ts` (the time of the last event that
   changed it), `runs` (per running run: its open calls, what it waits for, its open spans) and `calls`
   (per tool call: its run, its name and the runs it started).

   Every text of an event stays text here and is drawn as a text node. A count of an event is kept only
   when it is a whole number of a believable size; no number of an event ever becomes a coordinate: those
   are computed by layoutTree and laneLayout from the sizes they are given. */

import { est, ms, tokens, tps as tpsText } from "./fmt.js";
import { classText, endedText, patternText, selectionText, waitingText } from "./words.js";

export const MAP_NODES_MAX = 64;
const MORE = "+more";              // the id of the node that stands for the runs a picture leaves out
export const MORE_ID = MORE;
/* label widths in characters: the title of a box, its model line, any other line */
export const CLIP = { title: 22, model: 26, line: 30 };

const USAGE_KEYS = ["prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"];
const QUORUMS = new Set(["majority", "unanimous", "any"]);
const TERMINAL = { completed: "done", failed: "failed", cancelled: "cancelled", limit: "limit", interrupted: "interrupted" };
const ENDED = new Set(["done", "failed", "cancelled", "limit", "interrupted"]);
const WORKER_TOOLS = new Set(["delegate", "swarm", "ask_reader"]);
const CLASS_ORDER = ["confidential", "private", "hostile", "external", "internal"];   // most restrictive first
const PATTERNS = new Set(["fanout", "map", "panel", "refine", "pipeline"]);
const VERDICTS = new Set(["approve", "reject", "abstain"]);
const COUNT_MAX = 100000;

const STATE_WORDS = {
  planned: "planned", queued: "queued", thinking: "thinking", writing: "writing", tool: "running a tool",
  approval: "waiting for your approval", waiting_workers: "waiting for its workers",
  waiting_model: "waiting for the model", done: "done", failed: "failed", cancelled: "stopped",
  limit: "stopped at a limit", interrupted: "interrupted",
};

/* ---------- reading values of an event ---------- */

const count = (v, max = COUNT_MAX) => (Number.isSafeInteger(v) && v >= 0 && v <= max ? v : null);
const str = (v) => (typeof v === "string" ? v : null);
const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const list = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : null);
const zeroUsage = () => ({ prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, reasoning_tokens: 0 });

function usageOf(u) {
  const out = zeroUsage();
  if (u && typeof u === "object") for (const k of USAGE_KEYS) if (typeof u[k] === "number" && Number.isFinite(u[k])) out[k] = u[k];
  return out;
}
function addUsage(a, b) {
  const out = zeroUsage();
  for (const k of USAGE_KEYS) out[k] = a[k] + b[k];
  return out;
}

export function clip(text, n) {
  const chars = Array.from(text == null ? "" : String(text));
  return chars.length > n ? chars.slice(0, Math.max(1, n - 1)).join("") + "…" : chars.join("");
}

/* A name cut to `n` characters in its middle: the instances of one member differ only at their end
   ("security-code-reviewer#1", "#2", "#3"), and so do task types of one family, so the end is what a cut
   label has to keep. The last NAME_TAIL characters stay, and of a "#k" suffix all of it. */
const NAME_TAIL = 6;
export function clipName(text, n) {
  const chars = Array.from(text == null ? "" : String(text));
  if (chars.length <= n) return chars.join("");
  const suffix = /#\d+$/.exec(chars.join(""));
  const tail = Math.min(Math.max(NAME_TAIL, suffix ? suffix[0].length : 0), Math.max(0, n - 2));
  return chars.slice(0, Math.max(1, n - 1 - tail)).join("") + "…" + (tail ? chars.slice(-tail).join("") : "");
}

/* The most restrictive class of a set, or null. */
export function worstClass(classes) {
  if (!Array.isArray(classes)) return null;
  return CLASS_ORDER.find((c) => classes.includes(c)) || null;
}

export const stateText = (state) => (Object.hasOwn(STATE_WORDS, state) ? STATE_WORDS[state] : "unknown");
export const isEnded = (node) => ENDED.has(node.state);

/* ---------- the graph ---------- */

export function newGraph() {
  return {
    turn: { id: null, mode: null, status: null, limits: null, taint: null, t0: null, t1: null },
    nodes: {}, order: [], edges: [], swarms: {}, spans: [], seq: 0, ts: null, runs: {}, calls: {},
  };
}

const newOpen = () => ({ tools: [], approvals: [], waiting: null, ahead: null, writing: null, stepped: false, wait: null, model: null, info: false, spans: {}, asks: {} });

/* The runs a queued worker waits behind. `run.waiting` is sent once and gives a number: `position`, the
   workers of the turn that are served before this one on what it waits for, those at work included. What it
   waits for is a slot of its model or, when the turn already runs as many workers as it may, a place in the
   turn: the number says which, because it counts the unfinished workers on that model or all of them. Each
   of these runs that ends is one fewer ahead, so the line of a queued agent counts down while it waits. */
function aheadOf(g, run, waiting) {
  const others = Object.keys(g.runs).filter((id) => id !== run && Object.hasOwn(g.nodes, id) && g.nodes[id].role === "worker");
  const same = others.filter((id) => g.nodes[id].model === waiting.model);
  return waiting.position === others.length && waiting.position !== same.length ? others : same;
}

/* A run has ended: every worker that was queued behind it has one fewer ahead. */
function moveUp(d, ended) {
  for (const id of Object.keys(d.g.runs)) {
    const open = d.g.runs[id];
    if (id === ended || !open.ahead || !open.ahead.includes(ended)) continue;
    const waiting = open.waiting && open.waiting.waiting_for === "worker_slot" && open.waiting.position > 0
      ? { ...open.waiting, position: open.waiting.position - 1 } : open.waiting;
    d.open(id, { ahead: open.ahead.filter((x) => x !== ended), waiting });
    settle(d, id);
  }
}

function stateOf(open, calls) {
  if (open.approvals.length) return "approval";
  if (open.tools.some((id) => !WORKER_TOOLS.has(calls[id] && calls[id].name))) return "tool";
  if (open.tools.length) return "waiting_workers";
  if (open.waiting && open.waiting.waiting_for !== "worker_slot") return "waiting_model";
  if (open.writing != null) return "writing";
  if (open.stepped) return "thinking";
  return "queued";
}

function activityOf(state, node, open, calls) {
  const named = (ids) => (calls[ids[0]] ? calls[ids[0]].name : null);
  switch (state) {
    case "approval": return { kind: "approval", name: named(open.approvals), more: open.approvals.length - 1 };
    case "tool": {
      const own = open.tools.filter((id) => !WORKER_TOOLS.has(calls[id] && calls[id].name));
      return { kind: "tool", name: named(own), more: own.length - 1 };
    }
    case "waiting_workers": return { kind: "workers", name: named(open.tools), more: open.tools.length - 1 };
    case "waiting_model": return { kind: "waiting", name: open.waiting.waiting_for, more: 0 };
    case "queued": return open.waiting ? { kind: "waiting", name: open.waiting.waiting_for, more: 0 } : null;
    default: return { kind: "model", name: node.model, more: 0 };
  }
}

const sameActivity = (a, b) => a === b || (!!a && !!b && a.kind === b.kind && a.name === b.name && a.more === b.more);

/* A working copy of a graph. Parts are copied the first time they are written, so what the event did not
   touch is still the object it was. */
function draft(graph) {
  const g = { ...graph };
  const own = new Set();
  const part = (key) => {
    if (!own.has(key)) { g[key] = Array.isArray(g[key]) ? g[key].slice() : { ...g[key] }; own.add(key); }
    return g[key];
  };
  return {
    g,
    node(id, patch) { part("nodes")[id] = { ...g.nodes[id], ...patch }; },
    open(id, patch) { part("runs")[id] = { ...g.runs[id], ...patch }; },
    call(id, value) { part("calls")[id] = value; },
    swarm(id, patch) { part("swarms")[id] = { ...g.swarms[id], ...patch }; },
    turn(patch) { g.turn = { ...g.turn, ...patch }; },
    span(index, patch) { part("spans")[index] = { ...g.spans[index], ...patch }; },
    addSpan(lane, kind, t0, step, label) {
      const spans = part("spans");
      spans.push({ id: "sp" + spans.length, lane, kind, t0, t1: null, step, label, status: "running", cost_usd: null, usage: null, tps: null });
      return spans.length - 1;
    },
    edge(edge) {
      const at = g.edges.findIndex((x) => x.id === edge.id);
      if (at < 0) part("edges").push(edge);
      else part("edges")[at] = { ...g.edges[at], ...edge };
    },
    edges(fn) {
      g.edges.forEach((edge, i) => {
        const next = fn(edge);
        if (next && next !== edge) part("edges")[i] = next;
      });
    },
    dropOpen(id) { delete part("runs")[id]; },
    addNode(node) { part("nodes")[node.id] = node; part("order").push(node.id); },
  };
}

/* The node's state and activity, from what its run has open. */
function settle(d, id) {
  const node = d.g.nodes[id], open = d.g.runs[id];
  if (!node || !open) return;
  const state = stateOf(open, d.g.calls);
  const activity = activityOf(state, node, open, d.g.calls);
  if (node.state === state && sameActivity(node.activity, activity) && node.waiting === open.waiting) return;
  d.node(id, { state, activity: sameActivity(node.activity, activity) ? node.activity : activity, waiting: open.waiting });
}

function closeSpan(d, index, at, status, more = null) {
  const span = d.g.spans[index];
  if (!span || span.t1 != null) return;
  d.span(index, { t1: Math.max(at, span.t0), status, ...more });
}

/* The run has started to work: its delegation and handoff edges are no longer pending. */
function activate(d, id) {
  d.edges((edge) => (edge.to === id && edge.state === "pending" && edge.kind !== "result" ? { ...edge, state: "active" } : edge));
}

function endEdges(d, id, ok) {
  d.edges((edge) => (edge.to === id && edge.kind !== "result" && (edge.state === "pending" || edge.state === "active")
    ? { ...edge, state: ok ? "done" : "failed" } : edge));
}

/* Ends everything a run still has open: its spans, its place among the running runs. */
function endRun(d, id, at, state, status) {
  const open = d.g.runs[id];
  d.g.spans.forEach((span, i) => { if (span.lane === id && span.t1 == null) closeSpan(d, i, at, status); });
  if (open) d.dropOpen(id);
  endEdges(d, id, state === "done");
}

/* How far a swarm is, counted from its members' runs. `swarm.progress` comes once per phase (9.11), and the
   members of a parallel phase all end inside one: the frame would say "0 of 3 done" beside two members
   that are done. So as soon as the graph holds a member's run, the runs are what is counted: `done` are
   the members that completed, `stopped` the ones the user stopped, `failed` every other end. */
function countMembers(d, id) {
  if (id == null || !Object.hasOwn(d.g.swarms, id)) return;
  let seen = 0, done = 0, stopped = 0, failed = 0;
  for (const n of Object.values(d.g.nodes)) {
    if (n.swarm !== id) continue;
    seen++;
    if (n.state === "done") done++;
    else if (n.state === "cancelled") stopped++;
    else if (ENDED.has(n.state)) failed++;
  }
  const s = d.g.swarms[id];
  if (seen && (s.done !== done || s.stopped !== stopped || s.failed !== failed)) d.swarm(id, { done, stopped, failed });
}

const rootId = (g) => g.order.find((id) => g.nodes[id].role === "root") || g.order[0] || null;

function newNode(e, at) {
  const selection = e.selection && typeof e.selection === "object" ? e.selection : null;
  const model = str(e.model);
  return {
    id: e.run_id, role: e.role === "root" ? "root" : "worker", parent: str(e.parent_run_id), swarm: str(e.swarm_id),
    member: str(e.member), round: count(e.round, 99), task_type: str(e.task_type), goal: str(e.goal), model,
    model_wanted: (selection && str(selection.requested)) || model, selection, state: "queued", activity: null,
    waiting: null, step: 0, max_steps: count(e.max_steps, 999), usage: zeroUsage(), cost_usd: null, tps: null,
    taint: list(e.taint) || [], started: at, ended: null, hits: [], notices: [],
  };
}

export function reduceGraph(graph, e) {
  if (!e || typeof e.type !== "string") return graph;
  if (!graph) graph = newGraph();
  const at = num(e.ts) ?? graph.ts ?? 0;
  const seq = typeof e.seq === "number" && e.seq > graph.seq ? e.seq : graph.seq;
  const run = str(e.run_id);

  if (e.type === "turn.started") {
    return {
      ...newGraph(), seq, ts: at,
      turn: { id: str(e.turn_id), mode: str(e.mode), status: "running", limits: e.limits && typeof e.limits === "object" ? e.limits : null,
              taint: list(e.taint), t0: at, t1: null },
    };
  }
  if (e.type === "reasoning.delta" || e.type === "text.delta") {
    const open = run == null ? null : graph.runs[run];
    if (!open || open.writing === e.message_id) return graph;        // every delta after a message's first
  }

  const d = draft(graph);
  const g = d.g;
  g.seq = seq;
  g.ts = at;
  const node = run != null && Object.hasOwn(g.nodes, run) ? g.nodes[run] : null;
  let open = run != null && Object.hasOwn(g.runs, run) ? g.runs[run] : null;
  // a run that sends anything else is no longer waiting (a notice about a run is not the run going on)
  if (open && open.waiting && e.type !== "run.waiting" && e.type !== "notice") {
    d.open(run, { waiting: null });
    open = g.runs[run];
  }

  switch (e.type) {
    case "run.started": {
      if (run == null || node) break;
      d.addNode(newNode(e, at));
      d.open(run, newOpen());
      const made = g.nodes[run];
      if (made.parent != null && Object.hasOwn(g.nodes, made.parent)) {
        d.edge({ id: "d:" + run, from: made.parent, to: run, kind: "delegate", state: "pending", data_class: null });
      }
      for (const from of list(e.after) || []) {
        if (!Object.hasOwn(g.nodes, from) || from === run) continue;
        d.edge({ id: "h:" + from + ">" + run, from, to: run, kind: "handoff", state: "pending", data_class: worstClass(g.nodes[from].taint) });
      }
      const call = str(e.delegate_call_id);
      if (call != null && Object.hasOwn(g.calls, call)) d.call(call, { ...g.calls[call], kids: [...g.calls[call].kids, run] });
      break;
    }

    case "run.tools":
      if (!open) break;
      if (open.wait != null) { closeSpan(d, open.wait, at, "ok"); d.open(run, { wait: null }); }
      activate(d, run);
      break;

    case "run.waiting": {
      if (!open) break;
      const kind = e.waiting_for === "worker_slot" || e.waiting_for === "retry" || e.waiting_for === "hold" ? e.waiting_for : "model_slot";
      const waiting = { waiting_for: kind, model: str(e.model), position: count(e.position, 9999), wait_ms: count(e.wait_ms, 86400000) };
      const spanKind = kind === "worker_slot" ? "queue" : kind === "retry" ? "retry" : "model_wait";
      const patch = { waiting, ahead: kind === "worker_slot" && waiting.position != null ? aheadOf(g, run, waiting) : null };
      if (open.model != null && !open.info && kind !== "worker_slot") {
        // the call has waited since its step began: the span that was opened for it is this wait
        d.span(open.model, { kind: spanKind, label: waiting.model ?? g.spans[open.model].label });
        patch.wait = open.model;
        patch.model = null;
      } else if (open.wait == null || g.spans[open.wait].kind !== spanKind) {
        if (open.wait != null) closeSpan(d, open.wait, at, "ok");
        patch.wait = d.addSpan(run, spanKind, kind === "worker_slot" && node.started != null ? node.started : at, node.step, waiting.model ?? node.model);
      } else if (kind === "retry") {
        closeSpan(d, open.wait, at, "failed");
        patch.wait = d.addSpan(run, spanKind, at, node.step, waiting.model ?? node.model);
      }
      d.open(run, patch);
      break;
    }

    case "step.started": {
      if (!open) break;
      const step = count(e.step, 999) ?? node.step;
      if (open.wait != null) closeSpan(d, open.wait, at, "ok");
      if (open.model != null) closeSpan(d, open.model, at, "ok");
      d.node(run, { step: Math.max(step, node.step) });
      d.open(run, { stepped: true, writing: null, wait: null, info: false, model: d.addSpan(run, "model", at, step, node.model) });
      activate(d, run);
      break;
    }

    case "model.info": {
      if (!open) break;
      const answered = str(e.answered) ?? node.model;
      const patch = { info: true };
      if (open.wait != null) { closeSpan(d, open.wait, at, "ok"); patch.wait = null; }
      if (open.model == null) patch.model = d.addSpan(run, "model", at, node.step, answered);
      else if (g.spans[open.model].label !== answered) d.span(open.model, { label: answered });
      d.open(run, patch);
      // the budget breaker answered with another model than the one that was asked
      if (e.fallback === true && answered !== node.model) d.node(run, { model: answered });
      break;
    }

    case "model.failover": {
      if (!node) break;
      const to = str(e.to) ?? node.model;
      d.node(run, { model: to, model_wanted: node.model_wanted ?? str(e.from), selection: e.selection && typeof e.selection === "object" ? e.selection : node.selection });
      if (open && open.model != null && !open.info) {
        closeSpan(d, open.model, at, "failed");
        d.open(run, { model: d.addSpan(run, "model", at, node.step, to) });
      }
      break;
    }

    case "reasoning.delta":
    case "text.delta":
      d.open(run, { writing: e.message_id });
      break;

    case "message.completed": {
      if (!node || e.role !== "assistant") break;
      const usage = usageOf(e.usage);
      const cost = num(e.cost_usd);
      const speed = e.timing && typeof e.timing === "object" ? num(e.timing.completion_tps) : null;
      const patch = { usage: addUsage(node.usage, usage) };
      if (cost != null) patch.cost_usd = (node.cost_usd ?? 0) + cost;
      if (speed != null) patch.tps = speed;
      const answered = str(e.model);
      if (answered != null && str(e.fallback_from) != null && answered !== node.model) {
        patch.model = answered;
        if (node.model_wanted == null) patch.model_wanted = str(e.fallback_from);
      }
      d.node(run, patch);
      if (!open) break;
      const done = { cost_usd: cost, usage, tps: speed };
      if (open.wait != null) closeSpan(d, open.wait, at, "ok");
      if (open.model != null) {
        closeSpan(d, open.model, at, e.synthetic ? "synthetic" : "ok", e.synthetic ? { ...done, label: "harness" } : { ...done, label: answered ?? g.spans[open.model].label });
      } else if (!e.synthetic) {
        closeSpan(d, d.addSpan(run, "model", at, node.step, answered ?? node.model), at, "ok", done);
      }
      d.open(run, { writing: null, model: null, wait: null, info: false });
      break;
    }

    case "tool.started": {
      const id = str(e.tool_call_id);
      if (!node || id == null || Object.hasOwn(g.calls, id)) break;
      const name = str(e.name) ?? "tool";
      d.call(id, { run, name, kids: [] });
      if (open) {
        const span = d.addSpan(run, "tool", at, count(e.step, 999) ?? node.step, name);
        d.open(run, { tools: [...open.tools, id], spans: { ...open.spans, [id]: span } });
      }
      if (WORKER_TOOLS.has(name) && e.decision === "deny") {
        d.edge({ id: "x:" + id, from: run, to: null, kind: "delegate", state: "denied", data_class: null });
      }
      break;
    }

    case "approval.requested": {
      const id = str(e.tool_call_id);
      if (!open || id == null || open.approvals.includes(id)) break;
      const span = d.addSpan(run, "approval", at, node.step, g.calls[id] ? g.calls[id].name : "tool");
      d.open(run, { approvals: [...open.approvals, id], asks: { ...open.asks, [id]: span } });
      break;
    }

    case "approval.resolved": {
      const id = str(e.tool_call_id);
      if (!open || id == null || !open.approvals.includes(id)) break;
      closeSpan(d, open.asks[id], at, e.decision === "allow" ? "allow" : "deny");
      d.open(run, { approvals: open.approvals.filter((x) => x !== id) });
      break;
    }

    case "tool.completed": {
      const id = str(e.tool_call_id);
      const call = id != null && Object.hasOwn(g.calls, id) ? g.calls[id] : null;
      if (!call) break;
      const status = str(e.status) ?? "ok";
      if (open) {
        if (open.spans[id] != null) closeSpan(d, open.spans[id], at, status);
        if (open.asks[id] != null) closeSpan(d, open.asks[id], at, "timeout");
        d.open(run, { tools: open.tools.filter((x) => x !== id), approvals: open.approvals.filter((x) => x !== id) });
      }
      if (!WORKER_TOOLS.has(call.name)) break;
      for (const kid of call.kids) {
        if (!Object.hasOwn(g.nodes, kid)) continue;
        d.edge({ id: "r:" + kid, from: kid, to: call.run, kind: "result",
                 state: status === "ok" && g.nodes[kid].state === "done" ? "done" : "failed", data_class: str(e.data_class) });
      }
      if (!call.kids.length && status === "denied") {
        d.edge({ id: "x:" + id, from: call.run, to: null, kind: "delegate", state: "denied", data_class: null });
      }
      break;
    }

    case "taint.changed":
      d.turn({ taint: list(e.taint) || [] });
      break;

    case "limit.hit": {
      const target = node ? run : rootId(g);
      const limit = str(e.limit);
      if (target != null && limit != null) d.node(target, { hits: [...g.nodes[target].hits, limit] });
      break;
    }

    case "notice": {
      const target = node ? run : rootId(g);
      const code = str(e.code);
      if (target != null && code != null) d.node(target, { notices: [...g.nodes[target].notices, code] });
      break;
    }

    case "run.completed": {
      if (!node) break;
      const state = Object.hasOwn(TERMINAL, e.status) ? TERMINAL[e.status] : "failed";
      const answered = str(e.model_answered);
      d.node(run, {
        state, activity: null, waiting: null, step: count(e.steps, 999) ?? node.step, usage: usageOf(e.usage),
        cost_usd: num(e.cost_usd), model: answered ?? node.model, taint: list(e.taint) || node.taint, ended: at,
      });
      endRun(d, run, at, state, str(e.status) ?? "failed");
      countMembers(d, node.swarm);
      moveUp(d, run);
      return g;
    }

    case "swarm.started": {
      const id = str(e.swarm_id);
      if (id == null || Object.hasOwn(g.swarms, id)) break;
      const pattern = str(e.pattern);
      d.swarm(id, {
        id, name: str(e.name) ?? "", pattern: PATTERNS.has(pattern) ? pattern : null, round: null, done: 0, stopped: 0, failed: 0,
        total: count(e.runs_max, 999), status: "running", verdict: null, stop_reason: null, tally: null,
        phase: null, run, call: str(e.tool_call_id), rounds_max: count(e.rounds_max, 99), runs_max: count(e.runs_max, 999),
      });
      break;
    }

    case "swarm.progress": {
      const id = str(e.swarm_id);
      if (id == null || !Object.hasOwn(g.swarms, id) || g.swarms[id].status !== "running") break;
      const s = g.swarms[id];
      d.swarm(id, { round: count(e.round, 99) ?? s.round, phase: str(e.phase), done: count(e.done, 999) ?? s.done, total: count(e.total, 999) ?? s.total });
      countMembers(d, id);       // the event counts runs that ended, however; the runs say which completed
      break;
    }

    case "swarm.completed": {
      const id = str(e.swarm_id);
      if (id == null || !Object.hasOwn(g.swarms, id)) break;
      const s = g.swarms[id];
      d.swarm(id, {
        status: str(e.status) ?? "completed", stop_reason: str(e.stop_reason), verdict: VERDICTS.has(e.verdict) ? e.verdict : null,
        tally: e.tally && typeof e.tally === "object" ? e.tally : null, round: count(e.rounds, 99) ?? s.round,
        done: count(e.runs, 999) ?? s.done, phase: null,
      });
      countMembers(d, id);
      break;
    }

    case "turn.completed":
      d.turn({ t1: at, taint: list(e.taint) || g.turn.taint });
      return closeGraph(g, str(e.status) ?? "completed", true);

    default:
      break;       // files.attached, artifact.written: nothing the graph holds
  }
  if (run != null) settle(d, run);
  return g;
}

/* A turn whose events just end (a stored turn that a restart interrupted, or one whose journal was cut):
   every node, span, edge and swarm that is still open is closed with the turn's stored status. */
export function closeGraph(graph, status, force = false) {
  if (status === "running" && !force) return graph;
  const open = Object.keys(graph.runs);
  const running = Object.values(graph.swarms).some((s) => s.status === "running");
  if (!force && !open.length && !running && graph.turn.status !== "running") return graph;
  const known = Object.hasOwn(TERMINAL, status) ? status : "interrupted";
  const state = TERMINAL[known];
  const at = graph.turn.t1 ?? graph.ts ?? 0;
  const d = draft(graph);
  for (const id of open) {
    if (Object.hasOwn(graph.nodes, id)) d.node(id, { state, activity: null, waiting: null, ended: at });
    endRun(d, id, at, state, known);
  }
  d.g.spans.forEach((span, i) => { if (span.t1 == null) closeSpan(d, i, at, known); });
  for (const [id, s] of Object.entries(graph.swarms)) if (s.status === "running") d.swarm(id, { status: known, phase: null });
  for (const id of Object.keys(graph.swarms)) countMembers(d, id);
  d.turn({ status: known, t1: at });
  return d.g;
}

/* ---------- reading a graph ---------- */

/* The verdict each round of a swarm ended with: {round: verdict}. A voter of the tally is one run of the
   swarm, the n-th voter of a member name being the n-th run of that name; a round with one voter has that
   voter's verdict, and the last round has the swarm's own. */
export function roundVerdicts(graph, swarmId) {
  const s = graph.swarms[swarmId];
  const out = {};
  if (!s) return out;
  const runs = graph.order.map((id) => graph.nodes[id]).filter((n) => n.swarm === swarmId);
  const voters = s.tally && Array.isArray(s.tally.voters) ? s.tally.voters : [];
  const taken = new Set();
  const votes = {};
  for (const voter of voters) {
    if (!voter || !VERDICTS.has(voter.verdict)) continue;
    const hit = runs.find((n) => !taken.has(n.id) && n.member === voter.member);
    if (!hit) continue;
    taken.add(hit.id);
    const round = hit.round ?? 1;
    (votes[round] = votes[round] || []).push(voter.verdict);
  }
  for (const [round, cast] of Object.entries(votes)) if (cast.length === 1) out[round] = cast[0];
  const rounds = runs.map((n) => n.round ?? 1);
  const last = rounds.length ? Math.max(...rounds) : null;
  if (last != null && s.verdict != null && (s.pattern !== "refine" || !Object.hasOwn(out, last))) out[last] = s.verdict;
  return out;
}

export function activityText(node) {
  const a = node.activity;
  if (!a) return stateText(node.state);
  const more = a.more > 0 ? " and " + a.more + " more" : "";
  switch (a.kind) {
    case "approval": return "waiting for your approval: " + String(a.name) + more;
    case "tool": return "running " + String(a.name) + more;
    case "workers": return (a.name === "swarm" ? "waiting for its team" : "waiting for its worker") + more;
    case "waiting": return waitingText(node.waiting) || stateText(node.state);
    default: return stateText(node.state);
  }
}

/* Why the run is not on the model it asked for, in words; "" when it is. */
export function reasonText(node) {
  if (node.model == null || node.model_wanted == null || node.model === node.model_wanted) return "";
  return selectionText(node.selection) || "the budget breaker answered";
}

export const nodeName = (node) => node.member ?? (node.role === "root" ? "root" : node.task_type ?? "worker");

/* The lines of a node's box, each clipped to its width in characters. The full text is in describe(). */
export function labels(node) {
  const moved = reasonText(node);
  const wanted = moved ? clip(node.model_wanted, 12) : "";
  return {
    title: clipName(nodeName(node), CLIP.title),
    model: clip(node.model ?? "", CLIP.model - (wanted ? Array.from(wanted).length + 1 : 0)),
    wanted,
    reason: clip(moved, CLIP.line),
    activity: clip(activityText(node), CLIP.line),
  };
}

/* What the picture says about a node outside its box: the round a run of a loop belongs to, whose report it
   works from (the handoff edges), and of the run that called a team the line of that team's frame. */
const inRounds = (graph, n) => {
  const s = n.swarm != null && Object.hasOwn(graph.swarms, n.swarm) ? graph.swarms[n.swarm] : null;
  return n.round != null && n.round > 0 && (n.round > 1 || (!!s && s.pattern === "refine"));
};
function placeText(graph, node) {
  const from = graph.edges.filter((x) => x.kind === "handoff" && x.to === node.id && Object.hasOwn(graph.nodes, x.from)).map((x) => graph.nodes[x.from]);
  const teams = Object.values(graph.swarms).filter((s) => s.run === node.id);
  return {
    round: inRounds(graph, node) ? ", round " + node.round : "",
    more: (from.length ? "; works from the report of " + from.map((n) => nodeName(n) + (inRounds(graph, n) ? " in round " + n.round : "")).join(" and ") : "") +
      teams.map((s) => "; its team: " + swarmText(s)).join(""),
  };
}

/* One sentence about a node: the text of its tree item and the title of its box. With the graph it is in, it
   also says what only the picture shows otherwise. */
export function describe(node, graph = null) {
  if (!node) return "";
  if (node.id === MORE_ID) return String(node.goal ?? "");
  let out = nodeName(node);
  if (node.task_type && node.task_type !== nodeName(node)) out += " (" + node.task_type + ")";
  const at = graph ? placeText(graph, node) : { round: "", more: "" };
  out += at.round;
  if (node.model != null) {
    const moved = reasonText(node);
    out += (ENDED.has(node.state) ? ", ran on " : " on ") + node.model + (moved ? " (" + moved + ")" : "");
  }
  out += ": " + activityText(node);
  if (node.state !== "planned") {
    if (node.step > 0 || node.max_steps != null) out += "; step " + node.step + (node.max_steps != null ? " of " + node.max_steps : "");
    if (node.usage.prompt_tokens || node.usage.completion_tokens) out += "; " + tokens(node.usage);
    if (tpsText(node.tps)) out += "; " + tpsText(node.tps);
    if (node.cost_usd != null) out += "; " + est(node.cost_usd);
  }
  const worst = worstClass(node.taint);
  if (worst) out += "; holds " + worst + " data (" + classText(worst) + ")";
  if (node.hits.length) out += "; reached a limit (" + [...new Set(node.hits)].join(", ") + ")";
  out += at.more;
  if (node.goal) out += ". Goal: " + node.goal;
  return out;
}

/* The line of a swarm's frame: team, pattern, round, runs done. */
export function swarmText(s) {
  const parts = [s.name || "team"];
  if (s.pattern) parts.push(patternText(s.pattern));
  if (s.status === "planned") {
    if (s.total != null) parts.push(s.total + (s.total === 1 ? " run" : " runs"));
    return parts.join(" · ");
  }
  if (s.round != null && s.round > 0) parts.push("round " + s.round);
  if (s.total != null) parts.push(s.done + " of " + s.total + " done" + endedText(s.stopped, s.failed));
  // with the rule of a vote in one word, "approve (unanimous)": the line has little room, the card says it in full
  if (s.verdict) parts.push(s.verdict + (s.tally && QUORUMS.has(s.tally.quorum) ? " (" + s.tally.quorum + ")" : ""));
  return parts.join(" · ");
}

/* The same line as it is written on the frame. The frame is made as wide as it needs (`layoutTree`), so its
   end (the round, how many are done, the verdict) is never what is lost; only a long name is cut. */
const FRAME_NAME = 32, FRAME_CHARS = 160;
const FRAME_CHAR_W = 6.8, FRAME_PAD = 8;    // a letter of .gg-label (10 px mono, .06em apart), taken a little wide
export const frameText = (s) => clip(swarmText({ ...s, name: clipName(s.name || "team", FRAME_NAME) }), FRAME_CHARS);
const frameWidth = (s) => Array.from(frameText(s)).length * FRAME_CHAR_W + 2 * FRAME_PAD;

/* ---------- the map: a top-down tree on a grid ---------- */

export const PER_ROW = 4;            // the most boxes of one row; `dims.perRow` asks for fewer
const GROUP_HEAD = 24;
const size = (v, fallback, min, max) => (typeof v === "number" && Number.isFinite(v) && v >= min && v <= max ? v : fallback);
const r2 = (v) => Math.round(v * 100) / 100;

/* The nodes a picture shows: all of them, or the first 63 and how many more there are. */
export function shownNodes(graph) {
  const over = graph.order.length > MAP_NODES_MAX;
  const ids = over ? graph.order.slice(0, MAP_NODES_MAX - 1) : graph.order;
  return { ids, more: graph.order.length - ids.length };
}

export function layoutTree(graph, dims = {}) {
  const nodeW = size(dims.nodeW, 220, 40, 600), nodeH = size(dims.nodeH, 114, 20, 400);
  const gapX = size(dims.gapX, 28, 4, 200), gapY = size(dims.gapY, 40, 4, 200);
  const perRow = Number.isSafeInteger(dims.perRow) ? size(dims.perRow, PER_ROW, 1, PER_ROW) : PER_ROW;
  const { ids, more } = shownNodes(graph);
  const out = { width: 0, height: 0, nodes: {}, edges: [], groups: [], more };
  if (!ids.length) return out;

  const root = ids.find((id) => graph.nodes[id].role === "root") ?? ids[0];
  const blocks = [];
  const bySwarm = new Map();
  for (const id of ids) {
    if (id === root) continue;
    const swarm = graph.nodes[id].swarm;
    if (swarm != null && Object.hasOwn(graph.swarms, swarm)) {
      if (!bySwarm.has(swarm)) { bySwarm.set(swarm, { group: swarm, ids: [] }); blocks.push(bySwarm.get(swarm)); }
      bySwarm.get(swarm).ids.push(id);
    } else blocks.push({ group: null, ids: [id] });
  }
  if (more > 0) blocks.push({ group: null, ids: [MORE_ID] });

  const margin = gapX, cellW = nodeW + gapX, pad = Math.min(gapX, gapY) / 4;
  const top = gapY / 2;
  let free = top + nodeH + gapY, col = 0, rowTop = free, widest = 1;
  const headed = new Map();              // the box of a member in the first row of a frame -> the top of that frame
  const place = (id, c, y) => { out.nodes[id] = { x: r2(margin + c * cellW), y: r2(y), w: nodeW, h: nodeH }; widest = Math.max(widest, c + 1); };
  for (const block of blocks) {
    if (block.group == null) {
      if (col === 0) rowTop = free;
      place(block.ids[0], col, rowTop);
      col += 1;
      if (col === perRow) { col = 0; free = rowTop + nodeH + gapY; }
      continue;
    }
    if (col > 0) { col = 0; free = rowTop + nodeH + gapY; }
    const rows = Math.ceil(block.ids.length / perRow), cols = Math.min(block.ids.length, perRow);
    block.ids.forEach((id, i) => place(id, i % perRow, free + GROUP_HEAD + Math.floor(i / perRow) * (nodeH + gapY)));
    // the first row of a frame stands under the frame's head, where its label is: see `down`
    block.ids.slice(0, perRow).forEach((id) => headed.set(out.nodes[id], free));
    const h = GROUP_HEAD + rows * (nodeH + gapY) - gapY + pad;
    const w = Math.max(cols * cellW - gapX + 2 * pad, frameWidth(graph.swarms[block.group]));
    out.groups.push({ id: block.group, x: r2(margin - pad), y: r2(free), w: r2(w), h: r2(h) });
    free += h + gapY;
  }
  if (col > 0) free = rowTop + nodeH + gapY;
  // the root stands over the boxes: a line that grows (a verdict) widens its frame and moves no box
  const boxed = 2 * margin + widest * cellW - gapX;
  out.width = r2(Math.max(boxed, ...out.groups.map((g) => g.x + g.w + margin - pad)));
  out.height = r2(free - gapY + top);
  out.nodes[root] = { x: r2((boxed - nodeW) / 2), y: r2(top), w: nodeW, h: nodeH };

  const box = (id) => (id != null && Object.hasOwn(out.nodes, id) ? out.nodes[id] : null);
  const cx = (b) => b.x + b.w / 2, bottom = (b) => b.y + b.h, mid = (b) => b.y + b.h / 2;
  const down = (p, c, dx, dy) => {
    // The run of an edge above its box lies a third of a row gap over it. Over the first row of a frame that
    // would be inside the frame's head, along its label (team, pattern, round, runs done), so there the run
    // lies over the frame, and only the drop into the box crosses the head.
    const over = headed.has(c) ? headed.get(c) : c.y;
    const gutter = c.x - gapX / 2 + dx, bus = bottom(p) + gapY / 3 + dy, above = over - gapY / 3 + dy;
    // the row right under the parent is reached straight from its bus; a later row through the gutter beside it
    if (c.y - bottom(p) <= gapY + GROUP_HEAD + 1) return [[cx(p) + dx, bottom(p)], [cx(p) + dx, bus], [cx(c) + dx, bus], [cx(c) + dx, c.y]];
    return [[cx(p) + dx, bottom(p)], [cx(p) + dx, bus], [gutter, bus], [gutter, above], [cx(c) + dx, above], [cx(c) + dx, c.y]];
  };
  const denied = new Map();
  for (const edge of graph.edges) {
    const a = box(edge.from), b = box(edge.to);
    let points = null;
    if (edge.state === "denied" && a) {
      const k = Math.min(denied.get(edge.from) || 0, 5);
      denied.set(edge.from, k + 1);
      const x = cx(a) + 24 + 14 * k;
      points = [[x, bottom(a)], [x, bottom(a) + gapY / 4]];
    } else if (!a || !b) continue;
    else if (edge.kind === "delegate") points = down(a, b, 0, 0);
    else if (edge.kind === "result") points = down(b, a, 7, 4).reverse();
    else if (a.y === b.y && b.x === a.x + cellW) points = [[a.x + a.w, mid(a)], [b.x, mid(b)]];
    else if (a.y === b.y) {
      const under = bottom(a) + gapY / 4;
      points = [[cx(a), bottom(a)], [cx(a), under], [cx(b), under], [cx(b), bottom(b)]];
    } else {
      const under = bottom(a) + gapY / 4, gutter = b.x - gapX / 2;
      points = [[cx(a), bottom(a)], [cx(a), under], [gutter, under], [gutter, mid(b)], [b.x, mid(b)]];
    }
    out.edges.push({ id: edge.id, points: points.map(([x, y]) => [r2(x), r2(y)]) });
  }
  return out;
}

/* ---------- the timeline: one lane per run ---------- */

export function laneLayout(graph, { width = 600, now = null } = {}) {
  const w = size(width, 600, 1, 100000);
  const { ids } = shownNodes(graph);
  const shown = new Set(ids);
  const starts = ids.map((id) => graph.nodes[id].started).filter((v) => v != null);
  const t0 = graph.turn.t0 ?? (starts.length ? Math.min(...starts) : 0);
  const end = Math.max(graph.turn.t1 ?? Math.max(num(now) ?? t0, graph.ts ?? t0), t0);
  const seconds = Math.max(end - t0, 0.001);
  const x = (t) => r2(Math.min(Math.max((t - t0) / seconds, 0), 1) * w);
  const lanes = ids.map((id) => ({ id, depth: graph.nodes[id].role === "root" ? 0 : 1, group: graph.nodes[id].swarm }));
  const spans = [];
  for (const span of graph.spans) {
    if (!shown.has(span.lane)) continue;
    const a = x(span.t0), b = x(span.t1 ?? end);
    spans.push({ id: span.id, lane: span.lane, x: a, w: r2(Math.max(b - a, 0)), kind: span.kind });
  }
  const bands = [];
  for (const swarm of Object.keys(graph.swarms)) {
    const rounds = new Map();
    for (const id of ids) {
      const n = graph.nodes[id];
      if (n.swarm !== swarm || n.started == null) continue;
      const round = n.round ?? 1;
      const have = rounds.get(round) || { a: Infinity, b: -Infinity };
      rounds.set(round, { a: Math.min(have.a, n.started), b: Math.max(have.b, n.ended ?? end) });
    }
    for (const round of [...rounds.keys()].sort((p, q) => p - q)) {
      const a = x(rounds.get(round).a), b = x(rounds.get(round).b);
      bands.push({ swarm, round, x: a, w: r2(Math.max(b - a, 0)) });
    }
  }
  // to the microsecond: a turn of a few ms has an axis too
  return { lanes, spans, bands, seconds: Math.round(seconds * 1e6) / 1e6 };
}

/* What a turn spent, and on what. Times are in ms; a span that is still open ends at `now`. */
export function totals(graph, now = null) {
  const t0 = graph.turn.t0 ?? 0;
  const end = Math.max(graph.turn.t1 ?? Math.max(num(now) ?? t0, graph.ts ?? t0), t0);
  const by_kind = { model: 0, tool: 0, approval: 0, queue: 0, retry: 0 };
  const cost_by_model = {}, speeds = {};
  for (const span of graph.spans) {
    const length = Math.max((span.t1 ?? end) - span.t0, 0) * 1000;
    if (span.kind === "model_wait" || span.kind === "queue") by_kind.queue += length;
    else if (span.kind === "tool") { if (!WORKER_TOOLS.has(span.label)) by_kind.tool += length; }   // a worker's time is its own
    else if (Object.hasOwn(by_kind, span.kind)) by_kind[span.kind] += length;
    if (span.kind !== "model" || span.status === "synthetic") continue;
    const model = String(span.label);
    if (span.cost_usd != null) cost_by_model[model] = (Object.hasOwn(cost_by_model, model) ? cost_by_model[model] : 0) + span.cost_usd;
    if (span.tps != null) (speeds[model] = Object.hasOwn(speeds, model) ? speeds[model] : []).push(span.tps);
  }
  for (const k of Object.keys(by_kind)) by_kind[k] = Math.round(by_kind[k]);
  const tokens_by_run = {}, tps_by_model = {};
  for (const id of graph.order) tokens_by_run[id] = graph.nodes[id].usage.prompt_tokens + graph.nodes[id].usage.completion_tokens;
  for (const [model, values] of Object.entries(speeds)) tps_by_model[model] = Math.round((values.reduce((a, b) => a + b, 0) / values.length) * 10) / 10;
  return { wall_ms: Math.round((end - t0) * 1000), by_kind, cost_by_model, tokens_by_run, tps_by_model };
}

/* A span that did not succeed: a call that failed or timed out, a tool that was denied, an approval that was
   not given. A wait is not one, and neither is what the user stopped. */
const NOT_OK = new Set(["failed", "error", "timeout", "denied", "deny"]);
export const spanFailed = (span) => ["model", "tool", "approval"].includes(span.kind) && NOT_OK.has(span.status);

/* The words of a span, for its title and the table. */
export function spanText(span, end = null) {
  const words = { queue: "waiting for a worker slot on", model_wait: "waiting for", retry: "trying again on", model: "model call on", tool: "tool", approval: "approval for" };
  const length = span.t1 != null ? span.t1 - span.t0 : end != null ? Math.max(end - span.t0, 0) : null;
  return (Object.hasOwn(words, span.kind) ? words[span.kind] : "span") + " " + String(span.label ?? "") + (length == null ? "" : " · " + ms(length * 1000)) +
    (span.t1 == null ? " · running" : spanFailed(span) ? " · " + String(span.status) : "");
}

/* ---------- a team before it runs ---------- */

/* The planned graph of a team: a root, one node per planned run in state `planned`, a delegation edge to
   each, and the handoffs its pattern implies. `entry` is a swarm of the catalogue (or the composed form
   {pattern, roles, count, rounds}); `items` are the items of a `map`. */
export function fromSpec(entry, { items = null } = {}) {
  const spec = entry && typeof entry === "object" ? entry : {};
  const pattern = PATTERNS.has(spec.pattern) ? spec.pattern : "fanout";
  let members = Array.isArray(spec.members) ? spec.members.filter((m) => m && typeof m === "object") : null;
  if (!members) {
    const roles = Array.isArray(spec.roles) ? spec.roles.filter((r) => typeof r === "string") : [];
    members = roles.map((role) => ({ name: role, role, count: roles.length === 1 ? spec.count : 1, model: null }));
  }
  members = members.slice(0, 6).map((m) => ({
    name: str(m.name) ?? str(m.role) ?? "member", role: str(m.role), model: str(m.model), count: Math.max(count(m.count, 6) ?? 1, 1),
  }));
  const rounds = Math.max(count(spec.rounds, 4) ?? 1, 1);
  const things = Array.isArray(items) ? items.filter((x) => typeof x === "string" && x.trim()).slice(0, 12) : [];

  const g = newGraph();
  g.turn = { id: null, mode: "swarm", status: "planned", limits: null, taint: null, t0: null, t1: null };
  const add = (id, more) => {
    g.nodes[id] = {
      id, role: "worker", parent: "root", swarm: "planned", member: null, round: null, task_type: null, goal: null,
      model: null, model_wanted: null, selection: null, state: "planned", activity: null, waiting: null, step: 0,
      max_steps: null, usage: zeroUsage(), cost_usd: null, tps: null, taint: [], started: null, ended: null,
      hits: [], notices: [], ...more,
    };
    g.order.push(id);
  };
  add("root", { role: "root", parent: null, swarm: null });
  let n = 0;
  const run = (m, more = {}) => {
    n += 1;
    const id = "p" + n;
    add(id, { member: m.name, task_type: m.role, model: m.model, model_wanted: m.model, round: 1, ...more });
    g.edges.push({ id: "d:" + id, from: "root", to: id, kind: "delegate", state: "pending", data_class: null });
    return id;
  };
  const hand = (from, to) => g.edges.push({ id: "h:" + from + ">" + to, from, to, kind: "handoff", state: "pending", data_class: null });
  const instances = () => members.flatMap((m) => Array.from({ length: m.count }, (_x, k) => ({ ...m, name: m.count > 1 ? m.name + "#" + (k + 1) : m.name })));

  if (pattern === "map") {
    const m = members[0] || { name: "member", role: null, model: null };
    if (things.length) things.forEach((item, k) => run(m, { member: things.length > 1 ? m.name + "#" + (k + 1) : m.name, goal: item }));
    else run(m, { member: m.name + " x n" });
  } else if (pattern === "refine") {
    const author = members[0] || { name: "author", role: null, model: null };
    const critic = members[1] || { name: "critic", role: null, model: null };
    let draftRun = run(author, { round: 1 });
    for (let round = 1; round <= rounds; round++) {
      const review = run(critic, { round });
      hand(draftRun, review);
      const revision = run(author, { round });
      hand(review, revision);
      draftRun = revision;
    }
  } else if (pattern === "pipeline") {
    let before = null;
    for (const m of members) {
      const id = run(m);
      if (before) hand(before, id);
      before = id;
    }
  } else {
    for (const m of instances()) run(m);
  }
  g.swarms.planned = {
    id: "planned", name: str(spec.name) ?? "custom-" + pattern, pattern, round: null, done: 0,
    total: pattern === "map" && !things.length ? null : n, status: "planned", verdict: null, stop_reason: null,
    tally: null, phase: null, run: "root", call: null, rounds_max: pattern === "refine" ? rounds : 1,
    runs_max: pattern === "map" && !things.length ? null : n,
  };
  return g;
}
