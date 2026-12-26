/* The conversation list: newest first, the open one marked, a dot on those with a running turn. */

import * as api from "../api.js";
import { button, el, keyed, link, on, setAttr, setClass, setHidden, setText } from "../dom.js";
import { age } from "../fmt.js";
import { latest } from "../state.js";

const PAGE = 50;

export function createSidebar() {
  const list = el("ul", { class: "conv-list" });
  const status = el("p", { class: "note", role: "status" });
  const more = button("Older", () => load(older), { class: "btn btn-mini", hidden: true });
  const fresh = link("#/", "New chat", { class: "btn btn-go conv-new" });
  const node = el("nav", { class: "side", "aria-label": "Conversations" }, fresh, list, more, status);
  let items = [];
  let hasMore = false;
  let active = null;
  let watcher = null;         // told the row of the open conversation whenever the list was read

  /* One row per conversation, kept: the list is read again every half minute, at every turn's end and when
     another conversation is opened, and the link a reader is on (or is pressing) is still the same link then.
     A draw writes the title, the marks and the line below into the row that is there. */
  function row(c) {
    const a = link("#/c/" + c.id, "", { class: "conv-t" });
    // the address of the open conversation is the address that is shown: pressing it opens nothing, and reads
    on(a, "click", () => { if (c.id === active) load(newest); });
    const dot = el("span", { class: "run-dot", title: "a turn is running", hidden: true });
    const facts = el("span", {});
    return { node: el("li", { class: "conv" }, a, el("span", { class: "conv-m mono" }, dot, facts)), a, dot, facts };
  }

  /* `added`: the first conversation of an older page, where a reader goes on when `Older` has none left */
  function draw(added = null) {
    const now = Date.now() / 1000;
    const views = keyed(list, items, (c) => c.id, row, (view, c) => {
      const sel = c.id === active;
      setText(view.a, c.title || "New chat");
      if (view.a.title !== (c.title || "")) view.a.title = c.title || "";
      setClass(view.node, "conv" + (sel ? " is-active" : "") + (c.running ? " is-running" : ""));
      setAttr(view.node, "aria-current", sel ? "page" : null);
      setHidden(view.dot, !c.running);
      setText(view.facts, (c.mode === "orchestrator" ? "orch" : "single") + " · " + (c.model || "") + " · " + age(Math.max(0, now - (c.updated || now))));
    });
    setHidden(more, !hasMore, () => (added && views.has(added.id) ? views.get(added.id).a : null));
    setText(status, items.length ? "" : "No conversations yet.");
  }

  const page = (params = {}) => api.get("/api/v1/conversations", { limit: PAGE, ...params });
  /* a refresh replaces the first page and keeps the older pages already loaded */
  const newest = latest(() => page(), (res) => {
    const got = res.conversations || [];
    const ids = new Set(got.map((c) => c.id));
    const oldest = got.length ? got[got.length - 1].updated : Infinity;
    items = got.concat(items.filter((c) => !ids.has(c.id) && c.updated < oldest));
    if (items.length <= PAGE) hasMore = !!res.more;
    draw();
    const open = items.find((c) => c.id === active);
    if (open && watcher) watcher(open);
  });
  const older = latest(() => page(items.length ? { before: items[items.length - 1].updated } : {}), (res) => {
    const have = new Set(items.map((c) => c.id));
    const added = (res.conversations || []).filter((c) => !have.has(c.id));
    items = items.concat(added);
    hasMore = !!res.more;
    draw(added[0]);
  });

  async function load(read) {
    try { await read(); } catch (e) { setText(status, e && e.message ? e.message : "could not load the conversations"); }
  }

  /* the page changed the list itself: an answer that was asked for before does not undo it */
  function wrote() { newest.wrote(); older.wrote(); }

  return {
    node,
    refresh: () => load(newest),
    /* fn(row): the row of the open conversation, as the list has it, each time the list was read */
    watch(fn) { watcher = fn; },
    setActive(id) { if (id !== active) { active = id; draw(); } },
    /* a change the page made itself, shown before the next refresh */
    patch(id, values) {
      wrote();
      const i = items.findIndex((c) => c.id === id);
      if (i < 0) return;
      items[i] = { ...items[i], ...values };
      draw();
    },
    remove(id) { wrote(); items = items.filter((c) => c.id !== id); draw(); },
  };
}
