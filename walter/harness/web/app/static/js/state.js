/* Hash routing and the values every view shares.
   Routes: #/            a new chat
           #/c/<id>      a conversation
           #/admin/<tab> an admin page */

export const ADMIN_TABS = ["connections", "search", "models", "limits", "audit"];
const CONV_ID = /^c_[0-9a-f]{16}$/;

export function parseHash(hash = location.hash) {
  const raw = String(hash || "").replace(/^#\/?/, "").split("?")[0];
  const parts = raw.split("/").map((p) => { try { return decodeURIComponent(p); } catch { return ""; } });
  if (parts[0] === "c" && CONV_ID.test(parts[1] || "")) return { view: "chat", id: parts[1], tab: null };
  if (parts[0] === "admin") return { view: "admin", id: null, tab: ADMIN_TABS.includes(parts[1]) ? parts[1] : ADMIN_TABS[0] };
  return { view: "chat", id: null, tab: null };
}

export function buildHash(route) {
  if (route.view === "admin") return "#/admin/" + (ADMIN_TABS.includes(route.tab) ? route.tab : ADMIN_TABS[0]);
  return route.id ? "#/c/" + encodeURIComponent(route.id) : "#/";
}

export function navigate(route, { replace = false } = {}) {
  const h = buildHash(route);
  if (h === location.hash) return;
  if (replace) {
    history.replaceState(null, "", h);
    window.dispatchEvent(new HashChangeEvent("hashchange"));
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

/* ---------- reading the catalogue ---------- */

/* The models a mode may run on: every one with the role, unavailable ones included (they are shown, disabled). */
export function modelsFor(catalogue, mode) {
  const role = mode === "orchestrator" ? "orchestrator" : "single";
  return ((catalogue && catalogue.models) || []).filter((m) => (m.roles || []).includes(role));
}

/* The model a mode starts on: the wanted one when it may run there, else the configured default, else the first. */
export function pickModel(catalogue, mode, wanted = null) {
  const usable = modelsFor(catalogue, mode).filter((m) => m.available);
  const has = (id) => id != null && usable.some((m) => m.id === id);
  if (has(wanted)) return wanted;
  const preferred = mode === "orchestrator"
    ? catalogue && catalogue.orchestrator && catalogue.orchestrator.default
    : catalogue && catalogue.defaults && catalogue.defaults.model;
  if (has(preferred)) return preferred;
  return usable.length ? usable[0].id : null;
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
