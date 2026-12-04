// Formats, converting, "Export as folder…" and the Edits folder (edits and remixes from Logic & co.).

import { get, native, post } from "./api.js";
import { emit, flatCrates, store } from "./store.js";
import { errorToast, h, modal, toast } from "./ui.js";

const LOSSLESS = new Set(["aiff", "wav"]);

// ---- quality tag: "AIFF", "WAV", "MP3 320", "MP3 192". Lossless ones can be converted.

export function qualityTag(t, { big = false } = {}) {
  const fmt = t.audio_format || "";
  if (!fmt || t.download_status !== "done") return null;
  const kind = fmt.split(" ")[0];
  const lossless = LOSSLESS.has(kind);
  const title = lossless
    ? "Lossless. Click to convert (to MP3 320, or WAV → AIFF)"
    : t.is_manual ? "MP3" : "MP3 · downloads are 192 kbps; YouTube itself is ~130–160 kbps";
  const tag = h(lossless ? "button" : "span", { class: `q-tag${lossless ? " lossless" : ""}${big ? " big" : ""}`, title }, fmt.toUpperCase());
  if (lossless) tag.addEventListener("click", (e) => { e.stopPropagation(); convertDialog(t); });
  return tag;
}

export function convertDialog(t) {
  const kind = (t.audio_format || "").split(" ")[0];
  const keep = h("input", { type: "checkbox", class: "sel", checked: true });
  const run = (to) => async () => {
    try {
      const r = await post(`/api/tracks/${t.id}/convert`, { to, keep_original: keep.checked });
      const kept = r.kept ? (r.kept.includes("/Originals/") ? " The original is in Originals/." : " The original stays where it was.") : "";
      toast(`Converted to ${(r.track.audio_format || to).toUpperCase()}.${kept}`, { type: "success", timeout: 6000 });
      if (r.in_rekordbox) {
        toast("This song is in Rekordbox: there, right-click it → Relocate and pick the new file, or its cues stay on the old entry.",
          { timeout: 12000 });
      }
      emit("refresh-tracks");
      emit("track-updated", r.track);
    } catch (e) { errorToast(e); return false; }
  };
  const buttons = [{ label: "Cancel" }];
  if (kind === "wav") buttons.push({ label: "Convert to AIFF (lossless)", fn: run("aiff") });
  buttons.push({ label: "Convert to MP3 320", kind: kind === "wav" ? "" : "primary", fn: run("mp3") });
  modal({
    title: `Convert “${t.title}”`,
    body: h("div", {},
      kind === "wav" ? h("p", {}, h("b", {}, "AIFF"), " is the same quality as WAV, but tags (title, artist, cover) show up in Rekordbox and everywhere. Nothing is lost.") : null,
      h("p", {}, h("b", {}, "MP3 320"), " is about 5× smaller and plays everywhere, but it's lossy: some quality is gone for good, and you can't get the "
        + `${kind.toUpperCase()} quality back from the MP3.`),
      h("label", { class: "row gap", style: { cursor: "pointer" } }, keep,
        "Keep the original in the Originals folder (for editing again later), instead of moving it to the Trash"),
      h("p", { class: "muted small" }, "The file's name stays the same with a new extension. If the song is already in Rekordbox, Rekordbox will need to be pointed at the new file (Relocate).")),
    buttons,
  });
}

// ---- Export as folder: real copies of a crate's songs, e.g. to edit in Logic or hand to a friend.

export async function exportCrateFolder(c) {
  const dest = await native.pickFolder("Folder to export into:");
  if (!dest) return;
  try {
    await post("/api/export_folder", { crate_id: c.id, dest });
    toast(`Exporting “${c.name}”…`, { timeout: 3000 });
    watchExport = true;
  } catch (e) { errorToast(e); }
}

let watchExport = false;

// Called on every status poll: tell when an export finishes.
export function exportProgress(s) {
  const job = s.export;
  if (!watchExport || !job || job.running) return;
  watchExport = false;
  if (job.error) { toast(`Export failed: ${job.error}`, { type: "error", timeout: 10000 }); return; }
  const r = job.result || {};
  const missing = (r.missing?.length ? ` ${r.missing.length} missing file${r.missing.length === 1 ? "" : "s"} skipped.` : "")
    + (r.already_there ? ` ${r.already_there} already there from a previous export.` : "");
  toast(`Exported ${r.copied} song${r.copied === 1 ? "" : "s"}.${missing}`, {
    type: "success", timeout: 10000, actions: [{ label: "Show in Finder", fn: () => post("/api/reveal", { target: "export" }).catch(errorToast) }],
  });
}

// ---- The Edits folder

export function openEditsFolder() {
  return post("/api/edits/open").catch(errorToast);
}

export async function openEditsReview() {
  let data;
  try { data = await get("/api/edits"); } catch (e) { errorToast(e); return; }
  const body = h("div", { class: "edits-review" });
  const m = modal({ title: "Edits folder", wide: true, body, buttons: [{ label: "Open Edits folder", fn: () => { openEditsFolder(); return false; } }, { label: "Done", kind: "primary" }] });
  const refresh = (u, retag) => async (e) => {
    e.target.disabled = true;
    try { await post("/api/edits/refresh", { track_id: u.track_id, retag }); data.updated = data.updated.filter((x) => x !== u); render(); emit("refresh-tracks"); }
    catch (err) { errorToast(err); e.target.disabled = false; }
  };
  const render = () => {
    const parts = [];
    if (!data.new.length && !data.updated.length && !data.unsupported.length) {
      parts.push(h("p", { class: "muted" }, "Nothing new. Bounce (or drop) edits into the Edits folder and they show up here."));
    }
    for (const u of data.updated) {
      parts.push(h("div", { class: "edit-item" },
        h("div", {}, h("b", {}, u.title), h("span", { class: "muted" }, ` — ${u.artists || ""}`),
          h("div", { class: "muted small" }, `${u.name} was bounced again. Update the song with the new version (its tags are written back)?`)),
        h("div", { class: "row gap" },
          h("button", { class: "btn small primary", title: "Write the song's title, artist and Made by into the new file", onclick: refresh(u, true) }, "Update"),
          h("button", { class: "btn small", title: "Use the new file as it is, without rewriting its tags", onclick: refresh(u, false) }, "Keep as is"))));
    }
    for (const n of data.new) parts.push(newItem(n));
    if (data.unsupported.length) {
      parts.push(h("p", { class: "muted small" }, `Can't use: ${data.unsupported.map((u) => u.name).join(", ")}. Bounce as WAV, AIFF or MP3.`));
    }
    body.replaceChildren(...parts,
      h("p", { class: "muted small" }, "Edits stay in the Edits folder. Bouncing again with the same name updates the song (so Rekordbox keeps it); a new name is a new song."));
  };
  const newItem = (n) => {
    const input = (v, ph) => h("input", { value: v || "", placeholder: ph });
    const title = input(n.title, "Title, e.g. Song (Mike Edit)");
    const artists = input(n.artists, "Artist");
    const remixer = input(n.remixer, "Made by (who edited it)");
    const crates = flatCrates().filter((c) => c.kind !== "folder");
    const crate = h("select", {}, h("option", { value: "" }, "No crate (it's in Edits)"), crates.map((c) => h("option", { value: c.id }, c.path || c.name)));
    const add = h("button", { class: "btn small primary" }, "Add");
    add.onclick = async () => {
      add.disabled = true;
      try {
        await post("/api/edits/add", { file: n.file, title: title.value, artists: artists.value, remixer: remixer.value, crate_id: crate.value ? Number(crate.value) : null });
        data.new = data.new.filter((x) => x !== n);
        render();
        emit("refresh-tracks");
        emit("refresh-sidebar");
      } catch (e) { errorToast(e); add.disabled = false; }
    };
    const skip = h("button", { class: "btn small", title: "Not a song (a stem, a test bounce…). It's listed again if the file changes." }, "Not a song");
    skip.onclick = async () => {
      try { await post("/api/edits/ignore", { file: n.file }); data.new = data.new.filter((x) => x !== n); render(); } catch (e) { errorToast(e); }
    };
    return h("div", { class: "edit-item" },
      h("div", { class: "edit-file" }, h("b", {}, n.name), " ", h("span", { class: "q-tag" }, n.format)),
      h("div", { class: "edit-fields" }, title, artists, remixer, crate),
      h("div", { class: "row gap" }, add, skip));
  };
  render();
  return m;
}

// Banner line when the Edits folder has something to review.
export function editsBanner(s) {
  const e = s.edits || {};
  const n = (e.new || 0) + (e.updated || 0);
  if (!n) return null;
  const parts = [];
  if (e.new) parts.push(`${e.new} new edit${e.new === 1 ? "" : "s"}`);
  if (e.updated) parts.push(`${e.updated} bounced again`);
  return h("div", { class: "banner info" }, `Edits folder: ${parts.join(", ")}.`,
    h("button", { class: "btn small primary", onclick: openEditsReview }, "Review"));
}

export function editsToolbar() {
  const inEdits = store.view === "smart:edits";
  const open = document.getElementById("btn-edits-folder");
  const review = document.getElementById("btn-edits-review");
  if (open) open.hidden = !inEdits;
  if (review) review.hidden = !inEdits;
}
