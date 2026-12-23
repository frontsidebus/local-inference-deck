/* Hash routing and the shared time-range model.
   Route: #/<view>[/<arg>][?k=v&...]   e.g. #/search?i=spark-llm-calls&q=status%3Afailure&r=24h */

import { button, el, on } from "./dom.js";
import { formatUtc, parseUtc } from "./fmt.js";

export const VIEWS = ["overview", "search", "sessions"];
export const PRESETS = [["15m", 900], ["1h", 3600], ["6h", 21600], ["24h", 86400], ["7d", 604800], ["30d", 2592000]];
const PRESET_S = Object.fromEntries(PRESETS);

export function parseHash(hash = location.hash) {
  const raw = hash.replace(/^#\/?/, "");
  const [path, qs = ""] = raw.split("?");
  const [view, ...rest] = path.split("/").map((p) => { try { return decodeURIComponent(p); } catch { return ""; } });
  return { view: VIEWS.includes(view) ? view : "overview", arg: rest.join("/") || null, params: Object.fromEntries(new URLSearchParams(qs)) };
}

export function buildHash(view, arg = null, params = {}) {
  const qs = new URLSearchParams(Object.entries(params).filter(([, v]) => v != null && v !== "")).toString();
  return "#/" + view + (arg ? "/" + encodeURIComponent(arg) : "") + (qs ? "?" + qs : "");
}

export function navigate(view, arg = null, params = {}, { replace = false } = {}) {
  const h = buildHash(view, arg, params);
  if (h === location.hash) return;
  if (replace) history.replaceState(null, "", h);
  else location.hash = h;
  if (replace) window.dispatchEvent(new HashChangeEvent("hashchange"));
}

/* {r} preset or explicit {from,to} (epoch seconds) -> absolute range */
export function resolveRange(params, fallback = "24h") {
  const from = Number(params.from), to = Number(params.to);
  if (Number.isFinite(from) && Number.isFinite(to) && from > 0 && to > from) return { from, to, preset: null };
  const preset = Object.hasOwn(PRESET_S, params.r ?? "") ? params.r : fallback;
  const now = Math.floor(Date.now() / 1000) + 1;
  return { from: now - PRESET_S[preset], to: now, preset };
}

export const rangeParams = (range) => (range.preset ? { r: range.preset } : { from: range.from, to: range.to });

/* Typed custom range -> {from, to} in epoch seconds, or {error}. An empty "to" means now. */
export function checkRange(fromText, toText, nowS) {
  const from = parseUtc(fromText, nowS);
  if (from == null) return { error: String(fromText ?? "").trim() ? "From: use YYYY-MM-DD HH:MM or now-6h" : "From is required" };
  const to = String(toText ?? "").trim() ? parseUtc(toText, nowS, { end: true }) : Math.floor(nowS);
  if (to == null) return { error: "To: use YYYY-MM-DD HH:MM or now" };
  if (to <= from) return { error: "To must be after From" };
  return { from, to };
}

/* Preset select plus typed custom from/to (UTC). Calls onChange with route params.
   Custom values are committed only by Apply or Enter: onChange navigates and rebuilds the picker,
   so committing on every edit would pull the field out from under the user. */
export function rangePicker(range, onChange) {
  const sel = el("select", { "aria-label": "Range preset" },
    PRESETS.map(([p]) => el("option", { value: p, text: "last " + p, selected: range.preset === p })),
    el("option", { value: "custom", text: "custom (UTC)", selected: !range.preset }));
  const field = (label, placeholder) => el("input", { type: "text", inputmode: "text", autocomplete: "off", spellcheck: "false", "aria-label": label, placeholder });
  const from = field("From (UTC)", "YYYY-MM-DD HH:MM or now-6h");
  const to = field("To (UTC), empty for now", "YYYY-MM-DD HH:MM or now");
  const note = el("span", { class: "note err", role: "status", "aria-live": "polite" });
  const clear = () => { note.textContent = ""; from.removeAttribute("aria-invalid"); to.removeAttribute("aria-invalid"); };
  const restore = () => { from.value = formatUtc(range.from); to.value = formatUtc(range.to); clear(); };
  const apply = () => {
    const now = Math.floor(Date.now() / 1000);
    const res = checkRange(from.value, to.value, now);
    clear();
    if (!res.error) return onChange({ from: res.from, to: res.to });
    const bad = parseUtc(from.value, now) == null ? from : to;
    note.textContent = res.error;
    bad.setAttribute("aria-invalid", "true");
    bad.focus();
  };
  const custom = el("span", { class: "toolbar", hidden: !!range.preset }, from, to, button("Apply", apply, { class: "btn btn-go" }), note);
  restore();
  on(sel, "change", () => {
    custom.hidden = sel.value !== "custom";
    if (custom.hidden) return onChange({ r: sel.value });
    restore();
    from.focus();
  });
  for (const f of [from, to]) {
    on(f, "input", clear);
    on(f, "keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); apply(); }
      else if (e.key === "Escape") restore();
    });
  }
  return el("div", { class: "fld rng", role: "group", "aria-label": "Time range" },
    el("span", { "aria-hidden": "true", text: "Range" }), el("span", { class: "toolbar" }, sel, custom));
}
