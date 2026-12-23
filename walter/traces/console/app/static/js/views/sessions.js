import * as api from "../api.js";
import { button, chip, el, link, on, panel, table } from "../dom.js";
import { age, int, ms, offset, qvalue, time, toEpoch, usd } from "../fmt.js";
import { buildHash, navigate, rangeParams, rangePicker, resolveRange } from "../state.js";
import { documentView } from "../table.js";

const LLM = "spark-llm-calls", AGENT = "spark-agent-events";
const BAD = new Set(["error", "failed", "failure", "blocked", "interrupted"]);

function kpi(label, value, unit = null, cls = "") {
  return el("div", { class: ("kpi " + cls).trim() }, el("div", { class: "kpi-l", text: label }), el("div", { class: "kpi-v", text: value }), unit ? el("div", { class: "kpi-u", text: unit }) : null);
}

function statusChip(ev) {
  const s = ev.status == null ? "" : String(ev.status);
  if (!s) return null;
  const bad = ev.event === "post_tool_call" ? s !== "ok" : BAD.has(s);
  return chip(s.length > 28 ? s.slice(0, 27) + "…" : s, "chip-st " + (bad ? "chip-bad" : s === "ok" || s === "completed" ? "chip-ok" : "chip-none"));
}

/* One line saying what the event was, from its own fields. */
function gist(ev) {
  if (ev.event_kind === "tool") return ev.tool_input ? String(ev.tool_input).replace(/\s+/g, " ").slice(0, 200) : "";
  if (ev.event_kind === "delegation") return [ev.child_role, ev.goal || ev.summary].filter(Boolean).join(" · ").replace(/\s+/g, " ").slice(0, 200);
  if (ev.event_kind === "kanban") return [ev.board, ev.task_id, ev.assignee, ev.reason || ev.summary].filter(Boolean).join(" · ").replace(/\s+/g, " ").slice(0, 200);
  if (ev.event_kind === "llm") return [ev.model, ev.finish_reason].filter(Boolean).join(" · ");
  return [ev.model, ev.platform, ev.cwd].filter(Boolean).join(" · ");
}

function timeline(events, start) {
  const list = el("ol", { class: "tl" });
  for (const ev of events) {
    const t = toEpoch(ev.timestamp);
    const body = el("div", { class: "tl-b" });
    const row = el("details", { class: "tl-e kind-" + (["session", "tool", "llm", "delegation", "kanban"].includes(ev.event_kind) ? ev.event_kind : "other") },
      el("summary", { class: "tl-h" },
        el("span", { class: "tl-t", text: t == null ? "—" : offset(t - start), title: time(ev.timestamp, true) }),
        el("span", { class: "tl-k", text: ev.event_kind || "other" }),
        el("span", { class: "tl-n", text: ev.tool_name || ev.event || "" }),
        statusChip(ev) || el("span", {}),
        el("span", { class: "tl-d dim", text: ev.duration_ms != null ? ms(ev.duration_ms) : "" }),
        el("span", { class: "tl-g dim", text: gist(ev) })),
      body);
    on(row, "toggle", () => { if (row.open && !body.firstChild) body.append(documentView(AGENT, ev)); });
    list.append(el("li", {}, row));
  }
  return list;
}

async function renderOne(root, route, ctx) {
  const sid = route.arg;
  const d = await api.get("/api/v1/sessions/" + encodeURIComponent(sid), { alias: route.params.alias });
  if (!ctx.alive()) return;
  const win = { from: d.window.from, to: d.window.to };
  const head = panel("Session", { tag: link(buildHash("sessions", null, {}), "‹ all sessions") },
    el("p", { class: "mono sid", text: d.session_id }),
    el("div", { class: "kpis" },
      kpi("profile", d.profile || "—", null, "kpi-text"), kpi("started", time(d.start), null, "kpi-text"), kpi("duration", age(d.duration_s)), kpi("events", int(d.count)),
      kpi("tool calls", int(d.tool_calls)), kpi("tool failures", int(d.tool_failures), null, d.tool_failures ? "kpi-bad" : ""), kpi("delegations", int(d.delegations))),
    el("p", { class: "note", text: [d.host ? "host " + d.host : null, d.cwd ? "cwd " + d.cwd : null].filter(Boolean).join(" · ") }));

  const tl = panel("Timeline", { accent: "acc-purple", tag: link(buildHash("search", null, { i: AGENT, q: `session_id:${qvalue(d.session_id)}`, s: "timestamp:asc", ...win }), "open in search") },
    d.truncated ? el("p", { class: "note err", text: `the first ${int(d.events.length)} of ${int(d.count)} events are shown; use search for the rest` }) : null,
    el("p", { class: "note", text: "Offsets are from the session's first event. Open an event for its arguments and text." }),
    timeline(d.events, d.start));

  const l = d.llm;
  let calls;
  if (!l) calls = el("p", { class: "note err", text: d.llm_error || "the LLM calls could not be read" });
  else {
    const sel = el("select", { "aria-label": "Key alias" }, l.aliases.map((a) => el("option", { value: a.value, text: `${a.value} (${int(a.count)})`, selected: a.value === l.alias })));
    on(sel, "change", () => navigate("sessions", sid, { alias: sel.value }));
    calls = [
      el("p", { class: "note warn", text: "A time-window correlation, not a join: the two indexes share no session id. These are the calls the chosen key made between this session's " +
        "first and last event (± 5 s). Another session using the same key at the same time is in here too, and this session's calls under another key are not." }),
      el("div", { class: "toolbar" }, l.aliases.length ? el("label", { class: "fld" }, "Key alias", sel) : null,
        l.alias ? link(buildHash("search", null, { i: LLM, q: `key_alias:${qvalue(l.alias)}`, s: "timestamp:asc", ...win }), "open in search", { class: "btn" }) : null),
      l.count > l.calls.length ? el("p", { class: "note err", text: `the first ${int(l.calls.length)} of ${int(l.count)} calls are shown` }) : null,
      table(["offset", "model", "status", { label: "duration", r: true }, { label: "in", r: true }, { label: "out", r: true }, { label: "cost", r: true }, "tools called"],
        l.calls.map((c) => {
          const t = toEpoch(c.timestamp);
          return [c.call_id ? link(buildHash("search", null, { i: LLM, q: `call_id:${qvalue(c.call_id)}`, ...win }), t == null ? "—" : offset(t - d.start)) : "—",
            c.model_requested || "—", c.status || "—", ms(c.duration_ms), int(c.prompt_tokens), int(c.completion_tokens), usd(c.cost_usd), (c.tool_calls || []).join(", ")];
        }),
        { empty: l.alias ? `the key ${l.alias} made no calls in this window` : "no key made a call in this window" }),
    ];
  }
  root.replaceChildren(head, tl, panel("LLM calls in the same time window", { accent: "acc-yellow" }, calls));
}

export async function render(root, route, ctx) {
  if (!ctx.refresh) root.replaceChildren(el("div", { class: "empty", text: "loading…" }));
  if (route.arg) return renderOne(root, route, ctx);
  const range = resolveRange(route.params, "7d");
  const d = await api.get("/api/v1/sessions", { from: range.from, to: range.to, limit: 100 });
  if (!ctx.alive()) return;
  const rows = d.sessions.map((s) => [
    s.linkable ? link(buildHash("sessions", s.session_id, {}), s.session_id) : String(s.session_id),
    s.profile || "—", time(s.start), s.ended ? age(s.duration_s) : age(s.duration_s) + " · open", int(s.events), int(s.tool_calls),
    s.tool_failures == null ? "?" : int(s.tool_failures), int(s.delegations),
  ]);
  root.replaceChildren(
    panel("Agent sessions", { tag: el("span", { class: "tag", text: `${int(d.sessions.length)} of ${int(d.total)} sessions` }) },
      el("div", { class: "toolbar" }, rangePicker(range, (rp) => navigate("sessions", null, rp)),
        button("Search agent events", () => navigate("search", null, { i: AGENT, ...rangeParams(range) }))),
      el("p", { class: "note", text: "Hermes sessions with at least one event in the range, the most recently active first. A session without an end event is marked open." })),
    panel("Sessions", { accent: "acc-purple" },
      table(["session", "profile", "started", "duration", { label: "events", r: true }, { label: "tool calls", r: true }, { label: "failures", r: true }, { label: "delegations", r: true }],
        rows, { empty: "no agent sessions in this range (agent events come from a workstation that installed the trace hook)" })));
}
