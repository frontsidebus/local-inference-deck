/* Formatting. Everything returns plain strings. */

export const int = (v) => (v == null ? "—" : Math.round(v).toLocaleString("en-US"));

export function si(v) {
  if (v == null) return "—";
  const a = Math.abs(v);
  if (a >= 1e9) return (v / 1e9).toFixed(2) + "G";
  if (a >= 1e6) return (v / 1e6).toFixed(a >= 1e7 ? 1 : 2) + "M";
  if (a >= 1e4) return (v / 1e3).toFixed(1) + "k";
  return Math.round(v).toLocaleString("en-US");
}

export function age(s) {
  if (s == null) return "—";
  if (s < 90) return Math.round(s) + "s";
  if (s < 5400) return Math.round(s / 60) + "m";
  if (s < 172800) return (s / 3600).toFixed(1) + "h";
  return (s / 86400).toFixed(1) + "d";
}

export function secs(v) {
  if (v == null) return "—";
  if (v < 1) return Math.round(v * 1000) + " ms";
  if (v < 120) return v.toFixed(v < 10 ? 2 : 1) + " s";
  return age(v);
}

/* milliseconds, as stored: "840 ms", "12.4 s", "3m" */
export const ms = (v) => (v == null || Number.isNaN(Number(v)) ? "—" : secs(Number(v) / 1000));

/* a file's size: "103 B", "1.8 kB", "1.0 MB" */
export function bytes(v) {
  if (typeof v !== "number" || !Number.isFinite(v) || v < 0) return "—";
  if (v < 1000) return Math.round(v) + " B";
  if (v < 1e6) return (v / 1e3).toFixed(1) + " kB";
  return (v / 1e6).toFixed(1) + " MB";
}

/* generation speed of a call (timing.completion_tps): "73.2 tok/s"; "" when it was not measured */
export const tps = (v) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v.toFixed(1) + " tok/s" : "");

export function usd(v) {
  if (v == null) return "—";
  if (v === 0) return "$0";
  if (Math.abs(v) < 0.01) return "$" + v.toFixed(4);
  return "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/* Every amount this app shows is an estimate, and says so. */
export const est = (v) => (v == null ? "cost unknown" : "est. " + usd(v));

const pad = (n) => String(n).padStart(2, "0");

/* epoch seconds or an RFC 3339 string -> "MM-DD HH:MM:SS" in UTC */
export function time(v) {
  if (v == null) return "—";
  const d = new Date(typeof v === "number" ? v * 1000 : v);
  if (Number.isNaN(d.getTime())) return String(v);
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
}

/* A value as text: arrays joined, objects as compact JSON, long values clipped. */
export function cell(v, max = 400) {
  if (v == null) return "";
  let s;
  if (Array.isArray(v)) s = v.map((x) => (x != null && typeof x === "object" ? JSON.stringify(x) : String(x))).join(", ");
  else if (typeof v === "object") s = JSON.stringify(v);
  else s = String(v);
  return s.length > max ? s.slice(0, max) + "…" : s;
}

/* JSON text re-indented when it parses, else as it is: a model's arguments are not always JSON. */
export function pretty(text) {
  if (typeof text !== "string") return JSON.stringify(text, null, 2) ?? "";
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

export function tokens(usage) {
  if (!usage) return "";
  const parts = [si(usage.prompt_tokens || 0) + " in", si(usage.completion_tokens || 0) + " out"];
  if (usage.cached_tokens) parts.push(si(usage.cached_tokens) + " cached");
  if (usage.reasoning_tokens) parts.push(si(usage.reasoning_tokens) + " reasoning");
  return parts.join(" · ");
}
