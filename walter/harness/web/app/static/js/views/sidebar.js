/* The conversation list: newest first, the open one marked, a dot on those with a running turn. */

import * as api from "../api.js";
import { button, el, fill, link, setHidden, setText } from "../dom.js";
import { age } from "../fmt.js";

const PAGE = 50;

export function createSidebar() {
  const list = el("ul", { class: "conv-list" });
  const status = el("p", { class: "note", role: "status" });
  const more = button("Older", () => load(true), { class: "btn btn-mini", hidden: true });
  const fresh = link("#/", "New chat", { class: "btn btn-go conv-new" });
  const node = el("nav", { class: "side", "aria-label": "Conversations" }, fresh, list, more, status);
  let items = [];
  let hasMore = false;
  let active = null;
  let generation = 0;

  function draw() {
    const now = Date.now() / 1000;
    fill(list, items.map((c) => {
      const a = link("#/c/" + c.id, c.title || "New chat", { class: "conv-t" });
      a.title = c.title || "";
      const sel = c.id === active;
      return el("li", { class: "conv" + (sel ? " is-active" : "") + (c.running ? " is-running" : ""), "aria-current": sel ? "page" : null },
        a,
        el("span", { class: "conv-m mono" },
          c.running ? el("span", { class: "run-dot", title: "a turn is running" }) : null,
          (c.mode === "orchestrator" ? "orch" : "single") + " · " + (c.model || "") + " · " + age(Math.max(0, now - (c.updated || now)))));
    }));
    setHidden(more, !hasMore);
    setText(status, items.length ? "" : "No conversations yet.");
  }

  async function load(older = false) {
    const mine = ++generation;
    try {
      const params = { limit: PAGE };
      if (older && items.length) params.before = items[items.length - 1].updated;
      const res = await api.get("/api/v1/conversations", params);
      if (mine !== generation) return;
      const got = res.conversations || [];
      if (older) {
        const have = new Set(items.map((c) => c.id));
        items = items.concat(got.filter((c) => !have.has(c.id)));
      } else {
        // a refresh replaces the first page and keeps the older pages already loaded
        const ids = new Set(got.map((c) => c.id));
        const oldest = got.length ? got[got.length - 1].updated : Infinity;
        items = got.concat(items.filter((c) => !ids.has(c.id) && c.updated < oldest));
      }
      hasMore = older || items.length <= PAGE ? !!res.more : hasMore;
      draw();
    } catch (e) {
      if (mine !== generation) return;
      setText(status, e && e.message ? e.message : "could not load the conversations");
    }
  }

  return {
    node,
    refresh: () => load(false),
    setActive(id) { if (id !== active) { active = id; draw(); } },
    /* a change the page made itself, shown before the next refresh */
    patch(id, values) {
      const i = items.findIndex((c) => c.id === id);
      if (i < 0) return;
      items[i] = { ...items[i], ...values };
      draw();
    },
    remove(id) { items = items.filter((c) => c.id !== id); draw(); },
  };
}
