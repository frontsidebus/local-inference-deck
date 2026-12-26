/* The team control and the runs a turn may start: a team that needs more runs than that is not offered
   with Send enabled, so the user does not learn of it from a 409. */

import assert from "node:assert/strict";
import test from "node:test";
import { catalogue } from "./catalogue.mjs";
import { load } from "./common.mjs";
import { byAttr, byTag, install, settle, shownText } from "./fakedom.mjs";

const document = install();
const state = await load("state.js");
const { createComposer } = await load("views/composer.js");

function hiddenUp(el, stop) { for (let n = el; n && n !== stop; n = n.parentNode) if (n.hidden) return true; return false; }
const buttons = (node, label) => byTag(node, "button").filter((b) => b.textContent === label && !hiddenUp(b, node));
const radioOf = (node, value) => byTag(node, "input").find((i) => i.getAttribute("type") === "radio" && i.getAttribute("value") === value);
const pick = (node, value) => { const r = radioOf(node, value); r.checked = true; r.dispatch("change"); return r; };
const labelled = (node, label) => byAttr(node, "aria-label", label)[0];
const REAL = { "./agentmap.js": "views/agentmap.js", "../graph.js": "graph.js" };

const team = (over) => ({ origin: "index", description: "", rounds: 1, runs_at_once: 1, takes_rounds: false, needs_items: false,
  local_root_only: false, available: true, reason: null, ...over });

function composerWith(delegations) {
  const sent = [];
  const c = createComposer({ onSend: async (text, extra) => { sent.push({ text, ...extra }); return true; }, onStop() {}, onConfig() {},
    load: async (path) => load(REAL[path]) });
  const cat = catalogue();
  cat.limits.delegations = delegations;
  cat.limits.swarm_rounds = 4;
  cat.swarms.push(
    team({ name: "research-map", pattern: "map", runs_max: null, runs_at_once: 2, needs_items: true,
      members: [{ name: "reader", role: "research", count: 1, model: "coder-fast" }] }),
    team({ name: "draft-review", pattern: "refine", rounds: 1, runs_max: 3, takes_rounds: true,
      members: [{ name: "author", role: "research", count: 1, model: "coder-fast" }, { name: "critic", role: "review", count: 1, model: "coder" }] }));
  c.set({ catalogue: cat, config: state.draftConfig(cat) });
  document.body.append(c.node);
  const text = byTag(c.node, "textarea").find((t) => t !== labelled(c.node, "Items, one per line"));
  text.value = "Summarise the release notes."; text.dispatch("input");
  return { c, cat, sent, send: () => buttons(c.node, "Send")[0] };
}

test("the team control: a team that needs more runs than a turn may start is not sent", async () => {
  // a map: one run per item, and the turn may start 8
  const { c, cat, sent, send } = composerWith(8);
  pick(c.node, "research-map");
  const items = labelled(c.node, "Items, one per line");
  const lines = (n) => { items.value = Array.from({ length: n }, (_x, i) => "item " + i).join("\n"); items.dispatch("input"); };
  lines(8);
  await settle();
  assert.equal(send().disabled, false);
  assert.doesNotMatch(shownText(c.node), /a turn may start/);
  lines(9);
  await settle();
  assert.equal(send().disabled, true);
  assert.match(shownText(c.node), /This team needs 9 runs and a turn may start 8\. Use fewer items\./);
  send().click();
  await settle();
  assert.deepEqual(sent, []);
  lines(8);
  await settle();
  assert.equal(send().disabled, false);

  // a refine team: one draft, then two runs per round chosen here
  pick(c.node, "draft-review");
  await settle();
  assert.equal(send().disabled, false);
  const rounds = labelled(c.node, "Rounds");
  rounds.value = "4"; rounds.dispatch("input");
  await settle();
  assert.equal(send().disabled, true);
  assert.match(shownText(c.node), /This team needs 9 runs and a turn may start 8\. Use fewer rounds\./);
  rounds.value = "3"; rounds.dispatch("input");
  await settle();
  assert.equal(send().disabled, false);

  // a fixed team under a lowered limit: said before sending, and open again when the limit is
  c.set({ catalogue: { ...cat, limits: { ...cat.limits, delegations: 2 } } });
  pick(c.node, "review-panel");
  await settle();
  assert.equal(send().disabled, true);
  assert.match(shownText(c.node), /This team needs 3 runs and a turn may start 2\.(?! Use)/);
  c.set({ catalogue: { ...cat, limits: { ...cat.limits, delegations: 3 } } });
  assert.equal(send().disabled, false);
  // a catalogue that does not say the limit (version 1) refuses nothing here
  c.set({ catalogue: { ...cat, limits: { ...cat.limits, delegations: undefined } } });
  assert.equal(send().disabled, false);
  send().click();
  await settle();
  assert.deepEqual(sent.map((s) => s.swarm), [{ team: "review-panel" }]);
});

test("the team control: a composed team counts its runs against the same limit", async () => {
  const { c, send } = composerWith(4);
  pick(c.node, "custom");
  await settle();
  const pattern = byTag(c.node, "select").find((s) => [...byTag(s, "option")].some((o) => o.getAttribute("value") === "refine"));
  pattern.value = "refine"; pattern.dispatch("change");
  await settle();
  assert.equal(send().disabled, false);  // one round: 3 runs
  const rounds = byTag(c.node, "input").filter((i) => i.getAttribute("type") === "number" && !hiddenUp(i, c.node))
    .find((i) => /round/i.test(i.getAttribute("aria-label") || ""));
  rounds.value = "2"; rounds.dispatch("input"); rounds.dispatch("change");
  await settle();
  assert.equal(send().disabled, true);
  assert.match(shownText(c.node), /This team needs 5 runs and a turn may start 4\. Use fewer rounds\./);
});
