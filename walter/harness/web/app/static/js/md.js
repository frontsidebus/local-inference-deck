/* A safe Markdown subset to DOM nodes: paragraphs, headings, lists, quotes, rules, code spans and fences,
   emphasis and links. No images (`![alt](address)` is shown as it was written), no raw markup, no tables.

   The module builds nodes only through the element factory it is given, h(tag, attrs, ...kids), where a
   kid is a string (text) or a node. It never reads the document, so it runs anywhere.

   Links: `link()` accepts https only and always writes the destination host after the link text, as text,
   so a label cannot hide where a link goes. In a tainted conversation (one that holds tool data) nothing
   becomes an anchor: the label and the URL are written out as text. */

const TRAILING = /[.,;:!?)\]}]+$/;
const BARE_URL = /^https?:\/\/[^\s<>"'`\\^{}|]+/i;
const ESCAPABLE = "\\`*_{}[]()#+-.!>~|";
const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([A-Za-z0-9_+.#-]*)\s*$/;
const HEADING = /^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const RULE = /^ {0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const QUOTE = /^ {0,3}>\s?(.*)$/;
const MAX_DEPTH = 6;

/* A parsed https URL, or null. */
export function safeUrl(target) {
  let url = null;
  try { url = new URL(String(target ?? "").trim()); } catch { return null; }
  return url.protocol === "https:" && url.hostname ? url : null;
}

export function link(h, target, text, { tainted = false } = {}) {
  const raw = String(target ?? "").trim();
  const label = String(text ?? "").trim() || raw;
  const url = safeUrl(raw);
  if (!url) return h("span", { class: "md-nolink" }, label === raw ? raw : label + " (" + raw + ")");
  if (tainted) return h("span", { class: "md-nolink" }, label === raw || label === url.href ? url.href : label + " (" + url.href + ")");
  const a = h("a", { rel: "noopener noreferrer", target: "_blank" }, label);
  a.href = url.href;
  return h("span", { class: "md-link" }, a, h("span", { class: "md-host" }, " (" + url.hostname + ")"));
}

function isWord(c) {
  return c !== undefined && /[\p{L}\p{N}]/u.test(c);
}

/* Inline text to a list of strings and nodes. `dead` remembers delimiters with no closer further on, so a
   text full of stray markers is still scanned once. */
function inline(h, text, opts, depth = 0, dead = {}) {
  const out = [];
  let buf = "";
  const flush = () => { if (buf) { out.push(buf); buf = ""; } };
  let i = 0;
  const n = text.length;
  while (i < n) {
    const c = text[i];
    if (c === "\\" && i + 1 < n && ESCAPABLE.includes(text[i + 1])) { buf += text[i + 1]; i += 2; continue; }

    if (c === "`") {
      let run = 1;
      while (text[i + run] === "`") run++;
      const fence = "`".repeat(run);
      let j = dead[fence] ? -1 : text.indexOf(fence, i + run);
      while (j >= 0 && text[j + run] === "`") {          // a longer run is not the closer
        let k = j;
        while (text[k] === "`") k++;
        j = text.indexOf(fence, k);
      }
      if (j >= 0) {
        flush();
        out.push(h("code", { class: "md-code-span" }, text.slice(i + run, j).replace(/^ (.*) $/s, "$1")));
        i = j + run;
        continue;
      }
      dead[fence] = true;
      buf += fence; i += run; continue;
    }

    // image syntax stays text, whole: no picture is ever loaded, and its address is not made a link either
    if (c === "!" && text[i + 1] === "[" && !dead["]("]) {
      const close = text.indexOf("](", i + 2);
      const end = close < 0 ? -1 : text.indexOf(")", close + 2);
      const label = close < 0 ? "" : text.slice(i + 2, close);
      if (end >= 0 && !label.includes("[") && !label.includes("\n")) {
        buf += text.slice(i, end + 1);
        i = end + 1;
        continue;
      }
    }

    if (c === "[" && !dead["]("]) {
      const close = text.indexOf("](", i + 1);
      if (close < 0) dead["]("] = true;
      const end = close < 0 ? -1 : text.indexOf(")", close + 2);
      const label = close < 0 ? "" : text.slice(i + 1, close);
      if (end >= 0 && !label.includes("[") && !label.includes("\n")) {
        const target = text.slice(close + 2, end).trim().split(/\s+/)[0] || "";
        if (target) {
          flush();
          out.push(link(h, target.replace(/^<|>$/g, ""), label, opts));
          i = end + 1;
          continue;
        }
      }
    }

    if ((c === "h" || c === "H") && !isWord(text[i - 1])) {
      const m = BARE_URL.exec(text.slice(i, i + 2100));
      if (m) {
        const url = m[0].replace(TRAILING, "");
        flush();
        out.push(link(h, url, url, opts));
        i += url.length;
        continue;
      }
    }

    if ((c === "*" || c === "_") && depth < MAX_DEPTH) {
      const double = text[i + 1] === c;
      const mark = double ? c + c : c;
      const after = text[i + mark.length];
      const opens = after !== undefined && !/\s/.test(after) && (c === "*" || !isWord(text[i - 1]));
      if (opens && !dead[mark]) {
        let j = text.indexOf(mark, i + mark.length + 1);
        // the closer follows a non-space; an underscore closer is not inside a word; a single marker is not half of a double
        while (j >= 0 && (/\s/.test(text[j - 1]) || (c === "_" && isWord(text[j + mark.length])) || (!double && (text[j + 1] === c || text[j - 1] === c)))) {
          j = text.indexOf(mark, j + mark.length + (!double && text[j + 1] === c ? 1 : 0));
        }
        if (j >= 0) {
          flush();
          out.push(h(double ? "strong" : "em", {}, ...inline(h, text.slice(i + mark.length, j), opts, depth + 1, {})));
          i = j + mark.length;
          continue;
        }
        if (text.indexOf(mark, i + mark.length) < 0) dead[mark] = true;
      }
      buf += mark; i += mark.length; continue;
    }

    buf += c; i++;
  }
  flush();
  return out;
}

function listTree(h, entries, opts) {
  // entries: [{indent, ordered, text}] -> lists nested by indentation
  const lists = [];
  const stack = [];
  const top = () => stack[stack.length - 1];
  for (const e of entries) {
    while (stack.length && e.indent < top().indent) stack.pop();
    if (stack.length === 1 && e.indent < top().indent + 2 && top().ordered !== e.ordered) stack.pop();
    if (!stack.length) {
      const lst = { indent: e.indent, ordered: e.ordered, kids: [] };
      lists.push(lst);
      stack.push(lst);
    } else if (e.indent >= top().indent + 2 && top().kids.length && stack.length < MAX_DEPTH) {
      const parent = top().kids[top().kids.length - 1];
      const sub = { indent: e.indent, ordered: e.ordered, kids: [] };
      parent.sub.push(sub);
      stack.push(sub);
    }
    top().kids.push({ text: e.text, sub: [] });
  }
  const build = (lst) => h(lst.ordered ? "ol" : "ul", { class: "md-list" },
    ...lst.kids.map((it) => h("li", {}, ...inline(h, it.text, opts), ...it.sub.map(build))));
  return lists.map(build);
}

/* text -> an array of block nodes */
export function render(text, { h, tainted = false } = {}) {
  if (typeof h !== "function") throw new Error("md.render needs an element factory");
  const opts = { tainted };
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0;
  const blockStart = (line) => FENCE.test(line) || HEADING.test(line) || RULE.test(line) || ITEM.test(line) || QUOTE.test(line);
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }

    const fence = FENCE.exec(line);
    if (fence) {
      const mark = fence[1][0], len = fence[1].length;
      const body = [];
      i++;
      // an open fence runs to the end: a streaming answer shows its code as code from the first line
      while (i < lines.length) {
        const t = lines[i].trim();
        if (t.length >= len && t === mark.repeat(t.length)) { i++; break; }
        body.push(lines[i]);
        i++;
      }
      out.push(h("pre", { class: "md-code", "data-lang": fence[2] || null }, h("code", {}, body.join("\n"))));
      continue;
    }

    const heading = HEADING.exec(line);
    if (heading) {
      const level = heading[1].length;
      out.push(h("h" + Math.min(6, level + 2), { class: "md-h md-h" + level }, ...inline(h, heading[2], opts)));
      i++;
      continue;
    }

    if (RULE.test(line)) { out.push(h("hr", { class: "md-rule" })); i++; continue; }

    if (ITEM.test(line)) {
      const entries = [];
      while (i < lines.length) {
        const m = ITEM.exec(lines[i]);
        if (m) {
          entries.push({ indent: m[1].replace(/\t/g, "    ").length, ordered: /\d/.test(m[2]), text: m[3] });
        } else if (lines[i].trim() && /^\s+/.test(lines[i]) && entries.length && !FENCE.test(lines[i])) {
          entries[entries.length - 1].text += "\n" + lines[i].trim();
        } else if (!lines[i].trim() && i + 1 < lines.length && ITEM.test(lines[i + 1])) {
          // a blank line between items keeps the list going
        } else break;
        i++;
      }
      out.push(...listTree(h, entries, opts));
      continue;
    }

    if (QUOTE.test(line)) {
      const body = [];
      while (i < lines.length && QUOTE.test(lines[i])) { body.push(QUOTE.exec(lines[i])[1]); i++; }
      out.push(h("blockquote", { class: "md-quote" }, ...inline(h, body.join("\n"), opts)));
      continue;
    }

    const para = [line];
    i++;
    while (i < lines.length && lines[i].trim() && !blockStart(lines[i])) { para.push(lines[i]); i++; }
    out.push(h("p", { class: "md-p" }, ...inline(h, para.join("\n"), opts)));
  }
  return out;
}
