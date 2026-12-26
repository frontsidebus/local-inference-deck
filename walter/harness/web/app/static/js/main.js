/* Web harness - vanilla JS modules, no dependencies, no build step. */

import * as api from "./api.js";
import { $, el, fill, nobodyFocused, setClass, setHidden, setText } from "./dom.js";
import { usd } from "./fmt.js";
import { modelsOff } from "./reduce.js";
import { budgetState, createStore, latest, parseHash } from "./state.js";
import * as admin from "./views/admin.js";
import { createChat } from "./views/chat.js";
import { createSidebar } from "./views/sidebar.js";
import { holdText, modelsOffText } from "./words.js";

const CATALOGUE_MS = 60000;
const LIST_MS = 30000;

const store = createStore({ me: null, catalogue: null });
const root = $("#view");
const side = $("#sidebar");
const sidebar = createSidebar();
let generation = 0;
let shown = null;
let offline = false;
let streamState = "idle";

function setPill(node, cls, text, title = "") {
  setClass(node, "pill " + cls);
  setText($(".pill-text", node), text);
  if (node.title !== title) node.title = title;
}

function banner(text) {
  const b = $("#banner");
  setText(b, text || "");
  setHidden(b, !text);
}

function drawConnection() {
  const pill = $("#status-pill");
  if (offline) return setPill(pill, "pill-alert", offline === "signed_out" ? "SIGNED OUT" : "OFFLINE", offline === "signed_out" ? "Reload the page to sign in again." : "The harness does not answer.");
  if (streamState === "live" || streamState === "connecting") return setPill(pill, "pill-info", "STREAMING", "A turn is running; its events arrive as they happen.");
  if (streamState === "reconnecting" || streamState === "waiting") return setPill(pill, "pill-degraded", "RECONNECTING", "The event stream dropped. The turn runs on; the page catches up when it is back.");
  setPill(pill, "pill-ok", "ONLINE");
}

function drawBudget() {
  const pill = $("#budget-pill");
  const cat = store.get().catalogue;
  if (!cat) return;
  const b = cat.budget || {};
  const l = cat.limits || {};
  const s = budgetState(cat);
  const key = s.known ? "KEY " + usd(b.spend_usd ?? 0) + (b.soft_usd != null ? " / " + usd(b.soft_usd) : "") : "KEY SPEND UNKNOWN";
  const you = "YOU " + usd(l.user_spent_today_usd ?? 0) + (l.user_daily_cost_usd != null ? " / " + usd(l.user_daily_cost_usd) : "");
  setHidden(pill, false);
  setPill(pill, "pill-" + s.level, key + " · " + you + " EST.",
    (s.known ? "Spend of the harness's gateway key against its soft budget; beyond it the budget breaker answers with a local model. "
             : "The key's spend could not be read from the gateway. ") +
    "Your estimated spend of the last 24 hours against the daily cap. Ceiling per turn: " + usd(l.turn_cost_usd) + ". All amounts are estimates.");
}

/* Shown to every user while a model of the index is held or down, so nobody wonders why a task is slower
   today or ran on another model: "coder-fast is off; workers use coder". */
function drawModels() {
  const pill = $("#models-pill");
  const off = modelsOff(store.get().catalogue);
  setHidden(pill, !off.length);
  if (!off.length) return;
  const why = off.map((m) => {
    const wait = typeof m.retry_in_s === "number" && m.retry_in_s > 0 ? "; it is tried again in " + Math.ceil(m.retry_in_s) + " s" : "";
    return m.id + ": " + (m.hold ? "switched off by an admin (" + holdText(m.hold) + ")" : "not answering" + wait) +
      (m.instead ? ". Workers that would run on it use " + m.instead + "." : ".");
  });
  setPill(pill, "pill-degraded", modelsOffText(off), why.join(" "));
}

/* read every minute, at a turn's end, when the tab is looked at again and after a change of a team or a hold */
const readCatalogue = latest(() => api.get("/api/v1/catalogue"), (catalogue) => {
  offline = false;
  store.set({ catalogue });
});

async function refreshCatalogue() {
  try {
    await readCatalogue();
  } catch (e) {
    offline = e && e.code === "signed_out" ? "signed_out" : e && e.code === "network" ? "network" : offline;
  }
  drawConnection();
}

const chat = createChat({
  store,
  sidebar,
  setConnection: (s) => { streamState = s; drawConnection(); },
  setBanner: banner,
  refreshCatalogue,
});

/* `focus`: the reader went to another address, and the keyboard goes along to the view, once it is there. It
   is taken from nobody: a view can take seconds to load, and a reader who went to a field meanwhile is
   writing there. So it moves only while it is on nothing or still on the link that was used; and a new chat
   has put it into its message box. */
async function show(focus) {
  const used = document.activeElement;
  const route = parseHash();
  const mine = ++generation;
  const me = store.get().me;
  for (const [id, view] of [["nav-chat", "chat"], ["nav-admin", "admin"]]) {
    const a = $("#" + id);
    if (route.view === view) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  document.title = "Harness · " + (route.view === "admin" ? "admin · " + route.tab : "chat");
  if (route.view === "admin") {
    if (shown === "chat") chat.close();
    shown = "admin";
    setHidden(side, true);
    setClass(root, "view-admin");
    banner(null);
    await admin.render(root, route.tab, {
      alive: () => mine === generation,
      isAdmin: !!(me && me.user && me.user.is_admin),
      catalogue: () => store.get().catalogue,
      refreshCatalogue,
    });
  } else {
    if (shown !== "chat") {
      shown = "chat";
      setHidden(side, false);
      setClass(root, "view-chat");
      fill(root, chat.node);
    }
    await chat.open(route.id, route.query);
  }
  if (!focus || mine !== generation || (route.view === "chat" && !route.id)) return;
  const at = document.activeElement;
  if (nobodyFocused() || (at === used && at.tagName === "A")) root.focus({ preventScroll: true });
}

async function boot() {
  fill(side, sidebar.node);
  let me = null;
  try {
    me = await api.get("/api/v1/me");
  } catch (e) {
    offline = e && e.code === "signed_out" ? "signed_out" : "network";
    drawConnection();
    fill(root, el("div", { class: "empty note err", text: e && e.message ? e.message : "the harness is unreachable" }));
    banner(e && e.code === "signed_out" ? e.message : null);
    return;
  }
  store.set({ me });
  const who = (me.user && (me.user.display || me.user.email || me.user.id)) || "";
  const v = $("#viewer");
  setText(v, who + (me.user && me.user.is_admin ? " · admin" : "") + (me.dev ? " · dev" : ""));
  v.title = "Signed in as " + ((me.user && me.user.id) || "") + (me.version ? " · harness " + me.version : "");
  setHidden(v, !who);
  setHidden($("#nav-admin"), !(me.user && me.user.is_admin));
  store.subscribe(drawBudget);
  store.subscribe(drawModels);
  await refreshCatalogue();
  sidebar.refresh();
  window.addEventListener("hashchange", () => show(true));
  document.addEventListener("visibilitychange", () => {
    // pause CSS animations while hidden; catch up when the tab is looked at again
    document.documentElement.classList.toggle("page-hidden", document.hidden);
    if (!document.hidden) { refreshCatalogue(); sidebar.refresh(); }
  });
  setInterval(() => { if (!document.hidden) refreshCatalogue(); }, CATALOGUE_MS);
  setInterval(() => { if (!document.hidden && shown === "chat") sidebar.refresh(); }, LIST_MS);
  if (!location.hash) history.replaceState(null, "", "#/");
  show(false);
}

boot();
