/* Traces console - vanilla JS modules, no dependencies, no build step. */

import * as api from "./api.js";
import { $, $$, el, setClass, setHidden, setText } from "./dom.js";
import { VIEWS, parseHash } from "./state.js";
import * as overview from "./views/overview.js";
import * as search from "./views/search.js";
import * as sessions from "./views/sessions.js";

const views = { overview, search, sessions };
const root = $("#view");
let generation = 0;
let refreshTimer = null;
let refreshDue = false;

function setPill(node, cls, text) {
  setClass(node, "pill " + cls);
  setText($(".pill-text", node), text);
}

function banner(text) {
  const b = $("#banner");
  setText(b, text || "");
  setHidden(b, !text);
}

async function show(focusPanel, refresh = false) {
  const route = parseHash();
  const mine = ++generation;
  clearTimeout(refreshTimer);
  refreshDue = false;
  for (const tab of $$("#tabs .tab")) {
    const selected = tab.dataset.tab === route.view;
    if (tab.getAttribute("aria-selected") !== String(selected)) tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
  }
  root.setAttribute("aria-labelledby", "tab-" + route.view);
  document.title = "Traces · " + route.view + (route.arg ? " · " + route.arg : "");
  const ctx = {
    alive: () => mine === generation,
    // true on a timed refresh: the view keeps what is on screen until the new data is there
    refresh,
    // periodic refresh, skipped while the tab is hidden and run once when it becomes visible again
    refreshIn: (ms) => {
      refreshTimer = setTimeout(() => { if (document.hidden) refreshDue = true; else show(false, true); }, ms);
    },
  };
  try {
    await views[route.view].render(root, route, ctx);
    if (ctx.alive()) banner(null);
  } catch (e) {
    if (!ctx.alive()) return;
    // a failed background refresh leaves the last good view up and tries again; the status pill reports outages
    if (refresh && e && e.code !== "signed_out") { ctx.refreshIn(60000); return; }
    root.replaceChildren(el("div", { class: "empty note err", text: e && e.message ? e.message : "something went wrong" }));
    banner(e && e.code === "signed_out" ? e.message : null);
  }
  if (focusPanel && ctx.alive()) root.focus({ preventScroll: true });
}

/* Tabs follow the ARIA tabs pattern with manual activation: arrows move focus, Enter follows the link. */
function tabKeys(e) {
  const tabs = $$("#tabs .tab");
  const i = tabs.indexOf(document.activeElement);
  if (i < 0) return;
  let j = null;
  if (e.key === "ArrowRight") j = (i + 1) % tabs.length;
  else if (e.key === "ArrowLeft") j = (i - 1 + tabs.length) % tabs.length;
  else if (e.key === "Home") j = 0;
  else if (e.key === "End") j = tabs.length - 1;
  else if (e.key === " ") { e.preventDefault(); tabs[i].click(); return; }
  if (j == null) return;
  e.preventDefault();
  tabs[j].focus();
}

async function status() {
  try {
    const me = await api.get("/api/v1/me");
    const who = me.email || me.user;
    const v = $("#viewer");
    setText(v, who || "");
    setHidden(v, !who);
    setPill($("#status-pill"), me.quickwit_ready ? "pill-ok" : "pill-alert", me.quickwit_ready ? "STORE READY" : "STORE DOWN");
    const ask = $("#ask-pill");
    setHidden(ask, false);
    setPill(ask, me.ask.enabled ? "pill-info" : "pill-off", me.ask.enabled ? "ASK · " + String(me.ask.model).toUpperCase() : "ASK OFF");
    const why = me.ask.enabled ? "questions in plain language are translated to a query by " + me.ask.model : me.ask.problem || "natural-language search is off";
    if (ask.title !== why) ask.title = why;
  } catch (e) {
    setPill($("#status-pill"), "pill-alert", e.code === "signed_out" ? "SIGNED OUT" : "CONSOLE OFFLINE");
  }
}

document.addEventListener("visibilitychange", () => {
  // pause CSS animations while hidden; catch up on a refresh that came due meanwhile
  document.documentElement.classList.toggle("page-hidden", document.hidden);
  if (!document.hidden && refreshDue) show(false, true);
});
window.addEventListener("hashchange", () => show(true));
$("#tabs").addEventListener("keydown", tabKeys);
if (!VIEWS.includes(parseHash().view) || !location.hash) history.replaceState(null, "", "#/overview");
status();
setInterval(() => { if (!document.hidden) status(); }, 30000);
show(false);
