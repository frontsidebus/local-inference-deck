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

export function bytes(v) {
  if (v == null) return "—";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (Math.abs(v) >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return (v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)) + " " + u[i];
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

export function usd(v) {
  if (v == null) return "—";
  if (v === 0) return "$0";
  if (Math.abs(v) < 0.01) return "$" + v.toFixed(4);
  return "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export const pct = (v) => (v == null ? "—" : (v * 100).toFixed(v > 0 && v < 0.1 ? 1 : 0) + "%");

/* seconds relative to a moment: "+4.0 s", "0" */
export function offset(v) {
  if (v == null || Number.isNaN(v)) return "—";
  if (v === 0) return "0";
  return (v < 0 ? "\u2212" : "+") + secs(Math.abs(v));
}

const pad = (n) => String(n).padStart(2, "0");

/* epoch seconds or an RFC 3339 string -> "MM-DD HH:MM:SS" in UTC */
export function time(v, withMs = false) {
  if (v == null) return "—";
  const d = new Date(typeof v === "number" ? v * 1000 : v);
  if (Number.isNaN(d.getTime())) return String(v);
  const base = `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  return withMs ? base + "." + String(d.getUTCMilliseconds()).padStart(3, "0") : base;
}

/* an RFC 3339 string or epoch seconds -> epoch seconds, or null */
export function toEpoch(v) {
  if (typeof v === "number") return v;
  const t = Date.parse(v);
  return Number.isNaN(t) ? null : t / 1000;
}

export function bucketLabel(t, stepS) {
  const d = new Date(t * 1000);
  const day = `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
  if (stepS >= 86400) return day;
  const hm = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
  return stepS >= 60 ? `${day} ${hm}` : `${hm}:${pad(d.getUTCSeconds())}`;
}

/* epoch seconds -> "YYYY-MM-DD HH:MM[:SS]" in UTC, the form parseUtc reads back.
   Seconds are kept when set, so a range zoomed from a chart survives Apply unchanged. */
export function formatUtc(t) {
  const d = new Date(Math.floor(t) * 1000);
  const s = d.getUTCSeconds();
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}` + (s ? ":" + pad(s) : "");
}

const UNIT_S = { s: 1, m: 60, h: 3600, d: 86400, w: 604800 };
const ABS_RE = /^(\d{4})-(\d{2})-(\d{2})(?:(?:\s+|t)(\d{2}):(\d{2})(?::(\d{2}))?z?)?$/i;
const REL_RE = /^now(?:\s*-\s*(\d+)([smhdw]))?$/i;
const MIN_S = Date.UTC(2000, 0, 1) / 1000, MAX_S = Date.UTC(2101, 0, 1) / 1000;

/* "YYYY-MM-DD[ HH:MM[:SS]]" (UTC), "now" or "now-<n><s|m|h|d|w>" -> epoch seconds, else null.
   A date without a time is midnight; with `end` it is the next midnight, so a "to" date covers its whole day.
   Fields are checked by hand because Date.parse reads a bare date-time as local time and rolls 02-30 into March. */
export function parseUtc(text, nowS, { end = false } = {}) {
  const s = String(text ?? "").trim();
  const rel = REL_RE.exec(s);
  if (rel) {
    const t = Math.floor(nowS) - (rel[1] ? Number(rel[1]) * UNIT_S[rel[2].toLowerCase()] : 0);
    return t >= MIN_S && t < MAX_S ? t : null;
  }
  const m = ABS_RE.exec(s);
  if (!m) return null;
  const [y, mo, d, h, mi, sec] = m.slice(1).map((v) => Number(v ?? 0));
  if (y < 2000 || y > 2100) return null;
  const date = new Date(Date.UTC(y, mo - 1, d, h, mi, sec));
  if (date.getUTCMonth() !== mo - 1 || date.getUTCDate() !== d || date.getUTCHours() !== h || date.getUTCMinutes() !== mi || date.getUTCSeconds() !== sec) return null;
  return date.getTime() / 1000 + (end && m[4] == null ? 86400 : 0);
}

/* A cell value as text: arrays joined, objects as compact JSON, long values clipped. */
export function cell(v, max = 240) {
  if (v == null) return "";
  let s;
  if (Array.isArray(v)) s = v.map((x) => (x != null && typeof x === "object" ? JSON.stringify(x) : String(x))).join(", ");
  else if (typeof v === "object") s = JSON.stringify(v);
  else s = String(v);
  return s.length > max ? s.slice(0, max - 1) + "…" : s;
}

/* A field's value the way a table shows it: durations, money and counts in their units. */
const AS_MS = new Set(["duration_ms", "ttft_ms"]);
const AS_INT = new Set(["prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens", "message_count"]);
export function fieldText(field, v, max = 240) {
  if (v == null || v === "") return "";
  if (field === "timestamp") return time(v, true);
  if (typeof v === "number") {
    if (AS_MS.has(field)) return ms(v);
    if (field === "cost_usd") return usd(v);
    if (AS_INT.has(field)) return int(v);
    if (field === "tokens_per_s") return v.toFixed(1);
  }
  return cell(v, max);
}

/* Read "a.b.c" from nested objects or flat dotted keys. */
export function pick(obj, path) {
  if (obj == null || typeof obj !== "object") return undefined;
  if (Object.prototype.hasOwnProperty.call(obj, path)) return obj[path];
  const parts = path.split(".");
  for (let i = parts.length - 1; i > 0; i--) {
    const head = parts.slice(0, i).join(".");
    if (Object.prototype.hasOwnProperty.call(obj, head)) {
      const v = pick(obj[head], parts.slice(i).join("."));
      if (v !== undefined) return v;
    }
  }
  return undefined;
}

export function flatten(obj, prefix = "", out = []) {
  for (const [k, v] of Object.entries(obj || {})) {
    const key = prefix ? prefix + "." + k : k;
    if (v != null && typeof v === "object" && !Array.isArray(v)) flatten(v, key, out);
    else out.push([key, v]);
  }
  return out;
}

/* Quickwit term or phrase for a value. */
export function qvalue(v) {
  const s = String(v);
  return /^[A-Za-z0-9_.\-]+$/.test(s) ? s : '"' + s.replace(/\\/g, "\\\\").replace(/"/g, '\\"') + '"';
}

/* The readable text of a chat message's `content`: a string, or a list of typed parts. */
export function contentText(content) {
  if (content == null) return "";
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return JSON.stringify(content, null, 2);
  return content.map((p) => {
    if (typeof p === "string") return p;
    if (p == null || typeof p !== "object") return String(p);
    if (typeof p.text === "string") return p.text;
    if (typeof p.thinking === "string") return "[thinking] " + p.thinking;
    if (p.type === "tool_use") return `[tool_use ${p.name}] ` + JSON.stringify(p.input, null, 2);
    if (p.type === "tool_result") return "[tool_result] " + contentText(p.content);
    if (typeof p.content === "string" || Array.isArray(p.content)) return contentText(p.content);
    return JSON.stringify(p, null, 2);
  }).filter(Boolean).join("\n");
}

/* A request as stored in `request_json` -> [{role, text}], or null when it is not that shape. */
export function conversation(requestJson) {
  let d;
  try { d = JSON.parse(requestJson); } catch { return null; }
  if (!d || typeof d !== "object") return null;
  const out = [];
  if (d.system != null) out.push({ role: "system", text: contentText(d.system) });
  const msgs = typeof d.messages === "string" ? [{ role: "user", content: d.messages }] : d.messages;
  if (!Array.isArray(msgs)) return out.length ? out : null;
  for (const m of msgs) {
    if (typeof m === "string") { out.push({ role: "message", text: m }); continue; }
    if (!m || typeof m !== "object") continue;
    const parts = [];
    if (m.content != null) parts.push(contentText(m.content));
    for (const c of Array.isArray(m.tool_calls) ? m.tool_calls : []) {
      const fn = (c && c.function) || c || {};
      const args = typeof fn.arguments === "string" ? fn.arguments : JSON.stringify(fn.arguments ?? fn.input ?? null);
      parts.push(`[tool_call ${fn.name ?? "?"}] ${args}`);
    }
    if (m.content == null && !m.tool_calls && m.type) parts.push(JSON.stringify(m, null, 2));
    const text = parts.filter(Boolean).join("\n");
    if (text) out.push({ role: String(m.role || m.type || "message"), text, name: typeof m.name === "string" ? m.name : null });
  }
  return out.length ? out : null;
}
