/* The run tree of a conversation: per turn the user's text with the files it was sent with, then the root
   run's messages and tool cards in order. Reasoning is collapsed. A tool card shows arguments and the result
   preview; a `delegate` card carries the worker run it started, a `swarm` card the team's card with one lane
   per member; a call that wrote a file shows the file's card; a call that waits for approval shows the
   complete arguments, the reason and the two answers. A completed answer of a turn that has ended can be
   saved as a file.

   Everything is drawn from Turn objects (reduce.js). The reducer shares what an event did not touch, so a
   view whose item is still the same object does nothing: a streaming answer repaints one message. */

import { button, chip, el, fill, holdsFocus, mend, on, place, setAttr, setClass, setDisabled, setHidden, setText } from "../dom.js";
import { est, ms, pretty, tokens, tps } from "../fmt.js";
import * as md from "../md.js";
import { childRun, childRuns, costSoFar, fallbackOf, pendingApprovals, rootRun, swarmOf } from "../reduce.js";
import { classText, limitText, noticeText, ruleText, selectionText, statusClass, statusText, waitingText, withheldText } from "../words.js";
import { artifactCard, attachmentChips, classChip, syncCards } from "./cards.js";
import { createSwarmCard } from "./swarm.js";

/* status of a tool call -> the classes of its card; a status this page does not know is drawn as an error */
const TOOL_CLASS = {
  running: "tool tool-running", ok: "tool tool-ok", error: "tool tool-error", denied: "tool tool-denied",
  timeout: "tool tool-timeout", cancelled: "tool tool-cancelled",
};
/* the engine tools whose card carries more than arguments and a result */
const TOOL_KIND = { delegate: " tool-delegate", ask_reader: " tool-delegate", swarm: " tool-swarm", artifact_write: " tool-artifact" };
const TURN_CLASS = {
  running: "turn turn-running", completed: "turn turn-completed", failed: "turn turn-failed",
  cancelled: "turn turn-cancelled", limit: "turn turn-limit", interrupted: "turn turn-interrupted",
};
const pick = (map, key, fallback) => (Object.hasOwn(map, key) ? map[key] : fallback);
const spawns = (item) => item.kind === "tool" && (item.name === "delegate" || item.name === "swarm" || item.name === "ask_reader");
const asks = (item) => item.kind === "tool" && !!(item.approval && item.approval.pending);

/* The questions a run has open, as one text: the approval ids of its own calls and of the runs under them.
   Empty when nobody waits for the reader. */
function askedBy(run, turn) {
  const ids = [];
  for (const item of run.items) {
    if (asks(item)) ids.push(String(item.approval.approval_id));
    if (spawns(item)) for (const kid of childRuns(turn, item)) { const below = askedBy(kid, turn); if (below) ids.push(below); }
  }
  return ids.join(",");
}

/* Replaces what stands before `keep` in `parent` and leaves `keep` itself where it is: a control that is
   redrawn around, never rebuilt, so a click that is on its way and the keyboard focus both stay on it. */
function fillBefore(parent, keep, ...kids) {
  for (const n of [...parent.childNodes]) if (n !== keep) n.remove();
  if (keep && keep.parentNode !== parent) parent.append(keep);
  for (const k of kids.flat(Infinity)) if (k != null && k !== false) parent.insertBefore(k, keep);
}

/* The name a saved answer is offered: answer-<n>.md, n counting the answers of the conversation. */
export function answerName(n) {
  return "answer-" + n + ".md";
}

/* `Save as file` under a completed answer: a name field, the request, and the new file as a card. */
function saveView(actions) {
  const node = el("div", { class: "msg-save", hidden: true });
  const row = el("div", { class: "toolbar msg-save-row" });
  const saved = el("div", { class: "msg-saved" });
  const name = el("input", { type: "text", class: "msg-save-name", "aria-label": "File name", maxlength: "80", spellcheck: "false", autocomplete: "off" });
  let item = null, open = false, busy = false, error = "", offered = "";
  node.append(row, saved);

  async function save() {
    if (busy || !item) return;
    busy = true; error = ""; draw();
    try {
      const file = await actions.saveAnswer(item.id, name.value.trim());
      saved.append(artifactCard({ ...file, saved: true }, { api: actions.api || null }));
      open = false;
      if (actions.filesChanged) actions.filesChanged();
    } catch (e) {
      // the server's own words: which name rule, which limit, or that a turn is running
      error = e && e.message ? e.message : "the file was not saved";
    }
    busy = false;
    draw();
  }

  on(name, "keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); save(); }
    else if (e.key === "Escape") { open = false; draw(); }
  });

  /* The field and the buttons are made once and put where the state has them: a draw (the request going out,
     its answer, an error) leaves the name field in the page, with the keyboard and what was typed, so a name
     the server refused is corrected where the reader is. */
  const saveButton = button("Save", save, { class: "btn btn-mini" });
  const cancelButton = button("Cancel", () => { open = false; error = ""; draw(); }, { class: "btn btn-mini" });
  const openButton = button("Save as file", () => { open = true; name.value = offered; draw(); name.focus(); }, { class: "btn btn-mini" });
  const problem = el("p", { class: "note err", role: "alert" });

  function draw() {
    const held = holdsFocus(row);
    setText(saveButton, busy ? "Saving…" : "Save");
    setDisabled(saveButton, busy);
    setDisabled(cancelButton, busy);
    setText(problem, error);
    place(row, open ? [name, saveButton, cancelButton] : [openButton], error ? problem : null);
    // the form closed under the keyboard (saved, cancelled, Escape): it goes on at the button that opens it
    if (held && !holdsFocus(row)) openButton.focus();
  }

  return {
    node,
    /* shown: the answer is complete and its turn has ended; n: its number in the conversation */
    update(next, shown, n) {
      const can = shown && !!actions.saveAnswer;
      setHidden(node, !can && !saved.firstChild);
      setHidden(row, !can);
      if (next === item && answerName(n) === offered && row.firstChild) return;
      item = next;
      offered = answerName(n);
      draw();
    },
  };
}

function messageView(actions) {
  const reasonSum = el("summary", { text: "Reasoning" });
  const reasonBody = el("pre", { class: "reasoning-b" });
  const reasoning = el("details", { class: "reasoning", hidden: true }, reasonSum, reasonBody);
  const body = el("div", { class: "md" });
  const meta = el("div", { class: "msg-meta mono" });
  const save = saveView(actions);
  const node = el("div", { class: "amsg" }, reasoning, body, meta, save.node);
  let last = null, lastTaint = null, lastEnded = null, lastNo = null;

  return {
    node,
    tick() {},
    update(item, turn, ctx) {
      const ended = turn.status !== "running";
      const no = ctx.numbers ? ctx.numbers.get(item.id) ?? null : null;
      if (item === last && ctx.tainted === lastTaint && ended === lastEnded && no === lastNo) return;
      if (ended !== lastEnded || no !== lastNo || item !== last) {
        save.update(item, ended && !item.open && !item.synthetic && !!item.text && no != null, no);
      }
      lastEnded = ended;
      lastNo = no;
      if (item === last && ctx.tainted === lastTaint) return;
      if (!last || item.reasoning !== last.reasoning) {
        mend(reasonBody, item.reasoning || null);
        setHidden(reasoning, !item.reasoning);
      }
      setText(reasonSum, item.open && !item.text ? "Reasoning…" : "Reasoning");
      if (!last || item.text !== last.text || ctx.tainted !== lastTaint) {
        // a streaming answer grows in place: what the reader selected, or scrolled to, in it stays
        mend(body, md.render(item.text || "", { h: el, tainted: ctx.tainted }));
        setHidden(body, !item.text);
      }
      // the transcript is a live region: a message is read out when it is complete, not at every delta
      setAttr(node, "aria-busy", item.open ? "true" : null);
      setClass(node, "amsg" + (item.open ? " is-open" : "") + (item.synthetic ? " is-synthetic" : ""));
      const bits = [];
      if (item.open) bits.push(el("span", { class: "writing", text: item.text || item.reasoning ? "writing" : "waiting for the model" }));
      if (item.model) bits.push(el("span", { class: "msg-model", text: item.model }));
      if (item.fallback_from) bits.push(el("span", { class: "msg-fallback", text: "budget breaker: answered in place of " + item.fallback_from }));
      if (item.synthetic) bits.push(el("span", { text: "written by the harness, not by a model" }));
      if (item.finish_reason && !["stop", "tool_calls"].includes(item.finish_reason)) bits.push(el("span", { class: "msg-warn", text: "ended: " + item.finish_reason }));
      if (!item.open && typeof item.cost_usd === "number" && item.cost_usd > 0) bits.push(el("span", { text: est(item.cost_usd) }));
      const speed = !item.open && item.timing ? tps(item.timing.completion_tps) : "";
      if (speed) bits.push(el("span", { class: "msg-tps", text: speed }));
      fill(meta, bits);
      setHidden(meta, !bits.length);
      last = item;
      lastTaint = ctx.tainted;
    },
  };
}

function toolView(actions) {
  const head = el("summary", { class: "tool-h" });
  const body = el("div", { class: "tool-b" });
  const card = el("details", { class: "tool-card" }, head, body);
  const prompt = el("div", { class: "approval", hidden: true, role: "group", "aria-label": "Approval needed" });
  const file = el("div", { class: "tool-file", hidden: true });
  const child = el("div", { class: "tool-child", hidden: true });
  const node = el("div", { class: "tool" }, card, prompt, file, child);
  const childViews = new Map();                          // run id -> the view of a run this call started
  let last = null, lastTurnId = null;
  let full = null, fullError = "", loading = false;      // the complete stored result, once asked for
  let answering = false, answerError = "";
  let countdown = null, expires = null;
  let fileKey = null;                                    // the file and version the card under this call shows
  let swarmView = null, swarmKey = null, lastSwarm;

  /* `Show the complete result` is one button for as long as the card offers it: the press that uses it only
     relabels it, so it keeps the keyboard while the result is read. When the result is there the button is
     gone, and the keyboard goes on at the head of the card it belonged to. */
  const moreButton = button("Show the complete result", async () => {
    if (loading || !last) return;
    const id = last.id;
    const of = last.preview;
    loading = true; fullError = ""; drawBody(last);
    try {
      const text = String((await actions.loadResult(id)).result ?? "");
      // the stored result was replaced meanwhile (its file was deleted): what was read is not shown
      if (last.preview === of) full = text;
    } catch (e) { fullError = e && e.message ? e.message : "could not load the result"; }
    loading = false;
    const held = holdsFocus(moreButton);
    drawBody(last);
    if (held && !body.contains(moreButton)) head.focus();
  }, { class: "btn btn-mini" });

  function drawBody(item) {
    const kids = [el("h4", { text: "Arguments" }), el("pre", { class: "json", text: pretty(item.arguments) })];
    if (item.approval && !item.approval.pending) {
      kids.push(el("p", { class: "note", text: (item.approval.decision === "allow" ? "Allowed" : "Denied") + " by " + (item.approval.by === "timeout" ? "nobody (the question timed out)" : item.approval.by) + ", for this one call." }));
    } else if (item.decision === "deny") {
      const rule = item.rule && item.rule !== "none" ? " Rule: " + ruleText(item.rule) + "." : "";
      kids.push(el("p", { class: "note warn", text: "Refused by policy before it ran." + rule }));
    }
    if (item.error) {
      kids.push(el("p", { class: "note err", text: (item.error.code ? item.error.code + ": " : "") + (item.error.message || "the call failed") }));
    }
    if (item.status !== "running") {
      const text = full != null ? full : item.preview || "";
      kids.push(el("h4", { text: full != null ? "Result (complete)" : "Result" }));
      kids.push(text ? el("pre", { class: "json result", text }) : el("p", { class: "note", text: "no output" }));
      const more = typeof item.result_chars === "number" && item.result_chars > (item.preview || "").length;
      const facts = [];
      if (typeof item.result_chars === "number") facts.push(item.result_chars.toLocaleString("en-US") + " characters");
      if (item.truncated) facts.push("clipped before the model saw it");
      if (item.data_class) facts.push("data class " + item.data_class + " (" + classText(item.data_class) + ")");
      kids.push(el("p", { class: "note", text: facts.join(" · ") }));
      if (more && full == null) {
        setText(moreButton, loading ? "Loading…" : "Show the complete result");
        setDisabled(moreButton, loading);
        kids.push(moreButton);
      }
      if (fullError) kids.push(el("p", { class: "note err", text: fullError }));
    }
    place(body, kids);
  }

  /* The question is built once: its two answers are the same buttons while it is open, whatever is drawn
     around them (the press itself, an answer that did not arrive, a delta of the call), so the one that was
     pressed keeps the keyboard while the countdown runs. */
  let asked = null;                                      // {turnId, approvalId}: what an answer is for
  const answer = (decision) => async () => {
    if (answering || !asked) return;
    const { turnId, approvalId } = asked;
    answering = true; answerError = ""; drawAnswers();
    try { await actions.approve(turnId, approvalId, decision); } catch (e) {
      // the question may have been closed meanwhile, or be another one: then this is not its error
      if (!asked || asked.approvalId !== approvalId) return;
      answerError = e && e.message ? e.message : "the answer did not arrive";
      answering = false;
      drawAnswers();
    }
  };
  const allowButton = button("Allow this call", answer("allow"), { class: "btn btn-go" });
  const denyButton = button("Deny", answer("deny"), { class: "btn neg" });
  const askedName = el("span", { class: "mono" });
  const askedTime = el("span", { class: "mono dim", "aria-live": "off" });   // counts every second: not read out
  const askedWhy = el("p", { class: "approval-why" });
  const askedArgs = el("pre", { class: "json" });
  const askedError = el("p", { class: "note err", role: "alert" });
  const askedParts = [
    el("div", { class: "approval-h" }, el("strong", { text: "Approval needed" }), askedName, askedTime),
    askedWhy,
    el("h4", { text: "Complete arguments" }),
    askedArgs,
    el("div", { class: "toolbar" }, allowButton, denyButton, el("span", { class: "note", text: "The answer is for this one call." })),
  ];

  function drawAnswers() {
    setDisabled(allowButton, answering);
    setDisabled(denyButton, answering);
    setText(askedError, answerError);
    place(prompt, askedParts, answerError ? askedError : null);
  }

  function drawPrompt(item, turn) {
    const a = item.approval;
    if (!a || !a.pending) {
      // the question is answered and leaves the page: the keyboard that was on it goes on at the card's head
      const held = holdsFocus(prompt);
      setHidden(prompt, true); fill(prompt); countdown = null; expires = null; answering = false; answerError = ""; asked = null;
      if (held) head.focus();
      return;
    }
    if (!asked || asked.approvalId !== a.approval_id) { answering = false; answerError = ""; setText(askedTime, ""); }
    asked = { turnId: turn.id, approvalId: a.approval_id };
    countdown = askedTime;
    expires = a.expires;
    setText(askedName, item.name);
    setText(askedWhy, a.reason || "This call needs your approval.");
    setText(askedArgs, pretty(a.arguments ?? item.arguments));
    drawAnswers();
    setHidden(prompt, false);
  }

  /* The file this call wrote: the three fields of the Turn, and beside them what the stream said about it. */
  function drawFile(item, ctx) {
    const written = (ctx.live && ctx.live.artifacts && ctx.live.artifacts[item.id]) || null;
    const art = item.artifact || written;
    if (!art) { if (fileKey) { fill(file); setHidden(file, true); fileKey = null; } return; }
    const key = String(art.file_id) + "@" + String(art.version) + (written ? "+" : "");
    if (key === fileKey) return;
    fileKey = key;
    fill(file, artifactCard({ ...(written || {}), ...art }, { api: actions.api || null }));
    setHidden(file, false);
  }

  /* The runs this call started: one worker under a delegate card, the members as lanes of a swarm card. */
  function drawChildren(item, turn, ctx) {
    let runs = childRuns(turn, item);
    if (!runs.length) { const one = childRun(turn, item); if (one) runs = [one]; }
    const isSwarm = item.name === "swarm";
    const swarm = isSwarm ? swarmOf(turn, item) : null;
    if (!runs.length && !swarm) return;
    for (const run of runs) {
      let v = childViews.get(run.id);
      if (!v) { v = runView(actions, true, { lane: isSwarm }); childViews.set(run.id, v); }
      v.update(run, turn, ctx);
    }
    if (isSwarm) {
      // One card for the call, made once. Its words are redrawn when the swarm or the state of a member
      // changed; the card and the lanes stay in the page, so a control in a lane keeps the focus.
      const key = runs.map((r) => r.id + ":" + r.status + ":" + askedBy(r, turn)).join(",");
      if (!swarmView) {
        swarmView = createSwarmCard({ runView: (run) => childViews.get(run.id).node });
        child.append(swarmView.node);
      }
      if (swarm !== lastSwarm || key !== swarmKey) {
        swarmView.update(turn, item);
        lastSwarm = swarm;
        swarmKey = key;
      }
    } else {
      let prev = null;
      for (const run of runs) {
        const n = childViews.get(run.id).node;
        const want = prev ? prev.nextSibling : child.firstChild;
        if (want !== n) child.insertBefore(n, want);
        prev = n;
      }
    }
    setHidden(child, false);
  }

  return {
    node,
    tick(now) {
      if (countdown && typeof expires === "number") {
        const left = Math.max(0, Math.round(expires - now));
        setText(countdown, left > 0 ? "denied automatically in " + left + " s" : "timing out");
      }
      for (const v of childViews.values()) v.tick(now);
    },
    update(item, turn, ctx) {
      if (item !== last || turn.id !== lastTurnId) {
        setClass(node, pick(TOOL_CLASS, item.status, TOOL_CLASS.error) + pick(TOOL_KIND, item.name, ""));
        fill(head,
          el("span", { class: "tool-n mono", text: item.name }),
          item.server ? el("span", { class: "tag", text: item.server }) : null,
          chip(item.approval && item.approval.pending ? "waiting for approval" : statusText(item.status), item.approval && item.approval.pending ? "chip-st chip-warn" : statusClass(item.status)),
          item.data_class ? classChip(item.data_class) : null,
          item.duration_ms != null ? el("span", { class: "tool-d mono dim", text: ms(item.duration_ms) }) : null);
        // another result than the one that was read in full: the server replaced it when its file was deleted
        if (last && last.preview !== item.preview) { full = null; fullError = ""; }
        drawBody(item);
        last = item;
        lastTurnId = turn.id;
        drawPrompt(item, turn);
      }
      drawFile(item, ctx);
      drawChildren(item, turn, ctx);
    },
  };
}

/* A run: the root run of a turn, a worker under its delegate card, or (lane) a member of a swarm, which is
   the same view folded to its head line until the reader opens it. */
function runView(actions, nested, { lane = false } = {}) {
  const head = el(lane ? "summary" : "div", { class: "run-h", hidden: !nested });
  const goal = el("p", { class: "run-goal", hidden: true });
  const offer = el("details", { class: "run-tools", hidden: true });
  const list = el("div", { class: "run-items" });
  const node = lane ? el("details", { class: "run run-worker run-lane" }, head, goal, offer, list)
    : el("div", { class: nested ? "run run-worker" : "run run-root" }, head, goal, offer, list);
  const views = new Map();
  let last = null, lastTools = null, lastTaint = null, lastWait = null, lastTurn = null, lastEnded = null, lastNumbers = null;
  let lastAsked = "", openedFor = "";
  let at = { turnId: null, runId: null };      // what the head's button shows in the map
  /* made once: the head is redrawn around it on every delta of the run. In a lane the head is the summary of
     a <details>, so the click must not fold or unfold the lane as well. */
  const inMap = actions.showInMap
    ? button("Show in map", (e) => { if (e && e.preventDefault) e.preventDefault(); actions.showInMap(at.turnId, at.runId); }, { class: "btn btn-mini run-map" })
    : null;

  const waitOf = (run, ctx) => (ctx.live && ctx.live.waiting && ctx.live.waiting[run.id]) || null;

  function drawHead(run, turn, wait, asked) {
    const model = run.model_answered && run.model_answered !== run.model_requested
      ? run.model_answered + " (asked: " + run.model_requested + ")" : run.model_requested;
    const why = selectionText(run.selection);
    at = { turnId: turn.id, runId: run.id };
    // the numbers of a run that works change with every step: they are not read out, its end is
    setAttr(head, "aria-live", run.status === "running" ? "off" : null);
    fillBefore(head, inMap,
      el("span", { class: "run-k", text: run.member || "Worker" }),
      run.task_type ? el("span", { class: "tag", text: run.task_type }) : null,
      el("span", { class: "mono", text: model }),
      chip(statusText(run.status), statusClass(run.status)),
      asked ? chip("waiting for approval", "chip-st chip-warn run-asks") : null,
      Number.isSafeInteger(run.round) && run.round > 1 ? el("span", { class: "mono dim", text: "round " + run.round }) : null,
      el("span", { class: "mono dim", text: run.steps + (run.steps === 1 ? " step" : " steps") }),
      run.status !== "running" ? el("span", { class: "mono dim", text: est(run.cost_usd) }) : null,
      why ? el("span", { class: "run-why", text: why }) : null,
      wait && run.status === "running" ? el("span", { class: "run-wait", text: waitingText(wait) }) : null,
      run.reason ? el("span", { class: "note warn", text: run.reason }) : null);
  }

  return {
    node,
    tick(now) { for (const v of views.values()) v.tick(now); },
    update(run, turn, ctx) {
      const tools = (ctx.live && ctx.live.tools[run.id]) || null;
      const wait = waitOf(run, ctx);
      const ended = turn.status !== "running";
      const numbers = ctx.numbers ? ctx.numbers.key : null;
      setAttr(node, "data-run-id", run.id);
      // A call of this run, or of a run under it, waits for the reader. A lane is folded, and the question
      // (reason, arguments, the two answers) is inside it: it is opened, once per question, so that the
      // reader may fold it again; and the head says that somebody waits, whether it is open or not.
      const asked = nested ? askedBy(run, turn) : "";
      if (lane && asked && asked !== openedFor && !node.open) node.open = true;
      openedFor = asked;
      if (nested && (run !== last || wait !== lastWait || turn.id !== lastTurn || asked !== lastAsked)) {
        lastAsked = asked;
        drawHead(run, turn, wait, asked);
        if (run !== last) {
          setText(goal, run.goal || "");
          setHidden(goal, !run.goal);
        }
        lastWait = wait;
        lastTurn = turn.id;
      }
      if (run === last && tools === lastTools && ctx.tainted === lastTaint && ended === lastEnded && numbers === lastNumbers) {
        // nothing of this run changed, but a run below one of its delegate or swarm cards may have, and so may
        // what the stream says about a file one of its calls wrote
        for (const item of run.items) {
          if (spawns(item) || (item.kind === "tool" && item.name === "artifact_write")) views.get("tool:" + item.id).update(item, turn, ctx);
        }
        return;
      }
      if (tools !== lastTools) {
        const withheld = tools ? tools.withheld : [];
        setHidden(offer, !tools);
        if (tools) {
          fill(offer,
            el("summary", { text: tools.offered.length + (tools.offered.length === 1 ? " tool offered" : " tools offered") + (withheld.length ? ", " + withheld.length + " withheld" : "") }),
            el("p", { class: "note", text: tools.offered.length ? tools.offered.join(", ") : "no tools" }),
            withheld.length ? el("ul", { class: "withheld" }, withheld.map((w) => el("li", {}, el("span", { class: "mono", text: w.name }), ": " + withheldText(w.reason)))) : null);
        }
      }
      const seen = new Set();
      let prev = null;
      for (const item of run.items) {
        const key = item.kind + ":" + item.id;
        let v = views.get(key);
        if (!v) { v = item.kind === "tool" ? toolView(actions) : messageView(actions); views.set(key, v); }
        v.update(item, turn, ctx);
        const want = prev ? prev.nextSibling : list.firstChild;
        if (want !== v.node) list.insertBefore(v.node, want);
        prev = v.node;
        seen.add(key);
      }
      for (const [key, v] of views) if (!seen.has(key)) { v.node.remove(); views.delete(key); }
      last = run;
      lastTools = tools;
      lastTaint = ctx.tainted;
      lastEnded = ended;
      lastNumbers = numbers;
    },
  };
}

function turnView(actions) {
  const user = el("div", { class: "umsg" });
  const files = el("div", { class: "umsg-files", hidden: true });
  const runs = el("div", { class: "turn-runs" });
  const waiting = el("p", { class: "note", hidden: true, text: "Waiting for the first event…" });
  const notes = el("ul", { class: "turn-notes", hidden: true });
  const foot = el("div", { class: "turn-foot mono" });
  const node = el("section", { class: "turn" }, user, files, runs, waiting, notes, foot);
  let root = null, last = null, lastLive = null, lastTaint = null, lastFiles = null, lastNumbers = null, lastAsking = null;
  let at = { turnId: null, runId: null };
  /* made once: the foot is redrawn around it while the turn streams */
  const inMap = actions.showInMap
    ? button("Show in map", () => actions.showInMap(at.turnId, at.runId), { class: "btn btn-mini run-map" })
    : null;

  return {
    node,
    tick(now) { if (root) root.tick(now); },
    update(turn, ctx) {
      // the number of an answer changes only when a turn before this one changed
      const numbers = ctx.numbers ? ctx.numbers.key : null;
      if (turn === last && ctx.live === lastLive && ctx.tainted === lastTaint && numbers === lastNumbers) return;
      lastNumbers = numbers;
      setAttr(node, "data-turn-id", turn.id);
      setText(user, turn.user ? turn.user.text : "");
      setHidden(user, !turn.user);
      const attached = (turn.user && turn.user.attachments) || null;
      if (attached !== lastFiles) {
        lastFiles = attached;
        const any = Array.isArray(attached) && attached.length > 0;
        fill(files, any ? attachmentChips(attached) : null);
        setHidden(files, !any);
      }
      const run = rootRun(turn);
      if (run) {
        if (!root) { root = runView(actions, false); runs.append(root.node); }
        root.update(run, turn, ctx);
      }
      setHidden(waiting, !!run || turn.status !== "running");

      const live = ctx.live;
      // a question may be far down the page, under a worker or in a team's lane: the turn says that it is there
      const asking = turn.status === "running" ? pendingApprovals(turn).length : 0;
      // what the turn itself holds is said after a reload too; what a run waits for is only of the stream
      if (!last || turn.notices !== last.notices || turn.hits !== last.hits || live !== lastLive || asking !== lastAsking) {
        lastAsking = asking;
        const lines = [];
        if (asking) {
          lines.push(el("li", { class: "warn turn-approval", text: (asking === 1 ? "1 call is" : asking + " calls are") +
            " waiting for your approval. Without an answer a call is denied when its time is up." }));
        }
        const seen = new Set();
        for (const n of turn.notices || []) {
          if (seen.has(n.code)) continue;           // one line per kind of notice
          seen.add(n.code);
          lines.push(el("li", { class: n.level === "warn" ? "warn" : "", text: noticeText(n) }));
        }
        for (const h of turn.hits || []) lines.push(el("li", { class: "warn", text: limitText(h) }));
        const wait = run && turn.status === "running" && live && live.waiting ? live.waiting[run.id] : null;
        if (wait) lines.push(el("li", { class: "turn-wait", text: waitingText(wait) }));
        fill(notes, lines);
        setHidden(notes, !lines.length);
      }

      const fb = fallbackOf(turn);
      const bits = [chip(statusText(turn.status), statusClass(turn.status))];
      if (turn.reason) bits.push(el("span", { class: "turn-reason", text: turn.reason }));
      bits.push(el("span", { text: turn.mode + " · " + turn.model }));
      const why = run ? selectionText(run.selection) : "";
      if (why) bits.push(el("span", { class: "run-why", text: why }));
      const cost = costSoFar(turn);
      bits.push(el("span", { class: "turn-cost", text: est(cost) + (turn.cost_known === false ? " (incomplete: a price was missing)" : "") + (turn.status === "running" && cost != null ? " so far" : "") }));
      if (turn.status !== "running") bits.push(el("span", { class: "dim", text: tokens(turn.usage) }));
      const took = live && live.duration_ms != null ? live.duration_ms : turn.ended != null && turn.started != null ? (turn.ended - turn.started) * 1000 : null;
      if (took != null && took >= 0) bits.push(el("span", { class: "dim", text: ms(took) }));
      if (fb) bits.push(el("span", { class: "msg-fallback", text: "budget breaker: local " + (fb.model || "model") + " answered" }));
      at = { turnId: turn.id, runId: run ? run.id : null };
      setAttr(foot, "aria-live", turn.status === "running" ? "off" : null);      // as the head of a run
      fillBefore(foot, inMap, bits);
      setClass(node, pick(TURN_CLASS, turn.status, "turn"));
      last = turn;
      lastLive = live;
      lastTaint = ctx.tainted;
    },
  };
}

/* The answers of a turn that can be saved: every assistant message that has text, in the order of its runs
   and their items. */
function answersOf(turn) {
  const ids = [];
  for (const run of turn.runs || []) {
    for (const item of run.items || []) {
      if (item.kind === "message" && !item.synthetic && item.text) ids.push(item.id);
    }
  }
  return ids;
}

/* actions: {approve(turnId, approvalId, decision) -> Promise, loadResult(toolCallId) -> Promise<{result}>} and,
   each optional: saveAnswer(messageId, name) -> Promise<File> (`Save as file`), showInMap(turnId, runId),
   filesChanged(), api ({get, seg}: what an artifact card reads a file with) */
export function createTranscript(actions) {
  const empty = el("div", { class: "empty", text: "Nothing here yet. Pick a mode and a model below and ask." });
  const node = el("div", { class: "transcript" }, empty);
  const views = new Map();

  return {
    node,
    tick(now) { for (const v of views.values()) v.tick(now); },
    /* the node of a run's view, for "show this run" from the map */
    runNode(runId) { return node.querySelector('[data-run-id="' + String(runId).replace(/[^A-Za-z0-9_]/g, "") + '"]'); },
    /* files: [File] as the server lists them now: a card of a file that was deleted since says so */
    files(list) { syncCards(node, list); },
    /* turns: [Turn]; tainted: links render as text; lives: {turn id: live state of reduce.js} */
    render(turns, { tainted = false, lives = {} } = {}) {
      setHidden(empty, turns.length > 0);
      const seen = new Set();
      let prev = empty, before = 0;
      for (const turn of turns) {
        let v = views.get(turn.id);
        if (!v) { v = turnView(actions); views.set(turn.id, v); }
        // message id -> the number of that answer in the conversation, for `answer-<n>.md`; `key` is how many
        // answers came before this turn, which is all of the numbering a view of this turn cannot see itself
        const numbers = new Map(answersOf(turn).map((id, i) => [id, before + i + 1]));
        numbers.key = before;
        before += numbers.size;
        v.update(turn, { tainted, live: lives[turn.id] || null, numbers });
        if (prev.nextSibling !== v.node) node.insertBefore(v.node, prev.nextSibling);
        prev = v.node;
        seen.add(turn.id);
      }
      for (const [id, v] of views) if (!seen.has(id)) { v.node.remove(); views.delete(id); }
    },
  };
}
