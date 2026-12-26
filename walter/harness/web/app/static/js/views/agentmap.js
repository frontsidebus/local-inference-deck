/* The agent map: the runs of a turn as a top-down tree. The root on top, its workers below, the members of
   a swarm inside a frame that says team, pattern, round and how many are done.

   The picture is an SVG built by dom.svg and hidden from assistive technology; the real interface is the
   tree list under it (`ul role="tree"`, one `treeitem` per run, arrow keys, Enter selects), which is also
   all there is at phone width. One status line announces state changes, at most one message every 2 s; the
   end of the turn is said when it comes, because no clock runs after it to say it later.

   Everything a model, a tool or a user wrote (a goal, a member, a tool or a model name) is a text node.
   Geometry comes from graph.layoutTree; a class comes from one of the tables below, never from a value of
   an event. A state is shown by a glyph and a class, never by colour alone. Every write goes through
   setAttr and setText, so a second render of the same graph writes nothing. */

import { el, on, setAttr, setHidden, setText, svg } from "../dom.js";
import { est, si, tps } from "../fmt.js";
import { MORE_ID, PER_ROW, activityText, clip, describe, frameText, labels, layoutTree, nodeName, shownNodes, stateText, worstClass } from "../graph.js";
import { statusText } from "../words.js";

const DIMS = { nodeW: 220, nodeH: 114, gapX: 28, gapY: 40 };
/* A planned box holds a name, a model and a task type, and none of what a run adds (its steps, its tokens,
   its speed): it is as high as its three lines, so the shape of a team fits where it is chosen. */
const PLAN_DIMS = { ...DIMS, nodeH: 76 };
/* A picture wider than the panel hides most of a team, and one that is squeezed into it cannot be read. So the
   boxes are put in as many columns as the panel has room for, drawn at no less than SCALE_MIN of their size;
   what is left over (a long line on a frame, a panel narrower than one box) is scrolled to. */
const SCALE_MIN = 0.8;
const columnsFor = (width) => {
  let n = PER_ROW;
  while (n > 1 && (2 * DIMS.gapX + n * (DIMS.nodeW + DIMS.gapX) - DIMS.gapX) * SCALE_MIN > width) n -= 1;
  return n;
};
const TICKS_MAX = 30;
const SAY_EVERY_S = 2;

const GLYPH = {
  planned: "○", queued: "…", thinking: "◔", writing: "✎", tool: "⚙", approval: "?", waiting_workers: "⇣",
  waiting_model: "⧖", done: "✓", failed: "✕", cancelled: "■", limit: "!", interrupted: "–",
};
const NODE_CLASS = {
  planned: "gn gn-planned", queued: "gn gn-queued", thinking: "gn gn-thinking", writing: "gn gn-writing",
  tool: "gn gn-tool", approval: "gn gn-approval", waiting_workers: "gn gn-workers", waiting_model: "gn gn-waiting",
  done: "gn gn-done", failed: "gn gn-failed", cancelled: "gn gn-cancelled", limit: "gn gn-limit",
  interrupted: "gn gn-interrupted",
};
const ITEM_CLASS = {
  planned: "gt gt-planned", queued: "gt gt-queued", thinking: "gt gt-thinking", writing: "gt gt-writing",
  tool: "gt gt-tool", approval: "gt gt-approval", waiting_workers: "gt gt-workers", waiting_model: "gt gt-waiting",
  done: "gt gt-done", failed: "gt gt-failed", cancelled: "gt gt-cancelled", limit: "gt gt-limit",
  interrupted: "gt gt-interrupted",
};
const EDGE_CLASS = { delegate: "ge ge-delegate", result: "ge ge-result", handoff: "ge ge-handoff" };
const EDGE_STATE = { pending: "is-pending", active: "is-active", done: "is-done", failed: "is-failed", denied: "is-denied" };
const EDGE_KIND = { delegate: "delegate", result: "result", handoff: "handoff" };
const EDGE_WORDS = { delegate: "delegates to", result: "reports to", handoff: "hands its report to" };
const CHIP_CLASS = {
  confidential: "gn-chip gn-chip-confidential", private: "gn-chip gn-chip-private", hostile: "gn-chip gn-chip-hostile",
  external: "gn-chip gn-chip-external", internal: "gn-chip gn-chip-internal",
};
const CHIP_WORDS = { confidential: "local-only", private: "private", hostile: "hostile", external: "external", internal: "internal" };
const pick = (table, key, fallback) => (Object.hasOwn(table, key) ? table[key] : fallback);

/* Children of `parent`, kept by key: made once, moved only when the list of keys changes. */
export function pool(parent, make) {
  const have = new Map();
  let order = [];
  return {
    sync(keys, update) {
      const same = keys.length === order.length && keys.every((k, i) => k === order[i]);
      if (!same) {
        const wanted = new Set(keys);
        for (const k of order) if (!wanted.has(k)) have.delete(k);
        for (const k of keys) if (!have.has(k)) have.set(k, make(k));
        parent.replaceChildren(...keys.map((k) => have.get(k).node));
        order = keys.slice();
      }
      for (const k of keys) update(have.get(k), k);
    },
    get: (k) => have.get(k) || null,
    keys: () => order,
  };
}

/* The element children of `parent` become `nodes`, in that order, and a node that is already in its place is
   not touched: an item that is taken out of the page and put back loses the keyboard focus. */
function arrange(parent, nodes) {
  const wanted = new Set(nodes);
  for (const n of [...parent.children]) if (!wanted.has(n)) n.remove();
  // what stays, in the order it has: the longest run of it that is already in the wanted order stays put
  const have = [...parent.children];
  const place = new Map(nodes.map((n, i) => [n, i]));
  const still = longestRising(have.map((n) => place.get(n)));
  const fixed = new Set(still.map((i) => have[i]));
  let next = null;
  for (let i = nodes.length - 1; i >= 0; i--) {
    const n = nodes[i];
    if (!fixed.has(n)) parent.insertBefore(n, next);
    next = n;
  }
}

/* the indices of a longest strictly rising run of `values` */
function longestRising(values) {
  const best = values.map(() => 1), from = values.map(() => -1);
  let end = -1;
  for (let i = 0; i < values.length; i++) {
    for (let j = 0; j < i; j++) if (values[j] < values[i] && best[j] + 1 > best[i]) { best[i] = best[j] + 1; from[i] = j; }
    if (end < 0 || best[i] > best[end]) end = i;
  }
  const out = [];
  for (let i = end; i >= 0; i = from[i]) out.unshift(i);
  return out;
}

const pointsText = (points) => points.map(([x, y]) => x + "," + y).join(" ");

/* The head of an arrow at the end of a path: a triangle that points along its last segment. */
function arrow(points) {
  const [x2, y2] = points[points.length - 1];
  const [x1, y1] = points[points.length - 2];
  const length = Math.hypot(x2 - x1, y2 - y1) || 1;
  const ux = (x2 - x1) / length, uy = (y2 - y1) / length;
  const r = (v) => Math.round(v * 100) / 100;
  return pointsText([[x2, y2], [r(x2 - 7 * ux - 4 * uy), r(y2 - 7 * uy + 4 * ux)], [r(x2 - 7 * ux + 4 * uy), r(y2 - 7 * uy - 4 * ux)]]);
}

function boxView(id, select) {
  const title = svg("title");
  const rect = svg("rect", { class: "gn-box", x: 0, y: 0, rx: 4, ry: 4 });
  const glyph = svg("text", { class: "gn-glyph", x: 10, y: 19 });
  const name = svg("text", { class: "gn-name", x: 28, y: 19 });
  const wanted = svg("tspan", { class: "gn-struck" });
  const model = svg("tspan", { class: "gn-now" });
  const modelLine = svg("text", { class: "gn-model", x: 10, y: 36 }, wanted, model);
  const reason = svg("text", { class: "gn-reason", x: 10, y: 50 });
  const activity = svg("text", { class: "gn-act", x: 10, y: 66 });
  const ticks = svg("g", { class: "gn-ticks", transform: "translate(10 74)" });
  const tickPool = pool(ticks, () => ({ node: svg("rect", { class: "gn-tick", y: 0, width: 4, height: 6 }) }));
  const tokens = svg("text", { class: "gn-stats", x: 10, y: 95 });
  const speed = svg("text", { class: "gn-stats", x: 10, y: 107 });
  const chip = svg("text", { class: "gn-chip", "text-anchor": "end", y: 95 });
  const node = svg("g", { class: "gn", "data-run-id": id }, title, rect, glyph, name, modelLine, reason, activity, ticks, tokens, speed, chip);
  on(node, "click", () => select(id, rect));
  return { node, title, rect, glyph, name, wanted, model, reason, activity, tickPool, tokens, speed, chip };
}

function drawBox(view, n, box, { graph, planned, selected }) {
  const text = labels(n);
  setAttr(view.node, "transform", "translate(" + box.x + " " + box.y + ")");
  setAttr(view.node, "class", pick(NODE_CLASS, planned ? "planned" : n.state, "gn") + (selected ? " is-selected" : ""));
  setAttr(view.rect, "width", box.w);
  setAttr(view.rect, "height", box.h);
  setText(view.title, describe(n, graph));
  setText(view.glyph, pick(GLYPH, n.state, "·"));
  setText(view.name, text.title);
  setText(view.wanted, text.wanted);
  setText(view.model, text.model);
  setAttr(view.model, "dx", text.wanted ? 6 : null);
  setText(view.reason, text.reason);
  setText(view.activity, planned ? (n.task_type ? clip(n.task_type, 30) : "") : text.activity);
  // one tick per step the run may take: a count of an event, used only when it is a small whole number
  const max = !planned && Number.isSafeInteger(n.max_steps) && n.max_steps > 0 && n.max_steps <= TICKS_MAX ? n.max_steps : 0;
  view.tickPool.sync(Array.from({ length: max }, (_x, i) => i), (tick, i) => {
    setAttr(tick.node, "x", i * 6);
    setAttr(tick.node, "class", i < n.step ? "gn-tick is-done" : "gn-tick");
  });
  const used = n.usage.prompt_tokens || n.usage.completion_tokens;
  setText(view.tokens, planned || !used ? "" : si(n.usage.prompt_tokens) + " in · " + si(n.usage.completion_tokens) + " out");
  setText(view.speed, planned ? "" : [tps(n.tps), n.cost_usd != null ? est(n.cost_usd) : ""].filter(Boolean).join(" · "));
  const worst = worstClass(n.taint);
  setAttr(view.chip, "x", box.w - 10);
  setAttr(view.chip, "class", pick(CHIP_CLASS, worst, "gn-chip"));
  setText(view.chip, worst ? pick(CHIP_WORDS, worst, "") : "");
}

function moreBox() {
  const rect = svg("rect", { class: "gn-box", x: 0, y: 0, rx: 4, ry: 4 });
  const name = svg("text", { class: "gn-name", x: 10, y: 19 });
  return { node: svg("g", { class: "gn gn-more" }, rect, name), rect, name };
}

function edgeView() {
  const title = svg("title");
  const line = svg("polyline", { class: "ge-line" });
  const head = svg("polygon", { class: "ge-head" });
  const cross = svg("text", { class: "ge-cross", "text-anchor": "middle" });
  return { node: svg("g", { class: "ge" }, title, line, head, cross), title, line, head, cross };
}

function groupView() {
  const rect = svg("rect", { class: "gg-box", rx: 6, ry: 6 });
  return { node: svg("g", { class: "gg" }, rect), rect };
}

/* The line of a frame is drawn over the edges, not under them: an edge that drops into a member crosses the
   frame's head, and the line that says pattern, round and progress has to stay readable there (inspect.css
   gives it a rim of the background's colour). */
const groupLabel = () => ({ node: svg("text", { class: "gg-label" }) });

/* uncover(node): called with what was brought into view, for a holder that lays something over the map */
export function createAgentMap({ onSelect = () => {}, uncover = () => {} } = {}) {
  const status = el("p", { class: "amap-status note", role: "status", "aria-live": "polite" });
  const empty = el("p", { class: "amap-empty note", text: "No run has started yet." });
  const groupLayer = svg("g", { class: "amap-groups" });
  const edgeLayer = svg("g", { class: "amap-edges" });
  const labelLayer = svg("g", { class: "amap-labels" });
  const nodeLayer = svg("g", { class: "amap-nodes" });
  const picture = svg("svg", { class: "amap-svg", "aria-hidden": "true", focusable: "false", preserveAspectRatio: "xMinYMin meet" },
    groupLayer, edgeLayer, labelLayer, nodeLayer);
  const scroll = el("div", { class: "amap-scroll" }, picture);
  const tree = el("ul", { class: "amap-tree", role: "tree", "aria-label": "Agents of this turn" });
  const denied = el("p", { class: "amap-denied note", hidden: true });
  const node = el("div", { class: "amap" }, status, empty, scroll, tree, denied);

  let graph = null, selected = null, planned = false;
  let layoutNow = null;                 // where the boxes of the picture are
  let room = null;                      // the width the picture is drawn for, in pixels; null: its own
  let scale = 1;                        // pixels of the page per unit of the layout
  let cursor = null;                    // the tree item that has the keyboard
  const collapsed = new Set();
  const items = new Map();              // id -> {li, row, glyph, text, kids}
  let shape = "";                       // which items exist, under whom, in which order
  let states = new Map();               // what was last announced about each node
  let lastNow = null, saidAt = null, waitingToSay = [];
  let turnKey = null;                   // the turn the announced states belong to
  let wasEnded = false;                 // that turn had ended when it was last drawn

  const choose = (id, from) => {
    if (id === MORE_ID) return;
    selected = id;
    cursor = id;
    unfold(id);
    draw();
    reveal(id);
    onSelect(id);
    uncover(from);        // what is said about the run opens now, and not over what was pressed
  };
  const boxes = pool(nodeLayer, (id) => (id === MORE_ID ? moreBox() : boxView(id, choose)));
  const edges = pool(edgeLayer, edgeView);
  const groups = pool(groupLayer, groupView);
  const groupLabels = pool(labelLayer, groupLabel);

  /* Opens every tree item above `id`: a run that is chosen is not left under one the reader folded. */
  function unfold(id) {
    const seen = new Set();
    for (let n = graph.nodes[id]; n && n.parent != null && !seen.has(n.parent); n = graph.nodes[n.parent]) { seen.add(n.parent); collapsed.delete(n.parent); }
  }

  /* The selected run is brought into view. The picture is wider and higher than its scroll box as soon as a
     turn has a handful of runs, and a run that was chosen elsewhere (`Show in map` in the transcript, an item
     of the tree) may be a box far outside it: the scroll box moves just enough to show the whole box. A run
     that was chosen from outside the map (`outside`) is also brought into the panel that holds the map: its
     box where the picture is shown, its tree item where the tree is all there is. Only a new selection does
     this; a picture that is drawn again leaves the scroll position to the reader. */
  const REVEAL_PAD = 12;
  function reveal(id, { outside = false } = {}) {
    const at = layoutNow && Object.hasOwn(layoutNow.nodes, id) ? layoutNow.nodes[id] : null;
    const box = at && { x: at.x * scale, y: at.y * scale, w: at.w * scale, h: at.h * scale };
    const w = scroll.clientWidth, h = scroll.clientHeight;
    if (box && w > 0 && h > 0) {
      const left = scroll.scrollLeft || 0, top = scroll.scrollTop || 0;
      if (box.x - REVEAL_PAD < left) scroll.scrollLeft = Math.max(0, box.x - REVEAL_PAD);
      else if (box.x + box.w + REVEAL_PAD > left + w) scroll.scrollLeft = Math.max(0, Math.min(box.x - REVEAL_PAD, box.x + box.w + REVEAL_PAD - w));
      if (box.y - REVEAL_PAD < top) scroll.scrollTop = Math.max(0, box.y - REVEAL_PAD);
      else if (box.y + box.h + REVEAL_PAD > top + h) scroll.scrollTop = Math.max(0, Math.min(box.y - REVEAL_PAD, box.y + box.h + REVEAL_PAD - h));
    }
    if (!outside) return;
    const pictured = scroll.offsetParent !== null && boxes.get(id);
    const target = pictured ? boxes.get(id).rect : items.has(id) ? items.get(id).row : null;
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ block: "nearest", inline: "nearest" });
      uncover(target);
    }
  }

  /* ----- the tree list ----- */

  function itemView(id) {
    const glyph = el("span", { class: "gt-glyph", "aria-hidden": "true" });
    const text = el("span", { class: "gt-text" });
    const row = el("span", { class: "gt-row" }, glyph, text);
    const kids = el("ul", { class: "gt-kids", role: "group" });
    const li = el("li", { class: "gt", role: "treeitem", tabindex: "-1", "data-run-id": id }, row, kids);
    on(row, "click", () => choose(id, row));
    return { li, row, glyph, text, kids };
  }

  const kidsOf = (ids, id) => ids.filter((k) => graph.nodes[k].parent === id);

  /* the items a reader can reach, in reading order: a collapsed item hides what is under it */
  function visible() {
    const { ids, more } = shownNodes(graph);
    const out = [];
    const roots = ids.filter((id) => graph.nodes[id].parent == null || !ids.includes(graph.nodes[id].parent));
    const walk = (id) => {
      out.push(id);
      if (!collapsed.has(id)) for (const k of kidsOf(ids, id)) walk(k);
    };
    for (const id of roots) walk(id);
    if (more > 0) out.push(MORE_ID);
    return out;
  }

  function drawTree() {
    const { ids, more } = shownNodes(graph);
    const all = more > 0 ? [...ids, MORE_ID] : ids;
    const roots = ids.filter((id) => graph.nodes[id].parent == null || !ids.includes(graph.nodes[id].parent));
    const next = all.map((id) => id + "<" + (id === MORE_ID ? "" : graph.nodes[id].parent ?? "")).join("|");
    if (next !== shape) {
      for (const id of [...items.keys()]) if (!all.includes(id)) items.delete(id);
      for (const id of all) if (!items.has(id)) items.set(id, itemView(id));
      // the item that has the keyboard: it keeps it through a run that starts beside it
      const active = document.activeElement;
      const focused = active && tree.contains(active) ? active : null;
      for (const id of ids) arrange(items.get(id).kids, kidsOf(ids, id).map((k) => items.get(k).li));
      arrange(tree, [...roots.map((id) => items.get(id).li), ...(more > 0 ? [items.get(MORE_ID).li] : [])]);
      shape = next;
      // an item that had to move was out of the page for a moment, and the focus with it
      if (focused && document.activeElement !== focused && tree.contains(focused)) focused.focus();
    }
    const reach = visible();
    if (cursor == null || !reach.includes(cursor)) cursor = selected != null && reach.includes(selected) ? selected : reach[0] ?? null;
    for (const id of all) {
      const view = items.get(id);
      if (id === MORE_ID) {
        setText(view.glyph, "+");
        setText(view.text, more + " more runs are not drawn");
        setAttr(view.li, "class", "gt gt-more");
        setAttr(view.li, "aria-level", 1);
        setAttr(view.li, "tabindex", cursor === id ? "0" : "-1");
        setHidden(view.kids, true);
        continue;
      }
      const n = graph.nodes[id];
      const has = kidsOf(ids, id).length > 0;
      setText(view.glyph, pick(GLYPH, n.state, "·"));
      setText(view.text, describe(n, graph));
      setAttr(view.li, "class", pick(ITEM_CLASS, planned ? "planned" : n.state, "gt") + (id === selected ? " is-selected" : ""));
      setAttr(view.li, "aria-level", n.parent != null && ids.includes(n.parent) ? 2 : 1);
      setAttr(view.li, "aria-selected", id === selected ? "true" : "false");
      setAttr(view.li, "aria-expanded", has ? (collapsed.has(id) ? "false" : "true") : null);
      setAttr(view.li, "tabindex", cursor === id ? "0" : "-1");
      setHidden(view.kids, !has || collapsed.has(id));
    }
  }

  function move(to) {
    if (to == null || !items.has(to)) return;
    cursor = to;
    drawTree();
    items.get(to).li.focus();
    uncover(items.get(to).row);
  }

  on(tree, "keydown", (e) => {
    if (!graph || cursor == null) return;
    const reach = visible();
    const at = reach.indexOf(cursor);
    const n = cursor === MORE_ID ? null : graph.nodes[cursor];
    const { ids } = shownNodes(graph);
    const kids = n ? kidsOf(ids, cursor) : [];
    let handled = true;
    if (e.key === "ArrowDown") move(reach[Math.min(at + 1, reach.length - 1)]);
    else if (e.key === "ArrowUp") move(reach[Math.max(at - 1, 0)]);
    else if (e.key === "Home") move(reach[0]);
    else if (e.key === "End") move(reach[reach.length - 1]);
    else if (e.key === "ArrowRight") {
      if (kids.length && collapsed.has(cursor)) { collapsed.delete(cursor); drawTree(); }
      else if (kids.length) move(kids[0]);
    } else if (e.key === "ArrowLeft") {
      if (kids.length && !collapsed.has(cursor)) { collapsed.add(cursor); drawTree(); }
      else if (n && n.parent != null && ids.includes(n.parent)) move(n.parent);
    } else if (e.key === "Enter" || e.key === " ") choose(cursor, items.get(cursor).row);
    else handled = false;
    if (handled && e.preventDefault) e.preventDefault();
  });

  /* ----- the status line ----- */

  function say() {
    if (!waitingToSay.length) return;
    if (saidAt === "unknown") {             // something was said before the first tick: count from that tick
      if (lastNow == null) return;
      saidAt = lastNow;
      return;
    }
    if (saidAt != null && (lastNow == null || lastNow - saidAt < SAY_EVERY_S)) return;
    const last = waitingToSay[waitingToSay.length - 1];
    setText(status, waitingToSay.length > 1 ? last + " (and " + (waitingToSay.length - 1) + " more changes)" : last);
    waitingToSay = [];
    saidAt = lastNow == null ? "unknown" : lastNow;
  }

  const ENDED_TURN = new Set(["completed", "failed", "cancelled", "limit", "interrupted"]);

  function noteChanges(key) {
    // another turn is another picture: its nodes did not change, and what was held back is not about it
    if (key !== turnKey) { turnKey = key; states = new Map(); waitingToSay = []; wasEnded = false; setText(status, ""); }
    const next = new Map();
    const first = states.size === 0;       // a picture that is drawn for the first time announces nothing
    for (const id of graph.order) {
      const n = graph.nodes[id];
      next.set(id, n.state);
      if (!first && states.get(id) !== n.state) waitingToSay.push(nodeName(n) + ": " + (n.activity ? activityText(n) : stateText(n.state)));
    }
    states = next;
    if (waitingToSay.length > 20) waitingToSay = waitingToSay.slice(-20);
    // The turn ended while it was watched. The clock that says what was held back stops with the turn, so
    // the end is said now, in place of the changes that led to it.
    const ended = ENDED_TURN.has(graph.turn.status);
    const justEnded = ended && !wasEnded && !first;
    wasEnded = ended;
    if (justEnded) {
      setText(status, "The turn has ended: " + statusText(graph.turn.status) + ".");
      waitingToSay = [];
      saidAt = lastNow == null ? "unknown" : lastNow;
      return;
    }
    say();
  }

  /* ----- the picture ----- */

  function draw() {
    const fitted = !planned && room != null;
    const layout = layoutTree(graph, planned ? PLAN_DIMS : fitted ? { ...DIMS, perRow: columnsFor(room) } : DIMS);
    layoutNow = layout;
    scale = fitted && layout.width > room ? Math.max(room / layout.width, SCALE_MIN) : 1;
    const { ids, more } = shownNodes(graph);
    setHidden(empty, ids.length > 0);
    setHidden(scroll, ids.length === 0);
    setHidden(tree, ids.length === 0);
    setAttr(picture, "viewBox", "0 0 " + layout.width + " " + layout.height);
    setAttr(picture, "width", Math.floor(layout.width * scale));
    setAttr(picture, "height", Math.ceil(layout.height * scale));
    setAttr(picture, "class", planned ? "amap-svg is-planned" : "amap-svg");

    groups.sync(layout.groups.map((g) => g.id), (view, id) => {
      const g = layout.groups.find((x) => x.id === id);
      setAttr(view.rect, "x", g.x);
      setAttr(view.rect, "y", g.y);
      setAttr(view.rect, "width", g.w);
      setAttr(view.rect, "height", g.h);
    });
    groupLabels.sync(layout.groups.map((g) => g.id), (view, id) => {
      const g = layout.groups.find((x) => x.id === id);
      setAttr(view.node, "x", g.x + 8);
      setAttr(view.node, "y", g.y + 16);
      setText(view.node, frameText(graph.swarms[id]));
    });

    const byId = new Map(graph.edges.map((edge) => [edge.id, edge]));
    edges.sync(layout.edges.map((x) => x.id), (view, id) => {
      const edge = byId.get(id);
      const points = layout.edges.find((x) => x.id === id).points;
      const gone = edge.state === "denied";
      setAttr(view.node, "class", pick(EDGE_CLASS, edge.kind, "ge") + " " + pick(EDGE_STATE, edge.state, "is-pending"));
      setAttr(view.node, "data-kind", pick(EDGE_KIND, edge.kind, null));
      setAttr(view.line, "points", pointsText(points));
      setAttr(view.head, "points", gone ? null : arrow(points));
      setAttr(view.cross, "x", gone ? points[1][0] : null);
      setAttr(view.cross, "y", gone ? points[1][1] + 10 : null);
      setText(view.cross, gone ? "✕" : "");
      const from = graph.nodes[edge.from], to = edge.to != null ? graph.nodes[edge.to] : null;
      setText(view.title, gone
        ? nodeName(from) + ": a delegation was denied"
        : nodeName(from) + " " + pick(EDGE_WORDS, edge.kind, "to") + " " + nodeName(to) + (edge.data_class ? " (" + String(edge.data_class) + " data)" : ""));
    });

    boxes.sync(more > 0 ? [...ids, MORE_ID] : ids, (view, id) => {
      const box = layout.nodes[id];
      if (id === MORE_ID) {
        setAttr(view.node, "transform", "translate(" + box.x + " " + box.y + ")");
        setAttr(view.rect, "width", box.w);
        setAttr(view.rect, "height", box.h);
        setText(view.name, "+" + more + " more");
        return;
      }
      drawBox(view, graph.nodes[id], box, { graph, planned, selected: id === selected });
    });

    drawTree();
    const refused = graph.edges.filter((edge) => edge.state === "denied").length;
    setHidden(denied, refused === 0);
    setText(denied, refused === 0 ? "" : refused === 1 ? "1 delegation was denied." : refused + " delegations were denied.");
  }

  return {
    node,
    /* `turn`: the id of the turn the graph is of, when the caller shows more than one (the inspector).
       `width`: the room there is for the picture, in pixels; without it the picture has its own width */
    render(next, { selected: sel = null, planned: plan = false, turn = null, width = null } = {}) {
      if (!next) return;
      const wide = typeof width === "number" && Number.isFinite(width) && width > 0 ? width : null;
      if (next === graph && sel === selected && !!plan === planned && wide === room) return;
      room = wide;
      const before = selected;
      graph = next;
      selected = sel != null && Object.hasOwn(next.nodes, sel) ? sel : null;
      planned = !!plan;
      const chosen = selected != null && selected !== before;
      if (chosen) unfold(selected);
      draw();
      // chosen by the caller, not in this map: `choose` has drawn its own selection before the caller hears of it
      if (chosen) reveal(selected, { outside: true });
      if (planned) { setHidden(status, true); return; }
      setHidden(status, false);
      noteChanges(turn ?? next.turn.id ?? null);
    },
    /* the run that is selected already was asked for again from outside (`Show in map`): it is shown again */
    reveal(id) {
      if (!graph || !Object.hasOwn(graph.nodes, id)) return;
      unfold(id);
      drawTree();
      reveal(id, { outside: true });
    },
    tick(now) {
      if (typeof now !== "number" || !Number.isFinite(now)) return;
      lastNow = now;
      say();
    },
  };
}
