// Sets (in Boards): build a set as a board of song / mix-note / text nodes (branches
// welcome). The main path — the bright wires — is the set as you'd play it, and
// is what the List view, running time and text export show.

import { del, get, patch, post, put } from "./api.js";
import { Board, noteBody, songBody } from "./board.js";
import { songPicker } from "./pickers.js";
import { DRAG_TYPE, songBrowser } from "./songbrowser.js";
import { emit, on, readOnly } from "./store.js";
import { closePopover, copyText, debounce, errorToast, fill, fmtMs, h, menu, modal, popover, toast } from "./ui.js";

let sets = [];
let currentId = Number(localStorage.getItem("djc.set")) || null;
// Those ids belong to the other library: drop the open set and anything not saved yet.
on("library-switched", () => { currentId = null; current = null; metaPending = null; savedVersion = version; });
let current = null;       // last server board {set, nodes, edges, main_path, total_ms}
let nodes = [], edges = []; // local, editable copy
let mode = localStorage.getItem("djc.setmode") || "board";
let board = null;
let tempId = -1;
let version = 0, savedVersion = 0, saving = null;
let editAfterSave = null;

// Boards borrows this screen (while it's being built next to the old tab): draw into `el`, or back home with null.
let host = null;
const home = () => document.getElementById("view-sets");
const root = () => host || home();
export function mountSets(el) {
  const from = root(), to = el || home();
  host = el || null;
  if (from !== to) to.replaceChildren(...from.childNodes);
}
const STEP_SONG = 300, STEP_NOTE = 280;

// The song list on the left: drag a song onto the board, double-click to add it to the end, click to look at it.
let browser = null;
function songList() {
  browser ||= songBrowser({
    onOpen: (t, anchor) => preview(t, anchor),
    onAdd: (t) => addSong(t),
    hint: "Drag it onto the board · double-click adds it to the end of the set",
    emptyMixes: "No mixes yet. Write them on song boards, or with “Save as mix” on a note here.",
  });
  browser.el.classList.add("sets-browser");
  return browser.el;
}

// Add a song to the set: at the end of the main path (wired in), or where it was dropped (loose).
async function addSong(t, at = null) {
  if (!current) return toast("Make a set first (+ New set).", { type: "info" });
  if (readOnly()) return toast("This library is read-only.", { type: "warn" });
  if (t.duration_ms === undefined || t.download_status === undefined) {   // from a list without the details
    try { t = (await get(`/api/tracks/${t.id}`)).track; } catch (e) { return errorToast(e); }
  }
  closePopover();
  const end = at ? null : mainEnd();
  const node = addNode("song", songProps(t), at ? { at, wire: false } : {});
  changed();
  if (end?.kind === "song" && end.track_id) {
    const m = await savedMix(end.track_id, t.id);
    const edge = edges.find((e) => e.from_node === end.id && e.to_node === node.id);
    if (!m || !edge || !byId(node.id)) return;
    const mix = addNode("mix", { mix_id: m.id, text: m.note, saved: true },
      { at: { x: (end.x + node.x) / 2 + 20, y: end.y + 90 }, wire: false });
    edges.splice(edges.indexOf(edge), 1, { from_node: end.id, to_node: mix.id, main: edge.main }, { from_node: mix.id, to_node: node.id, main: edge.main });
    changed();
    mixAddedNotice(m, () => removeNode(mix.id));   // removing the note joins the two songs again
  }
}

// A saved mix was put in by itself: say so, with a way back.
function mixAddedNotice(m, undo) {
  const note = (m.note || "").trim();
  toast(`Added your existing mix from Songs${note ? `: “${note.length > 70 ? `${note.slice(0, 70)}…` : note}”` : ""}`,
    { type: "info", timeout: 7000, actions: [{ label: "Undo", fn: undo }] });
}

// ---- Your saved mixes in sets: used automatically between two songs, switchable from the note.
const mixCache = new Map();   // track id -> promise of its saved mixes (cleared when they change)
function mixesFrom(trackId) {
  if (!mixCache.has(trackId)) mixCache.set(trackId, get(`/api/mixes/from/${trackId}`).then((r) => r.mixes).catch(() => []));
  return mixCache.get(trackId);
}
const ids = (side) => side.map((s) => s.track_id).filter(Boolean);
const exact = (m, a, b) => ids(m.ins).length === 1 && ids(m.ins)[0] === a && ids(m.outs).length === 1 && ids(m.outs)[0] === b;
const newestFirst = (x, y) => (y.updated_at || "").localeCompare(x.updated_at || "");

// The A → B mix to use: exactly those two songs, the one you changed last.
async function savedMix(a, b) {
  return (await mixesFrom(a)).filter((m) => exact(m, a, b)).sort(newestFirst)[0] || null;
}

async function autoLink(mixNode, a, b) {
  if (!a.track_id || !b.track_id) return;
  const m = await savedMix(a.track_id, b.track_id);
  const n = byId(mixNode.id) || nodes.find((x) => x === mixNode);
  if (!m || !n || n.mix_id || (n.text || "").trim()) return;   // you've started writing: leave it
  if (editAfterSave === mixNode.id) editAfterSave = null;
  Object.assign(n, { mix_id: m.id, text: m.note, saved: true });
  changed();
  mixAddedNotice(m, () => {
    const x = byId(n.id) || n;
    if (x.mix_id !== m.id) return;   // you've changed it since
    Object.assign(x, { mix_id: null, saved: false, text: "" });
    changed();
    startEditing(x.id);
  });
}

// The songs on either side of a note (when it sits between exactly one of each).
function around(n) {
  const into = edges.filter((e) => e.to_node === n.id).map((e) => byId(e.from_node)).filter((x) => x?.kind === "song");
  const out = edges.filter((e) => e.from_node === n.id).map((e) => byId(e.to_node)).filter((x) => x?.kind === "song");
  return into.length === 1 && out.length === 1 ? [into[0], out[0]] : null;
}

// Clicking a note between two songs: pick another of your saved mixes for them, make it this set's own, or empty it.
async function switchMix(n, anchor) {
  const pair = around(n);
  const others = pair ? (await mixesFrom(pair[0].track_id)).filter((m) => ids(m.outs).includes(pair[1].track_id)) : [];
  const exactOnes = pair ? others.filter((m) => exact(m, pair[0].track_id, pair[1].track_id)).sort(newestFirst) : [];
  const bigger = others.filter((m) => !exactOnes.includes(m));
  const label = (m) => `${m.id === n.mix_id ? "✓ " : ""}${(m.note || "(no note yet)").slice(0, 60)}`;
  const songsOf = (m) => [...m.ins, ...m.outs].map((x) => x.song?.title || x.label).join(" + ");
  const use = (m) => { Object.assign(n, { mix_id: m.id, text: m.note, saved: true }); changed(); };
  menu(anchor, [
    { label: pair ? `Your mixes: ${pair[0].title} → ${pair[1].title}` : "Your mixes", header: true },
    ...(exactOnes.length ? exactOnes.map((m) => ({ label: label(m), fn: () => use(m) })) : [{ label: "None saved for these two yet", header: true }]),
    ...(bigger.length ? [{ label: "With more songs", header: true }, ...bigger.map((m) => ({ label: `${label(m)}  (${songsOf(m)})`, fn: () => use(m) }))] : []),
    "-",
    n.mix_id ? { label: "Just for this set (a copy you can change)", fn: () => { Object.assign(n, { mix_id: null, saved: false }); changed(); } } : null,
    { label: "None (empty note)", fn: () => { Object.assign(n, { mix_id: null, saved: false, text: "" }); changed(); startEditing(n.id); } },
  ].filter(Boolean));
}

// Editing a note that's a saved mix: change it everywhere it's used, or keep the edit as a new note for this set.
function editLinked(n, text, revert) {
  const set = (changes) => {
    if (changes.mix_id === undefined) for (const x of nodes) if (x.mix_id && x.mix_id === n.mix_id) x.text = changes.text;   // all of them, or an old copy would win the save
    Object.assign(n, changes);
    mixCache.clear();
    changed();
  };
  modal({
    title: "Change this mix everywhere?",
    body: h("p", {}, "This note is one of your saved mixes, so it also shows on both songs' boards and in any other set that uses it."),
    buttons: [
      { label: "Cancel", fn: revert },
      { label: "Save as a new note", fn: () => set({ text, mix_id: null, saved: false }) },
      { label: "Change everywhere", kind: "primary", fn: () => set({ text }) },
    ],
    onClose: revert,   // also after a choice: it just redraws the board as it now is
  });
}

function preview(t, anchor) {
  const len = t.file_duration_ms ?? t.duration_ms;
  popover(anchor, h("div", { class: "song-preview" },
    h("div", { class: "row gap" },
      t.cover_url ? h("img", { class: "cover", src: t.cover_url, alt: "" }) : h("div", { class: "cover placeholder" }, "♪"),
      h("div", { class: "grow" },
        h("div", { class: "t-title" }, t.title),
        h("div", { class: "t-sub" }, [t.artists, len ? fmtMs(len) : null,
          t.download_status && t.download_status !== "done" ? "not downloaded yet" : null].filter(Boolean).join(" · ")))),
    h("div", { class: "row gap", style: { marginTop: "8px" } },
      h("button", { class: "btn small primary", disabled: readOnly() || !current, onclick: () => addSong(t) }, "Add to the end"),
      h("button", { class: "btn small", onclick: () => { closePopover(); emit("cutting-focus", t.id); emit("boards-mode", "songs"); } }, "Open its song board"))),
    { align: "left" });
}

export async function showSets() {
  mixCache.clear();   // mixes and samples written on song boards since last time
  sampleCache.clear();
  songList();
  browser.refresh();
  await loadList();
  if (currentId && sets.some((s) => s.id === currentId)) await openSet(currentId);
  else if (sets.length) await openSet(sets[0].id);
  else { current = null; render(); }
}

async function loadList() {
  try { sets = (await get("/api/sets")).sets; } catch (e) {
    if (e.code !== "library_unavailable") errorToast(e);
    sets = [];
  }
}

async function openSet(id) {
  await flush();
  mixCache.clear();
  try {
    adopt(await get(`/api/sets/${id}`));
    currentId = id;
    localStorage.setItem("djc.set", id);
  } catch (e) {
    errorToast(e);
    current = null;
  }
  render();
}

function adopt(data) {
  current = data;
  nodes = data.nodes.map((n) => ({ ...n }));
  edges = data.edges.map((e) => ({ from_node: e.from_node, to_node: e.to_node, main: e.main }));
  version = savedVersion = 0;
}

async function newSet() {
  try {
    const { id } = await post("/api/sets", { name: "New set" });
    await loadList();
    await openSet(id);
    root().querySelector(".set-name")?.select();
  } catch (e) { errorToast(e); }
}

async function deleteSet() {
  const name = current.set.name;
  try {
    await flush();
    const { snapshot } = await del(`/api/sets/${current.set.id}`);
    current = null;
    currentId = null;
    await showSets();
    toast(`Deleted “${name}”.`, {
      timeout: 10000,
      action: { label: "Undo", fn: async () => { const { id } = await post("/api/sets/restore", { snapshot }); await loadList(); await openSet(id); } },
    });
  } catch (e) { errorToast(e); }
}

// ------------------------------------------------ saving the board

// Name and notes edits: one pending patch per set, merged, sent 500ms after the last keystroke
// (or right away when you switch or delete sets).
let metaPending = null; // { setId, changes }
async function sendMeta() {
  const p = metaPending;
  metaPending = null;
  if (!p) return;
  try { await patch(`/api/sets/${p.setId}`, p.changes); await loadList(); renderList(); } catch (e) { errorToast(e); }
}
const queueMeta = debounce(sendMeta, 500);
function saveMeta(setId, changes) {
  if (metaPending && metaPending.setId !== setId) queueMeta.flush();
  metaPending = { setId, changes: { ...(metaPending?.changes || {}), ...changes } };
  queueMeta();
}

const queueSave = debounce(() => save(), 600);

function changed() {
  version += 1;
  if (mode === "list") queueSave.flush(); else queueSave();
  renderBoard();
  renderStats();
}

async function save() {
  while (saving) await saving; // another save may start while we wait, so check again
  if (!current || readOnly() || version === savedVersion) return;
  const sent = version;
  const setId = current.set.id;
  saving = (async () => {
    try {
      const r = await put(`/api/sets/${setId}/board`, {
        nodes: nodes.map((n) => ({ id: n.id, kind: n.kind, track_id: n.track_id, mix_id: n.mix_id, text: n.text, label: n.label,
          cue_time: n.cue_time, length_ms: n.length_ms, x: n.x, y: n.y })),
        edges,
      });
      if (!current || current.set.id !== setId) return;
      // Nodes may get new ids (new ones always, stale ones too): remap the local copy (it may have changed meanwhile).
      const map = r.idmap;
      for (const n of nodes) if (map[String(n.id)] !== undefined) n.id = map[String(n.id)];
      for (const e of edges) {
        e.from_node = map[String(e.from_node)] ?? e.from_node;
        e.to_node = map[String(e.to_node)] ?? e.to_node;
      }
      const fresh = new Map(r.nodes.map((n) => [n.id, n]));
      for (const n of nodes) {
        const s = fresh.get(n.id);
        if (s) Object.assign(n, { title: s.title, artists: s.artists, cover_url: s.cover_url,
          duration_ms: s.duration_ms, download_status: s.download_status, saved: s.saved, label: s.label });
      }
      current = { ...r, nodes: current.nodes };
      savedVersion = sent;
      if (editAfterSave) { const id = map[String(editAfterSave)] ?? editAfterSave; editAfterSave = null; renderBoard(); startEditing(id); }
      else renderBoard();
      if (mode === "list") renderListView();
      renderStats();
    } catch (e) { errorToast(e); }
  })();
  await saving;
  saving = null;
  if (version !== savedVersion) queueSave();
}

async function flush() {
  await queueMeta.flush();
  if (!current) return;
  await queueSave.flush();
  while (saving) await saving;
}

// ------------------------------------------------ graph helpers

const byId = (id) => nodes.find((n) => n.id === id);

function mainChain() {
  const main = edges.filter((e) => e.main && byId(e.from_node) && byId(e.to_node));
  if (!main.length) {
    const first = [...nodes].sort((a, b) => a.x - b.x)[0];
    return first ? [first] : [];
  }
  const hasIn = new Set(main.map((e) => e.to_node));
  const start = main.map((e) => byId(e.from_node)).filter((n) => !hasIn.has(n.id)).sort((a, b) => a.x - b.x)[0] || byId(main[0].from_node);
  const chain = [start], seen = new Set([start.id]);
  let cur = start;
  for (;;) {
    const e = main.find((x) => x.from_node === cur.id && !seen.has(x.to_node));
    if (!e) break;
    cur = byId(e.to_node);
    chain.push(cur);
    seen.add(cur.id);
  }
  return chain;
}

function mainEnd() {
  const chain = mainChain();
  return chain[chain.length - 1] || null;
}

function joinsMain(fromId, toId) {
  // A new wire joins the main path if it continues from its end and the target isn't already on it.
  const end = mainEnd();
  return (!end || end.id === fromId || !edges.some((e) => e.main)) && !edges.some((e) => e.main && e.to_node === toId) &&
    !edges.some((e) => e.main && e.from_node === fromId);
}

function addNode(kind, props, { at = null, wire = true } = {}) {
  const end = wire ? mainEnd() : null;
  const pos = at || (end ? { x: end.x + (kind === "mix" || end.kind === "mix" ? STEP_NOTE : STEP_SONG), y: end.y } : { x: 0, y: 0 });
  const node = { id: tempId--, kind, track_id: null, mix_id: null, text: "", label: "", cue_time: "", length_ms: null, ...pos, ...props };
  nodes.push(node);
  if (end && wire) edges.push({ from_node: end.id, to_node: node.id, main: true });
  return node;
}

function connect(fromId, toId) {
  const a = byId(fromId), b = byId(toId);
  if (!a || !b || a.id === b.id) return;
  if (edges.some((e) => e.from_node === a.id && e.to_node === b.id)) return;
  if (a.kind !== "mix" && b.kind !== "mix") {
    // song → song: put a mix note between them, ready to write.
    const main = joinsMain(a.id, b.id);
    const mix = addNode("mix", {}, { at: { x: (a.x + b.x) / 2 + 20, y: (a.y + b.y) / 2 + 70 }, wire: false });
    edges.push({ from_node: a.id, to_node: mix.id, main }, { from_node: mix.id, to_node: b.id, main });
    editAfterSave = mix.id;
    autoLink(mix, a, b);
  } else {
    edges.push({ from_node: a.id, to_node: b.id, main: joinsMain(a.id, b.id) });
  }
  changed();
}

function makeMain(edge) {
  for (const e of edges) {
    if (e === edge) continue;
    if (e.from_node === edge.from_node || e.to_node === edge.to_node) e.main = false;
  }
  edge.main = true;
  changed();
}

function splitEdge(edge) {
  const a = byId(edge.from_node), b = byId(edge.to_node);
  const mix = addNode("mix", {}, { at: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 + 60 }, wire: false });
  edges.splice(edges.indexOf(edge), 1,
    { from_node: a.id, to_node: mix.id, main: edge.main }, { from_node: mix.id, to_node: b.id, main: edge.main });
  editAfterSave = mix.id;
  changed();
}

function removeNode(id) {
  nodes = nodes.filter((n) => n.id !== id);
  // Keep the main path whole: if a main node is removed, join its neighbours.
  const inMain = edges.find((e) => e.main && e.to_node === id), outMain = edges.find((e) => e.main && e.from_node === id);
  edges = edges.filter((e) => e.from_node !== id && e.to_node !== id);
  if (inMain && outMain) edges.push({ from_node: inMain.from_node, to_node: outMain.to_node, main: true });
  changed();
}

function startEditing(id) {
  setTimeout(() => board?.nodes.get(`n:${id}`)?.data.body.startEditing?.(), 30);
}

// ------------------------------------------------ render

function render() {
  const listPane = songList();
  const editor = h("section", { class: `set-editor${mode === "board" ? " board-mode" : ""}`, id: "set-editor" });
  fill(root(), listPane, editor);
  board?.destroy();
  board = null;
  renderList();
  if (!current) {
    editor.append(h("div", { class: "empty" },
      h("h3", {}, "Plan a set"),
      h("p", {}, "Lay out songs on a board, wire them through mix notes, branch out backups — the bright path is your set. Export it as text for your phone."),
      h("button", { class: "btn primary", onclick: newSet }, "+ New set")));
    return;
  }
  const set = current.set;
  const name = h("input", { class: "set-name", value: set.name });
  name.addEventListener("input", () => {
    set.name = name.value;
    saveMeta(set.id, { name: name.value });
    const tab = root().querySelector(".set-tab.on .name");   // the tab follows as you type
    if (tab) tab.textContent = name.value;
    const row = sets.find((x) => x.id === set.id);
    if (row) row.name = name.value;
  });
  const notes = h("textarea", { placeholder: "Set notes — venue, vibe, start time, what to avoid…", rows: 2 }, set.notes);
  notes.addEventListener("input", () => { set.notes = notes.value; saveMeta(set.id, { notes: notes.value }); });
  const exportBtn = h("button", { class: "btn" }, "Export as text ▾");
  exportBtn.onclick = () => menu(exportBtn, [
    { label: "Copy to clipboard", fn: async () => { await flush(); const r = await get(`/api/sets/${current.set.id}/export`); await copyText(r.text); toast("Copied the set as text.", { type: "success" }); } },
    { label: "Save .txt to Downloads", fn: async () => { await flush(); const r = await post(`/api/sets/${current.set.id}/export_file`); toast(`Saved ${r.path.split("/").pop()} to Downloads.`, { type: "success" }); } },
  ], { align: "right" });
  const seg = h("div", { class: "seg" },
    h("button", { class: mode === "board" ? "on" : "", onclick: () => setMode("board") }, "Board"),
    h("button", { class: mode === "list" ? "on" : "", onclick: () => setMode("list") }, "List"));
  editor.append(
    setTabs(),
    h("div", { class: "set-head" }, name,
      h("div", { class: "spacer" }), exportBtn, h("button", { class: "btn danger", onclick: deleteSet }, "Delete set")),
    notes,
    h("div", { class: "set-mode" }, seg,
      mode === "board" ? h("label", { class: "row gap small mine-toggle", title: "Faint cards for the mixes you've written going out of the last song (and the song you select), and the songs it samples. Click or drag one in." },
        (() => { const box = h("input", { type: "checkbox", class: "sel", checked: showMine }); box.addEventListener("change", () => toggleMine(box.checked)); return box; })(),
        "Show my mixes") : null,
      h("span", { class: "muted small" }, "Drag songs in from the left, or double-click one to add it to the end."),
      h("button", { class: "btn small", disabled: readOnly(), onclick: () => { const n = addNode("text", { text: "" }); changed(); startEditing(n.id); } }, "+ Text"),
      h("div", { class: "spacer" }), h("span", { class: "set-stats", id: "set-stats", style: { margin: 0 } })),
    mode === "board" ? boardPane() : h("div", { id: "set-list" }));
  renderStats();
  if (mode !== "board") renderListView(); // the board builds itself once it's on screen
}

// Your sets as tabs along the top (the list on the left is for songs).
function setTabs() {
  return h("div", { class: "set-tabs", id: "set-tabs" },
    sets.map((x) => h("button", {
      class: `set-tab${x.id === currentId ? " on" : ""}`, title: x.name, onclick: () => x.id !== currentId && openSet(x.id),
    }, h("span", { class: "name" }, x.id === currentId ? current?.set.name || x.name : x.name),
      h("span", { class: "count" }, x.items))),
    h("button", { class: "set-tab new", onclick: newSet, disabled: readOnly() }, "+ New set"));
}

function songProps(t) {
  return { track_id: t.id, title: t.title, artists: t.artists, cover_url: t.cover_url,
    duration_ms: t.file_duration_ms ?? t.duration_ms, download_status: t.download_status, label: `${t.title} — ${t.artists}` };
}

async function setMode(m) {
  mode = m;
  localStorage.setItem("djc.setmode", m);
  try {
    await flush();
    if (current) adopt(await get(`/api/sets/${current.set.id}`));
  } catch (e) { errorToast(e); }
  render();
}

function renderList() {
  const nav = document.getElementById("sets-nav");
  if (!nav) return;
  fill(nav, sets.map((s) => h("div", {
    class: `nav-item${s.id === currentId ? " active" : ""}`, onclick: () => openSet(s.id),
  }, h("span", { class: "icon" }, "☰"), h("span", { class: "name" }, s.name), h("span", { class: "count" }, s.items))));
}

function played(n) {
  return n.length_ms || n.duration_ms || 0;
}

function renderStats() {
  const el = document.getElementById("set-stats");
  if (!el) return;
  const chain = mainChain().filter((n) => n.kind === "song");
  const total = chain.reduce((a, n) => a + played(n), 0);
  const notReady = chain.filter((n) => n.track_id && n.download_status !== "done").length;
  const branches = edges.filter((e) => !e.main).length ? " · has branches" : "";
  el.textContent = `${chain.length} song${chain.length === 1 ? "" : "s"} on the main path · ${fmtMs(total)}${branches}` +
    (notReady ? ` · ${notReady} not downloaded` : "");
}

// ------------------------------------------------ board view

function boardPane() {
  const wrap = h("div", { class: "board-wrap" },
    h("div", { id: "set-board", style: { flex: "1", display: "flex", minHeight: "0" } }),
    h("div", { class: "board-toolbar", id: "set-toolbar" }),
    h("div", { class: "suggest-panel", id: "set-suggest", hidden: true }),
    h("div", { class: "board-help" }, "Drag from ● to wire · bright wires = your set, dim = backups · drag on empty space to select several (Shift adds) · scroll or Space+drag to move around · Delete removes"));
  wrap.addEventListener("dragover", (e) => {
    if (!e.dataTransfer.types.includes(DRAG_TYPE)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    wrap.classList.add("drop-target");
  });
  wrap.addEventListener("dragleave", (e) => { if (!wrap.contains(e.relatedTarget)) wrap.classList.remove("drop-target"); });
  wrap.addEventListener("drop", (e) => {
    if (!e.dataTransfer.types.includes(DRAG_TYPE)) return;
    e.preventDefault();
    wrap.classList.remove("drop-target");
    const id = Number(e.dataTransfer.getData(DRAG_TYPE));
    if (!id || !board) return;
    const at = board.toBoard(e.clientX, e.clientY);
    addSong({ id }, { x: at.x - 110, y: at.y - 30 });
  });
  const container = wrap.querySelector("#set-board");
  setTimeout(() => {
    if (!container.isConnected) return; // re-rendered before we got here
    board?.destroy();
    board = new Board(container, { onConnect, onMove, onDelete, onSelect, onOpen });
    renderBoard();
    board.fit();
  });
  return wrap;
}

function renderBoard() {
  if (!board) return;
  const onMain = new Set(mainChain().map((n) => n.id));
  board.setData({
    nodes: nodes.map((n) => ({
      key: `n:${n.id}`, kind: n.kind, x: n.x, y: n.y, ghost: !onMain.has(n.id) && edges.some((e) => e.main), raw: n,
      body: n.kind === "song"
        ? songBody({ title: n.title || n.label || "(deleted song)", artists: n.artists || "", cover_url: n.cover_url },
          { sub: [n.artists, n.length_ms ? `plays ${fmtMs(n.length_ms)}` : null, n.cue_time || null].filter(Boolean).join(" · ") })
        : noteBody(n.text, {
          title: n.kind === "text" ? "Note" : "Mix",
          placeholder: n.kind === "text" ? "mic break, B2B with…, encore" : undefined,
          extra: n.kind === "mix" ? (n.saved ? h("span", { class: "saved-tag", title: "One of your saved mixes: it also shows on both songs' boards. Select the note, then “Your mixes ▾” to switch." }, "✓ SAVED MIX")
            : h("button", { class: "btn small", title: "Save this transition as one of your mixes: it shows on both songs' boards and in your other sets", onclick: () => saveAsMix(n) }, "Save as mix")) : null,
          onSave: (text) => {
            if (n.mix_id && n.saved && text.trim() !== (n.text || "").trim()) return editLinked(n, text, () => renderBoard());
            n.text = text;
            changed();
          },
        }),
    })).concat(ghostNodes()),
    edges: edges.map((e, i) => ({ key: `e:${i}`, from: `n:${e.from_node}`, to: `n:${e.to_node}`, main: e.main, dim: !e.main })).concat(ghostEdges()),
  });
  refreshGhosts();
}

const keyId = (key) => Number(key.split(":")[1]);

// ---- Show my mixes: faint cards for what you've written going out of the set's last song (and the
// song you select): each saved mix with the song it leads to, and the songs it samples. Click or drag one in.
let showMine = localStorage.getItem("djc.set.mine") !== "0";   // on unless you turned it off
let ghosts = [], ghostKey = "", selectedSong = null;
const sampleCache = new Map();
function samplesOf(trackId) {
  if (!sampleCache.has(trackId)) sampleCache.set(trackId, get(`/api/tracks/${trackId}/samples`).then((r) => r.samples).catch(() => []));
  return sampleCache.get(trackId);
}

function ghostSources() {
  if (!showMine) return [];
  const end = mainChain().filter((n) => n.kind === "song").pop() || nodes.filter((n) => n.kind === "song").pop();
  const out = [end, byId(selectedSong)].filter((n) => n?.kind === "song" && n.track_id);
  return out.filter((n, i) => out.findIndex((x) => x.id === n.id) === i);
}

async function refreshGhosts() {
  const sources = ghostSources();
  const key = JSON.stringify([sources.map((n) => [n.id, n.track_id, n.x, n.y]), nodes.map((n) => n.mix_id || n.track_id)]);
  if (key === ghostKey) return;
  ghostKey = key;
  const inSet = new Set(nodes.map((n) => n.mix_id).filter(Boolean));
  const songsIn = new Set(nodes.map((n) => n.track_id).filter(Boolean));
  const next = [];
  for (const src of sources) {
    const [mixes, samples] = await Promise.all([mixesFrom(src.track_id), samplesOf(src.track_id)]);
    let row = 0;
    for (const m of mixes) {
      if (inSet.has(m.id)) continue;   // already used in this set
      const y = src.y + 140 * ++row;
      const mx = { key: `g:m:${src.id}:${m.id}`, kind: "mix", x: src.x + STEP_NOTE, y, src, mix: m };
      next.push(mx);
      m.outs.filter((o) => o.track_id).slice(0, 3).forEach((o, i) => next.push({
        key: `g:s:${src.id}:${m.id}:${o.track_id}`, kind: "song", x: mx.x + STEP_NOTE, y: y + i * 100, src, mix: m, song: { ...o.song, id: o.track_id }, parent: mx.key,
      }));
    }
    for (const smp of samples.filter((x) => x.sample_track_id && x.song && !songsIn.has(x.sample_track_id))) {
      next.push({ key: `g:p:${src.id}:${smp.id}`, kind: "song", x: src.x - 40, y: src.y + 140 * ++row, src, sample: smp, song: smp.song });
    }
  }
  if (ghostKey !== key) return;   // something changed while we looked: a newer call draws
  ghosts = next;
  renderBoard();
}

function ghostNodes() {
  return ghosts.map((g) => ({
    key: g.key, kind: g.kind, x: g.x, y: g.y, ghost: true, cls: "mine-ghost", pickable: false, ports: { in: false, out: false },
    body: g.kind === "mix"
      ? h("div", { class: "bnode-body note" }, h("div", { class: "note-head" }, "Your mix · click to add"),
        h("div", { class: "note-text" }, g.mix.note || h("span", { class: "muted" }, "(no note yet)")))
      : songBody(g.song, { sub: g.sample ? `sampled · ${g.song.artists || ""}` : g.song.artists }),
  }));
}

function ghostEdges() {
  return ghosts.map((g) => g.sample
    ? { key: `ge:${g.key}`, from: `n:${g.src.id}`, to: g.key, kind: "sample", ghost: true }
    : g.kind === "mix" ? { key: `ge:${g.key}`, from: `n:${g.src.id}`, to: g.key, ghost: true, dim: true }
      : { key: `ge:${g.key}`, from: g.parent, to: g.key, ghost: true, dim: true });
}

// A ghost clicked or dragged in: its mix (with its song) or its sampled song joins the set.
async function adoptGhost(key, at = null) {
  const g = ghosts.find((x) => x.key === key);
  if (!g || readOnly()) return;
  const src = byId(g.src.id);
  if (!src) return;
  if (g.sample) {
    let t = g.song;
    if (t.duration_ms === undefined) { try { t = (await get(`/api/tracks/${g.song.id}`)).track; } catch (e) { return errorToast(e); } }
    addNode("song", songProps(t), { at: at || { x: g.x, y: g.y }, wire: false });
    changed();
  } else {
    if (nodes.some((n) => n.mix_id === g.mix.id)) return renderBoard();   // already added (e.g. its mix and its song both clicked)
    const mixAt = at && g.kind === "mix" ? at : at ? { x: at.x - STEP_NOTE, y: at.y } : { x: g.x - (g.kind === "song" ? STEP_NOTE : 0), y: g.y };
    useMix(src, g.mix, mixAt);
  }
}

function toggleMine(on) {
  showMine = on;
  localStorage.setItem("djc.set.mine", on ? "1" : "0");
  ghostKey = "";
  if (!on) { ghosts = []; renderBoard(); } else refreshGhosts();
}

function onConnect(fromKey, toKey, at) {
  if (readOnly() || fromKey.startsWith("g") || toKey?.startsWith("g")) return;
  if (toKey) return connect(keyId(fromKey), keyId(toKey));
  songPicker({ clientX: at.clientX, clientY: at.clientY }, {
    title: "Wire to which song?",
    onPick: (t) => {
      const n = addNode("song", songProps(t), { at: { x: at.x, y: at.y - 30 }, wire: false });
      connect(keyId(fromKey), n.id);
    },
  });
}

function onMove(data, x, y) {
  if (data.key.startsWith("g:")) return board.multi.size ? undefined : adoptGhost(data.key, { x, y });   // dragged in: it goes where you let go
  const n = byId(keyId(data.key));
  if (n) { n.x = x; n.y = y; version += 1; queueSave(); }
}

function onDelete(sel) {
  if (readOnly() || sel.key.startsWith("g")) return;   // ghosts aren't in the set
  if (sel.type === "node") removeNode(keyId(sel.key));
  else { edges.splice(keyId(sel.key), 1); changed(); }
  document.getElementById("set-suggest").hidden = true;
}

function onOpen(data) {
  if (data.kind !== "song") data.body.startEditing?.();
}

async function onSelect(sel) {
  const bar = document.getElementById("set-toolbar");
  const panel = document.getElementById("set-suggest");
  if (!bar) return;
  panel.hidden = true;
  if (sel?.key?.startsWith("ge:")) return bar.replaceChildren();   // a ghost's wire: nothing to do with it
  if (sel?.key?.startsWith("g:")) {   // clicked a ghost: add it (the selected song keeps its ghosts)
    const keep = selectedSong;
    board.select(null);
    selectedSong = keep;
    return adoptGhost(sel.key);
  }
  const song = sel?.type === "node" ? byId(keyId(sel.key)) : null;
  const was = selectedSong;
  selectedSong = song?.kind === "song" ? song.id : null;
  if (showMine && was !== selectedSong) refreshGhosts();   // its mixes show as ghosts too
  if (!sel) return bar.replaceChildren();
  if (sel.type === "edge") {
    const e = edges[keyId(sel.key)];
    return fill(bar,
      h("button", { class: "btn small", onclick: () => splitEdge(e) }, "Add mix note here"),
      e.main ? null : h("button", { class: "btn small primary", onclick: () => makeMain(e) }, "Make main path"),
      h("button", { class: "btn small danger", onclick: () => onDelete(sel) }, "Delete wire"));
  }
  const n = byId(keyId(sel.key));
  const other = n.kind === "mix" && around(n) ? h("button", { class: "btn small" }, "Your mixes ▾") : null;
  if (other) other.onclick = () => switchMix(n, other);
  fill(bar,
    other,
    n.kind === "mix" && !n.saved ? h("button", { class: "btn small", onclick: () => saveAsMix(n) }, "Save as mix") : null,
    n.kind !== "song" ? h("button", { class: "btn small", onclick: () => startEditing(n.id) }, "Edit") : null,
    h("button", { class: "btn small danger", onclick: () => onDelete(sel) }, "Remove"));
  if (n.kind === "song" && n.track_id && !showMine) showSuggestions(n);   // with Show my mixes on, they're on the board instead
}

async function showSuggestions(n) {
  const panel = document.getElementById("set-suggest");
  let mixes;
  try { mixes = (await get(`/api/mixes/from/${n.track_id}`)).mixes; } catch (e) { return errorToast(e); }
  if (board?.selected?.key !== `n:${n.id}`) return;
  panel.hidden = false;
  fill(panel,
    h("div", { class: "section-title", style: { marginTop: 0 } }, `Saved mixes from ${n.title}`),
    mixes.length ? mixes.map((m) => h("button", { class: "item", onclick: () => useMix(n, m) },
      h("div", { class: "t-title" }, "→ " + m.outs.map((s) => s.song?.title || s.label).join(", ")),
      m.ins.length > 1 ? h("div", { class: "t-sub" }, "with " + m.ins.filter((s) => s.track_id !== n.track_id).map((s) => s.song?.title || s.label).join(", ")) : null,
      h("div", { class: "note" }, m.note || "(no note yet)")))
      : h("div", { class: "muted small" }, "No saved mixes from this song yet. Write one on its song board, or wire it here and click “Save as mix”."));
}

function useMix(from, m, at = null) {
  const main = joinsMain(from.id, null);
  const mix = addNode("mix", { mix_id: m.id, text: m.note, saved: true }, { at: at || { x: from.x + STEP_NOTE, y: from.y }, wire: false });
  edges.push({ from_node: from.id, to_node: mix.id, main });
  m.outs.filter((s) => s.track_id).forEach((s, i) => {
    const there = nodes.find((x) => x.kind === "song" && x.track_id === s.track_id);   // already in the set: wire to it
    const song = there || addNode("song", songProps({ ...s.song, id: s.track_id }), { at: { x: mix.x + STEP_NOTE, y: mix.y + i * 110 }, wire: false });
    edges.push({ from_node: mix.id, to_node: song.id, main: main && i === 0 && !edges.some((e) => e.main && e.to_node === song.id) });
  });
  document.getElementById("set-suggest").hidden = true;
  changed();
}

async function saveAsMix(n) {
  try {
    await flush();
    const real = byId(n.id);
    if (!real || real.id < 0) return toast("Still saving — try again in a second.", { type: "warn" });
    adopt(await post(`/api/sets/${current.set.id}/nodes/${real.id}/save_mix`));
    mixCache.clear();
    renderBoard();
    toast("Saved: it now shows on both songs' boards, and in your other sets.", { type: "success" });
  } catch (e) { errorToast(e); }
}

// ------------------------------------------------ list view (the main path)

function parseTime(text) {
  const t = (text || "").trim();
  if (!t) return null;
  if (!/^\d+(:\d{1,2}){0,2}$/.test(t)) return NaN;
  const parts = t.split(":").map(Number);
  if (parts.slice(1).some((p) => p >= 60)) return NaN;
  const secs = parts.reduce((acc, p) => acc * 60 + p, 0);
  return secs > 0 ? secs * 1000 : NaN;
}

async function apply(promise) {
  mixCache.clear();   // a note edited in the list may be a saved mix
  try { adopt(await promise); renderListView(); renderStats(); } catch (e) { errorToast(e); }
}

function renderListView() {
  const box = document.getElementById("set-list");
  if (!box) return;
  const path = current.main_path;
  const setId = current.set.id;
  let n = 0;
  const rows = path.map((r, idx) => {
    const next = path[idx + 1];
    const isSong = r.kind === "song";
    if (isSong) n += 1;
    const cue = h("input", { value: r.cue_time || "", placeholder: "e.g. drop 1:04" });
    cue.addEventListener("change", () => apply(patch(`/api/sets/${setId}/nodes/${r.node_id}`, { cue_time: cue.value })));
    const plays = h("input", { value: r.length_ms ? fmtMs(r.length_ms) : "", placeholder: fmtMs(r.duration_ms), style: { fontVariantNumeric: "tabular-nums" },
      title: "How long it plays in the set — e.g. you mix in at 1:04 of a 3:03 song → 1:59. Empty = full length." });
    plays.addEventListener("change", () => {
      const ms = parseTime(plays.value);
      if (Number.isNaN(ms)) { plays.classList.add("invalid"); return toast("Use m:ss, like 1:59.", { type: "error" }); }
      apply(patch(`/api/sets/${setId}/nodes/${r.node_id}`, ms ? { length_ms: ms } : { clear_length: true }));
    });
    const trans = h("textarea", { placeholder: next ? "How to mix into the next song…" : "Outro / ending…" }, r.transition?.text || "");
    trans.addEventListener("change", () => apply(r.transition
      ? patch(`/api/sets/${setId}/nodes/${r.transition.node_id}`, { text: trans.value })
      : post(`/api/sets/${setId}/transition`, { after_node: r.node_id, text: trans.value })));
    let savedCell = null;
    if (isSong && next?.kind === "song" && r.track_id && next.track_id) {
      savedCell = r.transition?.saved || r.saved_mix_id
        ? h("span", { class: "saved-tag", title: "This transition is one of your saved mixes" }, "✓ saved mix")
        : h("button", {
          class: "btn small", title: "Save this transition as a mix (it shows on both songs' boards)",
          onclick: () => apply(r.transition
            ? post(`/api/sets/${setId}/nodes/${r.transition.node_id}/save_mix`)
            : post(`/api/sets/${setId}/save_pair`, { a_node: r.node_id, b_node: next.node_id, text: trans.value })),
        }, "Save as mix");
    }
    const song = isSong
      ? h("div", { class: "song" },
        r.cover_url ? h("img", { class: "cover", src: r.cover_url, alt: "" }) : h("div", { class: "cover placeholder" }, "♪"),
        h("div", { style: { minWidth: 0 } },
          h("div", { class: "t-title" }, r.title || r.label || "(deleted song)"),
          h("div", { class: "t-sub" }, r.title ? [r.artists, r.download_status !== "done" ? "not downloaded" : null].filter(Boolean).join(" · ") : "No longer in your library")))
      : h("div", { class: "t-title" }, `— ${r.text || "note"} —`);
    return h("tr", { class: isSong ? "" : "free" },
      h("td", { class: "num" }, isSong ? n : ""),
      h("td", { class: "start" }, isSong ? fmtMs(r.start_ms) : ""),
      h("td", {}, song),
      h("td", {}, isSong ? h("div", {}, plays, r.length_ms && r.duration_ms && r.length_ms !== r.duration_ms ? h("div", { class: "t-sub" }, `of ${fmtMs(r.duration_ms)}`) : null) : null),
      h("td", {}, cue),
      h("td", {}, trans),
      h("td", {}, savedCell));
  });
  fill(box,
    h("p", { class: "muted small" }, "This is your main path. Reorder, branch and add backups on the Board."),
    h("table", { class: "timeline" },
      h("colgroup", {}, h("col", { style: { width: "34px" } }), h("col", { style: { width: "62px" } }), h("col", {}),
        h("col", { style: { width: "96px" } }), h("col", { style: { width: "130px" } }), h("col", { style: { width: "30%" } }), h("col", { style: { width: "96px" } })),
      h("thead", {}, h("tr", {}, h("th", {}, "#"), h("th", {}, "Starts"), h("th", {}, "Song"), h("th", {}, "Plays for"),
        h("th", {}, "Cue / time"), h("th", {}, "Transition notes"), h("th", {}))),
      h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { colspan: "7", class: "muted", style: { padding: "20px", textAlign: "center" } },
        "Empty set — add songs with + Song.")))));
}
