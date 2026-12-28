// Track table: rows, link pasting, Find YouTube link, inline player, flags,
// multi-select (checkboxes only — no Shift-click ranges) and bulk actions.

import { linkArtistsDialog } from "./artists.js";
import { editsWelcome, qualityTag } from "./edits.js";
import { get, native, patch, post } from "./api.js";
import { cleanBadge, findTag, otherCopy, swapOwed, swapVersion } from "./cleanver.js";
import { drag } from "./sidebar.js";
import { LINK_RE, emit, flatCrates, findCrate, on, store } from "./store.js";
import {
  closePopover, confirmDialog, errorToast, fill, fmtBpm, fmtDiff, fmtKey, fmtMs, h, isPopoverOpenFor, menu, popover, toast,
} from "./ui.js";

const NO_ANALYSIS = "Not in your Rekordbox export yet";
const rows = new Map(); // track id -> { tr, sig }
export const selected = new Set();
let player = null;      // { trackId, row, playBtn }
const audio = () => document.getElementById("audio");

// ------------------------------------------------ rendering

export function renderTracks() {
  const body = document.getElementById("track-body");
  const tracks = store.tracks;
  const ids = new Set(tracks.map((t) => t.id));

  for (const [id, entry] of rows) {
    if (!ids.has(id)) { entry.tr.remove(); rows.delete(id); selected.delete(id); }
  }
  if (player && !ids.has(player.trackId)) closePlayer();

  let prev = null;
  for (const t of tracks) {
    const sig = JSON.stringify(t);
    let entry = rows.get(t.id);
    if (!entry) {
      entry = { tr: rowFor(t), sig };
      rows.set(t.id, entry);
    } else if (entry.sig !== sig && entry.tr.contains(document.activeElement)) {
      if (!entry.pending) {
        // Don't clobber typing; redraw as soon as focus leaves the row.
        entry.pending = true;
        entry.tr.addEventListener("focusout", () => setTimeout(() => {
          entry.pending = false;
          if (!entry.tr.contains(document.activeElement)) renderTracks();
        }, 0), { once: true });
      }
    } else if (entry.sig !== sig) {
      const tr = rowFor(t);
      entry.tr.replaceWith(tr);
      if (player?.trackId === t.id) {
        player.playBtn = tr.querySelector(".play-btn");
        player.playBtn?.classList.add("active");
        player.trackRow = tr;
      }
      entry.tr = tr;
      entry.sig = sig;
    }
    const expectedPrev = prev ? (player?.trackId === prev ? player.row : rows.get(prev).tr) : null;
    if (entry.tr.previousElementSibling !== expectedPrev || entry.tr.parentNode !== body) {
      if (expectedPrev) expectedPrev.after(entry.tr); else body.prepend(entry.tr);
    }
    if (player?.trackId === t.id && entry.tr.nextElementSibling !== player.row) entry.tr.after(player.row);
    prev = t.id;
  }
  syncSelection();
  renderEmpty();
}

function renderEmpty() {
  const el = document.getElementById("empty-state");
  if (store.tracks.length) { el.hidden = true; return; }
  el.hidden = false;
  const q = document.getElementById("search").value.trim();
  const v = store.view;
  let content;
  if (store.mytag) content = [h("h3", {}, `No songs here with the My Tag “${store.mytag}”${q ? ` matching “${q}”` : ""}`),
    h("button", { class: "btn", onclick: () => emit("filter-mytag", null) }, "Show all songs")];
  else if (q) content = [h("h3", {}, `No matches for “${q}”`)];
  else if (v === "smart:all") {
    content = [
      h("h3", {}, "Your library is empty"),
      h("p", {}, "Import a Spotify playlist to fill a crate with song info, then paste a YouTube link for each song."),
      h("div", { class: "row gap", style: { justifyContent: "center" } },
        h("button", { class: "btn primary", onclick: () => emit("import-spotify") }, "+ Import playlist"),
        h("button", { class: "btn", onclick: () => emit("add-manual") }, "+ Add track (or music you have)")),
    ];
  } else if (v.startsWith("crate:")) {
    const c = findCrate(Number(v.split(":")[1]));
    content = c?.kind === "folder"
      ? [h("h3", {}, "This folder has no songs yet"), h("p", {}, "Make crates inside it, or drag crates in from the sidebar.")]
      : [h("h3", {}, "This crate is empty"), h("p", {}, "Go to All Tracks, tick some songs and use “Add to crate”, or drag rows onto this crate.")];
  } else {
    const msgs = {
      "smart:needs_link": "Every song has a link. 🎉",
      "smart:to_download": "Nothing waiting to download.",
      "smart:downloaded": "No downloads yet.",
      "smart:check_version": "No length mismatches — every download matches its Spotify length.",
      "smart:missing": "No missing files.",
      "smart:clean_versions": "No clean versions found. Songs whose YouTube link is the clean copy of an explicit song show up here.",
      "smart:no_crate": "Every song is in a crate. Songs that aren't in any crate (e.g. from a crate deleted before the Trash existed) show up here.",
      "smart:hidden": "No hidden songs. Tick songs and choose Hide to keep them out of every list without deleting them.",
      "smart:trash": "The Trash is empty. Songs you delete, songs from deleted crates and songs removed from a Spotify playlist land here.",
    };
    content = v === "smart:edits" ? editsWelcome() : [h("h3", {}, msgs[v] || "Nothing here")];
  }
  el.replaceChildren(...content);
}

function coverEl(t) {
  return t.cover_url
    ? h("img", { class: "cover", src: t.cover_url, loading: "lazy", alt: "" })
    : h("div", { class: "cover placeholder" }, "♪");
}

function rowFor(t) {
  const tr = h("tr", { class: `track${t.removed_from_source ? " removed" : ""}`, dataset: { id: t.id } });
  // Only the cover, title and artist open the song card (rows are easy to misclick).
  const opens = (td) => {
    td.classList.add("opens");
    td.addEventListener("click", (e) => {
      if (e.target.closest("input, button, a")) return;
      emit("open-detail", t.id);
    });
    return td;
  };
  const sel = h("input", { type: "checkbox", class: "sel", checked: selected.has(t.id), title: "Select" });
  sel.addEventListener("change", () => {
    sel.checked ? selected.add(t.id) : selected.delete(t.id);
    syncSelection();
  });
  sel.addEventListener("click", (e) => { if (e.shiftKey) { /* no range select, on purpose */ } e.stopPropagation(); });

  tr.append(
    h("td", { class: "c-sel" }, sel),
    opens(h("td", { class: "c-cover", title: "Open song details" }, coverEl(t))),
    opens(h("td", { title: `${t.title}\nClick to open song details` },
      t.clean_flag ? h("div", { class: "t-title-row" }, h("div", { class: "t-title" }, t.title), cleanBadge(t)) : h("div", { class: "t-title" }, t.title),
      t.trash ? h("div", { class: "muted small trash-why" }, trashWhy(t.trash)) : null)),
    opens(h("td", { class: "artist", title: `${t.artists}\nClick to open song details` }, t.artists)),
    h("td", { class: "c-album muted", title: t.album }, t.album),
    h("td", { class: "c-time muted" }, fmtMs(t.duration_ms ?? t.file_duration_ms), qualityTag(t)),
    h("td", { class: "c-bpm muted", title: t.bpm ? "" : NO_ANALYSIS }, fmtBpm(t.bpm)),
    h("td", { class: "c-key muted", title: t.musical_key ? "" : NO_ANALYSIS }, fmtKey(t.musical_key)),
    h("td", { class: "c-mytags" }, mytagChips(t)),
    h("td", { class: "c-link" }, linkCell(t)),
    h("td", { class: "c-play" }, playButton(t, tr)),
    h("td", { class: "c-status" }, statusCell(t)),
    h("td", { class: "c-action" }, actionButton(t)),
  );

  tr.addEventListener("mousedown", (e) => {
    tr.draggable = !e.target.closest("input, textarea, button, select, a");
  });
  tr.addEventListener("dragstart", (e) => {
    drag.type = "tracks";
    drag.ids = selected.has(t.id) ? [...selected] : [t.id];
    e.dataTransfer.effectAllowed = "copy";
    e.dataTransfer.setData("text/plain", drag.ids.length > 1 ? `${drag.ids.length} songs` : t.title);
  });
  tr.addEventListener("dragend", () => { drag.type = null; });
  if (store.detailId === t.id) tr.classList.add("open");
  return tr;
}

// Rekordbox My Tags: read-only chips (edit them in Rekordbox). Clicking one shows only songs with that tag.
export function mytagChips(t, { all = false } = {}) {
  const tags = t.mytags || [];
  if (!tags.length) return null;
  const shown = all ? tags : tags.slice(0, 2);
  const box = h("div", { class: "mytag-cell", title: `My Tags from Rekordbox: ${tags.join(", ")}\nRead-only. Edit them in Rekordbox. Click a tag to show only songs with it.` },
    shown.map((tag) => h("button", {
      class: `mytag${store.mytag && store.mytag.toLowerCase() === tag.toLowerCase() ? " on" : ""}`,
      onclick: (e) => { e.stopPropagation(); emit("filter-mytag", tag); },
    }, tag)),
    tags.length > shown.length ? h("span", { class: "muted small" }, `+${tags.length - shown.length}`) : null);
  return box;
}

// Why a song is in the Trash, and since when.
export function trashWhy(tr) {
  const why = tr.kind === "crate" ? `From the deleted crate “${tr.crate}”`
    : tr.kind === "spotify" ? `Removed from the Spotify playlist “${tr.crate}”`
    : "Deleted";
  return tr.at ? `${why} · ${ago(tr.at)}` : why;
}

function linkCell(t) {
  let saved = t.source_url || "";
  let sending = null; // the value being PATCHed right now (paste + Enter fire save twice)
  const input = h("input", { value: saved, placeholder: "Paste YouTube link…", spellcheck: false });
  const save = async () => {
    const v = input.value.trim();
    if (v === saved || v === sending) { if (v === saved) input.classList.remove("invalid"); return; }
    if (v && !LINK_RE.test(v)) {
      input.classList.add("invalid");
      input.title = "Not a YouTube/SoundCloud/Bandcamp link — not saved";
      toast("That's not a YouTube/SoundCloud/Bandcamp link, so it wasn't saved.", { type: "error" });
      return;
    }
    input.classList.remove("invalid");
    input.title = "";
    sending = v;
    try {
      const r = await patch(`/api/tracks/${t.id}`, { source_url: v });
      saved = v;
      r.warnings.forEach((w) => toast(w, { type: "warn", timeout: 7000 }));
      updateTrack(r.track);
      emit("refresh-sidebar");
    } catch (e) { errorToast(e); } finally { if (sending === v) sending = null; }
  };
  input.addEventListener("change", save);
  input.addEventListener("paste", () => setTimeout(save, 0));
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") input.blur();
    if (e.key === "Escape") { input.value = saved; input.classList.remove("invalid"); input.blur(); }
  });
  const find = h("button", { class: "find-btn", title: "Find YouTube link" }, "Find ▾");
  find.addEventListener("click", (e) => { e.stopPropagation(); openFind(t, find, input); });
  const auto = t.link_auto && t.source_url ? h("span", {
    class: "auto-tag",
    title: "Filled by Auto-fill: the top YouTube result whose length matches Spotify's, with no version warnings.\n" +
      "Worth a quick listen (▶ after downloading). Goes away once you download it or change the link.",
  }, "Auto") : null;
  return h("div", { class: "link-cell" }, auto, input, find);
}

function statusCell(t) {
  const chips = [];
  const s = t.download_status;
  if (t.job_status === "interrupted") {
    chips.push(h("span", { class: "chip warn", title: "Interrupted when DJ Crate closed. Resume it from Activity." }, "Interrupted"));
  } else if (s === "none") {
    chips.push(t.source_url ? h("span", { class: "chip" }, "Ready") : h("span", { class: "chip" }, "Needs link"));
  } else if (s === "queued") {
    const retrying = t.job_error && t.job_status === "queued";
    chips.push(h("span", { class: "chip busy", title: retrying ? t.job_error : "Waiting for a free download slot" }, retrying ? "Retrying soon" : "Queued"));
  } else if (s === "downloading") {
    const pct = Math.round((t.job_progress || 0) * 100);
    const stage = { converting: "Converting", tagging: "Tagging", starting: "Starting" }[t.job_stage] || `${pct}%`;
    chips.push(h("div", { class: "status-stack", style: { width: "100%" } },
      h("span", { class: "chip busy" }, stage),
      h("div", { class: "progress" }, h("div", { style: { width: `${pct}%` } }))));
  } else if (s === "done" && swapOwed(t)) {
    chips.push(h("span", { class: "chip warn", title: `${t.job_error || "The download failed."}\nThe file is still the old version. Download to try again.` },
      `${swapOwed(t).to[0].toUpperCase()}${swapOwed(t).to.slice(1)} not downloaded`));
  } else if (s === "done") {
    chips.push(h("span", { class: "chip ok" }, "✓ Downloaded"));
  } else if (s === "error") {
    chips.push(h("span", { class: "chip bad", title: t.error_msg || "Failed" }, "✕ " + shortError(t)));
  } else if (s === "missing") {
    chips.push(h("span", { class: "chip bad", title: `File not found: ${t.file_rel_path}\nRelocate it, or use ⋯ → Auto Relocate.` }, "! Missing"));
  }
  if (t.check_version) {
    chips.push(h("span", {
      class: "chip warn",
      title: `The file is ${fmtMs(t.file_duration_ms)} but Spotify says ${fmtMs(t.duration_ms)} (${fmtDiff(t.file_duration_ms - t.duration_ms)}).\n` +
        "Check you got the right version of the song.",
    }, "⚠ Check version"));
  }
  if (t.tag_error) chips.push(h("span", { class: "chip warn", title: t.tag_error + "\nOpen the song and click Retry tags." }, "Tags failed"));
  return h("div", { class: "status-stack" }, chips);
}

function shortError(t) {
  return {
    unavailable: "Unavailable", needs_cookies: "Needs sign-in", cookies_failed: "Cookies", ytdlp_outdated: "Update yt-dlp", no_formats: "No audio offered", invalid_url: "Bad link",
    transient: "Network", disk_full: "Disk full", ffmpeg_missing: "No ffmpeg",
  }[t.error_code] || "Failed";
}

function actionButton(t) {
  if (store.view === "smart:no_artist") {
    return h("button", { class: "btn small primary", onclick: (e) => { e.stopPropagation(); linkArtistsDialog(t); } }, "Link artists…");
  }
  const s = t.download_status;
  if (t.job_status === "interrupted") {
    return h("button", { class: "btn small", onclick: (e) => { e.stopPropagation(); emit("open-activity"); } }, "Resume…");
  }
  if (s === "queued" || s === "downloading") {
    return h("button", {
      class: "btn small ghost",
      onclick: async (e) => {
        e.stopPropagation();
        try { await post(`/api/jobs/${t.job_id}/cancel`); emit("refresh-tracks"); } catch (err) { errorToast(err); }
      },
    }, "Cancel");
  }
  if (s === "missing") {
    return h("button", { class: "btn small", onclick: (e) => { e.stopPropagation(); relocateTrack(t); } }, "Relocate…");
  }
  if (s === "done" && swapOwed(t)) {
    return h("button", { class: "btn small primary", title: `Try downloading the ${swapOwed(t).to} version again`,
      onclick: (e) => { e.stopPropagation(); startDownloads([t.id]); } }, "Download");
  }
  if (s === "done") {
    return h("button", {
      class: "btn small ghost", title: "Download again (e.g. with a better link)",
      onclick: async (e) => {
        e.stopPropagation();
        const ok = await confirmDialog("Replace the audio?",
          "This downloads the link again and replaces the file at the same path (the old file goes to the Trash).\n\n" +
          "If this song is already in Rekordbox, its cues and beatgrid may no longer line up.", { ok: "Replace audio" });
        if (ok) startDownloads([t.id], true);
      },
    }, "Re-download");
  }
  return h("button", {
    class: `btn small ${s === "error" ? "" : "primary"}${t.source_url ? "" : " no-link"}`,
    onclick: (e) => {
      e.stopPropagation();
      if (!t.source_url) {
        toast(`No link yet for “${t.title}” — paste a YouTube link (or use Find ▾) first.`, { type: "warn" });
        rows.get(t.id)?.tr.querySelector(".link-cell input")?.focus();
        return;
      }
      startDownloads([t.id]);
    },
  }, s === "error" ? "Retry" : "Download");
}

export async function relocateTrack(t) {
  const path = await native.pickFile("audio", "Path to the audio file (MP3, AIFF or WAV):");
  if (!path) return;
  try {
    const r = await post("/api/library/relocate", { track_id: t.id, path });
    updateTrack(r);
    emit("refresh-sidebar");
    toast("Relinked.", { type: "success" });
  } catch (e) { errorToast(e); }
}

async function startDownloads(ids, replace = false) {
  try {
    const r = await post("/api/downloads", { ids, replace });
    const parts = [];
    if (r.queued) parts.push(`Queued ${r.queued} download${r.queued === 1 ? "" : "s"}.`);
    const noLink = r.skipped.filter((s) => s.reason === "No link").length;
    if (noLink) parts.push(`${noLink} skipped — no link yet.`);
    const dupes = r.skipped.filter((s) => s.reason === "Already queued").length;
    if (dupes) parts.push(`${dupes} already queued.`);
    toast(parts.join(" ") || "Nothing to download.", { type: r.queued ? "success" : "info" });
    emit("refresh-tracks");
  } catch (e) { errorToast(e); }
}

export function updateTrack(track) {
  const i = store.tracks.findIndex((t) => t.id === track.id);
  if (i >= 0) {
    // keep per-view fields (crate position, removed flag, job info)
    store.tracks[i] = { ...store.tracks[i], ...track };
    renderTracks();
  }
  emit("track-updated", store.tracks[i] || track);
}

// ------------------------------------------------ selection & bulk

function syncSelection() {
  for (const [id, { tr }] of rows) {
    const on = selected.has(id);
    tr.classList.toggle("selected", on);
    const cb = tr.querySelector("input.sel");
    if (cb && cb.checked !== on) cb.checked = on;
  }
  const all = document.getElementById("select-all");
  const n = store.tracks.filter((t) => selected.has(t.id)).length;
  all.checked = n > 0 && n === store.tracks.length;
  all.indeterminate = n > 0 && n < store.tracks.length;
  renderBulkbar();
}

function renderBulkbar() {
  const bar = document.getElementById("bulkbar");
  const ids = store.tracks.filter((t) => selected.has(t.id)).map((t) => t.id);
  if (!ids.length) { bar.hidden = true; return; }
  bar.hidden = false;
  const viewCrate = store.view.startsWith("crate:") ? findCrate(Number(store.view.split(":")[1])) : null;
  const inCrate = !!viewCrate && viewCrate.kind !== "folder";
  const addBtn = h("button", { class: "btn small" }, "Add to crate ▾");
  addBtn.onclick = () => {
    const crates = flatCrates().filter((c) => c.kind !== "folder");
    menu(addBtn, crates.length
      ? crates.map((c) => ({ label: c.path, fn: () => addToCrate(ids, c) }))
      : [{ label: "No crates yet — make one with +♪", disabled: true, fn: () => {} }]);
  };
  const picked = store.tracks.filter((t) => selected.has(t.id));
  const toExplicit = picked.filter((t) => otherCopy(t)?.to === "explicit");
  const toClean = picked.filter((t) => otherCopy(t)?.to === "clean");
  const n = ids.length;
  if (store.view === "smart:trash") {
    fill(bar,
      h("span", { class: "count" }, `${n} selected`),
      h("button", { class: "btn small primary", onclick: () => restoreSongs(ids) }, "Restore"),
      h("button", { class: "btn small danger", onclick: () => deleteForGood(ids) }, "Delete permanently…"),
      h("div", { class: "spacer" }),
      h("button", { class: "btn small ghost", onclick: () => { selected.clear(); syncSelection(); } }, "Clear selection"));
    return;
  }
  const hiddenView = store.view === "smart:hidden";
  fill(bar,
    h("span", { class: "count" }, `${n} selected`),
    hiddenView ? h("button", { class: "btn small primary", onclick: () => hideSongs(ids, false) }, "Unhide") : null,
    addBtn,
    h("button", { class: "btn small", onclick: () => startDownloads(ids) }, "⬇ Download"),
    toExplicit.length ? h("button", { class: "btn small", onclick: () => swapVersion(toExplicit, "explicit") }, `Swap ${toExplicit.length} to explicit`) : null,
    toClean.length ? h("button", { class: "btn small", onclick: () => swapVersion(toClean, "clean") }, `Swap ${toClean.length} to clean`) : null,
    inCrate ? h("button", { class: "btn small", onclick: () => removeFromCrate(ids) }, "Remove from crate") : null,
    hiddenView ? null : h("button", { class: "btn small", title: "Hide from every view. Nothing is deleted; find them under Hidden.", onclick: () => hideSongs(ids, true) }, "Hide"),
    h("button", { class: "btn small danger", onclick: () => moveToTrash(ids) }, "Move to Trash"),
    h("div", { class: "spacer" }),
    h("button", { class: "btn small ghost", onclick: () => { selected.clear(); syncSelection(); } }, "Clear selection"),
  );
}

async function addToCrate(ids, c) {
  try {
    const r = await post(`/api/crates/${c.id}/tracks`, { ids });
    toast(`Added ${r.added} to “${c.name}”${r.already ? ` (${r.already} already there)` : ""}.`, { type: "success" });
    emit("refresh-sidebar");
  } catch (e) { errorToast(e); }
}

async function removeFromCrate(ids) {
  const crateId = Number(store.view.split(":")[1]);
  const c = findCrate(crateId);
  try {
    const r = await post(`/api/crates/${crateId}/tracks/remove`, { ids });
    ids.forEach((id) => selected.delete(id));
    emit("refresh-tracks");
    emit("refresh-sidebar");
    toast(`Removed ${r.removed.length} from “${c?.name}”. Songs are still in All Tracks.`, {
      timeout: 10000,
      action: {
        label: "Undo",
        fn: async () => {
          await post(`/api/crates/${crateId}/tracks/restore`, { rows: r.removed });
          emit("refresh-tracks");
          emit("refresh-sidebar");
        },
      },
    });
  } catch (e) { errorToast(e); }
}

const plural = (n, one = "song") => `${n} ${one}${n === 1 ? "" : "s"}`;

function afterChange(ids) {
  ids.forEach((id) => selected.delete(id));
  emit("refresh-tracks");
  emit("refresh-sidebar");
}

export async function moveToTrash(ids) {
  try {
    const r = await post("/api/tracks/trash", { ids });
    afterChange(ids);
    toast(`Moved ${plural(r.trashed)} to the Trash.`, {
      timeout: 8000,
      action: { label: "Undo", fn: async () => { await post("/api/tracks/restore", { ids }); afterChange([]); } },
    });
  } catch (e) { errorToast(e); }
}

async function restoreSongs(ids) {
  try {
    const r = await post("/api/tracks/restore", { ids });
    afterChange(ids);
    toast(`Restored ${plural(r.restored)}.`, { type: "success" });
  } catch (e) { errorToast(e); }
}

async function hideSongs(ids, hidden) {
  try {
    const r = await post("/api/tracks/hide", { ids, hidden });
    afterChange(ids);
    toast(hidden ? `Hid ${plural(r.changed)}. They're under Hidden.` : `Unhid ${plural(r.changed)}.`, hidden ? {
      timeout: 8000,
      action: { label: "Undo", fn: async () => { await post("/api/tracks/hide", { ids, hidden: false }); afterChange([]); } },
    } : { type: "success" });
  } catch (e) { errorToast(e); }
}

// Permanently delete (from the Trash only): rows go, MP3s go to the macOS Trash.
export async function deleteForGood(ids, { all = false } = {}) {
  const list = all ? store.tracks : store.tracks.filter((t) => ids.includes(t.id));
  const files = list.filter((t) => t.file_rel_path).length;
  const ok = await confirmDialog(all ? `Empty the Trash?` : `Permanently delete ${plural(list.length)}?`,
    `${all ? `All ${plural(list.length)} in the Trash` : (list.length === 1 ? "It" : "They")} will be deleted for good, with their notes and crates` +
    `${files ? `, and ${plural(files, "MP3 file")} will be moved to the macOS Trash` : ""}. This can't be undone in DJ Crate.\n\n` +
    "If they're in Rekordbox, Rekordbox will show them as missing.",
    { ok: all ? "Empty Trash" : "Delete permanently", danger: true });
  if (!ok) return;
  try {
    const r = all ? await post("/api/trash/empty") : await post("/api/tracks/delete", { ids });
    afterChange(list.map((t) => t.id));
    if (r.failed.length) toast(`Couldn't trash ${r.failed.length} file(s): ${r.failed[0].reason}`, { type: "error", timeout: 9000 });
    toast(`Deleted ${plural(r.deleted)}${r.trashed_files ? ` (${plural(r.trashed_files, "file")} in the macOS Trash)` : ""}.`);
  } catch (e) { errorToast(e); }
}

// ------------------------------------------------ Find YouTube link

async function openFind(t, anchor, input) {
  if (isPopoverOpenFor(anchor)) return closePopover();
  const box = h("div", { class: "find" });
  popover(anchor, box, { align: "right" });
  let seq = 0; // only the latest search (and its clean-version marks) may draw
  const load = async (refresh = false) => {
    const mine = ++seq;
    const current = () => mine === seq && box.isConnected;
    box.replaceChildren(h("div", { class: "head" }, h("span", { class: "spinner" }), ` Searching YouTube for “${t.artists} - ${t.title}”…`));
    try {
      const r = await get(`/api/tracks/${t.id}/yt_search${refresh ? "?refresh=1" : ""}`);
      if (!current()) return;
      const again = () => load(true);
      renderFind(box, t, r, input, again);
      searchAhead(t);
      markCleanResults(box, t, r, input, again, current);
    } catch (e) {
      if (!current()) return;
      fill(box,
        h("div", { class: "head", style: { color: e.code === "rate_limited" ? "var(--yellow)" : "var(--red)" } },
          e.code === "rate_limited" ? `Rate-limited by YouTube. ${e.message}` : `Search failed: ${e.message}`),
        h("div", { class: "foot" },
          h("button", { class: "btn small", onclick: () => load() }, "Retry"),
          e.extra?.search_url ? h("button", { class: "btn small", onclick: () => post("/api/open_url", { url: e.extra.search_url }) }, "Open YouTube search ↗") : null));
    }
  };
  load();
}

// After Find shows its results, ask (behind the scenes) which are the clean copy of an
// explicit song, and mark them. Find never waits for this.
async function markCleanResults(box, t, r, input, refresh, current) {
  let clean;
  try { clean = (await get(`/api/tracks/${t.id}/yt_search/clean`)).clean; } catch { return; }
  if (!current() || !Object.keys(clean).length) return;
  r.results.forEach((res) => { res.clean_of = clean[res.url] || null; });
  renderFind(box, t, r, input, refresh);
}

// Quietly search the next songs in on-screen order that still need a link, so
// their Find opens instantly. The server caps this at the Search ahead setting.
function searchAhead(t) {
  const i = store.tracks.findIndex((x) => x.id === t.id);
  if (i < 0) return;
  const next = store.tracks.slice(i + 1).filter((x) => !x.source_url && x.download_status !== "done").slice(0, 10).map((x) => x.id);
  if (next.length) post("/api/yt_search/ahead", { ids: next }).catch(() => {});
}

function ago(ts) {
  const mins = Math.round((Date.now() / 1000 - ts) / 60);
  if (mins < 2) return "just now";
  if (mins < 60) return `${mins} min ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs} hour${hrs === 1 ? "" : "s"} ago`;
  const days = Math.round(hrs / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

function renderFind(box, t, r, input, refresh) {
  const items = r.results.map((res) => {
    let lengthNote = null;
    if (res.diff_ms !== null && res.diff_ms !== undefined) {
      lengthNote = res.close
        ? h("span", { class: "match" }, "✓ length matches Spotify")
        : h("span", { class: "off" }, `${fmtDiff(res.diff_ms)} vs Spotify`);
    }
    return h("button", {
      class: `result${res.close ? " close" : ""}`,
      onclick: async () => {
        input.value = res.url;
        input.dispatchEvent(new Event("change"));
        closePopover();
      },
    },
      h("div", { class: "rt" },
        // Watch it first, in the browser (the row itself still picks it).
        h("span", {
          class: "open-link", title: "Open this video in your browser, to check it before picking",
          onclick: (e) => { e.stopPropagation(); post("/api/open_url", { url: res.url }); },
        }, "Open ↗"),
        res.title),
      h("div", { class: "rm" }, [res.channel, fmtMs(res.duration_ms)].filter(Boolean).join(" · "), lengthNote ? " · " : "", lengthNote),
      res.flags.map((f) => h("div", { class: "flagline" }, "⚠ " + f)),
      findTag(res),
      res.clean_of ? h("span", {
        class: "use-explicit",
        onclick: (e) => {
          e.stopPropagation();
          input.value = `https://www.youtube.com/watch?v=${res.clean_of.video_id}`;
          input.dispatchEvent(new Event("change"));
          closePopover();
        },
      }, "Use the explicit one instead") : null);
  });
  fill(box,
    h("div", { class: "head" }, `Results for “${r.query}” · Spotify length ${fmtMs(t.duration_ms)}. Pick the right one — green means the length matches. Open ↗ plays one in your browser first.`),
    items.length ? items : h("div", { class: "head" }, "No results."),
    h("div", { class: "foot" },
      r.cached_at
        ? h("span", { class: "muted small" }, `Saved results · ${ago(r.cached_at)} · `, h("a", { href: "#", onclick: (e) => { e.preventDefault(); refresh(); } }, "Search again"))
        : h("span", { class: "muted small" }, "Not here?"),
      h("button", { class: "btn small", onclick: () => post("/api/open_url", { url: r.search_url }) }, "Open YouTube search ↗")),
  );
}

// ------------------------------------------------ inline player

function playButton(t, tr) {
  const btn = h("button", {
    class: `play-btn${player?.trackId === t.id ? " active" : ""}`,
    disabled: t.download_status !== "done", title: t.download_status === "done" ? "Preview" : "Download first",
  }, player?.trackId === t.id ? "■" : "▶");
  btn.addEventListener("click", (e) => { e.stopPropagation(); btn.blur(); togglePlayer(t, rows.get(t.id)?.tr || tr); });
  return btn;
}

function togglePlayer(t, tr) {
  if (player && player.trackId === t.id) return closePlayer();
  closePlayer();
  const a = audio();
  const pp = h("button", { class: "pp", title: "Play/pause (Space)" }, "❚❚");
  const cur = h("span", { class: "time" }, "0:00");
  const dur = h("span", { class: "time" }, fmtMs(t.file_duration_ms));
  const range = h("input", { type: "range", min: "0", max: "1000", step: "1", value: "0", title: "Drag to skip through the song" });
  let seeking = false;
  pp.onclick = () => { pp.blur(); a.paused ? a.play() : a.pause(); };
  range.addEventListener("input", () => {
    seeking = true;
    if (a.duration) cur.textContent = fmtMs((range.value / 1000) * a.duration * 1000);
  });
  range.addEventListener("change", () => {
    if (a.duration) a.currentTime = (range.value / 1000) * a.duration;
    seeking = false;
    range.blur(); // so Space/Esc go back to the player shortcuts
  });
  a.ontimeupdate = () => {
    if (!a.duration) return;
    cur.textContent = fmtMs(a.currentTime * 1000);
    if (!seeking) range.value = String(Math.round((a.currentTime / a.duration) * 1000));
  };
  a.onloadedmetadata = () => { dur.textContent = fmtMs(a.duration * 1000); };
  a.onplay = () => { pp.textContent = "❚❚"; };
  a.onpause = () => { pp.textContent = "▶"; };
  a.onended = () => { pp.textContent = "▶"; };
  a.onerror = () => {
    if (!player) return;
    toast("Couldn't play this file — it may be missing or damaged. Try Rescan or Relocate.", { type: "error" });
    closePlayer();
  };
  const row = h("tr", { class: "player-row" },
    h("td", { colspan: "13" }, h("div", { class: "player" },
      pp, cur, range, dur, h("span", { class: "hint" }, "Space play/pause · Esc close"))));
  tr.after(row);
  const playBtn = tr.querySelector(".play-btn");
  playBtn?.classList.add("active");
  if (playBtn) playBtn.textContent = "■";
  player = { trackId: t.id, row, playBtn, trackRow: tr };
  // The file can be replaced at the same path (re-download, version swap): a new URL per version skips any cached copy.
  a.src = `/api/tracks/${t.id}/audio?v=${encodeURIComponent(t.updated_at || "")}-${t.file_duration_ms || ""}`;
  a.play().catch(() => {});
}

export function closePlayer() {
  if (!player) return false;
  const a = audio();
  a.pause();
  a.removeAttribute("src");
  a.load();
  player.row.remove();
  if (player.playBtn) { player.playBtn.classList.remove("active"); player.playBtn.textContent = "▶"; }
  player = null;
  return true;
}

export function playerOpen() {
  return !!player;
}

export function togglePlayPause() {
  if (!player) return false;
  const a = audio();
  a.paused ? a.play() : a.pause();
  return true;
}

export function resetTable() {
  closePlayer();
  rows.forEach(({ tr }) => tr.remove());
  rows.clear();
  selected.clear();
  document.getElementById("table-wrap").scrollTop = 0;
}

export function initTracks() {
  on("track-changed", updateTrack);
  document.getElementById("select-all").addEventListener("change", (e) => {
    if (e.target.checked) store.tracks.forEach((t) => selected.add(t.id));
    else selected.clear();
    syncSelection();
  });
  on("detail-changed", () => {
    for (const [id, { tr }] of rows) tr.classList.toggle("open", store.detailId === id);
  });
}
