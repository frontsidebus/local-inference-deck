/* The event stream of one turn.

   The browser reconnects by itself after a network drop and sends Last-Event-ID. What it cannot do is read
   an HTTP error: the stream then closes for good. In that case the turn is asked for: one that has ended
   means the conversation is reloaded; one that still runs means the stream is opened again after 2 s.
   Events are passed on once each, in order: a sequence number at or below the last one seen is dropped,
   whichever way the stream was resumed. */

import * as api from "./api.js";
import { EVENT_TYPES } from "./reduce.js";

export const RETRY_MS = 2000;

export function openTurnStream(turnId, handlers, deps = {}) {
  const { after = 0, onEvent, onState = () => {}, onEnded = () => {} } = handlers;
  const Source = deps.EventSource || globalThis.EventSource;
  const getTurn = deps.getTurn || ((id) => api.get("/api/v1/turns/" + api.seg(id)));
  const later = deps.setTimeout || ((fn, t) => setTimeout(fn, t));
  const cancel = deps.clearTimeout || ((t) => clearTimeout(t));
  let last = after;
  let source = null;
  let timer = null;
  let closed = false;

  function finish(reason) {
    if (closed) return;
    close();
    onEnded(reason);
  }

  function onMessage(msg) {
    if (closed) return;
    let e;
    try { e = JSON.parse(msg.data); } catch { return; }
    if (!e || typeof e.seq !== "number" || e.seq <= last) return;
    last = e.seq;
    onState("live");
    onEvent(e);
    if (e.type === "turn.completed") { close(); onState("done"); }
  }

  async function check() {
    let turn = null;
    try { turn = await getTurn(turnId); } catch (err) {
      if (closed) return;
      // gone, foreign or signed out: nothing more will come from here
      if (err && (err.status === 404 || err.status === 401)) return finish(err.code || "gone");
    }
    if (closed) return;
    if (turn && turn.status !== "running") return finish("ended");
    onState("waiting");
    timer = later(() => { timer = null; connect(); }, RETRY_MS);
  }

  function connect() {
    if (closed) return;
    source = new Source("/api/v1/turns/" + api.seg(turnId) + "/events?after=" + last);
    const mine = source;
    for (const type of EVENT_TYPES) source.addEventListener(type, onMessage);
    source.onopen = () => { if (!closed && mine === source) onState("live"); };
    source.onerror = () => {
      if (closed || mine !== source) return;
      if (mine.readyState === 2) {            // CLOSED: an HTTP error, which the stream cannot report
        source = null;
        check();
      } else onState("reconnecting");         // the browser is retrying by itself
    };
  }

  function close() {
    closed = true;
    if (timer != null) { cancel(timer); timer = null; }
    if (source) { source.close(); source = null; }
  }

  onState("connecting");
  connect();
  return { close, lastSeq: () => last };
}
