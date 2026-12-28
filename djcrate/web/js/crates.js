// Crates tab controller: which view is selected, toolbar, loading data.

import { linkAllSuggested, noArtistToolbar, renderArtistHead } from "./artists.js";
import { editsToolbar, openEditsFolder, openEditsReview } from "./edits.js";
import { swapOwed, swapVersion } from "./cleanver.js";
import { get, post } from "./api.js";
import { autoRelocate, initImporters } from "./importers.js";
import { openExport } from "./exporter.js";
import { closeDetail, initDetail } from "./detail.js";
import { crateMenu, deleteCrate, hideCrate, initSidebar, renderSidebar } from "./sidebar.js";
import { emit, findCrate, on, store } from "./store.js";
import { deleteForGood, initTracks, moveToTrash, renderTracks, resetTable } from "./tracks.js";
import { confirmDialog, debounce, errorToast, fill, h, keyOrder, menu, modal, toast } from "./ui.js";

let loadSeq = 0, sidebarSeq = 0;

const SORTS = {
  default: "Default order", title: "Title", artists: "Artist", album: "Album", duration: "Length", bpm: "BPM", musical_key: "Key",
  mytags: "My Tags", added: "Date added", status: "Status",
};
const STATUS_ORDER = { none: 1, queued: 2, downloading: 3, error: 4, missing: 5, done: 6 };
store.sort = JSON.parse(localStorage.getItem("djc.sort") || '{"key":"default","dir":1}');

function sortValue(t, key) {
  switch (key) {
    case "duration": return t.duration_ms ?? t.file_duration_ms ?? 0;
    case "bpm": return t.bpm ?? 0;
    case "musical_key": return keyOrder(t.musical_key);
    case "mytags": return t.mytags?.length ? t.mytags.join(" / ").toLowerCase() : "\uffff";
    case "added": return t.created_at || "";
    case "status": return t.download_status === "none" && !t.source_url ? 0 : STATUS_ORDER[t.download_status] ?? 9;
    default: return (t[key] || "").toLowerCase();
  }
}

function applySort() {
  const { key, dir } = store.sort;
  store.tracks.sort((a, b) => {
    if (key === "default") return a._order - b._order;
    const va = sortValue(a, key), vb = sortValue(b, key);
    const c = typeof va === "number" ? va - vb : va.localeCompare(vb, undefined, { numeric: true });
    return c * dir || a._order - b._order;
  });
  document.querySelectorAll("#tracks th.sortable").forEach((th) => {
    const on = th.dataset.sort === key;
    th.classList.toggle("sorted", on);
    th.dataset.label ||= th.textContent;
    th.textContent = th.dataset.label + (on ? (dir > 0 ? " ▲" : " ▼") : "");
  });
  document.getElementById("btn-sort").textContent = key === "default" ? "Sort ▾" : `Sort: ${SORTS[key]} ${dir > 0 ? "▲" : "▼"}`;
}

function setSort(key, dir) {
  store.sort = { key, dir };
  localStorage.setItem("djc.sort", JSON.stringify(store.sort));
  applySort();
  renderTracks();
}

function headerSort(key) {
  // click: ascending → descending → back to default order
  const { key: k, dir } = store.sort;
  if (k !== key) setSort(key, 1);
  else if (dir > 0) setSort(key, -1);
  else setSort("default", 1);
}

function sortMenu(anchor) {
  const { key, dir } = store.sort;
  menu(anchor, [
    ...Object.entries(SORTS).map(([k, label]) => ({ label: `${k === key ? "● " : ""}${label}`, fn: () => setSort(k, k === key ? dir : 1) })),
    "-",
    { label: "Ascending ▲", fn: () => setSort(store.sort.key, 1) },
    { label: "Descending ▼", fn: () => setSort(store.sort.key, -1) },
  ], { align: "right" });
}

export async function refreshSidebar() {
  const seq = ++sidebarSeq;
  try {
    const sidebar = await get("/api/sidebar");
    if (seq !== sidebarSeq) return; // a newer request won
    store.sidebar = sidebar;
    if (store.view.startsWith("crate:") && !findCrate(Number(store.view.split(":")[1]))) {
      return selectView("smart:all");
    }
    renderSidebar();
    renderToolbar();
  } catch (e) {
    if (e.code !== "library_unavailable") console.warn(e);
  }
}

export async function refreshTracks() {
  const seq = ++loadSeq;
  const q = document.getElementById("search").value;
  try {
    const tag = store.mytag ? `&mytag=${encodeURIComponent(store.mytag)}` : "";
    const r = await get(`/api/tracks?view=${encodeURIComponent(store.view)}&q=${encodeURIComponent(q)}${tag}`);
    if (seq !== loadSeq) return; // a newer request won
    r.tracks.forEach((t, i) => { t._order = i; });
    store.tracks = r.tracks;
    applySort();
    renderTracks();
    renderToolbar();
    emit("tracks-loaded");
  } catch (e) {
    if (e.status === 404 && store.view !== "smart:all") return selectView("smart:all");
    if (e.code !== "library_unavailable") errorToast(e);
  }
}

export function selectView(view) {
  if (view !== store.view) {
    store.view = view;
    // Artist and scene pages belong to the Artists tab: Crates reopens where you left it.
    if (!view.startsWith("artist:") && !view.startsWith("scene:") && !store.keepCratesView) localStorage.setItem("djc.view", view);
    resetTable();
    closeDetail();
    store.tracks = [];
  }
  renderSidebar();
  renderToolbar();
  renderArtistHead();
  refreshTracks();
}

function viewInfo() {
  const v = store.view;
  if (v.startsWith("crate:")) {
    const c = findCrate(Number(v.split(":")[1]));
    return { name: c?.name || "…", crate: c };
  }
  if (v.startsWith("artist:") || v.startsWith("scene:")) return { name: store.viewNames?.[v] || "…", crate: null };
  const key = v.split(":")[1];
  const s = [...(store.sidebar?.smart || []), ...(store.sidebar?.bins || [])].find((x) => x.key === key);
  return { name: s?.name || "All Tracks", crate: null };
}

// ---- My Tags filter (Rekordbox My Tags, read-only). Stays on while you switch views.
function setMytag(tag) {
  store.mytag = tag || null;
  resetTable();
  renderMytagButton();
  refreshTracks();
}

function renderMytagButton() {
  const btn = document.getElementById("btn-mytags");
  btn.textContent = store.mytag ? `My Tag: ${store.mytag} ✕` : "My Tags ▾";
  btn.classList.toggle("active", !!store.mytag);
  btn.title = store.mytag ? "Showing only songs with this Rekordbox My Tag. Click to show all songs." : "Show only songs with one of your Rekordbox My Tags";
}

async function mytagMenu(anchor) {
  if (store.mytag) return setMytag(null);
  try {
    const { tags } = await get("/api/mytags");
    menu(anchor, tags.length
      ? [{ label: "Rekordbox My Tags (read-only)", header: true },
        ...tags.map((t) => ({ label: `${t.name}  ·  ${t.songs}`, fn: () => setMytag(t.name) }))]
      : [{ label: "No My Tags found. See Settings → Rekordbox.", header: true }], { align: "right" });
  } catch (e) { errorToast(e); }
}

function renderToolbar() {
  const { name, crate } = viewInfo();
  document.getElementById("view-name").textContent = name;
  const ts = store.tracks;
  const done = ts.filter((t) => t.download_status === "done").length;
  const meta = [`${ts.length} song${ts.length === 1 ? "" : "s"}`, `${done} downloaded`];
  if (crate?.kind === "spotify" && crate.last_synced) meta.push(`synced ${crate.last_synced.slice(0, 16)} UTC`);
  if (crate?.kind === "spotify" && crate.spotify_playlist_id === "liked") meta.push("Liked Songs");
  document.getElementById("view-meta").textContent = meta.join(" · ");
  document.getElementById("btn-resync").hidden = crate?.kind !== "spotify";
  // A hidden crate: say so, with a way to bring it back.
  let unhide = document.getElementById("btn-unhide");
  if (!unhide) {
    unhide = h("button", { id: "btn-unhide", class: "btn small" }, "Show crate");
    document.getElementById("btn-resync").after(unhide);
  }
  unhide.hidden = !crate?.hidden;
  unhide.onclick = () => crate && hideCrate(crate, false);
  if (crate?.hidden) document.getElementById("view-meta").textContent += " · hidden crate";
  const flagged = store.view === "smart:clean_versions" ? ts.filter((t) => t.clean_flag) : [];
  const swapAll = document.getElementById("btn-swap-all");
  swapAll.hidden = !flagged.length;
  swapAll.textContent = `Swap all to explicit (${flagged.length})`;
  const toDownload = ts.filter((t) => (t.source_url && ["none", "error"].includes(t.download_status)) || swapOwed(t)).length;
  renderAutofill();
  editsToolbar();
  noArtistToolbar();
  const inTrash = store.view === "smart:trash";
  const empty = document.getElementById("btn-empty-trash");
  empty.hidden = !inTrash || !ts.length;
  const loose = document.getElementById("btn-trash-loose");
  loose.hidden = store.view !== "smart:no_crate" || !ts.length;
  loose.textContent = `Move all ${ts.length} to Trash`;
  const dl = document.getElementById("btn-download-all");
  dl.hidden = inTrash || store.view === "smart:hidden";
  dl.textContent = toDownload ? `⬇ Download All (${toDownload})` : "⬇ Download All";
  dl.title = toDownload ? "Download every song here that has a link and isn't downloaded yet" : "Nothing here has a link waiting to download";
}

// ---- Auto-fill links: the top fully green Find result for each song here that needs a link.
const needsLink = (t) => !t.source_url && !["done", "missing"].includes(t.download_status);

const etaText = (s) => (s < 50 ? "less than a minute left" : `about ${Math.round(s / 60)} min left`);

function renderAutofill() {
  const undo = document.getElementById("btn-autofill-undo");
  const autos = store.tracks.filter((t) => t.link_auto && ["none", "error"].includes(t.download_status)).length;
  undo.hidden = !autos || ["smart:trash", "smart:hidden"].includes(store.view);
  undo.textContent = `Undo auto-fill (${autos})`;
  const btn = document.getElementById("btn-autofill");
  const af = store.status?.autofill;
  const bin = ["smart:trash", "smart:hidden"].includes(store.view);
  if (af?.running) {
    btn.hidden = false;
    const eta = af.paused_until ? " · paused (YouTube is busy)" : af.eta_s != null ? ` · ${etaText(af.eta_s)}` : "";
    btn.textContent = `Auto-filling ${af.done}/${af.total}${af.filled ? ` · ${af.filled} filled` : ""}${eta} · Stop`;
    btn.title = "Click to stop. Links already filled stay.";
    return;
  }
  const n = bin ? 0 : store.tracks.filter(needsLink).length;
  btn.hidden = !n;
  btn.textContent = `Auto-fill links (${n})`;
  btn.title = "For each song here without a link, use the top YouTube result whose length matches Spotify's and has no version warnings " +
    "(Remix, Live, Sped up, Clean…). Songs without one stay for you to pick. Nothing downloads until you click Download All.";
}

async function autofillClick() {
  try {
    if (store.status?.autofill?.running) {
      await post("/api/autofill/stop");
      toast("Auto-fill stopped. Links it already filled stay.");
    } else {
      const r = await post("/api/autofill", { view: store.view });
      if (store.status) store.status.autofill = r;
      toast(`Auto-filling links for ${r.total} song${r.total === 1 ? "" : "s"}. Songs without a clear match stay for you.`, { type: "info" });
    }
    emit("poll");
    renderAutofill();
  } catch (e) { errorToast(e); }
}

async function undoAutofill() {
  const n = store.tracks.filter((t) => t.link_auto && ["none", "error"].includes(t.download_status)).length;
  const ok = await confirmDialog(`Undo auto-fill for ${n} song${n === 1 ? "" : "s"}?`,
    "The links Auto-fill added to the songs here (the ones marked Auto that aren't downloaded yet) are removed, " +
    "and those songs go back to Needs Link. Links you set yourself and downloaded songs aren't touched.", { ok: "Undo auto-fill" });
  if (!ok) return;
  try {
    const r = await post("/api/autofill/undo", { view: store.view });
    toast(`Removed ${r.undone} auto-filled link${r.undone === 1 ? "" : "s"}. Those songs are back in Needs Link.`);
    refreshTracks();
    refreshSidebar();
  } catch (e) { errorToast(e); }
}

// Called on every status poll: refresh the list as links come in, and sum up when a run ends.
let lastFilled = null, lastFinished;
export function autofillProgress(af) {
  if (lastFinished === undefined) lastFinished = af?.finished_at ?? null;   // don't replay an old run after a reload
  if (af && af.filled !== lastFilled) {
    lastFilled = af.filled;
    refreshTracks();
    refreshSidebar();
  }
  if (af && !af.running && af.finished_at && af.finished_at !== lastFinished) {
    lastFinished = af.finished_at;
    const left = af.left || [];
    const n = left.length;
    toast((af.stopped ? `Auto-fill stopped: filled ${af.filled} link${af.filled === 1 ? "" : "s"}.`
      : `Auto-fill done: filled ${af.filled} link${af.filled === 1 ? "" : "s"}.`) +
        (n ? ` ${n} song${n === 1 ? "" : "s"} couldn't be filled safely, so ${n === 1 ? "it needs" : "they need"} you to pick a link.` : "") +
        (af.filled ? " Hit Download All when you're ready." : ""),
    { type: "success", timeout: n ? 0 : 10000, actions: n ? [{ label: "See why", fn: () => showLeft(left) }] : null });
  }
  renderAutofill();
}

// The songs Auto-fill left alone, each with its reason, and what to do about them.
function showLeft(left) {
  const failed = left.some((l) => l.failed);
  modal({
    title: `${left.length} song${left.length === 1 ? "" : "s"} Auto-fill didn't fill`,
    wide: true,
    body: fill(h("div", {}),
      h("p", {}, "Auto-fill only uses a result it's sure is the same recording as on Spotify: the same length (within 3 seconds), ",
        "the title and artist match, and no different version (Remix, Live, Sped up, Clean…). For these songs no result passed, so it left them for you."),
      h("p", {}, h("b", {}, "What to do: "), "in the song list, click ", h("b", {}, "Find ▾"),
        " next to each one and pick the right result yourself (the warnings there show what's off), or paste a link from YouTube or SoundCloud. ",
        "Then hit Download All."),
      failed ? h("p", { class: "muted" }, "Where the search itself didn't work, check your connection, then run Auto-fill again.") : null,
      h("div", { class: "autofill-left" }, left.map((l) => h("div", { class: "item" },
        h("div", { class: "grow" },
          h("div", { class: "t-title" }, l.title, h("span", { class: "muted" }, ` · ${l.artists}`)),
          h("div", { class: "t-sub" }, l.reason || "No result was a clear match.")))))),
    buttons: [{ label: "Got it", kind: "primary" }],
  });
}

async function downloadAll() {
  try {
    const r = await post("/api/downloads/all", { view: store.view });
    toast(r.queued ? `Queued ${r.queued} download${r.queued === 1 ? "" : "s"}.` : "Nothing to download here.", { type: r.queued ? "success" : "info" });
    refreshTracks();
  } catch (e) { errorToast(e); }
}

function viewMenu(anchor) {
  const { crate } = viewInfo();
  const items = [
    { label: "Rescan for missing files", fn: rescan },
    { label: "Auto Relocate missing files…", fn: autoRelocate },
    { label: "Show library folder in Finder", fn: () => post("/api/reveal", { target: "library" }) },
  ];
  if (crate) {
    items.push("-", { label: "Crate options…", fn: () => crateMenu(anchor, crate) });
    items.push({ label: crate.kind === "folder" ? "Delete folder…" : "Delete crate…", danger: true, fn: () => deleteCrate(crate) });
  }
  menu(anchor, items, { align: "right" });
}

async function rescan() {
  try {
    const r = await post("/api/library/rescan");
    toast(r.missing
      ? `${r.missing} file${r.missing === 1 ? " is" : "s are"} missing. See “Missing Files” — use Relocate or Auto Relocate.`
      : "All files found. ✓", { type: r.missing ? "warn" : "success", timeout: 7000 });
    refreshSidebar();
    refreshTracks();
  } catch (e) { errorToast(e); }
}

export function initCrates() {
  initSidebar();
  initTracks();
  initDetail();
  initImporters();
  document.getElementById("btn-import-spotify").onclick = () => emit("import-spotify");
  document.getElementById("btn-resync-all").onclick = () => emit("resync-all");
  document.getElementById("btn-add-manual").onclick = () => emit("add-manual");
  document.getElementById("btn-export").onclick = openExport;
  document.getElementById("btn-download-all").onclick = downloadAll;
  document.getElementById("btn-autofill").onclick = autofillClick;
  document.getElementById("btn-autofill-undo").onclick = undoAutofill;
  document.getElementById("btn-resync").onclick = () => emit("resync", Number(store.view.split(":")[1]));
  const tagBtn = document.getElementById("btn-mytags");
  tagBtn.onclick = () => mytagMenu(tagBtn);
  on("filter-mytag", setMytag);
  renderMytagButton();
  // Empty Trash works on everything in the Trash, so clear the search first to show them all.
  document.getElementById("btn-edits-folder").onclick = openEditsFolder;
  document.getElementById("btn-link-suggested").onclick = linkAllSuggested;
  on("view-name", (name) => { document.getElementById("view-name").textContent = name; });
  document.getElementById("btn-edits-review").onclick = openEditsReview;
  document.getElementById("btn-empty-trash").onclick = async () => {
    const search = document.getElementById("search");
    if (search.value || store.mytag) { search.value = ""; store.mytag = null; renderMytagButton(); await refreshTracks(); }
    deleteForGood([], { all: true });
  };
  document.getElementById("btn-trash-loose").onclick = async () => {
    const ids = store.tracks.map((t) => t.id);
    const ok = await confirmDialog(`Move ${ids.length} song${ids.length === 1 ? "" : "s"} to the Trash?`,
      "These songs aren't in any crate. They'll leave All Tracks and every count; restore any of them from the Trash. Nothing is deleted until you empty the Trash.",
      { ok: "Move to Trash" });
    if (ok) moveToTrash(ids);
  };
  document.getElementById("btn-swap-all").onclick = () => swapVersion(store.tracks.filter((t) => t.clean_flag), "explicit");
  const more = document.getElementById("btn-view-menu");
  more.onclick = () => viewMenu(more);
  const sortBtn = document.getElementById("btn-sort");
  sortBtn.onclick = () => sortMenu(sortBtn);
  document.querySelectorAll("#tracks th.sortable").forEach((th) => th.addEventListener("click", () => headerSort(th.dataset.sort)));
  applySort();
  const search = document.getElementById("search");
  search.addEventListener("input", debounce(refreshTracks, 200));
  on("select-view", selectView);
  on("rescan", rescan);
  on("refresh-sidebar", debounce(refreshSidebar, 150));
  on("refresh-tracks", debounce(refreshTracks, 100));
}
