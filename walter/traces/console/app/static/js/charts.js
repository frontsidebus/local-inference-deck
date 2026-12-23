/* Inline SVG charts. One y-axis each; every chart has a hover readout and an aria-label, and the
   numbers behind it are also in a table on the same view. */

import { el, on, svg } from "./dom.js";
import { bucketLabel, int, secs } from "./fmt.js";

export const SERIES = { "spark-llm-calls": "#00f0ff", "spark-agent-events": "#b026ff", failed: "#ff3b3b" };
const W = 600;

/* Fill the gaps Quickwit leaves between non-empty buckets. */
export function densify(buckets, from, to, step) {
  const by = new Map(buckets.map((b) => [b.t, b]));
  const out = [];
  const start = Math.floor(from / step) * step;
  for (let t = start; t < to && out.length < 400; t += step) {
    const b = by.get(t);
    out.push({ t, count: b ? b.count : 0, failed: b ? b.failed || 0 : 0 });
  }
  return out;
}

function frame(cls, height, label) {
  const s = svg("svg", { viewBox: `0 0 ${W} ${height}`, preserveAspectRatio: "none", role: "img", "aria-label": label });
  const tip = el("div", { class: "tip", hidden: true });
  const wrap = el("div", { class: "chart " + cls }, s, tip);
  return { wrap, s, tip };
}

function showTip(wrap, tip, clientX, text) {
  const box = wrap.getBoundingClientRect();
  tip.textContent = text;
  tip.hidden = false;
  tip.style.left = Math.max(60, Math.min(box.width - 60, clientX - box.left)) + "px";
}

/* Bar histogram of document counts; the failed part of each bar (when the buckets carry one) is drawn in red
   from the baseline. Drag across it to zoom: onZoom(from, to) in epoch seconds. */
export function histogram(buckets, { from, to, step, onZoom = null, color = SERIES["spark-llm-calls"], noun = "documents" }) {
  const pts = densify(buckets, from, to, step);
  const H = 100;
  const { wrap, s, tip } = frame("hist", H, `${noun} per ${secs(step)} bucket` + (onZoom ? "; drag to zoom" : ""));
  const max = Math.max(1, ...pts.map((p) => p.count));
  const bw = W / Math.max(1, pts.length);
  const height = (n) => (n ? Math.max(1.5, (n / max) * (H - 4)) : 0);
  const bars = pts.map((p, i) => {
    const h = height(p.count);
    return svg("rect", { class: "bar", x: (i * bw + bw * 0.1).toFixed(2), y: (H - h).toFixed(2), width: (bw * 0.8).toFixed(2), height: h.toFixed(2), fill: color });
  });
  const failed = pts.map((p, i) => {
    if (!p.failed) return null;
    const h = height(p.failed);
    return svg("rect", { class: "bar-failed", x: (i * bw + bw * 0.1).toFixed(2), y: (H - h).toFixed(2), width: (bw * 0.8).toFixed(2), height: h.toFixed(2), fill: SERIES.failed });
  });
  const sel = svg("rect", { class: "sel", y: 0, height: H, x: 0, width: 0, visibility: "hidden" });
  s.append(...bars, ...failed.filter(Boolean), svg("line", { class: "axis", x1: 0, x2: W, y1: H - 0.5, y2: H - 0.5 }), sel);
  const idx = (clientX) => {
    const box = wrap.getBoundingClientRect();
    return Math.max(0, Math.min(pts.length - 1, Math.floor(((clientX - box.left) / box.width) * pts.length)));
  };
  let drag = null, hot = null;
  on(wrap, "pointermove", (e) => {
    if (!pts.length) return;
    const i = idx(e.clientX);
    if (hot !== i) {
      if (hot != null) bars[hot].setAttribute("class", "bar");
      bars[i].setAttribute("class", "bar hot");
      hot = i;
    }
    showTip(wrap, tip, e.clientX, `${bucketLabel(pts[i].t, step)} · ${int(pts[i].count)}` + (pts[i].failed ? ` · ${int(pts[i].failed)} failed` : ""));
    if (drag != null) {
      const a = Math.min(drag, i), b = Math.max(drag, i);
      sel.setAttribute("x", (a * bw).toFixed(2));
      sel.setAttribute("width", ((b - a + 1) * bw).toFixed(2));
      sel.setAttribute("visibility", "visible");
    }
  });
  on(wrap, "pointerleave", () => {
    tip.hidden = true;
    if (hot != null) bars[hot].setAttribute("class", "bar");
    hot = null;
  });
  if (onZoom) {
    on(wrap, "pointerdown", (e) => { if (pts.length) { drag = idx(e.clientX); wrap.setPointerCapture(e.pointerId); } });
    const end = (e) => {
      if (drag == null) return;
      const i = idx(e.clientX), a = Math.min(drag, i), b = Math.max(drag, i);
      drag = null;
      sel.setAttribute("visibility", "hidden");
      if (b > a || pts.length === 1) onZoom(pts[a].t, pts[b].t + step);
    };
    on(wrap, "pointerup", end);
    on(wrap, "pointercancel", () => { drag = null; sel.setAttribute("visibility", "hidden"); });
  }
  const anyFailed = pts.some((p) => p.failed);
  const meta = el("div", { class: "chart-meta" },
    el("span", { text: pts.length ? bucketLabel(pts[0].t, step) : "" }),
    el("span", { text: `${secs(step)} buckets · peak ${int(max)}` + (anyFailed ? " · red: failed" : "") + (onZoom ? " · drag to zoom" : "") }),
    el("span", { text: pts.length ? bucketLabel(pts[pts.length - 1].t + step, step) : "" }));
  return el("div", {}, wrap, meta);
}
