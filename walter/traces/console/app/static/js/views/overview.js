import * as api from "../api.js";
import { SERIES, histogram } from "../charts.js";
import { el, link, meter, on, panel, table } from "../dom.js";
import { int, ms, pct, qvalue, si, time, usd } from "../fmt.js";
import { buildHash, navigate, rangeParams, rangePicker, resolveRange } from "../state.js";

const LLM = "spark-llm-calls", AGENT = "spark-agent-events";

function kpi(label, value, unit = null, cls = "") {
  return el("div", { class: ("kpi " + cls).trim() }, el("div", { class: "kpi-l", text: label }), el("div", { class: "kpi-v", text: value }), unit ? el("div", { class: "kpi-u", text: unit }) : null);
}

/* A link to Search with a query, in the range on screen. */
function find(rp, index, query, text, extra = {}) {
  return link(buildHash("search", null, { i: index, q: query, ...rp, ...extra }), text);
}

function usageTable(rows, field, rp, scope, head, { kind = false } = {}) {
  const max = Math.max(1, ...rows.map((r) => r.calls));
  return table(
    [head, kind ? "class" : null, { label: "calls", r: true }, "", { label: "failed", r: true }, { label: "tok in", r: true }, { label: "tok out", r: true },
      { label: "cost", r: true }, { label: "p50", r: true }, { label: "p95", r: true }].filter((h) => h != null),
    rows.map((r) => [
      find(rp, LLM, scope(`${field}:${qvalue(r.value)}`), String(r.value)),
      kind ? r.kind || "—" : null,
      int(r.calls), meter(r.calls / max),
      r.failed ? find(rp, LLM, scope(`${field}:${qvalue(r.value)} AND status:failure`), int(r.failed), {}) : "0",
      si(r.tokens_in), si(r.tokens_out), usd(r.cost_usd), ms(r.p50_ms), ms(r.p95_ms),
    ].filter((c) => c != null)),
    { empty: "no calls in this range", cls: "tbl-usage" });
}

function callTable(rows, rp, lead, empty) {
  return table(
    ["time", "key", "model", lead, { label: "duration", r: true }, { label: "tokens", r: true }, { label: "cost", r: true }],
    rows.map((r) => [
      r.call_id ? find(rp, LLM, `call_id:${qvalue(r.call_id)}`, time(r.timestamp)) : time(r.timestamp),
      r.key_alias || "—", r.model_requested || "—",
      lead === "error" ? [r.error_class, r.error_code].filter(Boolean).join(" · ") || r.status : lead === "route" ? r.route_class || "—" : r.status,
      ms(r.duration_ms), int(r.total_tokens), usd(r.cost_usd),
    ]),
    { empty });
}

export async function render(root, route, ctx) {
  const range = resolveRange(route.params);
  const console_ = route.params.console === "1";
  const rp = rangeParams(range);
  const go = (patch) => navigate("overview", null, { ...(patch.rangeParams || rp), console: (patch.console ?? console_) ? "1" : null });
  if (!ctx.refresh) root.replaceChildren(el("div", { class: "empty", text: "loading…" }));
  const d = await api.get("/api/v1/overview", { from: range.from, to: range.to, console: console_ ? "1" : null });
  if (!ctx.alive()) return;
  // every link below searches what the numbers counted: without the console's own calls unless they are included
  const scope = (q) => (d.console_included ? q : `(${q}) AND NOT key_alias:${qvalue(d.console_alias)}`);

  const box = el("input", { type: "checkbox", id: "own", checked: console_ });
  on(box, "change", () => go({ console: box.checked }));
  const bar = panel("Overview", {},
    el("div", { class: "toolbar" },
      rangePicker(range, (r) => go({ rangeParams: r })),
      el("label", { class: "check" }, box, el("span", { text: `include the console's own calls (key ${d.console_alias})` }))),
    el("p", { class: "note", text: `Every question asked in Search is itself a model call, recorded under the key ${d.console_alias}. ` +
      (d.console_included ? "They are counted below." : "They are left out of every number below unless the box is ticked.") }));

  const c = d.calls;
  const parts = [bar];
  if (!c) parts.push(el("div", { class: "empty note err", text: d.calls_error || "the LLM calls could not be read" }));
  else {
    parts.push(panel("LLM calls", { tag: find(rp, LLM, scope("*"), "open in search", {}) },
      el("div", { class: "kpis" },
        kpi("calls", int(c.calls)), kpi("tokens in", si(c.tokens_in)), kpi("tokens out", si(c.tokens_out)), kpi("cost", usd(c.cost_usd)),
        kpi("error rate", pct(c.error_rate), c.failed ? `${int(c.failed)} failed` : "none failed", c.failed ? "kpi-bad" : ""),
        kpi("p50 latency", ms(c.p50_ms)), kpi("p95 latency", ms(c.p95_ms)),
        kpi("frontier fallbacks", int(c.frontier_fallbacks), "answered by the local model", c.frontier_fallbacks ? "kpi-warn" : "")),
      el("h3", { text: "Calls over time" }),
      histogram(c.histogram.buckets, { from: d.from, to: d.to, step: c.histogram.interval_s, color: SERIES[LLM], noun: "calls", onZoom: (a, b) => go({ rangeParams: { from: a, to: b } }) })));
    parts.push(el("div", { class: "grid" },
      panel("By model requested", { span: "span-6", accent: "acc-magenta" }, usageTable(c.by_model, "model_requested", rp, scope, "model"),
        el("h3", { text: "By key class" }), usageTable(c.by_kind, "key_kind", rp, scope, "class")),
      panel("By key", { span: "span-6", accent: "acc-purple" }, usageTable(c.by_key, "key_alias", rp, scope, "key alias", { kind: true }))));
    parts.push(el("div", { class: "grid" },
      panel("Slowest calls", { span: "span-6" }, callTable(d.slowest, rp, "status", "no calls in this range")),
      panel("Most expensive calls", { span: "span-6", accent: "acc-yellow" }, callTable(d.most_expensive, rp, "route", "no call cost anything in this range")),
      panel("Recent errors", { span: "span-12", accent: "acc-magenta" }, callTable(d.recent_errors, rp, "error", "no failed calls in this range"))));
  }

  const a = d.agent;
  if (!a) parts.push(el("div", { class: "empty note err", text: d.agent_error || "the agent events could not be read" }));
  else {
    const max = Math.max(1, ...a.tools.map((t) => t.count));
    parts.push(panel("Agent activity", { accent: "acc-green", tag: link(buildHash("sessions", null, rp), "sessions") },
      el("div", { class: "kpis" },
        kpi("sessions", int(a.sessions)), kpi("events", int(a.events)), kpi("tool calls", int(a.tool_calls)),
        kpi("tool failures", int(a.tool_failures), a.tool_calls ? pct(a.tool_failures / a.tool_calls) + " of tool calls" : null, a.tool_failures ? "kpi-bad" : ""),
        kpi("delegations", int(a.delegations))),
      el("div", { class: "grid" },
        el("div", { class: "span-8" }, el("h3", { text: "Tools" }),
          table(["tool", { label: "calls", r: true }, "", { label: "failed", r: true }],
            a.tools.map((t) => [find(rp, AGENT, `event:post_tool_call AND tool_name:${qvalue(t.value)}`, String(t.value)), int(t.count), meter(t.count / max, { color: SERIES[AGENT] }),
              t.failed ? find(rp, AGENT, `event:post_tool_call AND tool_name:${qvalue(t.value)} AND NOT status:ok`, int(t.failed)) : "0"]),
            { empty: "no tool calls in this range" })),
        el("div", { class: "span-4" }, el("h3", { text: "Profiles" }),
          table(["profile", { label: "events", r: true }], a.profiles.map((p) => [find(rp, AGENT, `profile:${qvalue(p.value)}`, String(p.value)), int(p.count)]), { empty: "no agent events in this range" })))));
  }
  root.replaceChildren(...parts);
  if (range.preset) ctx.refreshIn(60000);
}
