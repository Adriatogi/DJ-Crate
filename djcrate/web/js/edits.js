// Formats, converting, "Export as folder…" and the Edits folder (edits and remixes from Logic & co.).

import { get, native, post } from "./api.js";
import { emit, flatCrates, on, store } from "./store.js";
import { openDocsAt } from "./docs.js";
import { errorToast, h, menu, modal, toast } from "./ui.js";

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
on("export-started", () => { watchExport = true; });   // Export library as folders (artists.js)

// Called on every status poll: tell when an export finishes.
export function exportProgress(s) {
  const job = s.export;
  if (!watchExport || !job || job.running) return;
  watchExport = false;
  if (job.error) { toast(`Export failed: ${job.error}`, { type: "error", timeout: 10000 }); return; }
  const r = job.result || {};
  if (r.after_error) toast(`The songs were copied, but DJ Crate for Rekordbox.xml couldn't be written: ${r.after_error}`, { type: "error", timeout: 12000 });
  const missing = (r.missing?.length ? ` ${r.missing.length} missing file${r.missing.length === 1 ? "" : "s"} skipped.` : "")
    + (r.already_there ? ` ${r.already_there} already there from a previous export.` : "")
    + (r.failed?.length ? ` ${r.failed.length} couldn't be exported (${r.failed[0].file}: ${r.failed[0].reason}${r.failed.length > 1 ? "…" : ""}).` : "")
    + (r.kept_as_is?.length ? ` ${r.kept_as_is.length} 32-bit float WAV${r.kept_as_is.length === 1 ? "" : "s"} kept as WAV (AIFF can't hold it).` : "")
    + (r.rekordbox ? ` In Rekordbox, open the folder's DJ Crate for Rekordbox.xml (Preferences → Advanced → rekordbox xml).` : "");
  const file = r.path?.endsWith(".djcrate") ? r.path.split("/").pop() : null;
  toast(file ? `Saved “${file}”: ${r.counts?.songs ?? 0} songs${r.counts?.music_files ? ` with ${r.counts.music_files} music files` : ""}.${r.missing?.length ? ` ${r.missing.length} songs' files were missing (left out).` : ""}`
    : `Exported ${r.copied} song${r.copied === 1 ? "" : "s"}.${missing}`, {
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
  const firstTime = !localStorage.getItem("djc.edits_intro_seen") && data.new.length > 0;
  if (firstTime) localStorage.setItem("djc.edits_intro_seen", "1");
  const render = () => {
    const parts = [];
    if (firstTime) {
      parts.push(h("div", { class: "banner info", style: { borderRadius: "6px" } },
        "New here? These are files you (or a friend) bounced into the Edits folder. Check the title and artist, add who made it, then Add. "
        + "The file stays in the Edits folder; bouncing again with the same name updates the song."));
    }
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

// ---- Making an edit: open a song in Logic (or another music app), then bounce into the Edits folder.

let musicApps = null;
async function getMusicApps() {
  if (!musicApps) {
    try { musicApps = (await get("/api/music_apps")).apps; } catch { musicApps = []; }
  }
  return musicApps;
}

function bounceHowTo(appName) {
  return h("div", { class: "edit-howto" },
    h("ol", {},
      h("li", {}, appName ? `Make your edit in ${appName}.` : "Open the song in Logic Pro (or Ableton, FL Studio…) and make your edit."),
      h("li", {}, h("b", {}, "File → Bounce"), " (Export) and save it into DJ Crate's ", h("b", {}, "Edits"), " folder. WAV, AIFF or MP3."),
      h("li", {}, "DJ Crate notices it within seconds and asks what it is. It then shows up in ", h("b", {}, "Edits & Remixes"), ".")),
    h("p", { class: "muted small" }, "Bouncing again with the same name updates the song (so Rekordbox keeps it). A new name is a new song."));
}

export function editGuide(appName = null) {
  modal({
    title: appName ? `Opened in ${appName}` : "Make an edit or remix",
    body: bounceHowTo(appName),
    buttons: [
      { label: "How it works (Docs)", fn: () => { openDocsAt("logic"); } },
      { label: "Open Edits folder", fn: () => { openEditsFolder(); return false; } },
      { label: "Got it", kind: "primary" },
    ],
  });
}

// The song card's "Edit in Logic Pro" button (or a menu if several music apps are installed).
export function editInButton(t) {
  if (t.download_status !== "done" || !t.file_rel_path) return null;
  const btn = h("button", { class: "btn small", title: "Open this song in your music app to make an edit or remix" }, "Edit in…");
  getMusicApps().then((apps) => {
    if (apps.length === 1) btn.textContent = `Edit in ${apps[0].name}`;
    else if (!apps.length) btn.textContent = "Make an edit…";
  });
  const open = async (app) => {
    try { await post(`/api/tracks/${t.id}/open_in`, { app: app.path }); editGuide(app.name); } catch (e) { errorToast(e); }
  };
  btn.onclick = async (e) => {
    const apps = await getMusicApps();
    if (!apps.length) return editGuide(null);
    if (apps.length === 1) return open(apps[0]);
    menu(e.currentTarget, apps.map((a) => ({ label: a.name, fn: () => open(a) })));
  };
  return btn;
}

// What the Edits & Remixes view shows while it's empty.
export function editsWelcome() {
  return [
    h("h3", {}, "Your edits and remixes live here"),
    h("div", { class: "edit-howto", style: { textAlign: "left", maxWidth: "460px", margin: "0 auto" } }, bounceHowTo(null)),
    h("div", { class: "row gap", style: { justifyContent: "center", marginTop: "8px" } },
      h("button", { class: "btn primary", onclick: openEditsFolder }, "Open Edits folder"),
      h("button", { class: "btn", onclick: () => openDocsAt("logic") }, "How it works")),
    h("p", { class: "muted small" }, "Tip: on any downloaded song's card, “Edit in Logic Pro” opens it for you."),
  ];
}
