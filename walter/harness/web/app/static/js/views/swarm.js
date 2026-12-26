/* The card of one swarm call: the team and its pattern, how far it is, one lane per member run, the tally of
   a vote with what each voter had read, and why it stopped.

   Everything here is read from the Turn (reduce.js): the swarm of the call, and the runs the call started.
   The counts and the verdict are the engine's; nothing is read from what a member wrote. A number is shown
   only when it is a whole number, and a class becomes a style only through the table of cards.js. */

import { chip, el, place, setAttr } from "../dom.js";
import { est } from "../fmt.js";
import { childRuns, swarmOf } from "../reduce.js";
import { endedText, patternText, phaseText, quorumText, statusClass, statusText, stoppedText, verdictText } from "../words.js";
import { classChips } from "./cards.js";

const whole = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : null);
const ENDED = new Set(["completed", "failed", "cancelled", "limit", "interrupted"]);
/* verdict of the event -> class of the line; anything else is drawn as an abstention */
const sentence = (clause) => clause.charAt(0).toUpperCase() + clause.slice(1) + ".";
const VERDICT_CLASS = { approve: "vote vote-approve", reject: "vote vote-reject", abstain: "vote vote-abstain" };
const verdictClass = (v) => (Object.hasOwn(VERDICT_CLASS, v) ? VERDICT_CLASS[v] : VERDICT_CLASS.abstain);

/* What a vote is worth, said on every card that shows one (9.11). */
const AGREEMENT = "Agents that read the same untrusted source can agree and still be wrong: a vote is advice, not verification.";

/* "round 1 of 2", from the progress of a running swarm or the count of a finished one */
function roundText(swarm) {
  const max = whole(swarm.rounds_max);
  const at = swarm.progress ? whole(swarm.progress.round) : whole(swarm.rounds);
  if (at == null || at < 1) return max != null && max > 1 ? "up to " + max + " rounds" : "";
  return "round " + at + (max != null && max >= at ? " of " + max : "");
}

/* "2 of 3 runs done", and ", 1 stopped" when a run ended otherwise: done is a run that completed. The runs
   themselves are counted, as the agent map counts them; only a team whose runs the page does not hold
   (none came with the turn) is said from the count of its `swarm.completed`. */
function runsText(swarm, runs) {
  const completed = runs.filter((r) => r.status === "completed").length;
  const stopped = runs.filter((r) => r.status === "cancelled").length;
  const ended = runs.filter((r) => ENDED.has(r.status)).length;
  const total = (swarm.progress ? whole(swarm.progress.total) : null) ?? whole(swarm.runs_max) ?? runs.length;
  const said = runs.length || swarm.status === "running" ? completed : whole(swarm.runs) ?? 0;
  return said + " of " + Math.max(total, said, ended) + (total === 1 ? " run done" : " runs done") + endedText(stopped, ended - completed - stopped);
}

function laneLine(run) {
  return el("div", { class: "lane-line", "data-run-id": run.id },
    el("span", { class: "run-k", text: run.member || "Worker" }),
    el("span", { class: "mono", text: String(run.model_answered || run.model_requested || "") }),
    chip(statusText(run.status), statusClass(run.status)));
}

/* A panel's tally is a vote: the counts, then each voter. A refine's is its critic round by round (one voter
   per round, in round order), which is no vote: each round with what the critic said, and no counts. */
function tallyView(tally, pattern) {
  const n = (k) => whole(tally[k]) ?? 0;
  const voters = Array.isArray(tally.voters) ? tally.voters.filter((v) => v && typeof v === "object") : [];
  const rounds = pattern === "refine";
  return el("div", { class: "swarm-tally" },
    rounds ? null : el("p", { class: "tally-sum mono", text: n("approve") + " approve · " + n("reject") + " reject · " + n("abstain") + " abstain" }),
    !rounds && tally.quorum ? el("p", { class: "note tally-rule", text: "Approved when " + quorumText(tally.quorum) + "." }) : null,
    voters.length ? el("ul", { class: "tally-voters" }, voters.map((v, i) =>
      el("li", { class: verdictClass(v.verdict) },
        rounds ? el("span", { class: "mono dim", text: "round " + (i + 1) }) : null,
        el("span", { class: "mono", text: String(v.member ?? "") }),
        el("span", { class: "vote-v", text: v.verdict == null ? "no review" : verdictText(v.verdict) }),
        el("span", { class: "chips" }, classChips(v.classes)),
        Array.isArray(v.classes) && v.classes.length ? null : el("span", { class: "dim", text: "read nothing from outside" })))) : null);
}

/* The card of a swarm call as a view that is kept: `update(turn, tool)` redraws the words of the card and
   leaves the lanes where they are. A lane holds a member's run view, and with it the controls the reader may
   be on (the two answers of an approval, `Show in map`, an opened result): a lane that is taken out of the
   page for a moment loses the keyboard focus and any selection in it.
   runView(run) -> the node of that member's run view (the transcript keeps it, collapsed to one line and
   expandable). Without runView a lane is one line of text. */
export function createSwarmCard({ runView = null } = {}) {
  const node = el("div", { class: "swarm-card" });
  const lanes = el("div", { class: "swarm-lanes" });
  const lines = new Map();                 // run id -> the line of a lane without a run view

  function laneOf(run) {
    if (runView) return runView(run);
    const line = laneLine(run);
    const old = lines.get(run.id);
    // a line of text has no control: it is replaced when what it says changed
    if (old && old.textContent === line.textContent && old.getAttribute("class") === line.getAttribute("class")) return old;
    lines.set(run.id, line);
    return line;
  }

  function update(turn, tool) {
    const swarm = swarmOf(turn, tool);
    const runs = childRuns(turn, tool);
    place(lanes, runs.map(laneOf));
    if (!swarm) {
      // a call that was refused, or whose swarm.started has not arrived: the runs it has, if any
      setAttr(node, "data-swarm-id", null);
      place(node, runs.length ? lanes : null);
      return;
    }
    setAttr(node, "data-swarm-id", String(swarm.id));
    const round = roundText(swarm);
    // a member's question is inside its lane: the head of the card says that there is one
    const asking = runs.reduce((n, r) => n + r.items.filter((it) => it.kind === "tool" && it.approval && it.approval.pending).length, 0);
    const head = el("div", { class: "swarm-h" },
      el("span", { class: "swarm-k", text: "Team" }),
      el("span", { class: "swarm-n mono", text: String(swarm.name ?? "") }),
      el("span", { class: "tag", text: patternText(swarm.pattern) }),
      chip(statusText(swarm.status), statusClass(swarm.status)),
      round ? el("span", { class: "mono dim", text: round }) : null,
      el("span", { class: "mono dim swarm-runs", text: runsText(swarm, runs) }),
      asking ? chip(asking + " waiting for approval", "chip-st chip-warn swarm-asks") : null,
      swarm.progress && swarm.progress.phase ? el("span", { class: "swarm-phase", text: phaseText(swarm.progress.phase) }) : null,
      swarm.status !== "running" && typeof swarm.cost_usd === "number" ? el("span", { class: "mono dim", text: est(swarm.cost_usd) }) : null);

    const members = Array.isArray(swarm.members) ? swarm.members.filter((m) => m && typeof m === "object") : [];
    const named = members.length ? el("p", { class: "note swarm-members", text: "Members: " + members.map((m) =>
      String(m.name ?? "") + (whole(m.count) > 1 ? " × " + m.count : "") + (m.role && m.role !== m.name ? " (" + m.role + ")" : "")).join(", ") }) : null;

    const tally = swarm.tally && typeof swarm.tally === "object" ? swarm.tally : null;
    const verdict = swarm.verdict != null || tally ? el("div", { class: "swarm-verdict" },
      swarm.verdict != null ? el("p", { class: verdictClass(swarm.verdict) },
        el("span", { class: "swarm-k", text: "Verdict" }), el("span", { class: "vote-v", text: verdictText(swarm.verdict) })) : null,
      tally ? tallyView(tally, swarm.pattern) : null,
      el("p", { class: "note swarm-advice", text: AGREEMENT })) : null;
    const stop = swarm.stop_reason != null
      ? el("p", { class: "note swarm-stop", text: sentence(stoppedText("ended", swarm.stop_reason)) }) : null;
    place(node, head, named, lanes, verdict, stop);
  }

  return { node, update };
}

/* turn: the Turn; tool: the `swarm` tool item; runView as above. The card as it is now, as one node. */
export function swarmCard(turn, tool, { runView = null } = {}) {
  const card = createSwarmCard({ runView });
  card.update(turn, tool);
  return card.node;
}
