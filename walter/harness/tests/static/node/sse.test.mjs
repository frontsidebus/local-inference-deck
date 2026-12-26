import assert from "node:assert/strict";
import test from "node:test";
import { contracts, load, wire } from "./common.mjs";
import { fakeEventSource, settle } from "./fakedom.mjs";

const sse = await load("sse.js");
const single = wire("turn-single");
const TID = single[0].turn_id;

function harness(turnStatus = () => ({ status: "running" }), after = 0) {
  const es = fakeEventSource();
  const got = [], states = [], ended = [], timers = [], asked = [];
  const stream = sse.openTurnStream(TID, {
    after,
    onEvent: (e) => got.push(e),
    onState: (s) => states.push(s),
    onEnded: (why) => ended.push(why),
  }, {
    EventSource: es.Source,
    getTurn: async (id) => { asked.push(id); return turnStatus(); },
    setTimeout: (fn, ms) => { const t = { fn, ms, cancelled: false }; timers.push(t); return t; },
    clearTimeout: (t) => { t.cancelled = true; },
  });
  return { es, got, states, ended, timers, asked, stream };
}

test("the stream is opened after the last event seen and read to its end", () => {
  const h = harness();
  assert.equal(h.es.made.length, 1);
  assert.equal(h.es.last().url, "/api/v1/turns/" + TID + "/events?after=0");
  h.es.last().open();
  for (const e of single) h.es.last().emit(e);
  assert.deepEqual(h.got.map((e) => e.seq), single.map((e) => e.seq));
  assert.equal(h.es.last().closed, true, "closed on turn.completed, so the browser does not reconnect to a finished stream");
  assert.equal(h.states.at(-1), "done");
  assert.deepEqual(h.ended, []);
  assert.equal(h.stream.lastSeq(), single.length);
});

test("every event type of the protocol is listened for", () => {
  const h = harness();
  const heard = Object.keys(h.es.last().listeners).sort();
  assert.deepEqual(heard, [...contracts().event_types].sort());   // 8.3: a type that is not listened for is never delivered
  for (const type of [...new Set(single.map((e) => e.type)), "limit.hit", "notice"]) assert.ok(heard.includes(type), type);
  h.stream.close();
});

test("a version 2 stream arrives whole: every new type is delivered, in order", () => {
  const swarm = wire("turn-swarm");
  const added = ["run.waiting", "model.failover", "swarm.started", "swarm.progress", "swarm.completed", "files.attached", "artifact.written"];
  for (const type of added) assert.ok(swarm.some((e) => e.type === type), "the transcript carries " + type);
  const h = harness();
  h.es.last().open();
  for (const e of swarm) h.es.last().emit(e);        // the fake delivers by listener, as EventSource does: by name
  assert.deepEqual(h.got.map((e) => e.seq), swarm.map((e) => e.seq));
  assert.deepEqual([...new Set(h.got.map((e) => e.type))].sort(), [...new Set(swarm.map((e) => e.type))].sort());
  assert.deepEqual(h.got.find((e) => e.type === "run.waiting"), swarm.find((e) => e.type === "run.waiting"), "passed on as sent, optional keys included");
  assert.ok(h.got.every((e) => !("private" in e)), "the private payload never reaches the browser");
  assert.equal(h.states.at(-1), "done");
});

test("an event is passed on once, whichever way the stream resumed", () => {
  const h = harness();
  const src = h.es.last();
  for (const e of single.slice(0, 6)) src.emit(e);
  src.fail(0);                                  // a network drop: the browser reconnects by itself
  assert.equal(h.states.at(-1), "reconnecting");
  assert.equal(h.es.made.length, 1, "no second stream while the browser retries");
  for (const e of single.slice(3, 9)) src.emit(e);   // a server that replays from the query parameter
  assert.deepEqual(h.got.map((e) => e.seq), [1, 2, 3, 4, 5, 6, 7, 8, 9]);
  src.emit({ ...single[9], seq: "10" });
  for (const fn of src.listeners["text.delta"]) fn({ data: "not json" });
  assert.equal(h.got.length, 9, "an event without a numeric seq or with a broken body is dropped");
  h.stream.close();
});

test("an HTTP error on a turn that still runs: wait 2 s, then resume after the last event", async () => {
  const h = harness();
  for (const e of single.slice(0, 5)) h.es.last().emit(e);
  h.es.last().fail(2);
  await settle();
  assert.deepEqual(h.asked, [TID]);
  assert.equal(h.states.at(-1), "waiting");
  assert.deepEqual(h.timers.map((t) => t.ms), [2000]);
  assert.equal(h.es.made.length, 1);
  h.timers[0].fn();
  assert.equal(h.es.made.length, 2);
  assert.equal(h.es.last().url, "/api/v1/turns/" + TID + "/events?after=5");
  for (const e of single.slice(5)) h.es.last().emit(e);
  assert.equal(h.got.length, single.length);
  assert.deepEqual(h.ended, []);
});

test("an HTTP error on a turn that has ended: reload the conversation", async () => {
  const h = harness(() => ({ status: "completed" }));
  h.es.last().fail(2);
  await settle();
  assert.deepEqual(h.ended, ["ended"]);
  assert.deepEqual(h.timers, []);
  assert.equal(h.es.made.length, 1);
});

test("a turn that is gone ends the stream; an unreachable server is retried", async () => {
  const gone = harness(() => { throw Object.assign(new Error("not found"), { status: 404, code: "not_found" }); });
  gone.es.last().fail(2);
  await settle();
  assert.deepEqual(gone.ended, ["not_found"]);

  const down = harness(() => { throw Object.assign(new Error("unreachable"), { status: 0, code: "network" }); });
  down.es.last().fail(2);
  await settle();
  assert.deepEqual(down.ended, []);
  assert.equal(down.timers.length, 1);
  down.stream.close();
  assert.equal(down.timers[0].cancelled, true);
});

test("close stops everything", async () => {
  const h = harness();
  h.es.last().emit(single[0]);
  h.stream.close();
  assert.equal(h.es.last().closed, true);
  h.es.last().emit(single[1]);
  h.es.last().fail(2);
  await settle();
  assert.equal(h.got.length, 1);
  assert.deepEqual(h.asked, []);
  assert.deepEqual(h.ended, []);
});
