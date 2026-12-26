/* The inspector: the panel beside the transcript that shows one turn as a map of its agents and as a
   timeline. Its header holds a turn picker and the turn's trace id as text with a Copy button, which is
   the way from a slow turn on this page to its calls in the trace store.

   A live turn is fed its wire events (`feed`); a turn that was not fed is read once from
   `GET /api/v1/turns/{tid}/trace`, the journal of the turn, which holds the same events without their text.
   Both go through the same reducer (graph.js). A turn whose first events were missed (the panel is loaded
   when it is first opened) is read from the journal as well, and what was fed since is applied on top.
   So is a turn whose stream was lost before its last event and that ended meanwhile: what arrived is not the
   turn, and it is shown as the turn only until the journal has answered.
   A journal that could not be read because of the moment (the network, a server that was busy or failed) is
   asked for again when the panel is opened again, when the turn is shown again, and by `Try again`. An answer
   that says no (there is no such turn) is final.

   createInspector({api, onSelectRun, onChange, now, copy}) ->
     {node, open(tab), close(), isOpen(), setTurns([{id, status}]), feed(turnId, wireEvent), show(turnId),
      select(runId), tick(now)}
   `tab` is "map" or "time", the values of the hash query (state.js). `onChange({open, tab, turn})` tells the
   chat view what to put there. `onSelectRun(runId)` says that a run was chosen in a picture;
   `onSelectRun(runId, {show: true})` that the reader asked for it in the transcript. */

import * as defaultApi from "../api.js";
import { button, chip, el, fill, holdsFocus, keyed, on, place, setAttr, setDisabled, setHidden, setText } from "../dom.js";
import { closeGraph, describe, newGraph, reduceGraph, worstClass } from "../graph.js";
import { PANELS } from "../state.js";
import { classText, limitText, noticeText, selectVerdictText, selectWhyText, statusText } from "../words.js";
import { createAgentMap } from "./agentmap.js";
import { WIDTH_MIN, createTimeline } from "./timeline.js";

const TURN_ID = /^t_[0-9a-f]{16}$/;
const TRACE_ID = /^[0-9a-f]{32}$/;
const TAB_WORDS = { map: "Map", time: "Timeline" };
const TIMELINE_WIDTH = 640;
const MAP_EDGES = 18;
const CUT_NOTE = "The live stream of this turn was lost before its end: this is only what had arrived.";

export function createInspector({ api = defaultApi, onSelectRun = () => {}, onChange = () => {}, now = () => Date.now() / 1000, copy = null } = {}) {
  const copyText = copy || ((text) => navigator.clipboard.writeText(text));

  let opened = false, tab = PANELS[0];
  let turns = [];                         // [{id, status}] of the conversation, in order
  let shown = null, selected = null;
  // turn id -> {graph, whole, streamed, ended, cut, again, pending, loading, loaded, note, trace, lastTs, arrived}
  // whole: the graph is the turn so far. streamed: some of it came from the stream. ended: the stream said
  // the turn's last event. cut: the stream was lost before that, and the turn is over. again: the journal
  // that is being read was asked for before the stream was lost, and is read once more. failed: the last read
  // of the journal failed; passing: for a reason that may pass, so it may be asked for again.
  const held = new Map();
  let lastNow = null;
  let detailed;                           // the node the detail pane was last drawn for
  let said = "";                          // and its sentence, which also changes with the runs around it

  const map = createAgentMap({ onSelect: (id) => { pick(id); onSelectRun(id); }, uncover });
  const timeline = createTimeline({ onSelect: (id) => { pick(id); onSelectRun(id); } });

  const title = el("h2", { class: "insp-title", text: "Inspector" });
  const picker = el("select", { class: "insp-turn", "aria-label": "Turn" });
  const shut = button("Close", () => close(), { class: "btn btn-mini insp-close", "aria-label": "Close the inspector" });
  const traceId = el("code", { class: "insp-trace-id mono" });
  const copyButton = button("Copy", copyTrace, { class: "btn btn-mini insp-copy" });
  const copied = el("span", { class: "insp-copied note", role: "status", "aria-live": "polite" });
  const trace = el("div", { class: "insp-trace", title: "find this turn in the trace store by trace=<id>" },
    el("span", { class: "insp-trace-l", text: "trace" }), traceId, copyButton, copied);
  const tabs = {};
  for (const name of PANELS) {
    tabs[name] = on(el("button", { type: "button", class: "tab insp-tab", role: "tab", id: "insp-tab-" + name, text: TAB_WORDS[name] }),
      "click", () => open(name));
  }
  const tablist = el("div", { class: "tabs insp-tabs", role: "tablist", "aria-label": "Views of the turn" }, PANELS.map((name) => tabs[name]));
  /* One tab is in the tab order (the selected one); the arrow keys, Home and End move the selection, and the
     focus goes with it. */
  on(tablist, "keydown", (e) => {
    const at = PANELS.indexOf(tab);
    const to = e.key === "ArrowRight" || e.key === "ArrowDown" ? (at + 1) % PANELS.length
      : e.key === "ArrowLeft" || e.key === "ArrowUp" ? (at + PANELS.length - 1) % PANELS.length
      : e.key === "Home" ? 0 : e.key === "End" ? PANELS.length - 1 : -1;
    if (to < 0) return;
    if (e.preventDefault) e.preventDefault();
    open(PANELS[to]);
    tabs[PANELS[to]].focus();
  });
  const note = el("p", { class: "insp-note note", role: "status", "aria-live": "polite" });
  const again = button("Try again", () => { if (shown != null) load(shown); }, { class: "btn btn-mini insp-again", hidden: true });
  const mapPane = el("div", { class: "insp-pane", role: "tabpanel", "aria-labelledby": "insp-tab-map" }, map.node);
  const timePane = el("div", { class: "insp-pane", role: "tabpanel", "aria-labelledby": "insp-tab-time", hidden: true }, timeline.node);
  const detail = el("section", { class: "insp-detail", "aria-label": "The selected run", hidden: true });
  const body = el("div", { class: "insp-body" }, note, again, mapPane, timePane, detail);
  const node = el("aside", { class: "insp", "aria-label": "Inspector", hidden: true },
    el("div", { class: "insp-head" }, title, picker, shut), trace, tablist, body);

  on(picker, "change", () => show(picker.value));

  /* ----- what is held about a turn ----- */

  function entry(id) {
    if (!held.has(id)) {
      held.set(id, { graph: null, whole: false, streamed: false, ended: false, cut: false, again: false, pending: [], loading: false, loaded: false, failed: false, passing: false, note: "", trace: null, lastTs: null, arrived: null });
    }
    return held.get(id);
  }

  const statusOf = (id) => {
    const turn = turns.find((t) => t.id === id);
    return turn ? turn.status : null;
  };

  function apply(item, e) {
    const next = reduceGraph(item.graph, e);
    if (e.type === "turn.started" && typeof e.trace_id === "string") item.trace = e.trace_id;
    if (e.type === "turn.completed") item.ended = true;
    if (typeof e.ts === "number" && Number.isFinite(e.ts)) { item.lastTs = e.ts; item.arrived = now(); }
    if (next === item.graph) return false;
    item.graph = next;
    return true;
  }

  async function load(id) {
    const item = entry(id);
    if (item.loading || item.loaded) return;
    item.loading = true;
    item.note = "reading the journal of this turn";
    paint();
    try {
      const res = await api.get("/api/v1/turns/" + api.seg(id) + "/trace");
      if (item.whole) {
        // The stream began from its first event while the journal was read: it holds all the journal does,
        // and more. The older snapshot is not put over it.
        if (!item.trace && res && typeof res.trace_id === "string") item.trace = res.trace_id;
        item.pending = [];
        item.note = "";
        item.loaded = true;
        return;
      }
      const events = res && Array.isArray(res.events) ? res.events : [];
      if (item.cut && !events.length) {
        // nothing to put in its place: what arrived stays, and is not called the turn
        if (!item.trace && res && typeof res.trace_id === "string") item.trace = res.trace_id;
        item.pending = [];
        item.note = CUT_NOTE + " This turn has no journal to read the rest from.";
        item.loaded = true;
        return;
      }
      let graph = newGraph(), last = 0;
      for (const e of events) {
        graph = reduceGraph(graph, e);
        if (e && typeof e.seq === "number" && e.seq > last) last = e.seq;
      }
      item.graph = graph;
      item.trace = res && typeof res.trace_id === "string" ? res.trace_id : null;
      item.arrived = now();
      item.lastTs = graph.ts;
      // what the stream brought while the journal was read, and before the panel existed
      for (const e of item.pending) if (!(typeof e.seq === "number" && e.seq <= last)) apply(item, e);
      item.pending = [];
      item.whole = true;
      item.cut = false;
      const status = statusOf(id);
      if (status && status !== "running") item.graph = closeGraph(item.graph, status);
      item.note = !events.length ? "This turn has no journal: it ran before the journal existed, or its journal was deleted."
        : res.complete === false ? "The journal of this turn is not complete: it was cut at its row limit." : "";
      item.loaded = true;
    } catch (err) {
      item.pending = [];
      if (item.whole) item.note = "";     // the stream brought the whole turn meanwhile: nothing is missing
      else {
        const code = (err && err.status) || 0;
        item.failed = true;
        item.passing = code === 0 || code === 429 || code >= 500;
        item.note = (item.cut ? CUT_NOTE + " " : "") + "The journal of this turn could not be read: " + String((err && err.message) || "request failed");
      }
    } finally {
      item.loading = false;
      if (item.loaded || item.whole) item.failed = false;
      if (item.again) {
        // asked for while the turn still ran: it is not what the turn came to
        Object.assign(item, { again: false, whole: false, cut: true, loaded: false, failed: false });
        load(id);
      } else paint();
    }
  }

  /* the turn's own time: the last event's ts plus the local time since it arrived */
  function turnNow(item) {
    if (!item || item.lastTs == null) return null;
    if (item.graph && item.graph.turn.t1 != null) return item.graph.turn.t1;
    const local = lastNow ?? now();
    return item.lastTs + Math.max(local - (item.arrived ?? local), 0);
  }

  /* ----- drawing ----- */

  function pick(id) {
    selected = id;
    paint();
  }

  async function copyTrace() {
    const item = shown ? held.get(shown) : null;
    if (!item || !item.trace || !TRACE_ID.test(item.trace)) return;
    try {
      await copyText(item.trace);
      setText(copied, "copied");
    } catch {
      setText(copied, "could not copy: select the text instead");
    }
  }

  function drawPicker() {
    // an option per turn, kept: a turn that ends while the list is open only changes the words of its option
    const want = turns.map((t, i) => t.id + "=" + t.status + "#" + i).join("|");
    if (picker.getAttribute("data-list") !== want) {
      const numbered = turns.map((t, i) => ({ ...t, n: i + 1 }));
      keyed(picker, numbered, (t) => t.id, (t) => el("option", { value: t.id }), (option, t) => setText(option, "Turn " + t.n + " · " + statusText(t.status)));
      setAttr(picker, "data-list", want);
    }
    if (shown != null && picker.value !== shown) picker.value = shown;
    setHidden(picker, turns.length === 0);
  }

  /* The head, the sentence and `Show in the transcript` are made once. A running run's node changes at every
     step, tool, wait and message: the words between them are redrawn, the button stays where it is, so it
     keeps the focus and a click that is on its way. */
  const detailHead = el("h3", { class: "insp-detail-h", text: "Selected run" });
  const detailText = el("p", { class: "insp-detail-p" });
  const goTo = button("Show in the transcript", () => { if (detailed) onSelectRun(detailed.id, { show: true }); }, { class: "btn btn-mini insp-goto" });

  function drawDetail(graph) {
    const n = graph && selected != null && Object.hasOwn(graph.nodes, selected) ? graph.nodes[selected] : null;
    const words = n ? describe(n, graph) : "";
    if (detailed === n && said === words) return;
    detailed = n;
    said = words;
    setAttr(detail, "data-run-id", n ? n.id : null);
    setHidden(detail, !n);
    if (!n) { fill(detail); return; }
    setText(detailText, words);
    const kids = [];
    const candidates = n.selection && Array.isArray(n.selection.candidates) ? n.selection.candidates.filter((c) => c && typeof c === "object") : [];
    if (candidates.length) {
      kids.push(el("ul", { class: "insp-cands" }, candidates.map((c) =>
        el("li", { text: String(c.model) + ": " + selectVerdictText(c.verdict) + (c.why && c.why !== "ok" ? " (" + String(c.model) + " " + selectWhyText(c.why) + ")" : "") }))));
    }
    if (n.taint.length) kids.push(el("div", { class: "chips insp-classes" }, n.taint.map((c) => chip(String(c) + ": " + classText(c), c === worstClass(n.taint) ? "chip-warn" : ""))));
    for (const limit of [...new Set(n.hits)]) kids.push(el("p", { class: "note warn", text: limitText({ scope: n.role === "root" ? "turn" : "run", limit, max: null }) }));
    for (const code of [...new Set(n.notices)]) kids.push(el("p", { class: "note", text: noticeText({ code, message: null }) }));
    place(detail, detailHead, detailText, kids, goTo);
  }

  /* The detail pane stays at the lower edge of the panel (css/inspect.css), over what is scrolled there. What
     was just chosen, or has the keyboard, is not left under it: the panel scrolls on by as much as is
     covered, and no further than to the top of that thing. */
  function uncover(target) {
    const port = node.parentElement;
    if (detail.hidden || !target || !port) return;
    const it = target.getBoundingClientRect();
    const covered = it.bottom + 8 - detail.getBoundingClientRect().top;
    const room = it.top - port.getBoundingClientRect().top;
    if (covered > 0 && room > 0) port.scrollTop += Math.min(covered, room);
  }

  function paint() {
    setHidden(node, !opened);
    if (!opened) return;
    for (const name of PANELS) {
      setAttr(tabs[name], "aria-selected", name === tab ? "true" : "false");
      setAttr(tabs[name], "tabindex", name === tab ? "0" : "-1");
    }
    setHidden(mapPane, tab !== "map");
    setHidden(timePane, tab !== "time");
    drawPicker();
    const item = shown ? held.get(shown) : null;
    const id = item && item.trace && TRACE_ID.test(item.trace) ? item.trace : "";
    if (traceId.textContent !== id) setText(copied, "");
    setText(traceId, id || "none");
    setDisabled(copyButton, !id);
    setText(note, !shown ? "This conversation has no turn yet." : item ? item.note : "");
    // the button stays, switched off, while the journal is read again; when it goes, the keyboard goes to the tab
    const offered = !!item && item.failed && item.passing && !item.whole, leaving = !offered && holdsFocus(again);
    setHidden(again, !offered);
    setDisabled(again, !!item && item.loading);
    if (leaving) tabs[tab].focus();
    const graph = item && item.graph ? item.graph : null;
    setHidden(mapPane, tab !== "map" || !graph);
    setHidden(timePane, tab !== "time" || !graph);
    if (graph) {
      if (selected != null && !Object.hasOwn(graph.nodes, selected)) selected = null;
      drawDetail(graph);        // before the map brings the run into view: the pane takes room from it
      if (tab === "map") map.render(graph, { selected, turn: shown, width: mapWidth() });
      else timeline.render(graph, { now: turnNow(item), width: timelineWidth() });
    } else drawDetail(null);
  }

  /* the room the panel has, measured from the page; never a number of an event */
  function timelineWidth() {
    const w = body.clientWidth;
    return typeof w === "number" && w > 0 ? Math.max(w - 24, WIDTH_MIN) : TIMELINE_WIDTH;
  }

  /* the same for the map, less its border and the scroll bar a high picture gets; unknown outside the page */
  function mapWidth() {
    const w = body.clientWidth;
    return typeof w === "number" && w > MAP_EDGES ? w - MAP_EDGES : null;
  }

  /* Both pictures are drawn for one width, and the panel gets another one when the window is resized, a phone is
     turned or a scroll bar appears. The row of tabs is watched, which is as wide as the panel: what is drawn
     here changes the height of the body, and must not be what calls for the next draw. */
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(() => { if (opened) paint(); }).observe(tablist);
  }

  /* ----- the interface ----- */

  function announce() {
    onChange({ open: opened, tab, turn: shown });
  }

  function open(name = null) {
    const before = opened + "/" + tab;
    if (PANELS.includes(name)) tab = name;
    const reopened = !opened;
    opened = true;
    if (shown == null && turns.length) shown = turns[turns.length - 1].id;
    paint();
    if (shown != null) need(shown, reopened);
    if (before !== opened + "/" + tab) announce();
  }

  function close() {
    if (!opened) return;
    opened = false;
    paint();
    announce();
  }

  /* reads the journal of a turn the panel does not hold whole; `asked`: the reader came (back) to it, which
     is a reason to ask again for one whose read failed */
  function need(id, asked = false) {
    const item = entry(id);
    if (!item.whole && !item.loaded && !item.loading && (!item.failed || (asked && item.passing))) load(id);
  }

  function show(id) {
    if (typeof id !== "string" || !TURN_ID.test(id)) return;
    const changed = id !== shown;
    shown = id;
    if (changed) selected = null;
    entry(id);
    if (opened) need(id, changed);
    paint();
    if (changed && opened) announce();
  }

  return {
    node,
    open,
    close,
    isOpen: () => opened,
    setTurns(list) {
      turns = (Array.isArray(list) ? list : []).filter((t) => t && typeof t.id === "string" && TURN_ID.test(t.id))
        .map((t) => ({ id: t.id, status: typeof t.status === "string" ? t.status : "running" }));
      const ids = new Set(turns.map((t) => t.id));
      for (const id of [...held.keys()]) if (!ids.has(id)) held.delete(id);
      if (shown != null && !ids.has(shown)) { shown = null; selected = null; }
      if (shown == null && turns.length) shown = turns[turns.length - 1].id;
      for (const t of turns) {
        const item = held.get(t.id);
        if (!item || t.status === "running") continue;
        if (item.streamed && !item.ended) {
          /* The stream of this turn was lost before its last event, and the turn ended meanwhile: the graph
             holds only what arrived. Nothing in it runs any more, but it is not the turn (a member that never
             started is not in it, a verdict that came later is not either): the journal is read in its place. */
          Object.assign(item, { streamed: false, whole: false, cut: true, again: item.loading, loaded: false, failed: false, pending: [], note: CUT_NOTE });
        }
        // a stored turn whose events ended without the last one is closed with the status the server gives
        if (item.graph && (item.whole || item.cut)) item.graph = closeGraph(item.graph, t.status);
      }
      if (opened && shown != null) need(shown);
      paint();
    },
    feed(turnId, e) {
      if (typeof turnId !== "string" || !TURN_ID.test(turnId) || !e || typeof e.type !== "string") return;
      const item = entry(turnId);
      item.streamed = true;
      if (!turns.some((t) => t.id === turnId)) turns = [...turns, { id: turnId, status: "running" }];
      if (e.type === "turn.started") {
        item.whole = true;
        item.ended = false;
        item.cut = false;
        item.pending = [];
        item.note = "";                   // whatever was said about its journal: the stream brings the whole turn
        if (shown !== turnId) { shown = turnId; selected = null; if (opened) announce(); }      // the map follows the live turn
      }
      if (e.type === "turn.completed" && typeof e.status === "string") {
        turns = turns.map((t) => (t.id === turnId ? { ...t, status: e.status } : t));
      }
      if (!item.whole) {
        if (item.failed && !item.loading) return;
        item.pending.push(e);
        if (shown == null) shown = turnId;
        if (opened && shown === turnId) need(turnId);
        return;
      }
      const changed = apply(item, e);
      if (opened && shown === turnId && (changed || e.type === "turn.started" || e.type === "turn.completed")) paint();
    },
    show,
    select(runId) {
      if (typeof runId !== "string") return;
      for (const [id, item] of held) {
        if (item.graph && Object.hasOwn(item.graph.nodes, runId) && id !== shown) { shown = id; break; }
      }
      const same = selected === runId;
      selected = runId;
      paint();
      if (same && selected === runId && opened && tab === "map") map.reveal(runId);
    },
    tick(at) {
      if (typeof at !== "number" || !Number.isFinite(at)) return;
      lastNow = at;
      if (!opened) return;
      map.tick(at);
      const item = shown ? held.get(shown) : null;
      if (item && item.graph && tab === "time") timeline.tick(turnNow(item));
    },
  };
}
