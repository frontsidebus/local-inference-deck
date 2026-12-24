/* One conversation: its head (title, what data it holds), the transcript and the composer.

   A turn runs on the server, not in this page. Sending a message answers with a turn id; the page then
   follows that turn's event stream from the first event and builds the turn with the reducer. Opening a
   conversation whose turn is still running does the same, so a reload mid-answer loses nothing, and what a
   stream leaves on the page is what a reload shows. */

import * as api from "../api.js";
import { button, chip, el, fill, on, setHidden, setText } from "../dom.js";
import { fallbackOf, holdsToolData, newLive, newTurn, reduce, reduceLive, zeroUsage } from "../reduce.js";
import { openTurnStream } from "../sse.js";
import { draftConfig, navigate } from "../state.js";
import { classText, fallbackText } from "../words.js";
import { createComposer } from "./composer.js";
import { createTranscript } from "./transcript.js";

const NEAR_BOTTOM = 80;

/* host: {store, sidebar, setConnection(state), setBanner(text), refreshCatalogue()}; deps: test seams of sse.js */
export function createChat(host, deps = {}) {
  const frame = deps.requestFrame || ((fn) => requestAnimationFrame(fn));
  const newClientId = deps.clientId || (() => crypto.randomUUID());
  const now = deps.now || (() => Date.now() / 1000);

  let cid = null;               // the open conversation, or null for a chat that does not exist yet
  let conversation = null;
  let turns = [];
  let lives = {};
  let config = null;
  let activeTurn = null;
  let stream = null;
  let stopping = false;
  let error = "";
  let loading = false;
  let generation = 0;
  let framed = false;
  let ticker = null;
  let lastAttempt = null;       // {text, clientId}: a send that failed is retried under the same id
  let renaming = false, confirming = false;

  const title = el("h2", { class: "chat-title" });
  const titleBox = el("input", { type: "text", class: "chat-title-in", "aria-label": "Title", maxlength: "200", hidden: true });
  const taint = el("span", { class: "chips" });
  const tools = el("div", { class: "chat-tools" });
  const head = el("div", { class: "chat-head" }, el("div", { class: "chat-head-l" }, title, titleBox, taint), tools);
  const transcript = createTranscript({
    approve: (turnId, approvalId, decision) =>
      api.post("/api/v1/turns/" + api.seg(turnId) + "/approvals/" + api.seg(approvalId), { decision }),
    loadResult: (id) => api.get("/api/v1/tool-calls/" + api.seg(id)),
  });
  const scroller = el("div", { class: "chat-scroll", tabindex: "0", role: "log", "aria-label": "Conversation" }, transcript.node);
  const composer = createComposer({ onSend: send, onStop: stop, onConfig: configure });
  const node = el("div", { class: "chat" }, head, scroller, composer.node);

  const catalogue = () => host.store.get().catalogue;
  /* Links are written out as text as soon as the page holds data that a tool returned: in the taint of the
     conversation, or in any run it shows, a worker's included. The conversation's taint alone would be late:
     it changes when the root run's batch is over, and a worker writes its messages before that. */
  const tainted = () => !!(conversation && conversation.taint && conversation.taint.length) || turns.some(holdsToolData);

  /* ---------- drawing ---------- */

  function drawHead() {
    setText(title, conversation ? conversation.title || "New chat" : loading ? "Loading…" : "New chat");
    setHidden(title, renaming);
    setHidden(titleBox, !renaming);
    const classes = (conversation && conversation.taint) || [];
    fill(taint, classes.map((c) => {
      const node = chip("holds " + c, "cls-" + c);
      node.title = classText(c) + ". Links in this conversation are written out as text.";
      return node;
    }));
    const running = !!activeTurn;
    fill(tools, conversation ? [
      button(renaming ? "Save" : "Rename", () => (renaming ? rename() : startRename()), { class: "btn btn-mini" }),
      renaming ? button("Cancel", () => { renaming = false; drawHead(); }, { class: "btn btn-mini" }) : null,
      button(confirming ? "Really delete?" : "Delete", () => remove(), { class: "btn btn-mini neg", title: running ? "The running turn is stopped first." : null }),
    ] : []);
  }

  function drawBanner() {
    const last = turns[turns.length - 1];
    const fb = last ? fallbackOf(last) : null;
    const live = last ? lives[last.id] : null;
    const noticed = live && live.notices.some((n) => n.code === "frontier_fallback");
    host.setBanner(fb ? fallbackText(fb) : noticed ? fallbackText({}) : null);
  }

  function draw() {
    framed = false;
    const stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < NEAR_BOTTOM;
    transcript.render(turns, { tainted: tainted(), lives });
    if (stick) scroller.scrollTop = scroller.scrollHeight;
    drawHead();
    drawBanner();
    composer.set({ catalogue: catalogue(), config, running: !!activeTurn, stopping, locked: loading, error });
  }

  /* streamed events arrive many per frame: draw once per frame */
  function schedule() {
    if (framed) return;
    framed = true;
    frame(draw);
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
      onEnded: () => { if (mine === generation) { closeStream(); host.setConnection("idle"); load(cid, { keep: true }); } },
    }, deps);
    ticker = setInterval(() => transcript.tick(now()), 1000);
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
    if ((e.type === "taint.changed" || e.type === "turn.completed") && conversation && Array.isArray(e.taint)) {
      conversation = { ...conversation, taint: e.taint };
    }
    if (e.type === "turn.completed") {
      closeStream();
      host.setConnection("idle");
      host.sidebar.refresh();
      host.refreshCatalogue();
      refreshMeta();
    }
    schedule();
  }

  /* The title (the server writes it from the first message), the taint and the time, without the turns:
     those the page already has from the stream. */
  async function refreshMeta() {
    const id = cid, mine = generation;
    if (!conversation) return;
    try {
      const res = await api.get("/api/v1/conversations/" + api.seg(id));
      if (mine !== generation || cid !== id || !res || !res.conversation) return;
      // a taint only grows: what the stream already said is never taken back by an older answer
      const taintNow = [...new Set([...(conversation.taint || []), ...(res.conversation.taint || [])])].sort();
      conversation = { ...conversation, title: res.conversation.title, taint: taintNow, updated: res.conversation.updated };
      schedule();
    } catch { /* the next load shows it */ }
  }

  /* ---------- loading ---------- */

  async function load(id, { keep = false } = {}) {
    const mine = ++generation;
    closeStream();
    cid = id;
    error = "";
    renaming = false;
    confirming = false;
    host.sidebar.setActive(id);
    if (!id) {
      conversation = null;
      turns = [];
      lives = {};
      config = draftConfig(catalogue());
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
    try {
      res = await api.get("/api/v1/conversations/" + api.seg(id));
    } catch (e) {
      if (mine !== generation) return;
      loading = false;
      if (e && e.status === 404) { host.sidebar.remove(id); navigate({ view: "chat", id: null }, { replace: true }); return; }
      error = e && e.message ? e.message : "could not load the conversation";
      draw();
      return;
    }
    if (mine !== generation) return;
    loading = false;
    conversation = res.conversation;
    turns = res.turns || [];
    lives = {};
    config = { mode: conversation.mode, model: conversation.model, options: { web: true, servers: [], ...(conversation.options || {}) } };
    draw();
    scroller.scrollTop = scroller.scrollHeight;
    if (res.active_turn) follow(res.active_turn);
    else host.setConnection("idle");
    draw();
  }

  /* ---------- actions ---------- */

  async function configure(change) {
    const next = { ...config, ...change };
    if (!conversation) { config = next; error = ""; draw(); return; }
    const before = config;
    config = next;
    loading = true;
    draw();
    try {
      conversation = await api.patch("/api/v1/conversations/" + api.seg(conversation.id), change);
      conversation = conversation.conversation || conversation;
      config = { mode: conversation.mode, model: conversation.model, options: { web: true, servers: [], ...(conversation.options || {}) } };
      error = "";
      host.sidebar.patch(conversation.id, { mode: conversation.mode, model: conversation.model });
    } catch (e) {
      config = before;
      error = e && e.message ? e.message : "the change was refused";
    }
    loading = false;
    draw();
  }

  /* A conversation this page made for a first message that never became a turn is taken back, so that no
     empty "New chat" stays in the list. True when it is gone. */
  async function discard(made) {
    try { await api.del("/api/v1/conversations/" + api.seg(made.id)); } catch { return false; }
    host.sidebar.remove(made.id);
    return true;
  }

  async function send(text) {
    error = "";
    const mine = generation;
    let made = null;            // the conversation this send created, until its first turn has started
    try {
      if (!conversation) {
        const res = await api.post("/api/v1/conversations", { mode: config.mode, model: config.model, options: config.options });
        made = res.conversation || res;
        if (mine !== generation) { discard(made); return false; }
        conversation = made;
        cid = conversation.id;
        host.sidebar.setActive(cid);
        navigate({ view: "chat", id: cid }, { replace: true });
      }
      // the turn belongs to the conversation that is open now, whatever is open when the server has answered
      const sentTo = conversation.id;
      if (!lastAttempt || lastAttempt.text !== text || lastAttempt.cid !== sentTo) lastAttempt = { text, cid: sentTo, clientId: newClientId() };
      const attempt = lastAttempt;
      const res = await api.post("/api/v1/conversations/" + api.seg(sentTo) + "/turns", { text, client_id: attempt.clientId });
      made = null;
      if (lastAttempt === attempt) lastAttempt = null;   // the turn did start
      if (mine !== generation || !conversation || conversation.id !== sentTo) return false;
      if (!turns.some((t) => t.id === res.turn_id)) {
        turns = [...turns, {
          id: res.turn_id, status: "running", reason: null, mode: config.mode, model: config.model, usage: zeroUsage(),
          cost_usd: null, cost_known: true, fallback: false, started: now(), ended: null, user: { id: null, text }, runs: [],
        }];
      }
      follow(res.turn_id);
      draw();
      scroller.scrollTop = scroller.scrollHeight;
      host.sidebar.refresh();
      if (turns.length === 1) refreshMeta();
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
          navigate({ view: "chat", id: null }, { replace: true });
        }
      }
      if (mine !== generation) return false;   // another conversation is open: this is not its error
      error = e && e.message ? e.message : "the message was not sent";
      draw();
      return false;
    }
  }

  async function stop() {
    if (!activeTurn || stopping) return;
    stopping = true;
    draw();
    try { await api.post("/api/v1/turns/" + api.seg(activeTurn) + "/stop", {}); } catch (e) {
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
    try {
      const res = await api.patch("/api/v1/conversations/" + api.seg(conversation.id), { title: value });
      conversation = { ...conversation, title: (res.conversation || res).title ?? value };
      host.sidebar.patch(conversation.id, { title: conversation.title });
      error = "";
    } catch (e) { error = e && e.message ? e.message : "the title was not saved"; }
    draw();
  }

  async function remove() {
    if (!confirming) { confirming = true; drawHead(); return; }
    const id = conversation.id;
    try {
      await api.del("/api/v1/conversations/" + api.seg(id));
    } catch (e) {
      confirming = false;
      error = e && e.message ? e.message : "the conversation was not deleted";
      draw();
      return;
    }
    host.sidebar.remove(id);
    if (cid === id) { cid = "deleted"; navigate({ view: "chat", id: null }, { replace: true }); load(null); }
  }

  on(titleBox, "keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); rename(); }
    else if (e.key === "Escape") { renaming = false; drawHead(); }
  });

  host.store.subscribe(() => {
    // a new chat that was drawn before the catalogue arrived gets its defaults now
    if (cid === null && !conversation && (!config || !config.model)) config = draftConfig(catalogue());
    composer.set({ catalogue: catalogue(), config });
  });

  return {
    node,
    /* show conversation `id`, or a new chat for null; a no-op when it is the one already open */
    open(id) {
      if (id === cid && (id === null ? !conversation && config : conversation || loading)) { host.sidebar.setActive(id); return Promise.resolve(); }
      return load(id);
    },
    /* the view is leaving the page: stop following, the turn itself runs on */
    close() { generation++; closeStream(); cid = undefined; host.setBanner(null); },
    isRunning: () => !!activeTurn,
  };
}
