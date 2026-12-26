import assert from "node:assert/strict";
import test from "node:test";
import { load } from "./common.mjs";

const md = await load("md.js");

/* The element factory the module is given: plain objects, no document anywhere. */
const h = (tag, attrs = {}, ...kids) => ({ tag, attrs: Object.fromEntries(Object.entries(attrs || {}).filter(([, v]) => v != null)), kids });
const walk = (nodes, out = []) => { for (const n of nodes) if (n && typeof n === "object") { out.push(n); walk(n.kids, out); } return out; };
const text = (n) => (typeof n === "string" ? n : n.kids.map(text).join(""));
const render = (src, tainted = false) => md.render(src, { h, tainted });
const tags = (nodes) => walk(nodes).map((n) => n.tag);
const anchors = (nodes) => walk(nodes).filter((n) => n.tag === "a");
const all = (nodes) => nodes.map(text).join("\n");

const ALLOWED_TAGS = new Set(["p", "h3", "h4", "h5", "h6", "ul", "ol", "li", "pre", "code", "strong", "em", "a", "span", "blockquote", "hr"]);
const ALLOWED_ATTRS = new Set(["class", "rel", "target", "data-lang"]);

test("a link shows its destination host after the link text", () => {
  const out = render("Read [the docs](https://docs.example.com/a?b=1#c) first.");
  const [a] = anchors(out);
  assert.equal(a.href, "https://docs.example.com/a?b=1#c");
  assert.equal(text(a), "the docs");
  assert.deepEqual(a.attrs, { rel: "noopener noreferrer", target: "_blank" });
  assert.equal(all(out), "Read the docs (docs.example.com) first.");
  const wrap = walk(out).find((n) => n.attrs.class === "md-link");
  assert.equal(wrap.kids[0], a);
  assert.equal(wrap.kids[1].tag, "span", "the host is text beside the anchor, not part of it");
  assert.equal(text(wrap.kids[1]), " (docs.example.com)");
});

test("a label cannot hide where a link goes", () => {
  assert.equal(all(render("[https://good.example.com](https://evil.example.net/x)")), "https://good.example.com (evil.example.net)");
  const out = render("[sign in](https://good.example.com@evil.example.net/login)");
  assert.equal(text(walk(out).find((n) => n.attrs.class === "md-host")), " (evil.example.net)");
  assert.match(all(render("[x](https://EXAMPLE.com./a)")), /\(example\.com\.\)/);
  assert.match(all(render("[x](https://exämple.com/)")), /\(xn--exmple-cua\.com\)/, "the host is shown the way the browser will resolve it");
});

test("a bare https URL becomes a link, without the punctuation that follows it", () => {
  const out = render("See https://example.com/llama.cpp/releases). Also (https://example.com/a?b=c), done.");
  assert.deepEqual(anchors(out).map((a) => a.href), ["https://example.com/llama.cpp/releases", "https://example.com/a?b=c"]);
  assert.match(all(out), /releases \(example\.com\)\)\. Also/);
});

test("only https makes an anchor", () => {
  const refused = [
    "[a](http://example.com/)", "[a](javascript:alert(1))", "[a](JaVaScRiPt:alert(1))", "[a](data:text/html,x)",
    "[a](ftp://example.com/x)", "[a](/relative)", "[a](//example.com/x)", "[a](vbscript:x)", "[a](file:///etc/passwd)",
    "[a]( javascript:alert(1) )", "[a](https:)", "[a](mailto:alice@example.com)", "http://example.com/plain",
    "[a](blob:https://example.com/x)", "[a](\tjavascript:alert(1))",
  ];
  for (const src of refused) {
    const out = render(src);
    assert.deepEqual(anchors(out), [], src);
    assert.ok(all(out).includes("a") || all(out).includes("http://example.com/plain"), src);
  }
  assert.equal(all(render("[click](javascript:alert(1))")), "click (javascript:alert(1))", "the refused target is written out as text");
  for (const a of anchors(render(refused.join("\n\n") + "\n\n[ok](https://example.com/)"))) assert.ok(a.href.startsWith("https://"));
});

test("in a tainted conversation nothing is an anchor", () => {
  const src = "Read [the docs](https://docs.example.com/a) or https://example.com/b.";
  assert.equal(anchors(render(src)).length, 2);
  const out = render(src, true);
  assert.deepEqual(anchors(out), []);
  assert.equal(all(out), "Read the docs (https://docs.example.com/a) or https://example.com/b.", "the text and the URL, as plain text");
  assert.ok(!tags(out).includes("a"));
});

test("no images and no markup from the text", () => {
  const out = render("![alt](https://example.com/x.png)\n\n<script>alert(1)</script> <img src=x onerror=alert(1)>\n\n<a href=\"javascript:x\">y</a>");
  assert.ok(!tags(out).includes("img"));
  assert.ok(!tags(out).includes("script"));
  assert.match(all(out), /<script>alert\(1\)<\/script> <img src=x onerror=alert\(1\)>/, "angle brackets stay text");
  assert.deepEqual(anchors(out), [], "an image is not even a link");
});

test("image syntax stays text", () => {
  for (const tainted of [false, true]) {
    const out = render("Look: ![a chart](https://example.com/x.png?d=secret) and ![](https://example.com/y.png).\n\n- ![in a list](https://example.com/z.png)\n\n# ![in a heading](https://example.com/h.png)", tainted);
    assert.ok(!tags(out).includes("img"));
    assert.deepEqual(anchors(out), [], "neither a picture nor an anchor to it");
    assert.ok(!tags(out).includes("span"), "its address is not handed to link() at all");
    const said = all(out);
    assert.match(said, /Look: !\[a chart\]\(https:\/\/example\.com\/x\.png\?d=secret\) and !\[\]\(https:\/\/example\.com\/y\.png\)\./);
    assert.match(said, /!\[in a list\]\(https:\/\/example\.com\/z\.png\)/);
    assert.match(said, /!\[in a heading\]\(https:\/\/example\.com\/h\.png\)/);
  }
  // an exclamation mark before an ordinary link is still a link, and a link after an image is one too
  const mixed = render("Wow! [docs](https://docs.example.com/a) ![x](https://example.com/x.png) [more](https://example.com/b)");
  assert.deepEqual(anchors(mixed).map((a) => a.href), ["https://docs.example.com/a", "https://example.com/b"]);
  // the escaped opener an artifact is stored with (9.12) reads as the same text
  const stored = render("!\\[x](https://example.com/x.png)", true);
  assert.deepEqual(anchors(stored), []);
  assert.ok(!tags(stored).includes("img"));
});

test("only the subset's elements and attributes are ever built", () => {
  const nasty = [
    "# h1\n## h2\n### h3\n#### h4\n##### h5\n###### h6\n####### seven",
    "- a\n  - b\n    1. c\n- d\n\n1. one\n2) two\n\n> quote **bold**\n> more\n\n---\n***\n___",
    "```js\nlet x = '<b>';\n```\n~~~\ntilde\n~~~\n```\nnever closed",
    "*em* **strong** ***both*** _under_ __dunder__ snake_case_name 2*3*4 `code` ``a ` b`` \\*not\\*",
    "[a](https://example.com) [b](<https://example.com/x y>) [c] (d) [e]() []() [[f]](https://example.com)",
    "\u0000\u202e[rtl](https://example.com/\u202e)", "[" .repeat(50) + "]".repeat(50), "*".repeat(301), "`".repeat(77),
  ].join("\n\n");
  for (const tainted of [false, true]) {
    for (const n of walk(render(nasty, tainted))) {
      assert.ok(ALLOWED_TAGS.has(n.tag), "tag " + n.tag);
      for (const k of Object.keys(n.attrs)) assert.ok(ALLOWED_ATTRS.has(k), "attribute " + k);
      if (n.tag === "a") assert.ok(n.href.startsWith("https://"));
    }
  }
});

test("blocks: headings, paragraphs, lists, quotes, rules", () => {
  const out = render("# Title\n\nFirst line\nsecond line\n\n- one\n- two\n  - nested\n    more of nested\n- three\n\n1. a\n2. b\n\n> said\n\n---\nend");
  assert.deepEqual(out.map((n) => n.tag), ["h3", "p", "ul", "ol", "blockquote", "hr", "p"]);
  assert.equal(text(out[0]), "Title");
  assert.equal(text(out[1]), "First line\nsecond line", "a line break stays a line break");
  const [one, two, three] = out[2].kids;
  assert.deepEqual([text(one), text(three)], ["one", "three"]);
  assert.equal(two.kids.at(-1).tag, "ul");
  assert.equal(text(two.kids.at(-1)), "nested\nmore of nested");
  assert.deepEqual(out[3].kids.map(text), ["a", "b"]);
  assert.deepEqual(render("####### seven").map((n) => n.tag), ["p"]);
  assert.deepEqual(render("- a\n\n- b\n1. c").map((n) => n.tag), ["ul", "ol"]);
  assert.deepEqual(render(""), []);
  assert.deepEqual(render(null), []);
});

test("code is kept as written", () => {
  const out = render("Run `a * b * c` then:\n\n```python\nx = \"**not bold**\"\n[not a link](https://example.com)\n```\nafter");
  assert.deepEqual(out.map((n) => n.tag), ["p", "pre", "p"]);
  assert.equal(text(walk(out).find((n) => n.tag === "code" && n.attrs.class === "md-code-span")), "a * b * c");
  assert.equal(out[1].attrs["data-lang"], "python");
  assert.equal(text(out[1]), "x = \"**not bold**\"\n[not a link](https://example.com)");
  assert.deepEqual(anchors(out), []);
  // an answer that is still streaming: the open fence is code from its first line
  const open = render("```\nline one\nline two");
  assert.deepEqual(open.map((n) => n.tag), ["pre"]);
  assert.equal(text(open[0]), "line one\nline two");
});

test("emphasis", () => {
  const out = render("*em* and **strong** and _also_ but snake_case_name and 2 * 3 * 4 and \\*escaped\\*");
  assert.deepEqual(walk(out).filter((n) => n.tag === "em").map(text), ["em", "also"]);
  assert.deepEqual(walk(out).filter((n) => n.tag === "strong").map(text), ["strong"]);
  assert.equal(all(out), "em and strong and also but snake_case_name and 2 * 3 * 4 and *escaped*");
  const nested = render("**bold with *em* and `code` and [l](https://example.com)**");
  assert.deepEqual(tags(nested), ["p", "strong", "em", "code", "span", "a", "span"]);
});

test("a hostile text costs time in proportion to its length", () => {
  const big = ["*", "_", "`", "[", "](", "**", "[a](", "https://", "\\", "> ", "- ", "#"].map((s) => s.repeat(20000)).join("\n");
  const t0 = performance.now();
  render(big);
  render(big, true);
  const took = performance.now() - t0;
  assert.ok(took < 3000, "took " + Math.round(took) + " ms");
});

test("the element factory is required and is the only way nodes are made", () => {
  assert.throws(() => md.render("x"), /element factory/);
  assert.equal(typeof globalThis.document, "undefined", "the module ran without a document");
  assert.equal(md.safeUrl("https://example.com/a").hostname, "example.com");
  assert.equal(md.safeUrl("http://example.com/"), null);
  assert.equal(md.safeUrl(null), null);
});
