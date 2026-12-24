/* Shared by the node tests: where the scripts under test are, and the golden transcripts in wire form.
   pytest sets both (test_static_node.py): HARNESS_JS is a copy of static/js, HARNESS_WIRE holds the
   transcripts after contracts.to_wire. */

import { readFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const need = (name) => {
  if (!process.env[name]) throw new Error(name + " is not set: run these tests through pytest");
  return process.env[name];
};

export const load = (file) => import(pathToFileURL(path.join(need("HARNESS_JS"), file)).href);
export const wire = (name) => JSON.parse(readFileSync(path.join(need("HARNESS_WIRE"), name + ".json"), "utf8"));
export const contracts = () => JSON.parse(readFileSync(path.join(need("HARNESS_WIRE"), "contracts.json"), "utf8"));

export function deepFreeze(v) {
  if (v && typeof v === "object" && !Object.isFrozen(v)) {
    Object.freeze(v);
    for (const k of Object.keys(v)) deepFreeze(v[k]);
  }
  return v;
}

/* the Turn after every event, each one frozen: a reducer that wrote into its input would throw */
export function replay(reduce, events) {
  const states = [];
  let turn = null;
  for (const e of events) {
    turn = deepFreeze(reduce(turn, deepFreeze(e)));
    states.push(turn);
  }
  return states;
}

export const upTo = (events, states, pred) => states[events.findIndex(pred)];
