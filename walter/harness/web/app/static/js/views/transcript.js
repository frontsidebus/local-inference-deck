/* The run tree of a conversation: per turn the user's text, then the root run's messages and tool cards
   in order. Reasoning is collapsed. A tool card shows arguments and the result preview; a `delegate` card
   carries the worker run it started; a call that waits for approval shows the complete arguments, the
   reason and the two answers.

   Everything is drawn from Turn objects (reduce.js). The reducer shares what an event did not touch, so a
   view whose item is still the same object does nothing: a streaming answer repaints one message. */

import { button, chip, el, fill, setClass, setHidden, setText } from "../dom.js";
import { est, ms, pretty, tokens } from "../fmt.js";
import * as md from "../md.js";
import { childRun, costSoFar, fallbackOf, rootRun } from "../reduce.js";
import { classText, limitText, noticeText, statusClass, statusText, withheldText } from "../words.js";

function messageView() {
  const reasonSum = el("summary", { text: "Reasoning" });
  const reasonBody = el("pre", { class: "reasoning-b" });
  const reasoning = el("details", { class: "reasoning", hidden: true }, reasonSum, reasonBody);
  const body = el("div", { class: "md" });
  const meta = el("div", { class: "msg-meta mono" });
  const node = el("div", { class: "amsg" }, reasoning, body, meta);
  let last = null, lastTaint = null;

  return {
    node,
    tick() {},
    update(item, turn, ctx) {
      if (item === last && ctx.tainted === lastTaint) return;
      if (!last || item.reasoning !== last.reasoning) {
        setText(reasonBody, item.reasoning || "");
        setHidden(reasoning, !item.reasoning);
      }
      setText(reasonSum, item.open && !item.text ? "Reasoning…" : "Reasoning");
      if (!last || item.text !== last.text || ctx.tainted !== lastTaint) {
        fill(body, md.render(item.text || "", { h: el, tainted: ctx.tainted }));
        setHidden(body, !item.text);
      }
      setClass(node, "amsg" + (item.open ? " is-open" : "") + (item.synthetic ? " is-synthetic" : ""));
      const bits = [];
      if (item.open) bits.push(el("span", { class: "writing", text: item.text || item.reasoning ? "writing" : "waiting for the model" }));
      if (item.model) bits.push(el("span", { class: "msg-model", text: item.model }));
      if (item.fallback_from) bits.push(el("span", { class: "msg-fallback", text: "budget breaker: answered in place of " + item.fallback_from }));
      if (item.synthetic) bits.push(el("span", { text: "written by the harness, not by a model" }));
      if (item.finish_reason && !["stop", "tool_calls"].includes(item.finish_reason)) bits.push(el("span", { class: "msg-warn", text: "ended: " + item.finish_reason }));
      if (!item.open && typeof item.cost_usd === "number" && item.cost_usd > 0) bits.push(el("span", { text: est(item.cost_usd) }));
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
  const child = el("div", { class: "tool-child", hidden: true });
  const node = el("div", { class: "tool" }, card, prompt, child);
  let last = null, lastTurnId = null, childView = null;
  let full = null, fullError = "", loading = false;      // the complete stored result, once asked for
  let answering = false, answerError = "";
  let countdown = null, expires = null;

  function drawBody(item) {
    const kids = [el("h4", { text: "Arguments" }), el("pre", { class: "json", text: pretty(item.arguments) })];
    if (item.approval && !item.approval.pending) {
      kids.push(el("p", { class: "note", text: (item.approval.decision === "allow" ? "Allowed" : "Denied") + " by " + (item.approval.by === "timeout" ? "nobody (the question timed out)" : item.approval.by) + ", for this one call." }));
    } else if (item.decision === "deny") {
      kids.push(el("p", { class: "note warn", text: "Refused by policy before it ran." }));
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
        kids.push(button(loading ? "Loading…" : "Show the complete result", async () => {
          loading = true; fullError = ""; drawBody(last);
          try { full = String((await actions.loadResult(item.id)).result ?? ""); } catch (e) { fullError = e && e.message ? e.message : "could not load the result"; }
          loading = false; drawBody(last);
        }, { class: "btn btn-mini", disabled: loading }));
      }
      if (fullError) kids.push(el("p", { class: "note err", text: fullError }));
    }
    fill(body, kids);
  }

  function drawPrompt(item, turn) {
    const a = item.approval;
    if (!a || !a.pending) { setHidden(prompt, true); fill(prompt); countdown = null; expires = null; answering = false; answerError = ""; return; }
    const answer = (decision) => async () => {
      answering = true; answerError = ""; drawPrompt(last, turn);
      try { await actions.approve(turn.id, a.approval_id, decision); } catch (e) {
        answerError = e && e.message ? e.message : "the answer did not arrive";
        answering = false;
        if (last && last.approval && last.approval.pending) drawPrompt(last, turn);
      }
    };
    countdown = el("span", { class: "mono dim" });
    expires = a.expires;
    fill(prompt,
      el("div", { class: "approval-h" }, el("strong", { text: "Approval needed" }), el("span", { class: "mono", text: item.name }), countdown),
      el("p", { class: "approval-why", text: a.reason || "This call needs your approval." }),
      el("h4", { text: "Complete arguments" }),
      el("pre", { class: "json", text: pretty(a.arguments ?? item.arguments) }),
      el("div", { class: "toolbar" },
        button("Allow this call", answer("allow"), { class: "btn btn-go", disabled: answering }),
        button("Deny", answer("deny"), { class: "btn neg", disabled: answering }),
        el("span", { class: "note", text: "The answer is for this one call." })),
      answerError ? el("p", { class: "note err", role: "alert", text: answerError }) : null);
    setHidden(prompt, false);
  }

  return {
    node,
    tick(now) {
      if (countdown && typeof expires === "number") {
        const left = Math.max(0, Math.round(expires - now));
        setText(countdown, left > 0 ? "denied automatically in " + left + " s" : "timing out");
      }
      if (childView) childView.tick(now);
    },
    update(item, turn, ctx) {
      if (item !== last || turn.id !== lastTurnId) {
        setClass(node, "tool tool-" + item.status + (item.name === "delegate" ? " tool-delegate" : ""));
        fill(head,
          el("span", { class: "tool-n mono", text: item.name }),
          item.server ? el("span", { class: "tag", text: item.server }) : null,
          chip(item.approval && item.approval.pending ? "waiting for approval" : statusText(item.status), item.approval && item.approval.pending ? "chip-st chip-warn" : statusClass(item.status)),
          item.data_class ? el("span", { class: "cls cls-" + item.data_class, text: item.data_class, title: classText(item.data_class) }) : null,
          item.duration_ms != null ? el("span", { class: "tool-d mono dim", text: ms(item.duration_ms) }) : null);
        drawBody(item);
        last = item;
        lastTurnId = turn.id;
        drawPrompt(item, turn);
      }
      const run = childRun(turn, item);
      if (run) {
        if (!childView) { childView = runView(actions, true); child.append(childView.node); setHidden(child, false); }
        childView.update(run, turn, ctx);
      }
    },
  };
}

function runView(actions, nested) {
  const head = el("div", { class: "run-h", hidden: !nested });
  const goal = el("p", { class: "run-goal", hidden: true });
  const offer = el("details", { class: "run-tools", hidden: true });
  const list = el("div", { class: "run-items" });
  const node = el("div", { class: nested ? "run run-worker" : "run run-root" }, head, goal, offer, list);
  const views = new Map();
  let last = null, lastTools = null, lastTaint = null;

  return {
    node,
    tick(now) { for (const v of views.values()) v.tick(now); },
    update(run, turn, ctx) {
      const tools = (ctx.live && ctx.live.tools[run.id]) || null;
      if (run === last && tools === lastTools && ctx.tainted === lastTaint) {
        // nothing of this run changed, but a worker below one of its delegate cards may have
        for (const item of run.items) if (item.kind === "tool" && item.name === "delegate") views.get("tool:" + item.id).update(item, turn, ctx);
        return;
      }
      if (nested && run !== last) {
        const model = run.model_answered && run.model_answered !== run.model_requested
          ? run.model_answered + " (asked: " + run.model_requested + ")" : run.model_requested;
        fill(head,
          el("span", { class: "run-k", text: "Worker" }),
          run.task_type ? el("span", { class: "tag", text: run.task_type }) : null,
          el("span", { class: "mono", text: model }),
          chip(statusText(run.status), statusClass(run.status)),
          el("span", { class: "mono dim", text: run.steps + (run.steps === 1 ? " step" : " steps") }),
          run.status !== "running" ? el("span", { class: "mono dim", text: est(run.cost_usd) }) : null,
          run.reason ? el("span", { class: "note warn", text: run.reason }) : null);
        setText(goal, run.goal || "");
        setHidden(goal, !run.goal);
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
        if (!v) { v = item.kind === "tool" ? toolView(actions) : messageView(); views.set(key, v); }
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
    },
  };
}

function turnView(actions) {
  const user = el("div", { class: "umsg" });
  const runs = el("div", { class: "turn-runs" });
  const waiting = el("p", { class: "note", hidden: true, text: "Waiting for the first event…" });
  const notes = el("ul", { class: "turn-notes", hidden: true });
  const foot = el("div", { class: "turn-foot mono" });
  const node = el("section", { class: "turn" }, user, runs, waiting, notes, foot);
  let root = null, last = null, lastLive = null, lastTaint = null;

  return {
    node,
    tick(now) { if (root) root.tick(now); },
    update(turn, ctx) {
      if (turn === last && ctx.live === lastLive && ctx.tainted === lastTaint) return;
      setText(user, turn.user ? turn.user.text : "");
      setHidden(user, !turn.user);
      const run = rootRun(turn);
      if (run) {
        if (!root) { root = runView(actions, false); runs.append(root.node); }
        root.update(run, turn, ctx);
      }
      setHidden(waiting, !!run || turn.status !== "running");

      const live = ctx.live;
      if (live !== lastLive) {
        const lines = [];
        if (live) {
          const seen = new Set();
          for (const n of live.notices) {
            if (seen.has(n.code)) continue;         // one line per kind of notice
            seen.add(n.code);
            lines.push(el("li", { class: n.level === "warn" ? "warn" : "", text: noticeText(n) }));
          }
          for (const h of live.hits) lines.push(el("li", { class: "warn", text: limitText(h) }));
        }
        fill(notes, lines);
        setHidden(notes, !lines.length);
      }

      const fb = fallbackOf(turn);
      const bits = [chip(statusText(turn.status), statusClass(turn.status))];
      if (turn.reason) bits.push(el("span", { class: "turn-reason", text: turn.reason }));
      bits.push(el("span", { text: turn.mode + " · " + turn.model }));
      const cost = costSoFar(turn);
      bits.push(el("span", { class: "turn-cost", text: est(cost) + (turn.cost_known === false ? " (incomplete: a price was missing)" : "") + (turn.status === "running" && cost != null ? " so far" : "") }));
      if (turn.status !== "running") bits.push(el("span", { class: "dim", text: tokens(turn.usage) }));
      const took = live && live.duration_ms != null ? live.duration_ms : turn.ended != null && turn.started != null ? (turn.ended - turn.started) * 1000 : null;
      if (took != null && took >= 0) bits.push(el("span", { class: "dim", text: ms(took) }));
      if (fb) bits.push(el("span", { class: "msg-fallback", text: "budget breaker: local " + (fb.model || "model") + " answered" }));
      fill(foot, bits);
      setClass(node, "turn turn-" + turn.status);
      last = turn;
      lastLive = live;
      lastTaint = ctx.tainted;
    },
  };
}

/* actions: {approve(turnId, approvalId, decision) -> Promise, loadResult(toolCallId) -> Promise<{result}>} */
export function createTranscript(actions) {
  const empty = el("div", { class: "empty", text: "Nothing here yet. Pick a mode and a model below and ask." });
  const node = el("div", { class: "transcript" }, empty);
  const views = new Map();

  return {
    node,
    tick(now) { for (const v of views.values()) v.tick(now); },
    /* turns: [Turn]; tainted: links render as text; lives: {turn id: live state of reduce.js} */
    render(turns, { tainted = false, lives = {} } = {}) {
      setHidden(empty, turns.length > 0);
      const seen = new Set();
      let prev = empty;
      for (const turn of turns) {
        let v = views.get(turn.id);
        if (!v) { v = turnView(actions); views.set(turn.id, v); }
        v.update(turn, { tainted, live: lives[turn.id] || null });
        if (prev.nextSibling !== v.node) node.insertBefore(v.node, prev.nextSibling);
        prev = v.node;
        seen.add(turn.id);
      }
      for (const [id, v] of views) if (!seen.has(id)) { v.node.remove(); views.delete(id); }
    },
  };
}
