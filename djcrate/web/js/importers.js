// Dialogs that bring songs in: Spotify import, manual add, folder import,
// plus Auto Relocate for missing files.

import { get, native, post } from "./api.js";
import { emit, flatCrates, findCrate, on, store } from "./store.js";
import { debounce, errorToast, fill, fmtMs, h, modal, toast } from "./ui.js";

function folderSelect(defaultId = null) {
  const sel = h("select", {}, h("option", { value: "" }, "Top level"),
    flatCrates().filter((c) => c.kind === "folder").map((c) => h("option", { value: c.id, selected: c.id === defaultId }, c.path)));
  return sel;
}

function currentFolderId() {
  if (!store.view.startsWith("crate:")) return null;
  const c = findCrate(Number(store.view.split(":")[1]));
  if (!c) return null;
  return c.kind === "folder" ? c.id : c.parent_id;
}

function skippedList(skipped) {
  if (!skipped?.length) return null;
  return h("details", {},
    h("summary", { class: "muted" }, `${skipped.length} skipped — see why`),
    h("div", { class: "skipped" }, skipped.map((s) => h("div", {}, `${s.title || s.file} — ${s.reason}`))));
}

// ------------------------------------------------ Spotify

let spotifyModal = null;

// Import playlist: from Spotify, or a folder of music you have (it becomes a crate).
export function openSpotifyImport(from = "folder") {
  const pane = h("div", { class: "spotify-pane" });
  const folderPane = h("div", { class: "folder-pane", hidden: true });
  const filePane = h("div", { class: "djcrate-pane", hidden: true });
  const tabs = [["folder", "From a folder"], ["spotify", "From Spotify"], ["djcrate", "From a DJ Crate file"]].map(([key, label]) =>
    h("button", { dataset: { from: key }, onclick: () => show(key) }, label));
  const body = h("div", {}, h("div", { class: "seg import-from" }, tabs), pane, folderPane, filePane);
  spotifyModal = modal({ title: "Import playlist", body, wide: true, buttons: [{ label: "Close" }], onClose: () => { spotifyModal = null; } });
  const show = (key) => {
    tabs.forEach((b) => b.classList.toggle("on", b.dataset.from === key));
    pane.hidden = key !== "spotify";
    folderPane.hidden = key !== "folder";
    filePane.hidden = key !== "djcrate";
    spotifyModal.setButtons([{ label: "Close" }]);
    if (key === "folder") renderFolderImport(folderPane);
    else if (key === "djcrate") renderDjcrateChooser(filePane);
    else renderSpotify(pane);
  };
  show(from === "spotify" ? "spotify" : "folder");   // From a folder first, unless asked for Spotify
}

function renderDjcrateChooser(pane) {
  fill(pane,
    h("p", { class: "muted" }, "A file made with Export → DJ Crate, from your other Mac or someone else's library. ",
      "You choose whether it becomes a new library or goes into this one, and see anything you both have before anything changes."),
    h("button", {
      class: "btn primary", onclick: async () => {
        const p = await native.pickFile("djcrate", "Path to the DJ Crate file (.djcrate):");
        if (!p) return;
        spotifyModal?.close();
        openDjcrateImport(p);
      },
    }, "Choose a DJ Crate file…"),
    h("p", { class: "muted small" }, "You can also double-click a .djcrate file in Finder, or drag it onto this window."));
}

// ------------------------------------------------ opening a DJ Crate file

const CRATE_CHOICES = [["merge", "Merge"], ["replace", "Replace"], ["both", "Keep both"], ["skip", "Skip"]];
const FOLDER_CHOICES = [["merge", "Merge"], ["both", "Keep both"], ["skip", "Skip"]];
const SET_CHOICES = [["both", "Keep both"], ["replace", "Replace"], ["skip", "Skip"]];
const FILE_CHOICES = [["keep", "Keep yours"], ["replace", "Replace with theirs"], ["both", "Keep both"]];
const NOTE_CHOICES = [["append", "Add theirs below"], ["mine", "Keep yours"], ["theirs", "Use theirs"]];
const mb = (n) => (n ? `${Math.max(1, Math.round(n / 1e6))} MB` : "");

function choiceSelect(options, value, onChange) {
  const sel = h("select", {}, options.map(([v, label]) => h("option", { value: v, selected: v === value }, label)));
  sel.addEventListener("change", () => onChange(sel.value));
  return sel;
}

export async function openDjcrateImport(path) {
  const body = h("div", {}, h("p", {}, h("span", { class: "spinner" }), " Reading the file…"));
  const m = modal({ title: "Open a DJ Crate file", body, wide: true, buttons: [{ label: "Cancel" }] });
  let plan;
  try { plan = await post("/api/import/djcrate/plan", { path }); } catch (e) { fill(body, h("p", {}, e.message)); return; }
  const c = plan.manifest.counts || {};
  const src = plan.source.name;
  const what = [c.songs ? `${c.songs} songs` : null, c.crates ? `${c.crates} crates and folders` : null, c.sets ? `${c.sets} sets` : null,
    c.mixes ? `${c.mixes} mixes` : null, c.music_files ? `${c.music_files} music files` : "no music files"].filter(Boolean).join(" · ");
  const libName = store.status?.library?.name || "this library";
  let target = plan.default_target;
  const name = h("input", { value: src, style: { width: "260px" } });
  const group = `djc-target-${Date.now()}-${Math.random().toString(36).slice(2)}`;   // each window its own choice
  const radio = (value, label, extra) => {
    const r = h("input", { type: "radio", name: group, checked: target === value });
    r.addEventListener("change", () => { target = value; name.disabled = value !== "new"; });
    return h("label", { class: "row gap", style: { cursor: "pointer", margin: "6px 0" } }, r, label, extra);
  };
  const canAdd = plan.library_open && !store.status?.library?.read_only;
  if (!canAdd) target = "new";
  name.disabled = target !== "new";
  fill(body,
    h("p", {}, h("b", {}, `“${src}”`), ` · ${what}`),
    h("p", { class: "muted small" }, [plan.manifest.created ? `Made ${plan.manifest.created.slice(0, 10)}` : "Made",
      plan.manifest.app_version ? ` with DJ Crate ${plan.manifest.app_version}.` : "."].join("")),
    h("div", { class: "field" }, h("label", {}, "Where should it go?"),
      radio("new", "Make a new library from it, named ", name),
      canAdd ? radio("current", `Add it to “${libName}”`)
        : h("p", { class: "muted small" }, plan.library_open ? "This library is open read-only, so it can only become a new library." : "No library is open, so it becomes a new library.")));
  m.setButtons([{ label: "Cancel" }, {
    label: "Next", kind: "primary", fn: async () => {
      if (target === "new") return importAsNewLibrary(path, name.value.trim() || src, m);
      renderReview(body, m, plan, path);
      return false;
    },
  }]);
}

async function importAsNewLibrary(path, name, m) {
  m.setButtons([{ label: "Importing…", disabled: true }]);
  try {
    const r = await post("/api/import/djcrate/apply", { path, target: "new", name });
    m.close();
    toast(`Made the library “${r.name || name}”: ${r.songs_added} songs, ${r.crates_added} crates, ${r.sets_added} sets${r.files_added ? `, ${r.files_added} music files` : ""}.`,
      { type: "success", timeout: 9000 });
    emit("poll");
  } catch (e) {
    errorToast(e);
    m.setButtons([{ label: "Cancel" }, { label: "Try again", kind: "primary", fn: () => importAsNewLibrary(path, name, m) }]);
  }
  return false;   // the window closes itself once it's done
}

function renderReview(body, m, plan, path) {
  const k = plan.conflicts;
  const choices = { crates: {}, sets: {}, files: {}, notes: {} };
  const group = (key, title, rows, options, rowView, allOptions = options) => {
    if (!rows.length) return null;
    rows.forEach((r) => { choices[key][r.key] = r.default; });
    const selects = [];
    const all = choiceSelect([["", "Choose for all…"], ...allOptions], "", (v) => {
      for (const { sel, row } of selects) {
        const pick = v === "better" ? (row.better === "theirs" ? "replace" : "keep") : v;
        if ([...sel.options].some((o) => o.value === pick)) { sel.value = pick; choices[key][row.key] = pick; }
      }
    });
    return h("div", { class: "review-group" },
      h("div", { class: "review-head" }, h("b", {}, title), all),
      rows.map((row) => {
        const opts = typeof options === "function" ? options(row) : options;
        const sel = choiceSelect(opts, row.default, (v) => { choices[key][row.key] = v; });
        selects.push({ sel, row });
        return h("div", { class: "review-row" }, h("div", { class: "grow" }, rowView(row)), sel);
      }));
  };
  const n = plan.new;
  fill(body,
    h("p", {}, `Adding “${plan.source.name}” to this library. Nothing changes until you click Import, and you can undo it afterwards.`),
    h("p", { class: "muted" }, [
      `${n.songs} new song${n.songs === 1 ? "" : "s"}`, plan.matched_songs ? `${plan.matched_songs} you already have` : null,
      n.crates ? `${n.crates} new crate${n.crates === 1 ? "" : "s"}` : null, n.sets ? `${n.sets} new set${n.sets === 1 ? "" : "s"}` : null,
      n.mixes ? `${n.mixes} mixes in the file (the ones you have already aren't added twice)` : null].filter(Boolean).join(" · ")),
    group("crates", `Crates and folders you both have (${k.crates.length})`, k.crates,
      (row) => (row.kind === "folder" ? FOLDER_CHOICES : CRATE_CHOICES),
      (row) => [row.kind === "folder" ? "📁 " : "♪ ", row.mine.name, row.mine.name !== row.name ? h("span", { class: "muted" }, ` (theirs: ${row.name})`) : null,
        h("span", { class: "muted small" }, ` · ${row.songs} songs`)], CRATE_CHOICES),
    group("sets", `Sets you both have (${k.sets.length})`, k.sets, SET_CHOICES, (row) => row.mine.name),
    group("files", `Songs with a different file (${k.files.length})`, k.files, FILE_CHOICES,
      (row) => [h("div", {}, row.title, h("span", { class: "muted" }, ` · ${row.artists}`)),
        h("div", { class: "muted small" }, `yours: ${row.mine.format} · ${fmtMs(row.mine.length_ms)} · ${mb(row.mine.size)}   theirs: ${row.theirs.format} · ${fmtMs(row.theirs.length_ms)} · ${mb(row.theirs.size)}`,
          row.better === "theirs" ? h("b", {}, "  (theirs is better quality)") : null)],
      [["better", "Use the better quality"], ...FILE_CHOICES]),
    group("notes", `Notes you both wrote (${k.notes.length})`, k.notes, NOTE_CHOICES,
      (row) => [h("div", {}, row.title), h("div", { class: "muted small" }, `yours: ${row.mine}`), h("div", { class: "muted small" }, `theirs: ${row.theirs}`)]),
    !(k.crates.length + k.sets.length + k.files.length + k.notes.length) ? h("p", { class: "muted" }, "Nothing you both have needs a choice.") : null);
  m.setButtons([{ label: "Cancel" }, {
    label: "Import", kind: "primary", fn: async (btn) => {
      btn.textContent = "Importing…";
      try {
        const r = await post("/api/import/djcrate/apply", { path, target: "current", choices });
        showImported(r);
        emit("refresh-sidebar");
        emit("refresh-tracks");
      } catch (e) { errorToast(e); btn.textContent = "Import"; return false; }
    },
  }]);
}

function showImported(r) {
  const bits = [
    r.songs_added ? `${r.songs_added} new songs` : null, r.songs_matched ? `${r.songs_matched} matched` : null,
    r.files_added ? `${r.files_added} music files` : null, r.crates_added ? `${r.crates_added} new crates` : null,
    r.crates_updated ? `${r.crates_updated} crates updated` : null, r.sets_added ? `${r.sets_added} sets` : null,
    r.mixes_added ? `${r.mixes_added} mixes` : null].filter(Boolean);
  modal({
    title: `Imported “${r.source}”`,
    body: fill(h("div", {}),
      h("p", {}, bits.join(" · ") || "Nothing new."),
      r.held?.length ? h("p", { class: "muted small" }, `${r.held.length} of your files were replaced by theirs. Yours are kept aside so Undo can bring them back, then go to the Trash after a day.`) : null),
    buttons: [
      r.backup ? { label: "Undo import", fn: async () => {
        await post("/api/import/djcrate/undo", { backup: r.backup, added_files: r.added_files, held: r.held || [] });
        toast("Undone: your library is as it was before the import.", { type: "success" });
        emit("poll");
        emit("refresh-sidebar");
        emit("refresh-tracks");
      } } : null,
      { label: "Done", kind: "primary" },
    ].filter(Boolean),
  });
}

function renderFolderImport(pane) {
  let path = "";
  const chosen = h("span", { class: "muted" }, "No folder chosen");
  const folder = folderSelect(currentFolderId());
  const choose = h("button", { class: "btn" }, "Choose a folder…");
  choose.onclick = async () => {
    const p = await native.pickFolder("Folder of music to import (MP3, AIFF, WAV):");
    if (!p) return;
    path = p;
    chosen.textContent = `📁 ${p.split("/").filter(Boolean).pop()}`;
    chosen.className = "";
  };
  fill(pane,
    h("p", { class: "muted" }, "Every MP3, AIFF and WAV in the folder (and its sub-folders) becomes a crate named after the folder. ",
      "The files stay where they are and are marked Downloaded; songs you already have aren't added twice."),
    h("div", { class: "row gap", style: { margin: "10px 0" } }, choose, chosen),
    h("div", { class: "field" }, h("label", {}, "Put the new crate in"), folder),
    h("p", { class: "muted small" }, "Single files: use + Add track, or drag them from Finder onto a crate."));
  spotifyModal.setButtons([
    { label: "Cancel" },
    { label: "Import", kind: "primary", fn: async () => {
      if (!path) { toast("Choose a folder first.", { type: "warn" }); return false; }
      await importFolder(path, null, folder.value ? Number(folder.value) : null);
    } },
  ]);
}

function renderSpotify(body) {
  const sp = store.status?.spotify || {};
  body.replaceChildren();
  if (!sp.client_id_set) {
    body.append(
      h("p", {}, "First connect your own Spotify developer app (takes about 2 minutes, once). DJ Crate uses it to read your playlists — nothing is posted anywhere."),
      h("button", { class: "btn primary", onclick: () => { spotifyModal.close(); emit("show-tab", "settings"); } }, "Set up Spotify in Settings →"));
    return;
  }
  if (!sp.connected) return renderLogin(body);
  body.dataset.picker = "1";
  renderPicker(body);
}

function renderLogin(body) {
  delete body.dataset.picker;   // so logging in (again) brings the playlist picker back
  const sp = store.status?.spotify || {};
  const waiting = sp.login?.state === "waiting";
  const msg = sp.login?.message;
  fill(body,
    h("p", {}, "Log in to Spotify in your browser. When it says “Connected”, come back here."),
    msg && sp.login.state !== "waiting" ? h("p", { style: { color: sp.login.state === "ok" ? "var(--green)" : "var(--red)" } }, msg) : null,
    waiting
      ? h("div", {},
        h("p", {}, h("span", { class: "spinner" }), " Waiting for you to log in in the browser…"),
        h("p", { class: "muted small" },
          "If Spotify shows “INVALID_CLIENT: Invalid redirect URI”, add this exact Redirect URI in your Spotify app's settings: ",
          h("code", {}, `http://127.0.0.1:${location.port}/callback`)),
        h("button", { class: "btn", onclick: async () => { await post("/api/spotify/cancel_login"); emit("poll"); } }, "Cancel"))
      : h("button", {
        class: "btn spotify",
        onclick: async () => {
          try { await post("/api/spotify/login"); emit("poll"); } catch (e) { errorToast(e); }
        },
      }, "Log in to Spotify"),
  );
}

async function renderPicker(body) {
  body.replaceChildren(h("p", {}, h("span", { class: "spinner" }), " Loading your playlists…"));
  let data;
  try {
    data = await get("/api/spotify/playlists");
  } catch (e) {
    if (["revoked", "not_logged_in"].includes(e.code)) { emit("poll"); return renderLogin(body); }
    body.replaceChildren(h("p", { style: { color: "var(--red)" } }, e.message),
      h("button", { class: "btn", onclick: () => renderPicker(body) }, "Retry"));
    return;
  }
  const chosen = new Set();   // playlist ids; kept while you search, so you can search, pick, search again
  const url = h("input", { placeholder: "…or paste a playlist link (Share → Copy link to playlist)", style: { width: "100%" } });
  const folder = folderSelect(currentFolderId());
  const progress = h("div", { class: "muted small", style: { minHeight: "18px" } });
  const imported = new Set(flatCrates().map((c) => c.spotify_playlist_id).filter(Boolean));
  const hideBox = h("input", { type: "checkbox", checked: localStorage.getItem("djc.hideImported") !== "0" });
  const allHidden = h("p", { class: "muted", hidden: true }, "All your playlists are already imported.");
  const search = h("input", { type: "search", placeholder: "Search your playlists…", style: { width: "100%" } });
  const noMatch = h("p", { class: "muted", hidden: true });
  const picked = h("span", { class: "muted small grow" });
  const fold = (t) => (t || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const items = [{ id: "liked", name: "Liked Songs", count: null, readable: true, owner: data.me?.name }, ...data.playlists];
  const rows = [];
  const showPicked = () => {
    rows.forEach(({ el, box, p }) => { const on = chosen.has(p.id); el.classList.toggle("selected", on); box.checked = on; });
    const names = items.filter((p) => chosen.has(p.id)).map((p) => p.name);
    picked.textContent = names.length ? `${names.length} selected: ${names.join(", ")}` : "Click playlists to select them (as many as you like).";
    clearBtn.hidden = !names.length;
  };
  const toggle = (p) => {
    if (!p.readable) return;
    if (chosen.has(p.id)) chosen.delete(p.id); else chosen.add(p.id);
    url.value = "";
    showPicked();
  };
  const list = h("div", { class: "list" }, items.map((p) => {
    const box = h("input", { type: "checkbox", class: "sel", disabled: !p.readable, tabindex: -1, style: { pointerEvents: "none", flex: "none" } });
    const el = h("div", {
      class: `item${p.readable ? "" : " disabled"}${imported.has(p.id) ? " imported" : ""}`,
      title: p.readable ? "" : "Spotify only shares the songs of playlists you own or collaborate on. Copy its songs into your own playlist to import them.",
      onclick: () => toggle(p),
    },
      box,
      p.image ? h("img", { src: p.image, alt: "" }) : h("div", { class: "cover placeholder" }, p.id === "liked" ? "♥" : "♪"),
      h("div", { class: "grow" },
        h("div", { class: "t-title" }, p.name),
        h("div", { class: "t-sub" }, [p.count != null ? `${p.count} songs` : null, p.owner ? `by ${p.owner}` : null, imported.has(p.id) ? "already imported" : null, p.readable ? null : "not yours — can't import"].filter(Boolean).join(" · "))));
    rows.push({ el, box, p });
    return el;
  }));
  const visibleRows = () => rows.filter(({ el, p }) => !el.hidden && p.readable);
  const allBtn = h("button", { class: "btn small", onclick: () => { visibleRows().forEach(({ p }) => chosen.add(p.id)); url.value = ""; showPicked(); } }, "Select all shown");
  const clearBtn = h("button", { class: "btn small", onclick: () => { chosen.clear(); showPicked(); } }, "Clear");
  // Hide already imported + search by name (or owner): both apply together. Selections stay.
  const applyHide = () => {
    const hide = hideBox.checked;
    const q = fold(search.value.trim());
    localStorage.setItem("djc.hideImported", hide ? "1" : "0");
    let shown = 0;
    rows.forEach(({ el, p }) => {
      const gone = (hide && imported.has(p.id)) || (q && !fold(`${p.name} ${p.owner || ""}`).includes(q));
      el.hidden = gone;
      if (!gone) shown += 1;
    });
    allBtn.disabled = !visibleRows().length;
    allHidden.hidden = !(hide && !q && items.every((p) => imported.has(p.id)));
    noMatch.hidden = !(q && !shown);
    noMatch.textContent = `No playlist matches “${search.value.trim()}”${hide ? " (already imported ones are hidden)" : ""}.`;
  };
  hideBox.addEventListener("change", applyHide);
  search.addEventListener("input", applyHide);
  search.addEventListener("keydown", (e) => {   // Enter selects the first match
    if (e.key !== "Enter") return;
    e.preventDefault();
    const first = visibleRows()[0];
    if (first && !chosen.has(first.p.id)) toggle(first.p);
  });
  url.addEventListener("input", () => { if (url.value) { chosen.clear(); showPicked(); } });
  body.replaceChildren(
    h("p", { class: "muted" }, `Logged in as ${data.me?.name || "you"}. Pick one or more playlists:`),
    search,
    h("label", { class: "row gap small", style: { margin: "4px 0" } }, hideBox, "Hide already imported playlists"),
    list, allHidden, noMatch,
    h("div", { class: "row gap", style: { margin: "6px 0" } }, picked, allBtn, clearBtn),
    url,
    h("div", { class: "field", style: { marginTop: "10px" } }, h("label", {}, "Put the new crates in"), folder),
    progress);
  applyHide();
  showPicked();
  setTimeout(() => search.focus(), 30);
  if (body.hidden || !spotifyModal) return;   // you switched to From a folder while it loaded
  spotifyModal.setButtons([
    { label: "Cancel" },
    {
      label: "Import", kind: "primary",
      fn: async (btn) => {
        const refs = url.value.trim() ? [url.value.trim()] : items.filter((p) => chosen.has(p.id)).map((p) => p.id);
        if (!refs.length) { toast("Pick a playlist or paste a link.", { type: "warn" }); return false; }
        const parent_id = folder.value ? Number(folder.value) : null;
        const names = Object.fromEntries(items.map((p) => [p.id, p.name]));
        const results = [];
        let label = "";
        const timer = setInterval(() => { progress.textContent = [label, store.status?.spotify?.progress].filter(Boolean).join(" — "); }, 500);
        try {
          // One at a time: each import is a few Spotify requests, so this stays gentle on the rate limit.
          for (const [i, ref] of refs.entries()) {
            label = refs.length > 1 ? `${i + 1} of ${refs.length}: ${names[ref] || "playlist"}` : "";
            btn.textContent = refs.length > 1 ? `Importing ${i + 1} of ${refs.length}…` : "Importing…";
            try {
              results.push(await post("/api/spotify/import", { ref, parent_id }));
            } catch (e) {
              if (refs.length === 1) throw e;
              results.push({ error: e.message, name: names[ref] || ref });
              if (stopsImport(e)) break;   // the rest would fail too
            }
          }
        } finally {
          clearInterval(timer);
          btn.textContent = "Import";
          emit("refresh-sidebar");
        }
        const ok = results.filter((r) => !r.error);
        if (ok.length) emit("select-view", `crate:${ok[ok.length - 1].crate_id}`);
        if (refs.length === 1) showImportResult(results[0]);
        else showImportResults(results, refs.length);
      },
    },
  ]);
}

// Errors that aren't about one playlist (logged out, no Spotify app, slow down, Spotify or the library
// down…): the rest of a multi-import would each fail the same way, so it stops.
const STOP_CODES = ["revoked", "not_logged_in", "rate_limited", "offline", "spotify_down", "no_client_id", "not_registered",
  "library_unavailable", "backend_unreachable"];
const ONE_PLAYLIST = ["not_owned", "editorial", "bad_playlist_url"];   // about that playlist only: try the rest
const stopsImport = (e) => !ONE_PLAYLIST.includes(e.code)
  && (STOP_CODES.includes(e.code) || !e.status || [401, 403, 409, 429].includes(e.status) || e.status >= 500);

function showImportResults(results, asked) {
  const skipped = results.flatMap((r) => r.skipped || []);
  const line = (r) => {
    if (r.error) return h("li", { style: { color: "var(--red)" } }, `“${r.name}”: ${r.error}`);
    if (r.already_imported) return h("li", {}, `“${r.name}”: already imported, re-synced (${r.added} new, ${r.removed} removed on Spotify)`,
      r.warning ? h("div", { style: { color: "var(--red)" } }, r.warning) : null);
    return h("li", {}, `“${r.name}”: ${r.imported} songs${r.already_known ? ` (${r.already_known} already in your library)` : ""}`);
  };
  const done = results.filter((r) => !r.error).length;
  modal({
    title: `Imported ${done} of ${asked} playlists`,
    body: fill(h("div", {}),
      h("ul", {}, results.map(line)),
      results.length < asked ? h("p", { class: "muted" }, `Stopped early: the other ${asked - results.length} weren't tried.`) : null,
      done ? h("p", {}, "Next: paste a YouTube link for each song (or use Find ▾), then Download All.") : null,
      skippedList(skipped)),
    buttons: [{ label: "Got it", kind: "primary" }],
  });
}

function showImportResult(r) {
  if (r.already_imported) {
    if (r.warning) {
      toast(r.warning, { type: "warn", timeout: 0, actions: r.held_back ? [{ label: `Remove ${r.held_back} anyway`, fn: () => resyncCrate(r.crate_id, true) }] : null });
      return;
    }
    toast(`Already imported — re-synced “${r.name}”: ${r.added} new, ${r.removed} removed on Spotify${r.trashed ? ` (${r.trashed} moved to the Trash)` : ""}.`, { type: "success", timeout: 7000 });
    return;
  }
  modal({
    title: `Imported “${r.name}”`,
    body: h("div", {},
      h("p", {}, `${r.imported} songs are in the new crate.`),
      r.already_known ? h("p", { class: "muted" }, `${r.already_known} were already in your library — they share their links, notes and checkmarks.`) : null,
      h("p", {}, "Next: paste a YouTube link for each song (or use Find ▾), then Download All."),
      skippedList(r.skipped)),
    buttons: [{ label: "Got it", kind: "primary" }],
  });
}

export async function resyncCrate(crateId, force = false) {
  const c = findCrate(crateId);
  const close = toast(`Re-syncing “${c?.name}” from Spotify…`, { timeout: 0 });
  try {
    const r = await post(`/api/crates/${crateId}/resync${force === true ? "?force=true" : ""}`);
    close();
    if (r.warning) {   // most (or all) songs seemed gone: nothing was removed until you confirm
      toast(r.warning, { type: "warn", timeout: 0, actions: [{ label: `Remove ${r.held_back} anyway`, fn: () => resyncCrate(crateId, true) }] });
      emit("refresh-sidebar");
      emit("refresh-tracks");
      return;
    }
    const parts = [`${r.added} new`];
    if (r.removed) parts.push(`${r.removed} removed on Spotify${r.trashed ? ` (${r.trashed} moved to the Trash)` : ""}`);
    if (r.restored) parts.push(`${r.restored} back on Spotify`);
    toast(`Re-synced “${r.name}”: ${parts.join(", ")}.${r.skipped.length ? ` ${r.skipped.length} skipped.` : ""}`, { type: "success", timeout: 7000 });
    emit("refresh-sidebar");
    emit("refresh-tracks");
  } catch (e) {
    close();
    errorToast(e);
    if (["revoked", "not_logged_in"].includes(e.code)) emit("poll");
  }
}

let resyncing = false;

export async function resyncAll() {
  if (resyncing) return;
  const sp = store.status?.spotify || {};
  if (!sp.client_id_set || !sp.connected) return openSpotifyImport();
  const crates = flatCrates().filter((c) => c.spotify_playlist_id);
  if (!crates.length) {
    toast("No Spotify crates yet — import a playlist first.", { type: "info" });
    return;
  }
  resyncing = true;
  const btn = document.getElementById("btn-resync-all");
  btn.disabled = true;
  let close = () => {};
  const total = { added: 0, removed: 0, restored: 0, trashed: 0, done: 0 };
  const failed = [];
  const held = [];   // crates where most songs seemed gone: nothing removed there
  try {
    for (const [i, c] of crates.entries()) {
      close();
      close = toast(`Re-syncing ${i + 1} of ${crates.length}: “${c.name}”…`, { timeout: 0 });
      try {
        const r = await post(`/api/crates/${c.id}/resync`);
        total.added += r.added; total.removed += r.removed; total.restored += r.restored; total.trashed += r.trashed || 0; total.done++;
        if (r.warning) held.push(c.name);
      } catch (e) {
        if (["revoked", "not_logged_in"].includes(e.code)) {
          close();
          errorToast(e);
          emit("poll");
          return;
        }
        failed.push(c.name);
      }
    }
    close();
    const parts = [`${total.added} new`];
    if (total.removed) parts.push(`${total.removed} removed on Spotify${total.trashed ? ` (${total.trashed} moved to the Trash)` : ""}`);
    if (total.restored) parts.push(`${total.restored} back on Spotify`);
    let msg = `Re-synced ${total.done} crate${total.done === 1 ? "" : "s"}: ${parts.join(", ")}.`;
    if (failed.length) msg += ` ${failed.length} couldn't re-sync: ${failed.map((n) => `“${n}”`).join(", ")}.`;
    if (held.length) msg += ` Most songs seemed gone from ${held.map((n) => `“${n}”`).join(", ")}, so nothing was removed there: re-sync ${held.length === 1 ? "it" : "each"} on its own to confirm.`;
    toast(msg, { type: failed.length || held.length ? "warn" : "success", timeout: held.length ? 15000 : 8000 });
  } finally {
    close();
    resyncing = false;
    btn.disabled = false;
    emit("refresh-sidebar");
    emit("refresh-tracks");
  }
}

// ------------------------------------------------ manual add

export function openManualAdd() {
  const title = h("input", { placeholder: "From the file or the link if empty" });
  const artists = h("input", { placeholder: "All artists, comma separated (optional)" });
  const album = h("input", { placeholder: "Optional" });
  const link = h("input", { placeholder: "Paste a YouTube / SoundCloud / Bandcamp link" });
  const lookup = h("div", { class: "muted small", style: { minHeight: "16px" } });
  // Pasting a link fills in what's empty from the video (you can still change it).
  let looked = "";
  const lookUp = debounce(async () => {
    const url = link.value.trim();
    if (!/^https?:\/\//.test(url) || url === looked || link.disabled) return;
    looked = url;
    lookup.textContent = "Looking up the link…";
    try {
      const m = await post("/api/links/peek", { url });
      if (link.value.trim() !== url) return;
      if (!title.value) title.value = m.title || "";
      if (!artists.value) artists.value = m.artists || "";
      lookup.textContent = m.duration_ms ? `Length ${fmtMs(m.duration_ms)}` : "";
    } catch (e) { lookup.textContent = e.message; }
  }, 400);
  link.addEventListener("input", lookUp);
  const crateId = store.view.startsWith("crate:") && findCrate(Number(store.view.split(":")[1]))?.kind !== "folder"
    ? Number(store.view.split(":")[1]) : null;
  const f = (label, el) => h("div", { class: "field" }, h("label", {}, label), el);
  // Or a file you already have: then it's downloaded straight away and needs no link.
  let filePath = "";
  const fileName = h("span", { class: "muted small" }, "No file chosen");
  const clearFile = h("button", { class: "btn small ghost", hidden: true }, "✕");
  const pickFile = h("button", { class: "btn small" }, "Choose a file…");
  pickFile.onclick = async () => {
    const p = await native.pickFile("audio", "Path to the audio file (MP3, AIFF or WAV):");
    if (!p) return;
    try {
      const m = await post("/api/files/peek", { path: p });
      filePath = p;
      fileName.textContent = `${m.name} · ${m.audio_format ? m.audio_format.toUpperCase() : ""}${m.file_duration_ms ? ` · ${fmtMs(m.file_duration_ms)}` : ""}`;
      clearFile.hidden = false;
      link.disabled = true;
      // Fill in what's empty from the file's own tags (you can still change it).
      if (!title.value) title.value = m.title || "";
      if (!artists.value) artists.value = m.artists || "";
      if (!album.value) album.value = m.album || "";
    } catch (e) { errorToast(e); }
  };
  clearFile.onclick = () => { filePath = ""; fileName.textContent = "No file chosen"; clearFile.hidden = true; link.disabled = false; };
  modal({
    title: "Add a track",
    body: h("div", {},
      h("p", { class: "muted" }, "For bootlegs, edits and anything that isn't on Spotify, or a song you already have as a file."),
      h("p", { class: "small" }, h("b", {}, "Where it comes from: "), "a file you have, or a link. Everything else is filled in from it."),
      f("File", h("div", { class: "row gap" }, pickFile, fileName, clearFile)),
      f("…or a link", h("div", {}, link, lookup)),
      f("Title", title), f("Artists", artists), f("Album", album),
      h("p", { class: "muted small" }, "A file is copied into your library folder with these tags; the original stays where it is. ",
        "You can also drag files or folders from Finder onto a crate or the song list."),
      crateId ? h("p", { class: "muted small" }, `It'll also be added to “${findCrate(crateId).name}”.`) : null),
    buttons: [
      { label: "Cancel" },
      {
        label: "Add", kind: "primary",
        fn: async () => {
          if (!filePath && !link.value.trim()) { toast("Add a file or a link: that's where the song comes from.", { type: "warn" }); return false; }
          const r = await post("/api/tracks", { title: title.value, artists: artists.value, album: album.value,
            source_url: filePath ? "" : link.value, crate_id: crateId, file_path: filePath });
          const name = r.track.title;
          toast(r.outcome === "already_had_file" ? `“${name}” was already in your library with a file, so that one is used.`
            : r.outcome === "attached" ? `“${name}” was already in your library: this file is now its file.`
              : r.created ? `Added “${name}”.` : `“${name}” was already in your library — linked to it instead.`, { type: "success", timeout: 6000 });
          if (r.warning) toast(r.warning, { type: "warn", timeout: 10000 });
          emit("refresh-sidebar");
          emit("refresh-tracks");
        },
      },
    ],
  });
}

// ------------------------------------------------ files dragged in from Finder
// The app window tells Python where dropped files live (the page only gets their names), and Python hands
// the paths back here. Where you dropped them decides the crate: a crate in the sidebar, or the open crate.
let dropTarget = null;
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");

function crateUnder(el) {
  const row = el?.closest?.("#tree .nav-item[data-id]");
  if (row) return row.dataset.kind === "folder" ? undefined : Number(row.dataset.id);   // songs go in crates, not folders
  if (el?.closest?.("#main-pane") && store.view.startsWith("crate:")) {
    const c = findCrate(Number(store.view.split(":")[1]));
    return c && c.kind !== "folder" ? c.id : null;
  }
  return null;   // anywhere else: into the library, no crate (and a .djcrate file opens)
}

function initFileDrops() {
  document.addEventListener("dragover", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();   // otherwise the window would open the file
    const crate = crateUnder(e.target);
    e.dataTransfer.dropEffect = crate === undefined ? "none" : "copy";
    document.querySelectorAll(".file-drop").forEach((x) => x.classList.remove("file-drop"));
    if (crate !== undefined) (e.target.closest("#tree .nav-item") || document.getElementById("main-pane"))?.classList.add("file-drop");
  });
  document.addEventListener("dragleave", (e) => { if (!e.relatedTarget) document.querySelectorAll(".file-drop").forEach((x) => x.classList.remove("file-drop")); });
  document.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    document.querySelectorAll(".file-drop").forEach((x) => x.classList.remove("file-drop"));
    const crate = crateUnder(e.target);
    if (crate === undefined) { dropTarget = null; return; }
    dropTarget = { crate };
    if (!native.available) toast("Dragging files in works in the DJ Crate app window. Here, use + Add track → Choose a file.", { type: "info" });
  });
}

// A .djcrate file double-clicked in Finder (the app window hands its path over).
window.djcOpenFiles = (paths) => { if (paths?.length) openDjcrateImport(paths[0]); };

// Called by the app window (Python) with the full paths of what was just dropped.
window.djcFilesDropped = async (paths) => {
  const target = dropTarget || { crate: null };
  dropTarget = null;
  const files = paths.filter((p) => p.toLowerCase().endsWith(".djcrate"));
  if (files.length) openDjcrateImport(files[0]);   // a DJ Crate file: open it (the review decides what happens)
  paths = paths.filter((p) => !p.toLowerCase().endsWith(".djcrate"));
  if (!paths.length) return;
  const close = toast(`Adding ${paths.length === 1 ? "the file" : `${paths.length} files`}…`, { timeout: 0 });
  try {
    const r = await post("/api/tracks/add_files", { paths, crate_id: target.crate });
    close();
    const crate = target.crate ? findCrate(target.crate)?.name : r.new_crates?.length ? "a new crate" : null;
    const parts = [
      r.created ? `${r.created} new song${r.created === 1 ? "" : "s"}` : null,
      r.attached ? `${r.attached} matched to songs that needed a file` : null,
      r.already_had_file ? `${r.already_had_file} already in your library` : null,
    ].filter(Boolean);
    toast(`${parts.length ? parts.join(", ") : "Nothing added"}${crate ? ` · in ${crate === "a new crate" ? crate : `“${crate}”`}` : ""}.`, { type: r.track_ids.length ? "success" : "warn", timeout: 7000 });
    for (const w of r.warnings) toast(w, { type: "warn", timeout: 10000 });
    if (r.new_crates?.length === 1) emit("select-view", `crate:${r.new_crates[0]}`);   // a folder dropped on All Songs etc.
    if (r.skipped.length) modal({ title: `${r.skipped.length} file${r.skipped.length === 1 ? "" : "s"} skipped`, body: skippedList(r.skipped), buttons: [{ label: "OK", kind: "primary" }] });
    emit("refresh-sidebar");
    emit("refresh-tracks");
  } catch (e) { close(); errorToast(e); }
};

// ------------------------------------------------ folder import

// A folder of music you have (Import playlist → From a folder): imported where it is, into a new crate named after it.
async function importFolder(path, crateId = null, parentId = currentFolderId()) {
  const close = toast("Reading your music…", { timeout: 0 });
  try {
    const r = await post("/api/library/import_folder", { path, parent_id: parentId, crate_id: crateId });
    close();
    modal({
      title: "Folder added",
      body: h("div", {},
        h("p", {}, `${r.imported} new song${r.imported === 1 ? "" : "s"} added${r.already_known ? `, ${r.already_known} already known` : ""}.`),
        h("p", { class: "muted small" }, "Files stay where they are. They're marked as Downloaded."),
        skippedList(r.skipped)),
      buttons: [{ label: "OK", kind: "primary" }],
    });
    emit("refresh-sidebar");
    emit("refresh-tracks");
    if (r.crate_id && r.crate_id !== crateId) emit("select-view", `crate:${r.crate_id}`);
  } catch (e) {
    close();
    errorToast(e);
  }
}

// ------------------------------------------------ auto relocate

export async function autoRelocate() {
  const choice = await new Promise((resolve) => {
    let picked = null;
    modal({
      title: "Auto Relocate missing files",
      body: h("p", {}, "DJ Crate looks for files with the same name as your missing songs, then shows you what it found before changing anything."),
      buttons: [
        { label: "Cancel" },
        { label: "Choose another folder…", fn: () => { picked = "pick"; } },
        { label: "Search the library folder", kind: "primary", fn: () => { picked = "library"; } },
      ],
      onClose: () => resolve(picked),
    });
  });
  if (!choice) return;
  let folder = null;
  if (choice === "pick") {
    folder = await native.pickFolder("Folder to search:");
    if (!folder) return;
  }
  try {
    const { matches } = await post("/api/library/auto_relocate/preview", { folder });
    if (!matches.length) {
      toast("No matching files found. Use Relocate… on each song to point at it by hand.", { type: "warn", timeout: 7000 });
      return;
    }
    const checks = matches.map(() => h("input", { type: "checkbox", class: "sel", checked: true }));
    modal({
      title: `Found ${matches.length} file${matches.length === 1 ? "" : "s"}`,
      wide: true,
      body: h("div", { class: "list" }, matches.map((m, i) => h("label", { class: "item" }, checks[i],
        h("div", { class: "grow" },
          h("div", { class: "t-title" }, `${m.title} — ${m.artists}`),
          h("div", { class: "t-sub" }, `was ${m.old_path}`),
          h("div", { class: "t-sub" }, `now ${m.new_path}`))))),
      buttons: [
        { label: "Cancel" },
        {
          label: "Relink selected", kind: "primary",
          fn: async () => {
            const chosen = matches.filter((_, i) => checks[i].checked);
            const r = await post("/api/library/auto_relocate/apply", { matches: chosen });
            toast(`Relinked ${r.relinked} file${r.relinked === 1 ? "" : "s"}.`, { type: "success" });
            emit("refresh-sidebar");
            emit("refresh-tracks");
          },
        },
      ],
    });
  } catch (e) { errorToast(e); }
}

export function initImporters() {
  initFileDrops();
  on("import-spotify", openSpotifyImport);
  on("add-manual", openManualAdd);
  on("resync", resyncCrate);
  on("resync-all", resyncAll);
  on("status", (s) => {
    // Live-update the login step of the Spotify dialog.
    if (!spotifyModal) return;
    const body = spotifyModal.card.querySelector(".spotify-pane");
    if (!body || body.hidden) return;   // the folder tab is open
    const sp = s.spotify;
    if (sp.connected && !body.dataset.picker) { body.dataset.picker = "1"; renderPicker(body); }
    else if (!sp.connected && sp.client_id_set) {
      const key = `${sp.login?.state}|${sp.login?.message}`;
      if (body.dataset.loginKey !== key) { body.dataset.loginKey = key; renderLogin(body); }
    }
  });
}
