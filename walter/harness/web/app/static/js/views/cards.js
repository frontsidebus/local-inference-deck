/* Files on the page: the card of a file a run wrote (or an answer saved as a file), and the chips of the
   files a turn was sent with.

   A file's name, its title and its classes come from a model, a tool or an upload: they are shown as text.
   A class becomes a style only through the fixed table below, and the address of a download is built by
   dom.download from the file id and the version, never from a name. */

import { button, download, el, fill, place, setDisabled, setHidden, setText } from "../dom.js";
import { bytes, int } from "../fmt.js";
import { classText, inlineText } from "../words.js";

const FILE_ID = /^f_[0-9a-f]{16}$/;

/* class of the event -> class of the chip; an unknown class gets the plain chip */
const CLASS_CHIP = {
  internal: "cls cls-internal", external: "cls cls-external", private: "cls cls-private",
  hostile: "cls cls-hostile", confidential: "cls cls-confidential",
};
/* what a chip says: the class itself, and `confidential` in the words of the page */
const CLASS_LABEL = { confidential: "local-only" };
/* the provenance line names what a file's writer had read (9.12) */
const READ_WORDS = {
  hostile: "attacker-written", external: "third-party", private: "private", internal: "internal",
  confidential: "local-only",
};

const pick = (map, key, fallback) => (Object.hasOwn(map, key) ? map[key] : fallback);
const count = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : null);
const classesOf = (v) => (Array.isArray(v) ? v.filter((c) => typeof c === "string") : []);

/* One name per class wherever a file is shown (the composer, a message's files, the Files panel): the chip
   says the class, its title what that means. `external` is what an upload is unless its owner says more,
   and what the class select of the composer calls "an ordinary file". */
const CLASS_NOTE = { external: "the class of a web page, and of an ordinary uploaded file that is marked with nothing else" };
export const classLabel = (cls) => pick(CLASS_LABEL, String(cls), String(cls));
export function classTitle(cls) {
  const c = String(cls);
  return classText(c) + (Object.hasOwn(CLASS_NOTE, c) ? ": " + CLASS_NOTE[c] : "");
}

export function classChip(cls) {
  const c = String(cls);
  return el("span", { class: pick(CLASS_CHIP, c, "cls"), text: classLabel(c), title: classTitle(c) });
}

export const classChips = (classes) => classesOf(classes).map(classChip);

/* "It read: attacker-written, third-party." — the words the download's provenance line uses */
export function provenanceText(file) {
  const meta = file && file.meta && typeof file.meta === "object" ? file.meta : {};
  if (typeof meta.provenance === "string" && meta.provenance) return meta.provenance;
  const origin = file && file.origin && typeof file.origin === "object" ? file.origin : null;
  const saved = !!(file && file.saved) || !!(origin && origin.saved_by === "user");
  const read = classesOf(file && file.classes).map((c) => pick(READ_WORDS, c, c));
  const parts = [];
  if (origin && typeof origin.model === "string") {
    const who = [origin.role, origin.task_type ? "task " + origin.task_type : null].filter((v) => typeof v === "string" && v);
    parts.push("Written by model " + origin.model + (who.length ? " (" + who.join(", ") + ")" : "") + ".");
  } else parts.push("Written by a model.");
  if (read.length) parts.push("It read: " + read.join(", ") + ".");
  parts.push(saved ? "Saved from an answer by the user." : "Not reviewed by a person.");
  return parts.join(" ");
}

/* card node -> what the card can be told later (syncCards) */
const cards = new WeakMap();

/* The card of one version of an artifact.
   item: the three fields a tool item keeps ({file_id, name, version}), what artifact.written said beside them
   ({bytes, chars, lines, classes, meta}), or a File object of the API ({id, …}). With `api` (get, seg) the
   card reads what it was not given and offers Open, a preview of the first part as plain text.
   Open and Download are made once and relabelled: a draw never takes the control that was pressed away. */
export function artifactCard(item, { api = null } = {}) {
  let info = { ...item, file_id: item.file_id ?? item.id };
  const id = String(info.file_id ?? "");
  const known = FILE_ID.test(id);
  let preview = null, opened = false, loading = false, error = "";
  let kept = true;              // false: the server no longer keeps the content of this version
  let current = null;           // the file's current version, as the list of files last said

  const head = el("div", { class: "art-h" });
  const facts = el("p", { class: "note art-facts" });
  const origin = el("p", { class: "note art-prov" });
  const tools = el("div", { class: "toolbar art-tools" });
  const body = el("div", { class: "art-b", hidden: true });
  const node = el("div", { class: "art-card", "data-file-id": known ? id : null }, head, facts, origin, tools, body);
  const openButton = button("Open", () => open(), { class: "btn btn-mini" });
  const notKept = el("span", { class: "dl-none", text: "The content of this version is no longer kept." });
  let link = null, linkFor;     // the download control, and the version it was made for

  const version = () => (Number.isSafeInteger(info.version) && info.version >= 1 ? info.version : null);
  const gone = () => info.state === "deleted";

  async function read() {
    const params = version() == null ? {} : { version: version() };
    const file = await api.get("/api/v1/files/" + api.seg(id), params);
    // The card is about the version it was made for: the file's newer versions do not rewrite it. A File's
    // `meta` (title, counts, the provenance line) is of the file's current version, so a card of another
    // version keeps what it was given for its own and takes nothing from there.
    const mine = version() ?? file.version;
    const meta = mine === file.version ? file.meta : info.meta ?? null;
    info = { ...info, ...file, meta, file_id: id, version: mine };
    const v = (Array.isArray(file.versions) ? file.versions : []).find((x) => x && x.version === info.version);
    if (v) info = { ...info, bytes: v.bytes, chars: v.chars, lines: v.lines, classes: v.classes };
    kept = v ? v.has_content !== false : true;
    if (Number.isSafeInteger(file.version)) current = file.version;
    preview = kept && file.preview && typeof file.preview.text === "string" ? file.preview : null;
  }

  async function open() {
    if (opened) { opened = false; draw(); return; }
    opened = true;
    if (!preview && api && known) {
      loading = true; error = ""; draw();
      try { await read(); } catch (e) { error = e && e.message ? e.message : "could not load the file"; }
      loading = false;
    }
    draw();
  }

  function draw() {
    const v = version();
    const meta = info.meta && typeof info.meta === "object" ? info.meta : {};
    const name = String(info.name ?? "file") + (gone() ? " (deleted)" : "");
    fill(head,
      el("span", { class: "art-k", text: "File" }),
      el("span", { class: "art-n mono", text: name }),
      v != null ? el("span", { class: "tag", text: "v" + v }) : null,
      el("span", { class: "chips art-cls" }, classChips(info.classes)));
    const said = [];
    if (count(info.bytes) != null) said.push(bytes(info.bytes));
    if (count(info.chars) != null) said.push(int(info.chars) + " characters");
    if (count(info.lines) != null) said.push(int(info.lines) + (info.lines === 1 ? " line" : " lines"));
    if (typeof meta.title === "string" && meta.title) said.push("“" + meta.title + "”");
    if (count(meta.defanged) > 0) said.push(int(meta.defanged) + (meta.defanged === 1 ? " link or tag made inert" : " links or tags made inert"));
    if (count(meta.hidden_chars) > 0) said.push(int(meta.hidden_chars) + (meta.hidden_chars === 1 ? " invisible character removed" : " invisible characters removed"));
    setText(facts, said.join(" · "));
    setHidden(facts, !said.length);
    setText(origin, provenanceText(info));
    const there = !gone() && kept;
    setText(openButton, loading ? "Loading…" : opened ? "Close" : "Open");
    setDisabled(openButton, loading);
    if (there && (!link || linkFor !== v)) { link = download(id, v, "Download"); linkFor = v; }
    place(tools, api && known && there ? openButton : null, gone() ? null : kept ? link : notKept);
    const kids = [];
    if (opened && there && error) kids.push(el("p", { class: "note err", role: "alert", text: error }));
    if (opened && there && preview) {
      kids.push(el("pre", { class: "json art-pre", text: preview.text }));
      if (preview.truncated) kids.push(el("p", { class: "note", text: "The preview stops here: download for the rest." }));
    }
    fill(body, kids);
    setHidden(body, !kids.length);
  }

  /* What the list of the conversation's files says about this card's file: it was deleted, or it has a
     newer version, and then the card asks once whether the content of its own version is still kept. */
  function sync(file) {
    if (file.state === "deleted") {
      if (!gone()) { info = { ...info, state: "deleted" }; draw(); }
      return;
    }
    const now = Number.isSafeInteger(file.version) ? file.version : null;
    if (now == null || now === current) return;
    current = now;
    if (api && known && version() != null && now !== version()) read().then(draw, () => { /* the card stays as it is */ });
  }

  draw();
  if (known) cards.set(node, { id, sync });
  // a reloaded turn keeps three fields of the file: its size and its classes are read once
  if (api && known && info.classes === undefined) {
    read().then(draw, () => { /* the three fields stay */ });
  }
  return node;
}

/* Tells every artifact card under `root` what the server lists now. files: [File] of
   `GET /conversations/{cid}/files`, deleted ones included. */
export function syncCards(root, files) {
  const byId = new Map((Array.isArray(files) ? files : []).filter((f) => f && typeof f.id === "string").map((f) => [f.id, f]));
  if (!root || !byId.size) return;
  for (const node of root.querySelectorAll(".art-card")) {
    const card = cards.get(node);
    if (card && byId.has(card.id)) card.sync(byId.get(card.id));
  }
}

/* The files a turn was sent with, as chips on the user's message. A file deleted since reads "name (deleted)". */
export function attachmentChips(attachments) {
  const list = Array.isArray(attachments) ? attachments.filter((a) => a && typeof a === "object") : [];
  return el("div", { class: "att-chips" }, list.map((a) => {
    const said = [];
    if (count(a.lines) != null) said.push(int(a.lines) + (a.lines === 1 ? " line" : " lines"));
    if (count(a.chars) != null) said.push(int(a.chars) + " characters");
    if (a.inline != null) said.push(inlineText(a.inline));
    const chip = el("span", { class: "att-chip" },
      el("span", { class: "att-n mono", text: String(a.name ?? "file") + (a.state === "deleted" ? " (deleted)" : "") }),
      Number.isSafeInteger(a.version) && a.version > 1 ? el("span", { class: "dim", text: "v" + a.version }) : null,
      classChips(a.classes));
    chip.title = said.join(" · ");
    return chip;
  }));
}
