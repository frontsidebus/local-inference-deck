/* One conversation: its head (title, what data it holds, the panels), the transcript, beside it the panel
   that is open (the agent map, the timeline or the files), and the composer.

   A turn runs on the server, not in this page. Sending a message answers with a turn id; the page then
   follows that turn's event stream from the first event and builds the turn with the reducer. Opening a
   conversation whose turn is still running does the same, so a reload mid-answer loses nothing, and what a
   stream leaves on the page is what a reload shows.

   The inspector and the Files panel are other modules' views: each is fetched when it is first opened,
   through `load`, which a test replaces. */

import * as api from "../api.js";
import { button, chip, el, fill, holdsFocus, on, setAttr, setClass, setDisabled, setHidden, setText } from "../dom.js";
import { fallbackOf, holdsToolData, mergeTurns, newLive, newTurn, reduce, reduceLive, zeroUsage } from "../reduce.js";
import { openTurnStream } from "../sse.js";
import { PANELS, draftConfig, latest, navigate, pickModel } from "../state.js";
import { classText, fallbackText } from "../words.js";
import { createComposer } from "./composer.js";
import { createTranscript } from "./transcript.js";

const NEAR_BOTTOM = 80;
const importer = (path) => import(path);
/* class of the conversation's taint -> class of its chip */
const TAINT_CHIP = {
  internal: "cls-internal", external: "cls-external", private: "cls-private", hostile: "cls-hostile",
  confidential: "cls-confidential",
};
const SIDE_TITLE = { map: "Agent map", time: "Timeline", files: "Files" };
const SIDE_BUTTONS = [["map", "Map"], ["time", "Timeline"], ["files", "Files"]];

/* host: {store, sidebar, setConnection(state), setBanner(text), refreshCatalogue(), load?}; deps: test seams of
   sse.js, and `load`, the way another module's view is fetched: (path) -> Promise<module> */
export function createChat(host, deps = {}) {
  const frame = deps.requestFrame || ((fn) => requestAnimationFrame(fn));
  const newClientId = deps.clientId || (() => crypto.randomUUID());
  const now = deps.now || (() => Date.now() / 1000);
  const load = host.load || deps.load || importer;
  const later = deps.setTimeout || ((fn, ms) => setTimeout(fn, ms));

  let cid = null;               // the open conversation, or null for a chat that does not exist yet
  let left;                     // what was open when the view left the page: coming back to it is not opening another one
  let conversation = null;
  let turns = [];
  let lives = {};
  let config = null;
  let chosen = false;        // the reader changed the configuration of the chat that does not exist yet
  let standIn = null;        // the model a new chat was given in place of a default that is off, until another is chosen
  let activeTurn = null;
  let stream = null;
  let stopping = false;
  let error = "";
  let loading = false;
  let notRead = "";             // why the conversation at this address could not be read, until it is
  let renames = 0;              // titles this page saved: an answer from before one does not take it back
  let generation = 0;
  let framed = false;
  let ticker = null;
  let lastAttempt = null;       // {payload, clientId}: a send that failed is retried under the same id
  let renaming = false, confirming = false;
  let fileHeld = null;          // the conversation this page stored a file in: it is never taken back
  let side = null;              // the open panel: "map" | "time" | "files" | null
  let sideError = "";
  let inspector = null, inspectorReady = null;
  let driving = false;          // this view is calling the inspector: what it reports back is not news
  let filesPanel = null, filesFor = null;
  let gone = new Set();         // the files of the conversation that the page knows to be deleted
  let shownTurn = null;         // the turn the inspector shows
  let fed = { turnId: null, seq: 0, events: [] };   // the live turn's events, for an inspector opened mid-turn
  let retryTimer = null, retryAt = null;

  const title = el("h2", { class: "chat-title" });
  const titleBox = el("input", { type: "text", class: "chat-title-in", "aria-label": "Title", maxlength: "200", hidden: true });
  const taint = el("span", { class: "chips" });
  /* The controls of the head are made once and only relabelled: the head is drawn on every frame of a
     streaming turn, and a button that is replaced between pointer down and up gets no click and drops the
     keyboard focus. */
  const sideButtons = SIDE_BUTTONS.map(([kind, label]) => ({
    kind, node: button(label, () => (side === kind ? closeSide() : openSide(kind)), { class: "btn btn-mini", "aria-pressed": "false" }),
  }));
  const renameButton = button("Rename", () => (renaming ? rename() : startRename()), { class: "btn btn-mini" });
  const cancelButton = button("Cancel", () => { renaming = false; drawHead(); }, { class: "btn btn-mini", hidden: true });
  const deleteButton = button("Delete", () => remove(), { class: "btn btn-mini neg" });
  const tools = el("div", { class: "chat-tools", hidden: true }, sideButtons.map((b) => b.node), renameButton, cancelButton, deleteButton);
  const head = el("div", { class: "chat-head" }, el("div", { class: "chat-head-l" }, title, titleBox, taint), tools);
  const transcript = createTranscript({
    approve: (turnId, approvalId, decision) =>
      api.post("/api/v1/turns/" + api.seg(turnId) + "/approvals/" + api.seg(approvalId), { decision }),
    loadResult: (id) => api.get("/api/v1/tool-calls/" + api.seg(id)),
    saveAnswer: (messageId, name) =>
      api.post("/api/v1/conversations/" + api.seg(conversation.id) + "/artifacts", { message_id: messageId, name }),
    showInMap: (turnId, runId) => openSide("map", { turnId, runId }),
    filesChanged: () => filesChanged(),
    api,
  });
  const scroller = el("div", { class: "chat-scroll", tabindex: "0", role: "log", "aria-label": "Conversation" }, transcript.node);
  const sideTitle = el("h3", { class: "chat-side-t" });
  const sideNote = el("p", { class: "note err", role: "alert", hidden: true });
  const sideBody = el("div", { class: "chat-side-b" });
  /* From 1180 px the panel can take the transcript's place, as it always does below (css/v2.css). */
  let wide = false;
  const wideButton = button("Enlarge", () => { wide = !wide; drawSide(); }, { class: "btn btn-mini chat-side-wide", "aria-pressed": "false" });
  const sidePanel = el("aside", { class: "chat-side", hidden: true, "aria-label": "Panel" },
    el("div", { class: "chat-side-h" }, sideTitle, wideButton, button("Close", () => closeSide(), { class: "btn btn-mini" })), sideNote, sideBody);
  const body = el("div", { class: "chat-body" }, scroller, sidePanel);
  /* A conversation that could not be read: why, and the way to read it again. */
  const retryButton = button("Try again", () => loadConversation(cid, { keep: !!conversation }), { class: "btn" });
  const retryWords = el("p", { class: "note err", role: "alert" });
  const retryBox = el("div", { class: "toolbar chat-retry", hidden: true }, retryWords, retryButton);
  const composer = createComposer({
    onSend: send, onStop: stop, onConfig: configure,
    ensureConversation, onFiles: () => { if (conversation) fileHeld = conversation.id; filesChanged(); },
    // what the conversation already holds, for `From this conversation`: nothing before it exists
    listFiles: async () => {
      if (!conversation) return [];
      const res = await api.get("/api/v1/conversations/" + api.seg(conversation.id) + "/files");
      return (res && res.files) || [];
    },
    onTeams: () => host.refreshCatalogue(), load,
  });
  const node = el("div", { class: "chat" }, head, retryBox, body, composer.node);

  const catalogue = () => host.store.get().catalogue;
  /* The address names a conversation this page does not hold (it is being read, or could not be): what is held
     of a configuration is another conversation's, so nothing may be sent, stored or changed. */
  const absent = () => !!cid && !conversation;
  /* The mode and the model that are held are not to be changed or sent with now: a conversation is being read,
     a change of it is being saved, or it is being made with the configuration it was asked for with. */
  const settled = () => !loading && !absent() && !making();
  /* Links are written out as text as soon as the page holds data that a tool returned: in the taint of the
     conversation, or in any run it shows, a worker's included; and so when a turn was sent with a classed
     file or wrote one. The conversation's taint alone would be late: it changes when the root run's batch is
     over, and a worker writes its messages before that. */
  const tainted = () => !!(conversation && conversation.taint && conversation.taint.length) || turns.some((t) => holdsToolData(t, lives[t.id] || null));

  /* ---------- drawing ---------- */

  function drawHead() {
    const left = !renaming && (holdsFocus(titleBox) || holdsFocus(cancelButton));
    setText(title, conversation ? conversation.title || "New chat" : loading ? "Loading…" : notRead ? "Not loaded" : "New chat");
    setHidden(title, renaming);
    setHidden(titleBox, !renaming);
    const classes = (conversation && conversation.taint) || [];
    fill(taint, classes.map((c) => {
      const node = chip("holds " + (c === "confidential" ? "local-only" : c), Object.hasOwn(TAINT_CHIP, c) ? TAINT_CHIP[c] : "");
      node.title = classText(c) + ". Links in this conversation are written out as text.";
      return node;
    }));
    setHidden(tools, !conversation);
    for (const b of sideButtons) {
      setClass(b.node, side === b.kind ? "btn btn-mini is-on" : "btn btn-mini");
      setAttr(b.node, "aria-pressed", String(side === b.kind));
    }
    setText(renameButton, renaming ? "Save" : "Rename");
    setHidden(cancelButton, !renaming);
    setText(deleteButton, confirming ? "Really delete?" : "Delete");
    setAttr(deleteButton, "title", activeTurn ? "The running turn is stopped first." : null);
    // the title box and Cancel are gone: the keyboard goes on at the button that opened them
    if (left && conversation) renameButton.focus();
  }

  function drawBanner() {
    const last = turns[turns.length - 1];
    const fb = last ? fallbackOf(last) : null;
    const live = last ? lives[last.id] : null;
    const noticed = live && live.notices.some((n) => n.code === "frontier_fallback");
    host.setBanner(fb ? fallbackText(fb) : noticed ? fallbackText({}) : null);
  }

  function drawSide() {
    setHidden(sidePanel, !side);
    setClass(body, !side ? "chat-body" : wide ? "chat-body has-side is-wide" : "chat-body has-side");
    setText(wideButton, wide ? "Beside the chat" : "Enlarge");
    setAttr(wideButton, "aria-pressed", String(wide));
    setText(sideTitle, side ? SIDE_TITLE[side] : "");
    setText(sideNote, sideError);
    setHidden(sideNote, !sideError);
    const want = side === "files" ? (filesPanel && filesFor === cid ? filesPanel.node : null) : side && inspector ? inspector.node : null;
    if (sideBody.firstChild !== want || sideBody.childNodes.length > 1) fill(sideBody, want);
  }

  /* The composer is not shown for a conversation that could not be read: its model is not known. */
  function drawRetry() {
    const inComposer = !!notRead && absent() && holdsFocus(composer.node), inBox = !notRead && holdsFocus(retryButton);
    setText(retryWords, notRead);
    setHidden(retryBox, !notRead);
    setDisabled(retryButton, loading);
    setHidden(transcript.node, !!notRead && absent());
    setHidden(composer.node, !!notRead && absent());
    if (inComposer) retryButton.focus();
    if (inBox) composer.focus();
  }

  function draw() {
    framed = false;
    const stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < NEAR_BOTTOM;
    transcript.render(turns, { tainted: tainted(), lives });
    if (stick) scroller.scrollTop = scroller.scrollHeight;
    drawHead();
    drawBanner();
    drawSide();
    composer.set({ catalogue: catalogue(), config, fresh: isFresh(), running: !!activeTurn, stopping, locked: !settled(), error });
    drawRetry();
  }

  /* streamed events arrive many per frame: draw once per frame */
  function schedule() {
    if (framed) return;
    framed = true;
    frame(draw);
  }

  /* ---------- the panels beside the transcript ---------- */

  const turnList = () => turns.map((t) => ({ id: t.id, status: t.status }));

  function ensureInspector() {
    if (!inspectorReady) {
      inspectorReady = (async () => {
        const m = await load("./inspector.js");
        inspector = m.createInspector({ api, onSelectRun: selectRun, onChange: inspectorChanged });
        inspector.setTurns(turnList());
        // an inspector opened in the middle of a turn gets what the stream has said so far
        if (fed.turnId) {
          for (const e of fed.events) inspector.feed(fed.turnId, e);
          // and is told once more how the turns stand: a stream that was lost before its turn's end is not the turn
          inspector.setTurns(turnList());
        }
        return inspector;
      })();
      inspectorReady.catch(() => { inspectorReady = null; });
    }
    return inspectorReady;
  }

  async function ensureFiles() {
    const m = await load("./files.js");
    if (!conversation) return;
    if (!filesPanel || filesFor !== conversation.id) {
      filesFor = conversation.id;
      const mine = conversation.id;
      filesPanel = m.createFilesPanel({
        api, conversationId: mine, tainted: () => tainted(), running: () => !!activeTurn,
        // what the server lists: a card and a chip of a file that is gone say so, and offer it no longer
        onFiles: (files) => { if (cid === mine) { transcript.files(files); composer.files(files); filesGone(files); } },
        // a file of the list goes with the next message
        onAttach: (file) => (cid === mine ? composer.attachFile(file) : { ok: false, message: "another conversation is open" }),
      });
    }
    filesPanel.refresh();
  }

  /* A file that was deleted took its text out of the stored results that quoted it, and the messages it was
     sent with say so: the page does not go on showing either, and reads the conversation again. */
  function filesGone(files) {
    const lost = files.filter((f) => f.state === "deleted" && !gone.has(f.id));
    if (!lost.length) return;
    gone = new Set([...gone, ...lost.map((f) => f.id)]);
    readAgain.wrote();
    catchUp();
  }

  /* the files of the conversation changed, or what may be done with them did */
  function filesChanged() {
    if (filesPanel && filesFor === cid) filesPanel.refresh();
  }

  /* The address says which panel is open and on which turn. The page already shows that, so the route is
     written without telling the router: an answer to `hashchange` shows the route again and puts the keyboard
     on the view, away from the message box, the turn picker or the tab the reader is on. */
  function syncHash() {
    if (!conversation) return;
    const p = PANELS.includes(side) ? side : null;
    navigate({ view: "chat", id: conversation.id, query: { p, t: p ? shownTurn : null } }, { replace: true, quiet: true });
  }

  async function openSide(kind, { turnId = null, runId = null, quiet = false } = {}) {
    if (!conversation || !Object.hasOwn(SIDE_TITLE, kind)) return;
    const mine = generation;
    side = kind;
    sideError = "";
    drawHead();
    drawSide();
    try {
      if (kind === "files") await ensureFiles();
      else {
        const view = await ensureInspector();
        if (mine !== generation || side !== kind) return;
        const wanted = turnId && turns.some((t) => t.id === turnId) ? turnId : shownTurn && turns.some((t) => t.id === shownTurn) ? shownTurn : turns.length ? turns[turns.length - 1].id : null;
        // in the page before it is opened: the timeline is drawn as wide as the panel, which a node outside the page cannot say
        drawSide();
        drive(() => {
          view.open(kind);
          if (wanted) { shownTurn = wanted; view.show(wanted); }
          if (runId) view.select(runId);
        });
      }
    } catch {
      if (mine !== generation || side !== kind) return;
      sideError = "This panel could not be loaded.";
    }
    if (mine !== generation || side !== kind) return;
    drawSide();
    if (!quiet) syncHash();
  }

  function closeSide({ quiet = false } = {}) {
    if (!side) return;
    const from = holdsFocus(sidePanel) ? side : null;
    if (PANELS.includes(side) && inspector) drive(() => inspector.close());
    side = null;
    sideError = "";
    drawHead();
    drawSide();
    if (from) sideButton(from).focus();
    if (!quiet) syncHash();
  }

  /* the panel closed under the keyboard: it goes on at the button that opens that panel */
  const sideButton = (kind) => sideButtons.find((b) => b.kind === kind).node;

  function drive(fn) {
    driving = true;
    try { fn(); } finally { driving = false; }
  }

  /* The reader changed the tab or the turn inside the inspector, or closed it there: the head and the
     address follow. (An inspector that reports nothing is driven from the head's buttons alone.) */
  function inspectorChanged(now) {
    if (driving || !now || !PANELS.includes(side)) return;
    const from = now.open === false && holdsFocus(sidePanel) ? side : null;
    if (now.open === false) side = null;
    else {
      if (PANELS.includes(now.tab)) side = now.tab;
      if (typeof now.turn === "string" && turns.some((t) => t.id === now.turn)) shownTurn = now.turn;
    }
    drawHead();
    drawSide();
    if (from) sideButton(from).focus();
    syncHash();
  }

  /* Below 1180 px, and when it is enlarged, the open panel stands in place of the transcript (css/v2.css), which then has no box. */
  const covered = () => !!side && scroller.offsetParent === null;

  /* The map chose a run: bring its part of the transcript into view. Where the panel covers the transcript
     there is nothing to bring into view: choosing a run there only chooses it (the tree is the whole map at
     that width, and the detail pane shows the run), and `Show in the transcript` (`show`) leaves the panel
     and goes to the run. */
  function selectRun(runId, { show = false } = {}) {
    const target = transcript.runNode(runId);
    if (!target) return;
    const leave = covered();
    if (leave && !show) return;
    if (leave) closeSide();
    for (let n = target; n && n !== transcript.node; n = n.parentNode) if (n.tagName === "DETAILS") n.open = true;
    target.scrollIntoView({ block: "nearest" });
    // the control that was pressed went with the panel: the keyboard goes on in the transcript
    if (leave) scroller.focus({ preventScroll: true });
  }

  /* #/c/<id>?p=map&t=<turn>: the panel and the turn the address names */
  function applyQuery(query) {
    if (!conversation) return;
    const p = query && PANELS.includes(query.p) ? query.p : null;
    const t = query && typeof query.t === "string" ? query.t : null;
    if (p && (side !== p || (t && t !== shownTurn))) openSide(p, { turnId: t, quiet: true });
    else if (!p && PANELS.includes(side)) closeSide({ quiet: true });
  }

  function feedInspector(e) {
    if (fed.turnId !== e.turn_id) fed = { turnId: e.turn_id, seq: 0, events: [] };
    // a stream that is followed again starts from its first event: the graph gets each event once
    if (typeof e.seq === "number") {
      if (e.seq <= fed.seq) return;
      fed.seq = e.seq;
    }
    fed.events.push(e);
    // The panels follow the live turn (the inspector switches to it at its first event), and so does what
    // this view holds: a closed inspector reports nothing, and the next press of Map opens on this turn.
    if (e.type === "turn.started") shownTurn = e.turn_id;
    if (inspector) inspector.feed(e.turn_id, e);
  }

  /* ---------- the stream ---------- */

  function closeStream() {
    if (stream) { stream.close(); stream = null; }
    if (ticker != null) { clearInterval(ticker); ticker = null; }
    activeTurn = null;
    stopping = false;
  }

  function follow(turnId) {
    closeStream();
    activeTurn = turnId;
    const mine = generation;
    stream = openTurnStream(turnId, {
      after: 0,
      onEvent: (e) => { if (mine === generation) onEvent(e); },
      onState: (s) => { if (mine === generation) host.setConnection(s === "done" ? "idle" : s); },
      onEnded: () => { if (mine === generation) { closeStream(); host.setConnection("idle"); loadConversation(cid, { keep: true }); } },
    }, deps);
    ticker = setInterval(() => { transcript.tick(now()); if (inspector && PANELS.includes(side)) inspector.tick(now()); }, 1000);
    filesChanged();
  }

  function onEvent(e) {
    const i = turns.findIndex((t) => t.id === e.turn_id);
    if (e.type === "turn.started") {
      // the placeholder (what was sent, or the server's snapshot of a running turn) gives way to the stream
      const fresh = newTurn(e);
      const old = i >= 0 ? turns[i] : null;
      const turn = old && old.user ? { ...fresh, user: old.user } : fresh;
      turns = i >= 0 ? turns.map((t, j) => (j === i ? turn : t)) : [...turns, turn];
    } else if (i >= 0) {
      const next = reduce(turns[i], e);
      if (next !== turns[i]) turns = turns.map((t, j) => (j === i ? next : t));
    }
    lives = { ...lives, [e.turn_id]: reduceLive(lives[e.turn_id] || newLive(), e) };
    feedInspector(e);
    if ((e.type === "taint.changed" || e.type === "turn.completed") && conversation && Array.isArray(e.taint)) {
      conversation = { ...conversation, taint: e.taint };
    }
    if (e.type === "turn.completed") {
      closeStream();
      host.setConnection("idle");
      host.sidebar.refresh();
      host.refreshCatalogue();
      catchUp();
      if (inspector) inspector.setTurns(turnList());
      filesChanged();
    }
    schedule();
  }

  /* The conversation that is open, read again without closing it: its title (the server writes it from the
     first message), its taint, its configuration, and its turns. The page has its own turns from their
     streams; a turn that was added elsewhere (a second tab, a phone) and a result that was removed with its
     file it can only learn here. `mergeTurns` keeps every part that did not change, so nothing the reader
     opened, selected or typed is drawn anew. */
  const readAgain = latest((id, mine) => (mine === generation && cid === id ? api.get("/api/v1/conversations/" + api.seg(id)) : null), (res, id, mine) => {
    if (mine !== generation || cid !== id || !conversation || !res || !res.conversation) return;
    // a taint only grows: what the stream already said is never taken back by an older answer
    const taintNow = [...new Set([...(conversation.taint || []), ...(res.conversation.taint || [])])].sort();
    const got = configOf(res.conversation);
    conversation = { ...conversation, title: res.conversation.title, taint: taintNow, updated: res.conversation.updated,
      mode: got.mode, model: got.model, options: got.options };
    // a change of the configuration that is on its way says itself what came of it
    if (!loading && JSON.stringify(got) !== JSON.stringify(config)) config = got;
    if (Array.isArray(res.turns)) {
      const merged = mergeTurns(turns, res.turns, activeTurn);
      if (merged !== turns) { turns = merged; if (inspector) inspector.setTurns(turnList()); }
    }
    // a turn that was started elsewhere is followed like one of this page
    const running = res.active_turn && !activeTurn ? turns.find((t) => t.id === res.active_turn && t.status === "running") : null;
    if (running) follow(running.id);
    schedule();
  });
  async function catchUp() {
    if (!conversation || loading) return;
    try { await readAgain(cid, generation); } catch { /* the next read shows it */ }
  }
  /* The list is read every half minute, when the tab is looked at again, and when the open conversation is
     pressed in it. Its row says that the conversation went on without this page. */
  host.sidebar.watch((row) => {
    if (!conversation || row.id !== conversation.id || loading) return;
    if (row.updated > (conversation.updated || 0) || (row.running && !activeTurn)) catchUp();
  });

  /* `got`, a conversation as the server sent it, with the title that was saved here after it was asked for */
  const withTitle = (got, asked) => (asked !== renames && conversation && conversation.id === got.id ? { ...got, title: conversation.title } : got);

  /* ---------- loading ---------- */

  async function loadConversation(id, { keep = false } = {}) {
    const mine = ++generation;
    closeStream();
    if (cid !== id) notRead = "";
    cid = id;
    error = "";
    host.sidebar.setActive(id);
    if (!keep) {
      // read again (the stream was lost, the reader came back), it is the same conversation: the title that is
      // being typed stays, as the message does
      renaming = false;
      confirming = false;
      gone = new Set();
      // another conversation: its panel, its files and what was attached for the one before are not this one's
      if (side) { if (PANELS.includes(side) && inspector) drive(() => inspector.close()); side = null; sideError = ""; }
      shownTurn = null;
      fed = { turnId: null, seq: 0, events: [] };
      if (inspector) inspector.setTurns([]);
      composer.clear();
    }
    if (!id) {
      conversation = null;
      turns = [];
      lives = {};
      startDraft();
      loading = false;
      host.setConnection("idle");
      draw();
      composer.focus();
      return;
    }
    if (!keep) { conversation = null; turns = []; lives = {}; }
    loading = true;
    draw();
    let res = null;
    const asked = renames;
    try {
      res = await api.get("/api/v1/conversations/" + api.seg(id));
    } catch (e) {
      if (mine !== generation) return;
      loading = false;
      if (e && e.status === 404) { host.sidebar.remove(id); navigate({ view: "chat", id: null }, { replace: true }); return; }
      notRead = "This conversation could not be read: " + (e && e.message ? e.message : "the request failed") + ".";
      draw();
      return;
    }
    if (mine !== generation) return;
    loading = false;
    notRead = "";
    conversation = withTitle(res.conversation, asked);
    turns = res.turns || [];
    lives = {};
    config = configOf(conversation);
    if (inspector) inspector.setTurns(turnList());
    draw();
    scroller.scrollTop = scroller.scrollHeight;
    if (res.active_turn) follow(res.active_turn);
    else host.setConnection("idle");
    draw();
    filesChanged();
  }

  /* ---------- actions ---------- */

  /* What this view holds (`conversation`, `config`, `turns`, `error`, `loading`) is of the conversation that is
     open, and every request here is answered later, when another one may be. So each action takes `here()`
     before its first await and asks it after every one: false means that the answer belongs to a conversation
     that is no longer shown, and nothing of it may be written into the one that is. (`generation` counts the
     loads; a load of the same conversation, after a turn's end, is another generation too.) */
  function here() {
    const mine = generation, id = cid;
    return () => mine === generation && cid === id;
  }

  /* a chat whose first message has not been sent, whether or not a file has already made its conversation */
  const isFresh = () => (conversation ? !turns.length : cid === null);

  const configOf = (c) => ({ mode: c.mode, model: c.model, options: { web: true, servers: [], ...(c.options || {}) } });

  function startDraft() {
    chosen = false;
    config = draftConfig(catalogue());
    const wanted = ((catalogue() || {}).defaults || {}).model;
    standIn = config.mode === "single" && config.model !== wanted ? config.model : null;
  }

  async function configure(change) {
    // a control that was used in the moment it was locked shows again what is held
    if (!settled()) { draw(); return; }
    if ("model" in change || "mode" in change) standIn = null;
    const next = { ...config, ...change };
    if (!conversation) { config = next; chosen = true; error = ""; draw(); return; }
    const before = config, id = conversation.id, still = here(), asked = renames;
    config = next;
    loading = true;
    draw();
    try {
      const res = await api.patch("/api/v1/conversations/" + api.seg(id), change);
      const saved = res.conversation || res;
      // the list is of every conversation: the row of the one that was changed says so, whichever is open
      host.sidebar.patch(id, { mode: saved.mode, model: saved.model });
      if (!still()) return;
      readAgain.wrote();
      conversation = withTitle(saved, asked);
      config = configOf(conversation);
      error = "";
    } catch (e) {
      if (!still()) return;
      config = before;
      error = e && e.message ? e.message : "the change was refused";
    }
    loading = false;
    draw();
  }

  /* A conversation this page made for a first message that never became a turn is taken back, so that no
     empty "New chat" stays in the list. True when it is gone. A conversation that holds a file stays. */
  async function discard(made) {
    if (fileHeld === made.id) return false;
    try { await api.del("/api/v1/conversations/" + api.seg(made.id)); } catch { return false; }
    host.sidebar.remove(made.id);
    return true;
  }

  /* The conversation of a chat that did not exist yet, made by its first message or its first attachment. The
     request says which model it is for, so the configuration is locked until it has answered (`settled`): a
     model that was chosen meanwhile would be on the page only, and the message would go to the other one. */
  let creating = null;          // {mine, made}: the load it is for, and the promise of the conversation
  const making = () => !!creating && creating.mine === generation;
  function create(mine) {
    if (creating && creating.mine === mine) return creating.made;
    const job = { mine, made: null };
    creating = job;
    job.made = make(mine).finally(() => { if (creating === job) creating = null; if (mine === generation) draw(); });
    draw();
    return job.made;
  }
  async function make(mine) {
    const res = await api.post("/api/v1/conversations", { mode: config.mode, model: config.model, options: config.options });
    const made = res.conversation || res;
    if (mine !== generation) { discard(made); return null; }
    conversation = made;
    config = configOf(made);
    cid = conversation.id;
    host.sidebar.setActive(cid);
    // quiet: the page shows it already, and a `hashchange` would take the keyboard from the message
    navigate({ view: "chat", id: cid }, { replace: true, quiet: true });
    return made;
  }

  /* What the composer asks before it stores a file: the id of the conversation, made now when there is none. */
  async function ensureConversation() {
    if (conversation) return conversation.id;
    if (absent()) throw new Error("this conversation could not be read");
    const made = await create(generation);
    if (!made) throw new Error("another conversation was opened meanwhile");
    host.sidebar.refresh();
    return made.id;
  }

  async function send(text, extra = {}) {
    // the mode and the model that are held may not be the ones a message would run with: the text stays
    if (!settled()) return false;
    error = "";
    const mine = generation;
    const attachments = Array.isArray(extra.attachments) ? extra.attachments : [];
    const swarm = extra.swarm || null;
    let made = null;            // the conversation this send created, until its first turn has started
    try {
      if (!conversation) {
        made = await create(mine);
        if (!made) return false;
      }
      // the turn belongs to the conversation that is open now, whatever is open when the server has answered
      const sentTo = conversation.id;
      const payload = JSON.stringify([text, attachments, swarm]);
      if (!lastAttempt || lastAttempt.payload !== payload || lastAttempt.cid !== sentTo) lastAttempt = { payload, cid: sentTo, clientId: newClientId() };
      const attempt = lastAttempt;
      const request = { text, client_id: attempt.clientId };
      if (attachments.length) request.attachments = attachments;
      if (swarm) request.swarm = swarm;
      const sentWith = composer.attachments().filter((f) => attachments.includes(f.id)).map((f) => ({
        file_id: f.id, name: f.name, version: f.version ?? null, chars: f.chars ?? null, lines: f.lines ?? null,
        classes: Array.isArray(f.classes) ? f.classes : [], inline: null,
      }));
      const res = await api.post("/api/v1/conversations/" + api.seg(sentTo) + "/turns", request);
      made = null;
      if (lastAttempt === attempt) lastAttempt = null;   // the turn did start
      // Sent, whatever is shown by now. A page that was left meanwhile, or shows another conversation, adds
      // nothing: the turn is there when the conversation is read.
      if (mine !== generation || !conversation || conversation.id !== sentTo) return true;
      if (!turns.some((t) => t.id === res.turn_id)) {
        turns = [...turns, {
          id: res.turn_id, status: "running", reason: null, mode: swarm ? "swarm" : config.mode, model: config.model, usage: zeroUsage(),
          cost_usd: null, cost_known: true, fallback: false, started: now(), ended: null,
          user: { id: null, text, attachments: sentWith }, runs: [], trace_id: null, swarm, swarms: [], notices: [], hits: [],
        }];
      }
      if (inspector) inspector.setTurns(turnList());
      follow(res.turn_id);
      draw();
      scroller.scrollTop = scroller.scrollHeight;
      host.sidebar.refresh();
      if (turns.length === 1) catchUp();
      return true;
    } catch (e) {
      // the server refused the first message of a chat (too many turns in a minute, say): the page is the
      // draft again, with the text still in the box. An answer that never came says nothing about the turn.
      const refused = e && e.status >= 400 && e.status < 500;
      if (made && refused && await discard(made)) {
        if (lastAttempt && lastAttempt.cid === made.id) lastAttempt = null;
        if (mine === generation && conversation && conversation.id === made.id) {
          conversation = null;
          cid = null;
          host.sidebar.setActive(null);
          navigate({ view: "chat", id: null }, { replace: true, quiet: true });
        }
      }
      if (mine !== generation) return refused ? false : null;   // another conversation is open: this is not its error
      error = e && e.message ? e.message : "the message was not sent";
      draw();
      return refused ? false : null;           // null: no answer that says so, and the turn may have started
    }
  }

  async function stop() {
    if (!activeTurn || stopping) return;
    const turn = activeTurn, still = here();
    stopping = true;
    draw();
    try { await api.post("/api/v1/turns/" + api.seg(turn) + "/stop", {}); } catch (e) {
      if (!still() || activeTurn !== turn) return;
      stopping = false;
      error = e && e.message ? e.message : "the stop request did not arrive";
      draw();
    }
  }

  function startRename() {
    renaming = true;
    confirming = false;
    titleBox.value = conversation.title || "";
    drawHead();
    titleBox.focus();
  }

  async function rename() {
    const value = titleBox.value.trim();
    renaming = false;
    if (!value || value === conversation.title) { drawHead(); return; }
    // a title is the conversation's whatever was loaded since: the answer is this view's while that one is shown
    const id = conversation.id, still = () => cid === id && !!conversation && conversation.id === id;
    try {
      const res = await api.patch("/api/v1/conversations/" + api.seg(id), { title: value });
      const saved = (res.conversation || res).title ?? value;
      host.sidebar.patch(id, { title: saved });      // the row of the conversation that was renamed
      if (!still()) return;
      renames++;
      readAgain.wrote();
      conversation = { ...conversation, title: saved };
      error = "";
    } catch (e) {
      if (!still()) return;
      error = e && e.message ? e.message : "the title was not saved";
    }
    draw();
  }

  async function remove() {
    if (!confirming) { confirming = true; drawHead(); return; }
    const id = conversation.id, still = here();
    try {
      await api.del("/api/v1/conversations/" + api.seg(id));
    } catch (e) {
      if (!still()) return;
      confirming = false;
      error = e && e.message ? e.message : "the conversation was not deleted";
      draw();
      return;
    }
    host.sidebar.remove(id);
    if (cid === id) { cid = "deleted"; navigate({ view: "chat", id: null }, { replace: true }); loadConversation(null); }
  }

  on(titleBox, "keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); rename(); }
    else if (e.key === "Escape") { renaming = false; drawHead(); }
  });

  /* A model that is down is tried again when its breaker's time has passed (7.3): the catalogue is read again
     then, so that its option is no longer disabled. */
  function armRetry() {
    const waits = (((catalogue() || {}).models) || []).map((m) => (m.health ? m.health.retry_in_s : null)).filter((s) => typeof s === "number" && s > 0);
    const shortest = waits.length ? Math.min(...waits) : null;
    if (shortest === retryAt && retryTimer != null) return;
    if (retryTimer != null) { clearTimeout(retryTimer); retryTimer = null; }
    retryAt = shortest;
    if (shortest == null) return;
    retryTimer = later(() => { retryTimer = null; retryAt = null; host.refreshCatalogue(); }, (Math.min(shortest, 3600) + 1) * 1000);
    if (retryTimer && typeof retryTimer.unref === "function") retryTimer.unref();
  }

  /* A new chat that was drawn before the catalogue arrived gets its defaults now, and one that was given a
     stand-in for a default that was off gets the default when it is back. */
  function settleDraft() {
    if (cid !== null || conversation || making()) return;
    if (!config || !config.model) startDraft();
    else if (standIn !== null && config.model === standIn) {
      // the default is back before anything was sent: the page takes back the choice it made itself
      const wanted = ((catalogue() || {}).defaults || {}).model;
      if (pickModel(catalogue(), config.mode, wanted) === wanted) { config = { ...config, model: wanted }; standIn = null; }
    }
  }

  host.store.subscribe(() => {
    settleDraft();
    composer.set({ catalogue: catalogue(), config, fresh: isFresh() });
    armRetry();
  });

  return {
    node,
    /* show conversation `id`, or a new chat for null; a no-op when it is the one already open. `query` is the
       hash query of the route: {p: "map" | "time" | null, t: turn id | null} */
    open(id, query = null) {
      if (id === cid && (id === null ? !conversation && config : conversation || loading)) {
        host.sidebar.setActive(id);
        if (query) applyQuery(query);
        if (id !== null) catchUp();
        return Promise.resolve();
      }
      // Back from a page that took this one's place (an admin page): what was attached, the team, and the
      // text are of the conversation that was open, and stay when it is that one.
      const back = cid === undefined && left !== undefined && left === id;
      left = undefined;
      if (back && id === null && config) {
        cid = null;
        if (!chosen) startDraft();
        settleDraft();
        host.sidebar.setActive(null);
        host.setConnection("idle");
        draw();
        composer.focus();
        return Promise.resolve();
      }
      return loadConversation(id, { keep: back && !!conversation && conversation.id === id }).then(() => { if (query && cid === id) applyQuery(query); });
    },
    /* the view is leaving the page: stop following, the turn itself runs on */
    close() {
      generation++;
      closeStream();
      if (cid !== undefined) left = cid;
      cid = undefined;
      loading = false;
      host.setBanner(null);
      if (retryTimer != null) { clearTimeout(retryTimer); retryTimer = null; retryAt = null; }
    },
    isRunning: () => !!activeTurn,
  };
}
