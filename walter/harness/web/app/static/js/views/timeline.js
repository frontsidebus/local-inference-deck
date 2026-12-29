/* The timeline of a turn: one lane per run in the order the runs started, a span for every wait, model call,
   tool call and approval, and the rounds of a swarm as alternating bands behind its lanes, each with the
   verdict the round ended with and, after the last, why the swarm stopped.

   Above it a summary strip: wall time, agent time by kind, cost and tokens per second by model, and steps,
   delegations and cost against their limits. `Show as table` is the same content as rows: the form a screen
   reader reads and the one that can be copied.

   `now` is the turn's own time (the last event's `ts` plus the local time since it arrived: the inspector
   computes it), never the browser clock held against a server time. Geometry comes from graph.laneLayout
   and the sizes below; classes from the tables; every label is a text node. */

import { button, chip, el, fill, on, place, setAttr, setHidden, setText, svg } from "../dom.js";
import { est, int, ms, secs, tps } from "../fmt.js";
import { CLIP, clip, clipName, isEnded, laneLayout, nodeName, roundVerdicts, shownNodes, spanFailed, spanText, totals } from "../graph.js";
import { patternText, stopReasonText, stoppedText, verdictText } from "../words.js";
import { pool } from "./agentmap.js";

const LABEL_W = 136, LANE_H = 20, LANE_GAP = 8, TOP = 30, BOTTOM = 8, RIGHT = 8;
const BAND_HEAD = 14;          // the room above a swarm's first lane, for the verdicts of its rounds
/* The words above a swarm's lanes end where their band ends. Two that would be drawn over each other (a short
   last round, whose words also say why the swarm stopped) go on rows of their own: the picture has no layout
   to ask, so a word is as wide as its letters in the 10 px mono face of .tl-svg, taken a little wide. */
const WORD_CHAR_W = 6.2, WORD_GAP = 6, WORD_ROW = 12, WORD_ROWS = 3;
export const WIDTH_MIN = 280;
const WIDTH = 640, WIDTH_MAX = 4000;

const SPAN_CLASS = {
  queue: "tl-span tl-queue", model_wait: "tl-span tl-wait", model: "tl-span tl-model", tool: "tl-span tl-tool",
  approval: "tl-span tl-approval", retry: "tl-span tl-retry",
};
/* a delegate or swarm call is the time its workers took, which their own lanes show: drawn as an outline */
const WORKER_CALLS = new Set(["delegate", "swarm", "ask_reader"]);
const WORKERS_CLASS = "tl-span tl-workers";
const BAND_CLASS = ["tl-band tl-band-a", "tl-band tl-band-b"];
const KIND_KEYS = { queue: "queue", model_wait: "model_wait", model: "model", tool: "tool", approval: "approval", retry: "retry" };
const KIND_WORDS = { queue: "queued", model_wait: "waiting for the model", model: "model", tool: "tool", approval: "approval", retry: "retry" };
/* the key to the colours, in the order it is read: what is drawn, its swatch, its words */
const LEGEND = [
  ["queue", "tl-key tl-key-queue", "waiting for a worker slot"], ["model_wait", "tl-key tl-key-wait", "waiting for the model"],
  ["model", "tl-key tl-key-model", "model call"], ["tool", "tl-key tl-key-tool", "tool"],
  ["workers", "tl-key tl-key-workers", "its workers at work"], ["approval", "tl-key tl-key-approval", "waiting for an approval"],
  ["retry", "tl-key tl-key-retry", "waiting to try again"], ["failed", "tl-key tl-key-failed", "did not succeed"],
];
const pick = (table_, key, fallback) => (Object.hasOwn(table_, key) ? table_[key] : fallback);
const r2 = (v) => Math.round(v * 100) / 100;

export function createTimeline({ onSelect = () => {} } = {}) {
  const summary = el("div", { class: "tl-sum chips" });
  const bandLayer = svg("g", { class: "tl-bands" });
  const laneLayer = svg("g", { class: "tl-lanes" });
  const spanLayer = svg("g", { class: "tl-spans" });
  const wordLayer = svg("g", { class: "tl-words" });
  const axisLayer = svg("g", { class: "tl-axis" });
  const picture = svg("svg", { class: "tl-svg", "aria-hidden": "true", focusable: "false", preserveAspectRatio: "xMinYMin meet" },
    bandLayer, laneLayer, spanLayer, wordLayer, axisLayer);
  const scroll = el("div", { class: "tl-scroll" }, picture);
  /* of the picture only, so hidden with it from a screen reader; an entry is shown when its colour is drawn */
  const legendRows = LEGEND.map(([key, cls, words_]) => ({ key, node: el("li", { hidden: true }, el("span", { class: cls }), el("span", { text: words_ })) }));
  const legend = el("ul", { class: "tl-legend", "aria-hidden": "true" }, legendRows.map((row) => row.node));
  const verdicts = el("p", { class: "tl-verdicts note" });
  const rows = el("div", { class: "tl-table", hidden: true });
  const toggle = button("Show as table", () => {
    tabled = !tabled;
    setAttr(toggle, "aria-expanded", tabled ? "true" : "false");
    setText(toggle, tabled ? "Hide the table" : "Show as table");
    setHidden(rows, !tabled);
    if (tabled && graph) drawTable();
  }, { class: "btn btn-mini tl-toggle", "aria-expanded": "false" });
  const empty = el("p", { class: "tl-empty note", text: "No run has started yet." });
  const node = el("div", { class: "tl" }, summary, empty, scroll, legend, verdicts, el("div", { class: "tl-tools" }, toggle), rows);

  let graph = null, now = null, width = WIDTH, tabled = false, tabledFor = null;
  let said = "";

  const lanes = pool(laneLayer, (id) => {
    const back = svg("rect", { class: "tl-lane", x: LABEL_W, height: LANE_H });
    const label = svg("text", { class: "tl-label", x: 4 });
    const title = svg("title");
    const g = svg("g", { class: "tl-row", "data-run-id": id }, title, back, label);
    on(g, "click", () => onSelect(id));
    return { node: g, back, label, title };
  });
  const spans = pool(spanLayer, () => {
    const title = svg("title");
    const rect = svg("rect", { class: "tl-span", height: LANE_H - 6, rx: 2, ry: 2 }, title);
    return { node: rect, title, lane: null };
  });
  const bands = pool(bandLayer, () => ({ node: svg("rect", { class: "tl-band" }) }));
  const words = pool(wordLayer, () => ({ node: svg("text", { class: "tl-verdict" }) }));
  const axis = pool(axisLayer, () => ({ node: svg("text", { class: "tl-tick" }) }));

  function end() {
    return graph.turn.t1 ?? Math.max(now ?? graph.turn.t0 ?? 0, graph.ts ?? 0);
  }

  function drawSummary() {
    const t = totals(graph, now);
    const bits = ["wall " + ms(t.wall_ms), "model " + ms(t.by_kind.model)];
    if (t.by_kind.tool) bits.push("tools " + ms(t.by_kind.tool));
    if (t.by_kind.approval) bits.push("approval " + ms(t.by_kind.approval));
    if (t.by_kind.queue) bits.push("queued " + ms(t.by_kind.queue));
    if (t.by_kind.retry) bits.push("retry " + ms(t.by_kind.retry));
    const models = [...new Set([...Object.keys(t.cost_by_model), ...Object.keys(t.tps_by_model)])].sort();
    for (const model of models) {
      const parts = [];
      if (Object.hasOwn(t.cost_by_model, model)) parts.push(est(t.cost_by_model[model]));
      if (Object.hasOwn(t.tps_by_model, model) && tps(t.tps_by_model[model])) parts.push(tps(t.tps_by_model[model]));
      if (parts.length) bits.push(model + ": " + parts.join(" · "));
    }
    const limits = graph.turn.limits || {};
    const all = graph.order.map((id) => graph.nodes[id]);
    const root = all.find((n) => n.role === "root");
    const of = (max) => (typeof max === "number" && Number.isFinite(max) ? " of " + int(max) : "");
    if (root) bits.push("steps " + root.step + of(limits.steps));
    const workers = all.filter((n) => n.role !== "root").length;
    if (workers || typeof limits.delegations === "number") bits.push("delegations " + workers + of(limits.delegations));
    const costs = all.map((n) => n.cost_usd).filter((c) => typeof c === "number");
    if (costs.length) {
      const max = limits.turn_cost_usd;
      bits.push("cost " + est(costs.reduce((a, b) => a + b, 0)) + (typeof max === "number" && Number.isFinite(max) ? " of " + est(max).replace("est. ", "") : ""));
    }
    const text = bits.join("\n");
    if (text === said) return;
    said = text;
    fill(summary, bits.map((b) => chip(b, "tl-chip")));
  }

  /* The table is the form a screen reader reads and the one that is copied, and while a turn runs it is
     drawn every second. So it is made once: a row per span, kept for as long as the span is there, and a
     cell is written only when its text changed (for a running span that is its duration, once a second).
     A reader's place in the table, a selection and the scroll position stay. */
  const TABLE_HEAD = ["Run", { label: "Step", r: true }, "Kind", { label: "What", wrap: true }, { label: "Start", r: true },
    { label: "Duration", r: true }, "Status", { label: "Tok/s", r: true }];
  const tableBody = el("tbody");
  const nothing = el("tr", {}, el("td", { colspan: TABLE_HEAD.length, class: "dim", text: "nothing has run yet" }));
  const tableRows = new Map();               // span id -> {node, cells}
  let tableMade = false;

  function drawTable() {
    if (tabledFor && tabledFor.graph === graph && tabledFor.now === now) return;
    tabledFor = { graph, now };
    if (!tableMade) {
      tableMade = true;
      const head = el("tr", {}, TABLE_HEAD.map((h) => el("th", { scope: "col", class: h.r ? "r" : null, text: h.label ?? h })));
      fill(rows, el("div", { class: "table-wrap" }, el("table", { class: "tbl tl-tbl" }, el("thead", {}, head), tableBody)));
    }
    const stop = end();
    const t0 = graph.turn.t0 ?? 0;
    const shown = graph.spans.filter((s) => Object.hasOwn(graph.nodes, s.lane));
    const seen = new Set();
    const order = [];
    shown.forEach((s, i) => {
      const key = s.id == null || seen.has(String(s.id)) ? "#" + i : String(s.id);
      seen.add(key);
      let row = tableRows.get(key);
      if (!row) {
        const cells = TABLE_HEAD.map((h) => el("td", { class: [h.r ? "r" : "", h.wrap ? "wrap" : ""].join(" ").trim() || null }));
        row = { node: el("tr", {}, cells), cells };
        tableRows.set(key, row);
      }
      const texts = [
        nodeName(graph.nodes[s.lane]), s.step == null ? "" : String(s.step), pick(KIND_WORDS, s.kind, "span"), String(s.label ?? ""),
        secs(Math.max(s.t0 - t0, 0)), ms(Math.max((s.t1 ?? stop) - s.t0, 0) * 1000), String(s.status ?? ""), tps(s.tps) || "—",
      ];
      texts.forEach((text, c) => setText(row.cells[c], text));
      order.push(row.node);
    });
    for (const key of [...tableRows.keys()]) if (!seen.has(key)) tableRows.delete(key);
    place(tableBody, order.length ? order : nothing);
  }

  /* What is written above the lanes of each swarm, and on which row: {words: [{swarm, key, x, row, text}],
     rows: swarm id -> rows used, lines: the same in sentences}. A word ends at the end of its band, on the
     row next to the lanes where there is room; the reason the swarm stopped follows the last verdict when
     both fit in that round's band, and is left to the sentences under the picture otherwise: over the band
     of the round before, it would read as what that round came to. What fits on no row is cut: the
     sentences say all of it. */
  function bandWords(layout) {
    const out = { words: [], rows: new Map(), lines: [] };
    const wide = (text) => Array.from(text).length * WORD_CHAR_W;
    for (const swarmId of Object.keys(graph.swarms)) {
      const s = graph.swarms[swarmId];
      const of = layout.bands.filter((b) => b.swarm === swarmId);
      if (!of.length || !layout.lanes.some((lane) => lane.group === swarmId)) continue;
      const verdict = roundVerdicts(graph, swarmId);
      const ends = new Array(WORD_ROWS).fill(LABEL_W - WORD_GAP);        // where the last word of each row ends
      let used = 1;
      const seat = (key, x, text, only = null) => {
        let row = 0, shown = text;
        if (text) {
          const fits = (r) => x - wide(text) >= ends[r] + WORD_GAP;
          row = only != null ? (fits(only) ? only : -1) : ends.findIndex((_, r) => fits(r));
          if (row < 0 && only != null) return false;
          if (row < 0) {
            row = ends.indexOf(Math.min(...ends));
            const room = Math.floor((x - ends[row] - WORD_GAP) / WORD_CHAR_W);
            shown = room >= 2 ? clip(text, room) : "";
          }
          if (shown) { ends[row] = x; used = Math.max(used, row + 1); }
        }
        out.words.push({ swarm: swarmId, key, x, row, text: shown });
        return true;
      };
      const said_ = [];
      of.forEach((band, i) => {
        const key = swarmId + "/" + band.round;
        const last = i === of.length - 1;
        const word = Object.hasOwn(verdict, band.round) ? verdictText(verdict[band.round])
          : last || s.pattern !== "refine" ? "" : "not approved";
        const why = last && s.status !== "running" && s.stop_reason ? stopReasonText(s.stop_reason) : "";
        const x = r2(LABEL_W + band.x + Math.max(band.w, 1.5) - 4);
        // the reason stands in the last round's own band or, where there is one band only, left of its end
        const both = [word, why].filter(Boolean).join(" · ");
        const inBand = of.length === 1 || wide(both) <= band.w;
        if (!why || !inBand || !seat(key, x, both, 0)) seat(key, x, word);
        if (word) said_.push((of.length > 1 ? "round " + band.round + ": " : "") + word);
      });
      out.rows.set(swarmId, used);
      const why = s.status !== "running" && s.stop_reason ? stoppedText("stopped", s.stop_reason) : "";
      const head = (s.name || "team") + (s.pattern ? " (" + patternText(s.pattern) + ")" : "");
      if (said_.length || why) out.lines.push(head + ": " + [...said_, why].filter(Boolean).join("; "));
    }
    return out;
  }

  function draw() {
    const { ids } = shownNodes(graph);
    setHidden(empty, ids.length > 0);
    setHidden(scroll, ids.length === 0);
    const plot = width - LABEL_W - RIGHT;
    const layout = laneLayout(graph, { width: plot, now });
    const worded = bandWords(layout);
    const laneY = new Map();
    let nextY = TOP;
    layout.lanes.forEach((lane, i) => {
      if (lane.group != null && Object.hasOwn(graph.swarms, lane.group) && (i === 0 || layout.lanes[i - 1].group !== lane.group)) {
        nextY += BAND_HEAD + WORD_ROW * ((worded.rows.get(lane.group) ?? 1) - 1);
      }
      laneY.set(lane.id, nextY);
      nextY += LANE_H + LANE_GAP;
    });
    const height = nextY + BOTTOM;
    setAttr(picture, "viewBox", "0 0 " + width + " " + height);
    setAttr(picture, "width", width);
    setAttr(picture, "height", height);

    lanes.sync(layout.lanes.map((l) => l.id), (view, id) => {
      const n = graph.nodes[id];
      const y = laneY.get(id);
      setAttr(view.node, "class", n.role === "root" ? "tl-row tl-root" : "tl-row");
      setAttr(view.back, "y", y);
      setAttr(view.back, "width", plot);
      setAttr(view.label, "y", y + LANE_H - 6);
      setText(view.label, clipName(nodeName(n), CLIP.title));
      setText(view.title, nodeName(n) + (n.model ? " on " + n.model : ""));
    });

    const byId = new Map(graph.spans.map((s) => [s.id, s]));
    const stop = end();
    const drawnKeys = new Set();
    spans.sync(layout.spans.map((s) => s.id), (view, id) => {
      const at = layout.spans.find((s) => s.id === id);
      const span = byId.get(id);
      const workers = at.kind === "tool" && WORKER_CALLS.has(span.label);
      const failed = spanFailed(span);
      drawnKeys.add(failed ? "failed" : workers ? "workers" : at.kind);
      setAttr(view.node, "class", (workers ? WORKERS_CLASS : pick(SPAN_CLASS, at.kind, "tl-span")) + (span.t1 == null ? " is-running" : failed ? " is-failed" : ""));
      setAttr(view.node, "x", r2(LABEL_W + at.x));
      setAttr(view.node, "y", laneY.get(at.lane) + 3);
      setAttr(view.node, "width", Math.max(at.w, 1.5));
      setAttr(view.node, "data-kind", pick(KIND_KEYS, at.kind, null));
      setAttr(view.node, "data-run-id", at.lane);
      setText(view.title, spanText(span, stop));
    });

    for (const row of legendRows) setHidden(row.node, !drawnKeys.has(row.key));
    setHidden(legend, drawnKeys.size === 0);

    // a band per round of a swarm, behind the lanes of its members; the verdict of the round at its end
    const keys = [], boxes = new Map(), texts = new Map();
    for (const swarmId of Object.keys(graph.swarms)) {
      const mine = layout.lanes.filter((lane) => lane.group === swarmId).map((lane) => laneY.get(lane.id));
      const of = layout.bands.filter((b) => b.swarm === swarmId);
      if (!mine.length || !of.length) continue;
      const top = Math.min(...mine);
      const y = top - BAND_HEAD - WORD_ROW * ((worded.rows.get(swarmId) ?? 1) - 1) - 2;
      const h = Math.max(...mine) + LANE_H + 4 - y;
      of.forEach((band, i) => {
        const key = swarmId + "/" + band.round;
        keys.push(key);
        boxes.set(key, { x: r2(LABEL_W + band.x), y, w: Math.max(band.w, 1.5), h, odd: i % 2 });
      });
      for (const w of worded.words.filter((word) => word.swarm === swarmId)) texts.set(w.key, { x: w.x, y: top - 5 - WORD_ROW * w.row, text: w.text });
    }
    const lines = worded.lines;
    const wordKeys = worded.words.filter((w) => texts.has(w.key)).map((w) => w.key);
    bands.sync(keys, (view, key) => {
      const b = boxes.get(key);
      setAttr(view.node, "class", BAND_CLASS[b.odd]);
      setAttr(view.node, "x", b.x);
      setAttr(view.node, "y", b.y);
      setAttr(view.node, "width", b.w);
      setAttr(view.node, "height", b.h);
      setAttr(view.node, "data-round", key);
    });
    words.sync(wordKeys, (view, key) => {
      const t = texts.get(key);
      setAttr(view.node, "x", t.x);
      setAttr(view.node, "y", t.y);
      setAttr(view.node, "text-anchor", "end");
      setText(view.node, t.text);
    });
    setText(verdicts, lines.join(". "));
    setHidden(verdicts, !lines.length);

    axis.sync(ids.length ? [0, 1, 2] : [], (view, i) => {
      setAttr(view.node, "x", r2(LABEL_W + (plot * i) / 2));
      setAttr(view.node, "y", 12);
      setAttr(view.node, "text-anchor", i === 0 ? "start" : i === 1 ? "middle" : "end");
      const at = (layout.seconds * i) / 2;
      // below 10 ms whole milliseconds are too coarse for the middle of the axis
      setText(view.node, at > 0 && layout.seconds < 0.01 ? Number((at * 1000).toFixed(1)) + " ms" : secs(at));
    });

    drawSummary();
    if (tabled) drawTable();
  }

  return {
    node,
    render(next, { now: at = null, width: w = WIDTH } = {}) {
      if (!next) return;
      const wide = typeof w === "number" && Number.isFinite(w) && w >= WIDTH_MIN && w <= WIDTH_MAX ? Math.round(w) : WIDTH;
      const time = typeof at === "number" && Number.isFinite(at) ? at : null;
      if (next === graph && time === now && wide === width) return;
      graph = next;
      now = time;
      width = wide;
      draw();
    },
    tick(at) {
      if (!graph || typeof at !== "number" || !Number.isFinite(at)) return;
      if (graph.turn.t1 != null || graph.order.every((id) => isEnded(graph.nodes[id]))) return;   // nothing is running
      if (at === now) return;
      now = at;
      draw();
    },
  };
}
