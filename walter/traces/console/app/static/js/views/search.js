import * as api from "../api.js";
import { SERIES, histogram } from "../charts.js";
import { button, el, meter, on, panel } from "../dom.js";
import { int, qvalue } from "../fmt.js";
import { navigate, rangeParams, rangePicker, resolveRange } from "../state.js";
import { columnPicker, exportButtons, hitsTable } from "../table.js";

const PAGE_SIZES = [25, 50, 100, 250, 500];
const DEFAULT_INDEX = "spark-llm-calls";
const NAMES = { "spark-llm-calls": "LLM calls", "spark-agent-events": "agent events" };
let catalogue = null; // /api/v1/indexes, fetched once per page load

export async function indexes() {
  if (!catalogue) catalogue = api.get("/api/v1/indexes").catch((e) => { catalogue = null; throw e; });
  return catalogue;
}

export const indexName = (i) => NAMES[i] || i;

export function addFilter(query, field, value, negate) {
  const clause = `${negate ? "NOT " : ""}${field}:${qvalue(value)}`;
  const q = (query || "").trim();
  if (!q || q === "*") return negate ? "* AND " + clause : clause;
  return /\sOR\s/i.test(q) ? `(${q}) AND ${clause}` : `${q} AND ${clause}`;
}

/* Query input with field-name completion: an ARIA combobox over the index's field list. */
function queryBox(value, getFields, onSubmit) {
  const list = el("ul", { class: "suggest", role: "listbox", id: "q-suggest", hidden: true });
  const input = el("input", { type: "search", id: "q", value, placeholder: 'field:value AND NOT other:"a phrase"', autocomplete: "off", spellcheck: "false",
    role: "combobox", "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": "q-suggest", maxlength: "2000" });
  let items = [], active = -1;
  const word = () => {
    const m = /(?:^|[\s(])([A-Za-z_][\w.\-]*)$/.exec(input.value.slice(0, input.selectionStart));
    return m ? m[1] : "";
  };
  const close = () => { list.hidden = true; items = []; active = -1; input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); };
  const mark = () => {
    items.forEach((li, i) => li.setAttribute("aria-selected", String(i === active)));
    if (active >= 0) { input.setAttribute("aria-activedescendant", items[active].id); items[active].scrollIntoView({ block: "nearest" }); }
  };
  const accept = (field) => {
    const pos = input.selectionStart, w = word();
    input.value = input.value.slice(0, pos - w.length) + field + ":" + input.value.slice(pos);
    const caret = pos - w.length + field.length + 1;
    input.setSelectionRange(caret, caret);
    close();
    input.focus();
  };
  const open = () => {
    const w = word().toLowerCase();
    if (w.length < 1 || /^(and|or|not|in|to)$/.test(w)) return close();
    const fields = getFields();
    const hits = [...fields.filter((f) => f.name.toLowerCase().startsWith(w)), ...fields.filter((f) => !f.name.toLowerCase().startsWith(w) && f.name.toLowerCase().includes(w))].slice(0, 10);
    if (!hits.length) return close();
    items = hits.map((f, i) => on(el("li", { role: "option", id: "q-opt-" + i, "data-field": f.name }, el("span", { text: f.name }), el("span", { class: "dim", text: ` ${f.type} · ${f.about}` })),
      "mousedown", (e) => { e.preventDefault(); accept(f.name); }));
    active = -1;
    list.replaceChildren(...items);
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
  };
  on(input, "input", open);
  on(input, "blur", () => setTimeout(close, 100));
  on(input, "keydown", (e) => {
    if (!list.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault();
      active = (active + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
      mark();
    } else if (!list.hidden && active >= 0 && (e.key === "Enter" || e.key === "Tab")) {
      e.preventDefault();
      accept(items[active].dataset.field);
    } else if (e.key === "Escape") close();
    else if (e.key === "Enter") onSubmit();
  });
  return { input, node: el("label", { class: "fld grow" }, "Query", el("span", { class: "combo" }, input, list)) };
}

/* A question in plain language, turned into a query by the model. The query lands in the query box
   and runs like a typed one; what was asked, the query and what the model says it matches stay
   above the results until the query is changed. A query that was refused is shown with the reason. */
let asked = null; // the last answer of /api/v1/ask, kept across the navigation it causes

function askBox(state, ask, limits, go, queryInput) {
  const a = ask || {};
  const mine = () => asked && asked.index === state.index && asked.query === state.q;
  const input = el("input", { type: "text", id: "ask", value: mine() ? asked.text : "", autocomplete: "off", disabled: !a.enabled,
    maxlength: String(limits.max_question_len || 300),
    placeholder: a.enabled ? "in plain language: failed calls in the last hour · slowest calls on coder today · tool calls that errored" : a.problem || "off: the console has no gateway key" });
  const note = el("div", { class: "ask-note", role: "status", "aria-live": "polite" });
  const say = (cls, ...kids) => { note.setAttribute("class", "ask-note " + cls); note.replaceChildren(...kids.filter((k) => k != null)); };
  const paint = () => {
    if (!mine()) return say("");
    say("",
      el("p", { class: "note" }, el("span", { text: `${asked.model || "the model"} wrote this query for “${asked.text}”:` })),
      el("pre", { class: "ask-q", text: asked.query }),
      el("p", { class: "note", text: [asked.explanation, `${int(asked.count)} match${asked.count === 1 ? "" : "es"}`,
        asked.period !== "keep" ? "the question set the time range" : "the time range is the one you had selected",
        asked.sort && !asked.sort.startsWith("timestamp:desc") ? "order: " + asked.sort.replace(":", " ") : null,
        asked.range_limited ? "the period asked for is longer than the console searches; the range is the longest it allows" : null,
        "Read the query before relying on what it finds; edit it in the box above."].filter(Boolean).join(" · ") }));
  };
  const submit = async () => {
    const text = input.value.trim();
    if (!a.enabled || text.length < 3 || btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "writing…";
    say("", el("p", { class: "note", text: "waiting for the model to write a query…" }));
    try {
      const d = await api.post("/api/v1/ask", { index: state.index, text, from: state.range.from, to: state.range.to });
      asked = { ...d, text };
      // a period the question named: a preset when it is one, else the exact range it came to
      const rp = d.period === "keep" ? null : d.range ? { r: d.range } : { from: d.from, to: d.to };
      go({ index: d.index, q: d.query, offset: 0, sort: d.sort, cols: d.index === state.index ? state.cols : null, ...(rp ? { rangeParams: rp } : {}) });
      paint(); // the route did not change when the same query came back
    } catch (e) {
      const p = e.detail && e.detail.proposed;
      say("err", el("p", { class: "note err", text: e.message }),
        p && p.query ? el("p", { class: "note", text: "The query it proposed (not run):" }) : null,
        p && p.query ? el("pre", { class: "ask-q", text: p.query }) : null,
        p && p.query ? button("put it in the query box", () => { queryInput.value = p.query; queryInput.focus(); }, { class: "btn btn-mini" }) : null);
    }
    btn.disabled = false;
    btn.textContent = "Ask";
  };
  const btn = button("Ask", submit, { class: "btn btn-ask", disabled: !a.enabled, title: a.enabled ? `have ${a.model} write a query for this question` : null });
  on(input, "keydown", (e) => { if (e.key === "Enter") submit(); });
  paint();
  return el("div", { class: "ask" }, el("div", { class: "toolbar" }, el("label", { class: "fld grow" }, "Ask", input), btn), note);
}

function facetPanel(index, state, meta, go) {
  const body = el("div", {}, el("p", { class: "note", text: "loading facets…" }));
  const p = panel("Facets", { accent: "acc-purple" }, body);
  api.post("/api/v1/facets", { index, query: state.q, from: state.range.from, to: state.range.to, fields: meta.facet_fields.slice(0, 12), size: 8 })
    .then((d) => {
      const blocks = Object.entries(d.facets).filter(([, f]) => f.buckets.length || f.error).map(([field, f]) => {
        const max = Math.max(1, ...f.buckets.map((b) => b.count));
        return el("div", { class: "facet" },
          el("div", { class: "facet-h" }, el("span", { text: field }), el("span", { class: "dim", text: f.error ? "unavailable" : String(f.buckets.length) })),
          f.error ? el("p", { class: "note err", text: f.error }) : null,
          f.buckets.map((b) => el("div", {},
            el("div", { class: "facet-row" },
              el("span", { class: "v", text: String(b.value), title: String(b.value) }),
              el("span", { class: "n", text: int(b.count) }),
              el("span", { class: "ops" },
                button("+", () => go({ q: addFilter(state.q, field, b.value, false) }), { class: "btn btn-mini", "aria-label": `filter ${field} is ${b.value}` }),
                button("−", () => go({ q: addFilter(state.q, field, b.value, true) }), { class: "btn btn-mini neg", "aria-label": `exclude ${field} ${b.value}` }))),
            meter(b.count / max, { color: SERIES["spark-agent-events"] }))));
      });
      body.replaceChildren(...(blocks.length ? blocks : [el("p", { class: "note", text: "no facet values in this result" })]));
    })
    .catch((e) => body.replaceChildren(el("p", { class: "note err", text: e.message })));
  return p;
}

export function pager(count, offset, limit, maxOffset, go) {
  const last = Math.min(count, offset + limit);
  return el("div", { class: "pager" },
    button("‹ prev", () => go(Math.max(0, offset - limit)), { disabled: offset <= 0 }),
    el("span", { text: count ? `${int(offset + 1)}–${int(last)} of ${int(count)}` : "0 results" }),
    button("next ›", () => go(offset + limit), { disabled: last >= count || offset + limit > maxOffset }));
}

export async function render(root, route, ctx) {
  const cat = await indexes();
  if (!ctx.alive()) return;
  const p = route.params;
  const meta = cat.indexes.find((i) => i.index === p.i) || cat.indexes.find((i) => i.index === DEFAULT_INDEX) || cat.indexes[0];
  const sizes = PAGE_SIZES.filter((n) => n <= meta.page_max);
  const [sf, so] = String(p.s || "").split(":");
  const state = {
    index: meta.index, q: p.q || "*", range: resolveRange(p), offset: Math.max(0, Number(p.p) || 0),
    limit: sizes.includes(Number(p.n)) ? Number(p.n) : cat.limits.page_default,
    sort: p.s === "asc" ? "timestamp:asc" : meta.sortable.includes(sf) && (so === "asc" || so === "desc") ? `${sf}:${so}` : "timestamp:desc",
    cols: p.c ? p.c.split(",").filter((c) => /^[A-Za-z_][\w.\-]*$/.test(c)).slice(0, 16) : meta.default_columns,
  };
  if (!state.cols.length) state.cols = meta.default_columns;
  const go = (patch, opts) => {
    const s = { ...state, offset: 0, ...patch };
    const target = cat.indexes.find((i) => i.index === s.index) || meta;
    const cols = s.index === state.index && s.cols ? s.cols : target.default_columns;
    const sort = target.sortable.includes(String(s.sort).split(":")[0]) ? s.sort : "timestamp:desc";
    navigate("search", null, {
      i: s.index, q: s.q === "*" ? null : s.q, ...(patch.rangeParams || rangeParams(state.range)), p: s.offset || null,
      n: s.limit === cat.limits.page_default || s.limit > target.page_max ? null : s.limit, s: sort === "timestamp:desc" ? null : sort,
      c: cols.join(",") !== target.default_columns.join(",") ? cols.join(",") : null,
    }, opts);
  };

  const indexSel = el("select", { id: "ix" }, cat.indexes.map((i) => el("option", { value: i.index, text: indexName(i.index) + (i.ok ? "" : " (unavailable)"), selected: i.index === state.index })));
  on(indexSel, "change", () => go({ index: indexSel.value, q: "*", sort: "timestamp:desc" }));
  const qb = queryBox(state.q === "*" ? "" : state.q, () => meta.fields.filter((f) => f.type !== "stored"), () => submit());
  const submit = () => go({ q: qb.input.value.trim() || "*" });
  const sizeSel = el("select", {}, sizes.map((n) => el("option", { value: n, text: String(n), selected: n === state.limit })));
  on(sizeSel, "change", () => go({ limit: Number(sizeSel.value) }));
  const sorts = [["timestamp:desc", "newest first"], ["timestamp:asc", "oldest first"],
    ...meta.sortable.filter((f) => f !== "timestamp").map((f) => [f + ":desc", f + " · highest first"])];
  if (!sorts.some(([v]) => v === state.sort)) sorts.push([state.sort, state.sort.replace(":asc", " · lowest first")]);
  const sortSel = el("select", {}, sorts.map(([v, t]) => el("option", { value: v, text: t, selected: v === state.sort })));
  on(sortSel, "change", () => go({ sort: sortSel.value }));
  const bar = panel("Search", { tag: el("span", { class: "tag", text: meta.ok ? `${int(meta.docs)} documents stored` : "index unavailable" }) },
    el("div", { class: "toolbar" },
      el("label", { class: "fld" }, "Index", indexSel), qb.node,
      rangePicker(state.range, (rp) => go({ rangeParams: rp })),
      el("label", { class: "fld" }, "Order", sortSel), el("label", { class: "fld" }, "Rows", sizeSel),
      button("Run", submit, { class: "btn btn-go" })),
    el("p", { class: "note", text: "Quickwit query language: field:value, \"phrases\", AND / OR / NOT, field:>100, field:[a TO b], field:IN [a b], field:* for exists. " +
      "A word without a field searches the text of the request, the response and errors. Click a value to filter on it, Alt-click to exclude it." }),
    askBox(state, cat.ask, cat.limits, go, qb.input));

  const results = el("div", { class: "stack" }, el("div", { class: "empty", text: "searching…" }));
  const side = el("div", { class: "stack" });
  root.replaceChildren(bar, el("div", { class: "search-body" }, side, results));

  let d;
  try {
    d = await api.post("/api/v1/search", { index: state.index, query: state.q, from: state.range.from, to: state.range.to, limit: state.limit, offset: state.offset, sort: state.sort });
  } catch (e) {
    if (ctx.alive()) results.replaceChildren(el("div", { class: "empty note err", text: e.message }));
    return;
  }
  if (!ctx.alive()) return;
  const onFilter = (field, value, negate) => go({ q: addFilter(state.q, field, value, negate) });
  const allCols = [...new Set([...state.cols, ...meta.fields.map((f) => f.name)])];
  const noun = indexName(state.index);
  results.replaceChildren(
    panel(`${noun} over time`, { tag: el("span", { class: "tag", text: `${int(d.count)} ${noun} · ${d.took_ms ?? "?"} ms` }) },
      histogram(d.histogram.buckets, { from: d.from, to: d.to, step: d.histogram.interval_s, color: SERIES[state.index], noun, onZoom: (a, b) => go({ rangeParams: { from: a, to: b } }) })),
    panel("Results", { accent: "acc-magenta", tag: el("span", { class: "toolbar" },
        columnPicker(allCols, state.cols, (cols) => go({ cols, offset: state.offset }, { replace: true })), ...exportButtons(() => d.hits, () => state.cols, state.index)) },
      pager(d.count, d.offset, d.limit, cat.limits.max_offset, (offset) => go({ offset })),
      hitsTable(state.index, d.hits, state.cols, { onFilter, empty: `no ${noun} match in this range` })));
  side.replaceChildren(facetPanel(state.index, state, meta, go));
}
