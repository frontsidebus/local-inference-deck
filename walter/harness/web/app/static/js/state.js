/* Hash routing and the values every view shares.
   Routes: #/                         a new chat
           #/c/<id>                   a conversation
           #/c/<id>?p=map&t=<turn id> a conversation with the inspector open on a turn (p: map | time)
           #/admin/<tab>              an admin page */

export const ADMIN_TABS = ["connections", "search", "models", "limits", "audit"];
/* Every admin route the hash may name. `routing` is the version 2 page: the route exists here, and the
   admin view lists the tab once it has the page (until then it opens the first tab). */
export const ADMIN_ROUTES = [...ADMIN_TABS, "routing"];
const CONV_ID = /^c_[0-9a-f]{16}$/;
const TURN_ID = /^t_[0-9a-f]{16}$/;
export const PANELS = ["map", "time"];

/* The query of a conversation route, #/c/<id>?p=map&t=<turn id>: the open panel and the turn it shows.
   Anything that is not one of the known values reads as null. */
function parseQuery(text) {
  const query = { p: null, t: null };
  for (const pair of String(text || "").split("&")) {
    const at = pair.indexOf("=");
    if (at < 0) continue;
    let value = "";
    try { value = decodeURIComponent(pair.slice(at + 1)); } catch { continue; }
    const key = pair.slice(0, at);
    if (key === "p" && query.p === null && PANELS.includes(value)) query.p = value;
    if (key === "t" && query.t === null && TURN_ID.test(value)) query.t = value;
  }
  return query;
}

export function parseHash(hash = location.hash) {
  const [path, ...rest] = String(hash || "").replace(/^#\/?/, "").split("?");
  const parts = path.split("/").map((p) => { try { return decodeURIComponent(p); } catch { return ""; } });
  const none = { p: null, t: null };
  if (parts[0] === "c" && CONV_ID.test(parts[1] || "")) return { view: "chat", id: parts[1], tab: null, query: parseQuery(rest.join("?")) };
  if (parts[0] === "admin") return { view: "admin", id: null, tab: ADMIN_ROUTES.includes(parts[1]) ? parts[1] : ADMIN_ROUTES[0], query: none };
  return { view: "chat", id: null, tab: null, query: none };
}

export function buildHash(route) {
  if (route.view === "admin") return "#/admin/" + (ADMIN_ROUTES.includes(route.tab) ? route.tab : ADMIN_ROUTES[0]);
  if (!route.id) return "#/";
  const q = route.query || {};
  const pairs = [];
  if (PANELS.includes(q.p)) pairs.push("p=" + q.p);
  if (typeof q.t === "string" && TURN_ID.test(q.t)) pairs.push("t=" + q.t);
  return "#/c/" + encodeURIComponent(route.id) + (pairs.length ? "?" + pairs.join("&") : "");
}

/* `replace` writes the route over the current history entry and has the router show it. `quiet` (with
   `replace`) only writes it: for a view that already shows what the address now says, such as the panel and
   the turn of the inspector. */
export function navigate(route, { replace = false, quiet = false } = {}) {
  const h = buildHash(route);
  if (h === location.hash) return;
  if (replace) {
    history.replaceState(null, "", h);
    if (!quiet) window.dispatchEvent(new HashChangeEvent("hashchange"));
  } else location.hash = h;
}

/* What the server said about the user and the catalogue, with change listeners. */
export function createStore(initial = {}) {
  let value = { ...initial };
  const subs = new Set();
  return {
    get: () => value,
    set(patch) {
      value = { ...value, ...patch };
      for (const fn of [...subs]) fn(value);
    },
    subscribe(fn) { subs.add(fn); return () => subs.delete(fn); },
  };
}

/* Something the page reads again and again: the catalogue, a list, the head of a conversation. Its reads
   overlap (a timer, the end of a turn, a change that was just made), and their answers do not arrive in the
   order they were asked for. `latest(ask, take)` answers `read(...args)`, which asks and hands the answer to
   `take(answer, ...args)` unless what the page holds is newer: a later read was taken already, or the page
   changed the thing itself since (`read.wrote()`, called when a change was made). An answer that a change
   overtook is not lost: the thing is read once more, unless a later read is on its way. When `read` is
   done, what the page holds is at least as new as the moment it was called. The failure of a read is thrown,
   unless its answer would have been dropped. Whatever is read more than once is read through this. */
export function latest(ask, take) {
  let asked = 0, held = 0;       // the number of the last read asked for, and of the last one that counts
  async function read(...args) {
    for (;;) {
      const mine = ++asked;
      let answer = null, failure = null;
      try { answer = await ask(...args); } catch (e) { failure = e || new Error("the read failed"); }
      if (mine > held) {
        if (failure) throw failure;
        held = mine;
        take(answer, ...args);
        return;
      }
      if (mine !== asked) return;
    }
  }
  read.wrote = () => { held = asked; };
  return read;
}

/* ---------- reading the catalogue ---------- */

/* The models a mode may run on: every one with the role, unavailable ones included (they are shown, disabled). */
export function modelsFor(catalogue, mode) {
  const role = mode === "orchestrator" ? "orchestrator" : "single";
  return ((catalogue && catalogue.models) || []).filter((m) => (m.roles || []).includes(role));
}

/* the configured default model of a mode: an id, or null */
const defaultModel = (catalogue, mode) => (mode === "orchestrator"
  ? catalogue && catalogue.orchestrator && catalogue.orchestrator.default
  : catalogue && catalogue.defaults && catalogue.defaults.model) ?? null;

/* The model a mode starts on: the wanted one when it may run there, else the configured default, else one of
   the default's route (a default that is local is stood in for by a local model, as the engine does it: 9.10),
   and only then the first there is. `leavesDeck` says when that took a local default to a frontier model. */
export function pickModel(catalogue, mode, wanted = null) {
  const usable = modelsFor(catalogue, mode).filter((m) => m.available);
  const has = (id) => id != null && usable.some((m) => m.id === id);
  if (has(wanted)) return wanted;
  const preferred = defaultModel(catalogue, mode);
  if (has(preferred)) return preferred;
  const asked = modelsFor(catalogue, mode).find((m) => m.id === preferred);
  const standIn = (asked && usable.find((m) => m.route === asked.route)) || usable[0];
  return standIn ? standIn.id : null;
}

/* {from, to}: the local default model and the frontier model of `config`, while no local model can take the
   default's place; else null. A chat in that state sends its text off the deck because nothing local is up. */
export function leavesDeck(catalogue, config) {
  if (!config) return null;
  const models = modelsFor(catalogue, config.mode);
  const from = models.find((m) => m.id === defaultModel(catalogue, config.mode));
  const to = models.find((m) => m.id === config.model);
  if (!from || !to || from.route !== "local" || to.route !== "frontier") return null;
  return models.some((m) => m.available && m.route === "local") ? null : { from, to };
}

/* The configuration of a chat that does not exist yet */
export function draftConfig(catalogue) {
  const mode = catalogue && catalogue.defaults && catalogue.defaults.mode === "orchestrator" ? "orchestrator" : "single";
  return { mode, model: pickModel(catalogue, mode), options: { web: true, servers: [] } };
}

export const onboardedServers = (catalogue) =>
  ((catalogue && catalogue.tools && catalogue.tools.servers) || []).filter((s) => s.kind === "onboarded");

/* key spend against the soft budget, and the user's spend today against the daily cap -> pill class and fractions */
export function budgetState(catalogue) {
  const b = (catalogue && catalogue.budget) || {};
  const l = (catalogue && catalogue.limits) || {};
  const frac = (a, m) => (typeof a === "number" && typeof m === "number" && m > 0 ? a / m : null);
  const key = b.known === false ? null : frac(b.spend_usd, b.soft_usd);
  const user = frac(l.user_spent_today_usd, l.user_daily_cost_usd);
  const worst = Math.max(key ?? 0, user ?? 0);
  const level = b.known === false ? "wait" : worst >= 1 ? "alert" : worst >= 0.8 ? "degraded" : "ok";
  return { known: b.known !== false, key, user, level };
}
