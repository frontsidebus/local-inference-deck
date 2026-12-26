/* The Files panel of a conversation: its uploads and artifacts, with a version picker, a preview, the two
   download controls, the class control (add only) and delete.

   What a file holds was written by somebody else: an upload by whoever made the document, an artifact by a
   model that may have read an attacker's page. So the preview is built as text and nodes only. Markdown
   goes through md.render, and its links are plain text as soon as the file has any class, the conversation
   has any taint or a run on the page holds tool data. JSON is shown indented, CSV as a table of text cells,
   everything else preformatted. The preview stops at FILE_PREVIEW_CHARS.

   A download is the server's route and nothing else: the address comes from dom.download (a file id, a
   version, the raw flag), and this module neither sets an address nor builds a URL from content.

   While the conversation's turn runs the server refuses every change to a file (409 turn_running), so the
   class control and delete are disabled here, with the reason in words. The downloads stay. */

import { button, chip, download, el, field, fill, note, on, place, setAttr, setClass, setDisabled, setText, table } from "../dom.js";
import { bytes, int, pretty, time } from "../fmt.js";
import * as md from "../md.js";
import { latest } from "../state.js";
import { classText, errorText, originText } from "../words.js";
import { classLabel, classTitle } from "./cards.js";

export const FILE_PREVIEW_CHARS = 50000;
export const CSV_ROWS = 200;
export const CSV_COLS = 30;

const RUNNING_REASON = "A turn is running: a class can be added and a file deleted when this turn has ended.";

/* the classes an owner may add later (7.7), with the words of the upload form */
const ADDABLE = [["confidential", "local models only"], ["hostile", "written by an attacker"]];

/* class chips: looked up, never built from a value */
const CLASS_CHIPS = {
  external: "cls cls-external", internal: "cls cls-internal", private: "cls cls-private",
  hostile: "cls cls-hostile", confidential: "cls cls-confidential",
};

const read = (v) => (typeof v === "function" ? v() : v);
const isLive = (file) => !!file && file.state === "live";
const list = (v) => (Array.isArray(v) ? v : []);
const whole = (v) => (Number.isSafeInteger(v) && v >= 1 ? v : null);
const plural = (n, one, many) => int(n) + " " + (n === 1 ? one : many);

function classChips(classes) {
  const known = list(classes).filter((c) => typeof c === "string");
  if (!known.length) return el("span", { class: "chips" }, chip("no class", "chip-none"));
  return el("span", { class: "chips" }, known.map((c) => {
    // the name the composer's chip and the message's file card give the class, not another one beside them
    const node = chip(classLabel(c), Object.hasOwn(CLASS_CHIPS, c) ? CLASS_CHIPS[c] : "cls");
    node.title = classTitle(c);
    return node;
  }));
}

/* ---------- preview ---------- */

/* Delimited text to records: quoted fields, doubled quotes, LF or CRLF. Only the first `keep` records are
   held; `total` counts them all. Cells stay strings and are shown as text, so a formula is just letters. */
export function parseDelimited(text, delimiter = ",", keep = CSV_ROWS) {
  const rows = [];
  let total = 0;
  let row = [];
  let cell = "";
  let quoted = false;
  let any = false;
  const endRow = () => {
    row.push(cell);
    cell = "";
    if (any || row.length > 1 || row[0] !== "") {
      total++;
      if (rows.length < keep) rows.push(row);
    }
    row = [];
    any = false;
  };
  const s = String(text ?? "");
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (quoted) {
      if (c === '"') {
        if (s[i + 1] === '"') { cell += '"'; i++; } else quoted = false;
      } else cell += c;
    } else if (c === '"' && cell === "") { quoted = true; any = true; }
    else if (c === delimiter) { row.push(cell); cell = ""; any = true; }
    else if (c === "\n") endRow();
    else if (c === "\r") { if (s[i + 1] !== "\n") endRow(); }
    else cell += c;
  }
  if (cell !== "" || row.length || any) endRow();
  return { rows, total };
}

function csvPreview(text, name) {
  const delimiter = /\.tsv$/i.test(String(name || "")) ? "\t" : ",";
  const { rows, total } = parseDelimited(text, delimiter, CSV_ROWS);
  if (!rows.length) return [el("pre", { class: "file-pre", text: "" })];
  const widest = rows.reduce((n, r) => Math.max(n, r.length), 0);
  const width = Math.min(CSV_COLS, widest);
  const fit = (r) => Array.from({ length: width }, (_, i) => (r[i] == null ? "" : String(r[i])));
  const said = [];
  if (total > rows.length) said.push("the first " + int(rows.length) + " of " + int(total) + " rows");
  if (widest > width) said.push("the first " + width + " of " + int(widest) + " columns");
  return [
    table(fit(rows[0]).map((label) => ({ label, wrap: true })), rows.slice(1).map(fit), { empty: "no rows below the header", cls: "file-csv" }),
    said.length ? el("p", { class: "note", text: "Shown: " + said.join(", ") + "." }) : null,
  ];
}

/* The preview of a file's text by its kind. `tainted` decides whether a markdown link may be an anchor. */
export function previewNode(file, preview, { tainted = false } = {}) {
  const full = preview && typeof preview.text === "string" ? preview.text : "";
  const text = full.slice(0, FILE_PREVIEW_CHARS);
  const truncated = !!(preview && preview.truncated === true) || full.length > FILE_PREVIEW_CHARS;
  const kind = file && file.kind;
  let body;
  if (kind === "markdown") body = el("div", { class: "file-md" }, md.render(text, { h: el, tainted: !!tainted }));
  else if (kind === "json") body = el("pre", { class: "file-pre json", text: pretty(text) });
  else if (kind === "csv") body = csvPreview(text, file && file.name);
  else body = el("pre", { class: "file-pre", text });
  return el("div", { class: "file-preview" }, body,
    truncated ? el("p", { class: "note warn file-more", text: "The preview stops at " + int(FILE_PREVIEW_CHARS) + " characters: download for the rest." }) : null);
}

/* ---------- words ---------- */

/* What the two download controls give for this file (the table of 7.7), in words. */
export function downloadWords(file, classes) {
  const artifact = file.origin === "artifact";
  const classed = list(classes).length > 0;
  if (artifact && (file.kind === "markdown" || file.kind === "text")) {
    return "Download starts with a line that says which model wrote the file and what it had read. Download raw leaves that line out; nothing else differs.";
  }
  if (artifact && file.kind === "csv") {
    return "Both give the same file; where it came from travels in a response header." +
      (classed ? " Cells that a spreadsheet would run as a formula are prefixed with an apostrophe in both." : "");
  }
  if (artifact) return "Both give the same file, so it still parses; where it came from travels in a response header.";
  if (file.kind === "csv" && classed) {
    return "Download prefixes every cell that a spreadsheet would run as a formula with an apostrophe. Download raw is the stored text without that change.";
  }
  return "Both give the stored text.";
}

/* `meta` of a File (the title, the two counts and the provenance line) is of one version: the current one in
   the list, and in `GET /files/{id}?version=N` the version that was asked for (`file.meta_version`, which
   the panel notes when it reads a file). Under any other version it says nothing. */
const metaOf = (file, version) => (file.meta && typeof file.meta === "object" && (version == null || version === (whole(file.meta_version) ?? file.version)) ? file.meta : {});

/* Where an artifact came from: the server's words when the file carries them for the version shown (the
   line that version's download starts with: its model, its role, what it had read), else what the page
   knows of that version. */
function provenanceWords(file, version, classes) {
  if (file.origin !== "artifact") return "";
  const meta = metaOf(file, version);
  if (typeof meta.provenance === "string" && meta.provenance) return meta.provenance;
  const readWords = list(classes).length ? "It read: " + list(classes).map(classText).join(", ") + "." : "It read nothing from outside the conversation.";
  return String(file.name) + (version ? " v" + version : "") + ". Written by a model. " + readWords + " Not reviewed by a person.";
}

function metaLines(file, version) {
  const meta = metaOf(file, version);
  const out = [];
  if (typeof meta.title === "string" && meta.title) out.push("Title: " + meta.title);
  if (typeof meta.hidden_chars === "number" && meta.hidden_chars > 0) out.push(plural(meta.hidden_chars, "invisible character", "invisible characters") + " removed");
  if (typeof meta.defanged === "number" && meta.defanged > 0) out.push(plural(meta.defanged, "address", "addresses") + " made inert, so nothing loads when the file is opened elsewhere");
  return out;
}

const sizeWords = (f) => [bytes(f.bytes), typeof f.lines === "number" ? plural(f.lines, "line", "lines") : null].filter(Boolean).join(" · ");

/* ---------- the panel ---------- */

/* createFilesPanel({api, conversationId, tainted, running, onFiles, onAttach}) -> {node, refresh(), show(fileId, version)}
   `conversationId`, `tainted` and `running` are values, or functions that are asked at every draw.
   `onFiles([File])` is told the list each time the server gave it, deleted files included.
   `onAttach(File) -> {ok, message}` puts a file of the list on the next message (the composer's); with it the
   open file has `Attach to the next message`, so a report of an earlier turn can be given to a team.

   Every control is made once and relabelled: the file buttons of the list (one per file id), the version
   picker, the class control, Add class and Delete. A draw puts them where they belong and takes none of them
   out of the page, so the control that was just used keeps the keyboard focus (Delete, then `Really delete
   this file?`, is the same button). The preview is built again only when what it shows changed, so reading
   the list again leaves it where the reader scrolled it. */
export function createFilesPanel({ api, conversationId = null, tainted = false, running = false, onFiles = null, onAttach = null } = {}) {
  if (!api || typeof api.get !== "function") throw new Error("createFilesPanel needs the api client");
  const state = { files: [], usage: null, selected: null, version: null, detail: null, confirm: null };
  let generation = 0;

  const usage = el("p", { class: "note files-usage" });
  const status = note("files-status");
  const items = el("ul", { class: "files-list" });
  const detail = el("div", { class: "file-detail" });
  const node = el("section", { class: "files", "aria-label": "Files of this conversation" },
    el("div", { class: "files-h" }, el("h2", { text: "Files" }), button("Refresh", () => refresh(), { class: "btn btn-mini" })),
    usage, status, items, detail);

  function say(text, bad = false) {
    setClass(status, bad ? "note files-status err" : "note files-status");
    setText(status, text);
  }
  const problem = (e, fallback) => errorText(e && e.code, (e && e.message) || null) || fallback;

  /* ----- the list: one row per file id, kept ----- */
  const none = el("li", { class: "empty", text: "No files yet. Attach one in the composer, or ask for a report." });
  const rowViews = new Map();              // file id -> {node, pick, facts, chips, gone, key}

  function rowOf(id) {
    let row = rowViews.get(id);
    if (!row) {
      const pick = button("", () => show(id), { class: "btn file-pick" });
      const facts = el("span", { class: "note file-facts" });
      const gone = el("span", { class: "mono" });
      row = { node: el("li", { class: "files-item" }), pick, facts, gone, key: null };
      rowViews.set(id, row);
    }
    return row;
  }

  function drawList() {
    const u = state.usage;
    setText(usage, u && typeof u === "object"
      ? int(u.count) + " of " + int(u.max_count) + " files · " + bytes(u.bytes) + " of " + bytes(u.max_bytes)
      : "");
    const seen = new Set();
    const order = [];
    for (const f of state.files) {
      const id = String(f.id ?? "");
      if (seen.has(id)) continue;
      seen.add(id);
      const row = rowOf(id);
      const name = String(f.name ?? "");
      const open = f.id === state.selected;
      const key = JSON.stringify([name, isLive(f), open, f.origin, f.version, f.bytes, f.lines, f.classes]);
      if (key !== row.key) {
        row.key = key;
        if (!isLive(f)) {
          setClass(row.node, "files-item files-gone");
          setText(row.gone, name + " (deleted)");
          place(row.node, row.gone);
        } else {
          setClass(row.node, open ? "files-item is-open" : "files-item");
          setText(row.pick, name);
          setAttr(row.pick, "aria-expanded", String(open));
          setAttr(row.pick, "title", "Show " + name);
          setText(row.facts, [originText(f.origin), whole(f.version) ? "v" + f.version : null, sizeWords(f)].filter(Boolean).join(" · "));
          place(row.node, row.pick, row.facts, classChips(f.classes));
        }
      }
      order.push(row.node);
    }
    for (const id of [...rowViews.keys()]) if (!seen.has(id)) rowViews.delete(id);
    place(items, order.length ? order : none);
  }

  /* ----- the open file: its controls, kept ----- */
  const shownFile = () => (state.selected && state.detail ? state.detail : null);
  const fileName = el("h3", { class: "mono file-name" });
  const fileHead = el("div", { class: "file-head" }, fileName);
  const factsLine = el("p", { class: "note file-facts" });
  const provenanceLine = el("p", { class: "note file-provenance" });
  const picker = on(el("select", {}), "change", () => {
    const file = shownFile();
    const v = Number(picker.value);
    if (file && whole(v)) show(file.id, v);
  });
  const versionTools = el("div", { class: "toolbar file-tools" }, field("Version", picker));
  const downloadNote = el("p", { class: "note file-dl-note" });
  const choice = el("select", {});
  const add = button("Add class", () => {
    const file = shownFile();
    const cls = choice.value;
    if (!file || !cls) return;
    act(async () => {
      const made = await api.patch("/api/v1/files/" + api.seg(file.id), { class: cls });
      return "Added " + cls + " to " + ((made && made.name) || file.name) + ". A class is never removed.";
    });
  }, { class: "btn btn-mini" });
  const remove = button("Delete", () => {
    const file = shownFile();
    if (!file) return;
    if (state.confirm !== file.id) { state.confirm = file.id; drawDetail(); return; }
    state.confirm = null;
    act(async () => {
      await api.del("/api/v1/files/" + api.seg(file.id));
      // another file may have been opened while the request ran: that one stays open
      if (state.selected === file.id) { state.selected = null; state.version = null; state.detail = null; }
      return "Deleted " + file.name + ".";
    });
  }, { class: "btn btn-mini neg" });
  const attachBtn = button("Attach to the next message", () => {
    const file = shownFile();
    if (!file || !onAttach) return;
    // the file as the list has it: its current version is what a message is sent with
    const listed = state.files.find((f) => f.id === file.id) || file;
    let done = null;
    try { done = onAttach(listed); } catch (e) { done = { ok: false, message: (e && e.message) || "the file was not attached" }; }
    say((done && done.message) || String(file.name) + " is attached to the next message.", !!done && done.ok === false);
  }, { class: "btn btn-mini file-attach", title: "Send this file with the next message. Its current version is what goes, and a team's members are given it." });
  const classTools = el("div", { class: "toolbar file-tools" }, onAttach ? attachBtn : null, field("Add a class", choice), add, remove);
  const busyNote = el("p", { class: "note warn file-busy", text: RUNNING_REASON });
  const linksNote = el("p", { class: "note file-links-note" });
  const noContent = el("div", { class: "empty", text: "Nothing to preview: the content of this version is no longer kept." });
  const notKept = el("span", { class: "dl-none", text: "The content of this version is no longer kept." });
  let chipsNode = null, chipsKey = null;
  let metaNodes = [], metaKey = null;
  let links = [], linksKey = null;
  let pickerKey = null, choiceKey = null;
  let preview = null, previewKey = null;

  function drawDetail() {
    const file = shownFile();
    if (!file) { fill(detail); return; }
    const busy = !!read(running);
    const versions = list(file.versions).filter((v) => v && whole(v.version)).sort((a, b) => b.version - a.version);
    const shown = whole(state.version) ?? whole(file.version);
    const entry = versions.find((v) => v.version === shown) || null;
    const classes = [...new Set([...list(file.classes), ...list(entry && entry.classes)])].filter((c) => typeof c === "string");
    const hasContent = entry ? entry.has_content !== false : true;
    const name = String(file.name ?? "");

    setText(fileName, name);
    let key = JSON.stringify(classes);
    if (key !== chipsKey) { chipsKey = key; chipsNode = classChips(classes); }
    place(fileHead, fileName, chipsNode);

    const offered = versions.length ? versions : [{ version: shown, has_content: true }];
    setAttr(picker, "aria-label", "Version of " + name);
    key = JSON.stringify([file.id, file.version, offered.map((v) => [v.version, v.has_content])]);
    if (key !== pickerKey) {
      pickerKey = key;
      fill(picker, offered.map((v) => el("option", { value: String(v.version), text: "v" + v.version + (v.has_content === false ? " (content no longer kept)" : v.version === file.version ? " (current)" : "") })));
    }
    if (picker.value !== String(shown)) picker.value = String(shown);

    key = JSON.stringify([file.id, shown, hasContent]);
    if (key !== linksKey) {
      linksKey = key;
      links = hasContent ? [download(file.id, shown, "Download"), download(file.id, shown, "Download raw", { raw: true })] : [notKept];
    }
    place(versionTools, versionTools.firstChild, links);

    const addable = ADDABLE.filter(([c]) => !list(file.classes).includes(c));
    setAttr(choice, "aria-label", "Class to add to " + name);
    key = JSON.stringify([file.id, addable.map(([c]) => c)]);
    if (key !== choiceKey) {
      choiceKey = key;
      const before = choice.value;
      fill(choice, addable.length ? addable.map(([c, words]) => el("option", { value: c, text: c + " (" + words + ")" }))
                                  : el("option", { value: "", text: "nothing left to add" }));
      // what the reader had chosen stays chosen while it can still be added
      if (addable.some(([c]) => c === before)) choice.value = before;
    }
    setDisabled(choice, busy || !addable.length);
    setDisabled(add, busy || !addable.length);
    setText(remove, state.confirm === file.id ? "Really delete this file?" : "Delete");
    setDisabled(remove, busy);
    setDisabled(attachBtn, busy);

    setText(factsLine, [originText(file.origin), shown ? "v" + shown : null, sizeWords(entry || file),
      entry && entry.created != null ? time(entry.created) + " UTC" : null].filter(Boolean).join(" · "));
    const said = metaLines(file, shown);
    key = said.join("\n");
    if (key !== metaKey) { metaKey = key; metaNodes = said.map((line) => el("p", { class: "note file-meta", text: line })); }
    const provenance = provenanceWords(file, shown, classes);
    setText(provenanceLine, provenance);
    setText(downloadNote, downloadWords(file, classes));
    const pageTainted = !!read(tainted);
    const plain = classes.length > 0 || pageTainted;
    setText(linksNote, "Links in this preview are shown as text: " + (classes.length ? "the file holds text somebody else wrote." : "this conversation holds tool data."));

    // the preview is built again only when what it shows changed: the reader's place in it stays
    key = JSON.stringify([file.id, shown, file.kind, name, hasContent, plain, file.preview ?? null]);
    if (key !== previewKey) {
      previewKey = key;
      preview = hasContent ? previewNode(file, file.preview, { tainted: plain }) : noContent;
    }

    place(detail, fileHead, factsLine, metaNodes, provenance ? provenanceLine : null, versionTools, downloadNote, classTools,
      busy ? busyNote : null, plain ? linksNote : null, preview);
  }

  /* one change, said in the status line, then the list read again: the server is the record */
  async function act(change) {
    say("Working…");
    readList.wrote();
    let said = "";
    let bad = false;
    try { said = (await change()) || "Done."; } catch (e) { said = problem(e, "the change was refused"); bad = true; }
    readList.wrote();          // a list from before the change does not bring the old state back
    await refresh();
    say(said, bad);
  }

  async function loadDetail() {
    const mine = ++generation;
    const id = state.selected;
    if (!id) { drawDetail(); return; }
    try {
      const res = await api.get("/api/v1/files/" + api.seg(id), { version: whole(state.version) });
      if (mine !== generation) return;
      // the server describes the version it was asked for; unasked, the current one
      state.detail = res && typeof res === "object" ? { ...res, meta_version: whole(state.version) ?? res.version } : null;
    } catch (e) {
      if (mine !== generation) return;
      state.detail = null;
      say(problem(e, "the file could not be read"), true);
    }
    drawDetail();
  }

  async function show(fileId, version = null) {
    if (state.selected === fileId && version == null && state.detail) {   // the open file's name again closes it
      generation++;
      state.selected = null; state.version = null; state.detail = null; state.confirm = null;
      drawList(); drawDetail();
      return;
    }
    if (state.selected !== fileId) state.confirm = null;
    state.selected = fileId;
    state.version = whole(version);
    say("");
    drawList();
    await loadDetail();
  }

  /* The list and the open file are read apart: a file that is opened while the list is on its way does not
     cost the list its answer. */
  const readList = latest((cid) => api.get("/api/v1/conversations/" + api.seg(cid) + "/files"), (res, cid) => {
    if (cid !== read(conversationId)) return;
    state.files = list(res && res.files).filter((f) => f && typeof f === "object");
    state.usage = (res && res.usage) || null;
    say("");
    if (state.selected && !state.files.some((f) => f.id === state.selected && isLive(f))) {
      generation++;
      state.selected = null; state.version = null; state.detail = null; state.confirm = null;
    }
    if (onFiles) onFiles(state.files.slice());
    drawList();
  });

  async function refresh() {
    const cid = read(conversationId);
    if (!cid) {
      generation++;
      readList.wrote();
      Object.assign(state, { files: [], usage: null, selected: null, version: null, detail: null, confirm: null });
      say("");
      drawList(); drawDetail();
      return;
    }
    try { await readList(cid); } catch (e) {
      say(problem(e, "the files could not be read"), true);
      drawList(); drawDetail();
      return;
    }
    await loadDetail();
  }

  drawList();
  const first = refresh();
  return {
    node,
    refresh,
    /* open one file (an artifact card's Open): after the first load, so the list is there */
    show: async (fileId, version = null) => { await first; if (state.selected !== fileId || version != null || !state.detail) await show(fileId, version); },
  };
}
