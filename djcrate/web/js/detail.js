// The song card: edit metadata, notes (kept in DJ Crate), flags and
// samples. One card for the whole app: the Crates side panel, and song boards'
// right panel (via songCard).

import { editInButton, qualityTag } from "./edits.js";
import { patch, post } from "./api.js";
import { cleanSection } from "./cleanver.js";
import { samplesSection } from "./samples.js";
import { emit, on, store } from "./store.js";
import { errorToast, fill, fmtBpm, fmtDiff, fmtKey, fmtMs, h, toast, toolOutput } from "./ui.js";
import { mytagChips, relocateTrack, trashWhy, updateTrack } from "./tracks.js";

function current() {
  return store.tracks.find((t) => t.id === store.detailId) || null;
}

export function openDetail(id) {
  store.detailId = id;
  render();
  emit("detail-changed");
}

export function closeDetail() {
  if (!store.detailId) return false;
  store.detailId = null;
  document.getElementById("detail").hidden = true;
  emit("detail-changed");
  return true;
}

function render() {
  const panel = document.getElementById("detail");
  const t = current();
  if (!t) { closeDetail(); return; }
  panel.hidden = false;
  if (panel.contains(document.activeElement) && panel.dataset.id === String(t.id)) return; // don't clobber typing
  panel.dataset.id = t.id;
  fill(panel, songCard(t, {
    onClose: closeDetail,
    // A linked sample: open its card if it's in this list, otherwise its song board (Boards → Songs).
    openSong: (id) => store.tracks.some((x) => x.id === id) ? openDetail(id) : (emit("cutting-focus", id), emit("boards-mode", "songs")),
    openTitle: "Open this song",
  }));
}

// opts: onClose (shows ✕), extra (nodes under the title), openSong/openTitle
// (for linked samples), onSaved(track), onSamplesChange().
export function songCard(t, { onClose = null, extra = null, openSong, openTitle, onSaved = null, onSamplesChange = null } = {}) {
  const save = (changes, revert) => saveTrack(t, changes, revert, onSaved);
  const retag = () => retagTrack(t, onSaved);
  const field = (label, key, { multiline = false, placeholder = "" } = {}) => {
    const input = multiline
      ? h("textarea", { rows: 5, placeholder }, t[key] || "")
      : h("input", { value: t[key] || "", placeholder });
    input.addEventListener("change", () => save({ [key]: input.value }));
    if (!multiline) input.addEventListener("keydown", (e) => { if (e.key === "Enter") input.blur(); });
    return h("div", { class: "field" }, h("label", {}, label), input);
  };

  const hasFile = t.file_rel_path && t.download_status === "done";
  const lengthLine = t.file_duration_ms && t.duration_ms
    ? `${fmtMs(t.file_duration_ms)} (${fmtDiff(t.file_duration_ms - t.duration_ms)} vs Spotify)`
    : fmtMs(t.file_duration_ms);

  return [
    h("div", { class: "row", style: { justifyContent: "space-between", marginBottom: "8px" } },
      h("div", { class: "section-title", style: { margin: 0 } }, "Song"),
      onClose ? h("button", { class: "icon-btn", title: "Close (Esc)", onclick: onClose }, "✕") : null),
    h("div", { class: "detail-head" },
      t.cover_url ? h("img", { src: t.cover_url, alt: "" }) : h("div", { class: "cover placeholder" }, "♪"),
      h("div", {},
        h("div", { class: "t-title", style: { fontSize: "15px", whiteSpace: "normal" } }, t.title),
        h("div", { class: "muted" }, t.artists),
        t.spotify_url ? h("a", { href: "#", class: "small", onclick: (e) => { e.preventDefault(); post("/api/open_url", { url: t.spotify_url }); } }, "Open in Spotify ↗") : null,
        extra)),
    binBanner(t),
    t.mytags?.length ? h("div", { class: "field" }, h("label", {}, "My Tags (from Rekordbox)"), mytagChips(t, { all: true }),
      h("div", { class: "muted small", style: { marginTop: "4px" } }, "Read-only. Edit them in Rekordbox, then export the XML again.")) : null,
    cleanSection(t),
    field("Notes", "notes", { multiline: true, placeholder: "Anything about this song — drop at 1:04, vocal comes in late, pairs well with…" }),
    samplesSection(t, { openSong, openTitle, onChange: onSamplesChange }),
    h("div", { class: "section-title" }, "Metadata"),
    field("Title", "title"),
    field("Artists (all, including features)", "artists"),
    field(t.is_edit ? "Made by (who made this edit)" : "Remixer / made by", "remixer", { placeholder: "e.g. Mike — saved as the Remixer tag" }),
    field("Album", "album"),
    field("Release date", "release_date", { placeholder: "YYYY-MM-DD" }),
    h("div", { class: "muted small" }, "Editing these updates the file's tags. The filename stays the same so Rekordbox keeps its link."),
    h("div", { class: "section-title" }, "File"),
    h("div", { class: "kv" },
      h("div", { class: "k" }, "Status"), h("div", { class: "v" }, statusText(t)),
      h("div", { class: "k" }, "Spotify length"), h("div", { class: "v" }, fmtMs(t.duration_ms)),
      h("div", { class: "k" }, "BPM"), h("div", { class: "v", title: t.bpm ? "" : "Not in your Rekordbox export yet" }, fmtBpm(t.bpm)),
      h("div", { class: "k" }, "Key"), h("div", { class: "v", title: t.musical_key ? "" : "Not in your Rekordbox export yet" }, fmtKey(t.musical_key)),
      t.audio_format ? [h("div", { class: "k" }, "Quality"), h("div", { class: "v" }, qualityTag(t, { big: true }),
        ["aiff", "wav"].includes((t.audio_format || "").split(" ")[0]) ? h("span", { class: "muted small" }, " lossless · click to convert") : null)] : null,
      h("div", { class: "k" }, "File length"), h("div", { class: "v" }, t.file_duration_ms ? lengthLine : "–"),
      h("div", { class: "k" }, "File"), h("div", { class: "v" }, t.file_rel_path || "–"),
      t.isrc ? [h("div", { class: "k" }, "ISRC"), h("div", { class: "v" }, t.isrc)] : null,
      t.source_url ? [h("div", { class: "k" }, "Link"), h("div", { class: "v" },
        h("a", { href: "#", onclick: (e) => { e.preventDefault(); post("/api/open_url", { url: t.source_url }); } }, t.source_url))] : null),
    t.error_msg && t.download_status === "error" ? h("div", { class: "banner bad", style: { borderRadius: "6px", margin: "6px 0" } }, t.error_msg) : null,
    t.job_status === "failed" && t.job_detail ? toolOutput(t.job_detail, `job:${t.job_id}`) : null,
    t.tag_error ? h("div", { class: "banner warn", style: { borderRadius: "6px", margin: "6px 0" } }, t.tag_error) : null,
    h("div", { class: "row gap", style: { flexWrap: "wrap", marginTop: "8px" } },
      t.file_rel_path && t.download_status !== "missing"
        ? h("button", { class: "btn small", onclick: () => post("/api/reveal", { track_id: t.id }).catch(errorToast) }, "Show in Finder") : null,
      t.file_rel_path ? h("button", { class: "btn small", onclick: () => relocateTrack(t) }, "Relocate…") : null,
      editInButton(t),
      hasFile ? h("button", { class: "btn small", onclick: retag }, t.tag_error ? "Retry tags" : "Rewrite tags") : null),
    binActions(t),
  ];
}

function statusText(t) {
  return {
    none: t.source_url ? "Ready to download" : "Needs a link",
    queued: "Queued", downloading: "Downloading…", done: t.check_version ? "Downloaded — ⚠ length differs from Spotify" : "Downloaded",
    error: "Failed", missing: "File missing",
  }[t.download_status] || t.download_status;
}

async function saveTrack(t, changes, revert, onSaved) {
  try {
    const r = await patch(`/api/tracks/${t.id}`, changes);
    r.warnings.forEach((w) => toast(w, { type: "warn", timeout: 8000 }));
    Object.assign(t, r.track);
    updateTrack(r.track);
    onSaved?.(r.track);
    emit("refresh-sidebar");
  } catch (e) {
    revert && revert();
    errorToast(e);
  }
}

async function retagTrack(t, onSaved) {
  try {
    const r = await post(`/api/tracks/${t.id}/retag`);
    updateTrack(r.track);
    onSaved?.(r.track);
    toast("Tags written.", { type: "success" });
  } catch (e) { errorToast(e); }
}

export function initDetail() {
  on("open-detail", openDetail);
  on("track-updated", (t) => { if (t && t.id === store.detailId) render(); });
  on("tracks-loaded", () => { if (store.detailId) render(); });
}

// In the Trash or hidden: say so, with the way back.
function binBanner(t) {
  if (!t.trash && !t.hidden) return null;
  const back = async () => {
    try {
      if (t.trash) await post("/api/tracks/restore", { ids: [t.id] });
      else await post("/api/tracks/hide", { ids: [t.id], hidden: false });
      emit("refresh-tracks");
      emit("refresh-sidebar");
      closeDetail();
      toast(t.trash ? "Restored." : "Unhidden.", { type: "success" });
    } catch (e) { errorToast(e); }
  };
  return h("div", { class: "bin-banner" },
    h("div", {}, t.trash ? `In the Trash: ${trashWhy(t.trash)}.` : "Hidden. It doesn't show in any list but this one."),
    h("button", { class: "btn small", onclick: back }, t.trash ? "Restore" : "Unhide"));
}

// Hide / Move to Trash, for a song that's in neither (the banner at the top handles the way back).
function binActions(t) {
  if (t.trash || t.hidden) return null;
  const act = async (url, body, msg, undo) => {
    try {
      await post(url, body);
      emit("refresh-tracks");
      emit("refresh-sidebar");
      closeDetail();
      toast(msg, { timeout: 8000, action: { label: "Undo", fn: async () => { await post(...undo); emit("refresh-tracks"); emit("refresh-sidebar"); } } });
    } catch (e) { errorToast(e); }
  };
  return [
    h("div", { class: "section-title" }, "Remove"),
    h("div", { class: "row gap", style: { flexWrap: "wrap" } },
      h("button", { class: "btn small", title: "Hide from every list. Nothing is deleted; find it under Hidden.",
        onclick: () => act("/api/tracks/hide", { ids: [t.id], hidden: true }, `Hid “${t.title}”. It's under Hidden.`, ["/api/tracks/hide", { ids: [t.id], hidden: false }]) }, "Hide"),
      h("button", { class: "btn small danger", title: "Move to the Trash. Restore it from there any time until you empty the Trash.",
        onclick: () => act("/api/tracks/trash", { ids: [t.id] }, `Moved “${t.title}” to the Trash.`, ["/api/tracks/restore", { ids: [t.id] }]) }, "Move to Trash")),
  ];
}
