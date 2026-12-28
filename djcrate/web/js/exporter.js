// Export…: who's it for? Rekordbox (the playlists XML), DJ Crate (a file another DJ Crate opens, next),
// or Logic Pro (folders of real copies, optionally as AIFF). Each shows its settings, then Export now.

import { get, native, post, put } from "./api.js";
import { skipHiddenToggle } from "./artists.js";
import { emit, flatCrates, store } from "./store.js";
import { copyText, errorToast, fill, h, modal, toast } from "./ui.js";

const WHO = [["rekordbox", "Rekordbox"], ["djcrate", "DJ Crate"], ["logic", "Logic Pro"]];

// "Include hidden crates (and the songs they hid)": shown only when some crate is hidden.
function hiddenTick(checked, onChange) {
  const n = (store.sidebar?.hidden_crates || []).length;
  const box = h("input", { type: "checkbox", class: "sel", checked: !!checked });
  if (onChange) box.addEventListener("change", () => onChange(box.checked, box));
  const row = n ? h("label", { class: "row gap", style: { cursor: "pointer" } }, box,
    `Include hidden crates (${n}) and the songs they hid`) : null;
  return { row, box };
}

export function openExport() {
  const pane = h("div", { class: "export-pane" });
  const tabs = WHO.map(([key, label]) => h("button", { dataset: { who: key }, onclick: () => show(key) }, label));
  const m = modal({
    title: "Export",
    wide: true,
    body: h("div", {}, h("p", { class: "muted", style: { marginTop: 0 } }, "Who's it for?"), h("div", { class: "seg export-who" }, tabs), pane),
    buttons: [{ label: "Close" }],
  });
  let seq = 0;   // only the newest tab may draw (one can still be loading when you click another)
  const show = async (key) => {
    const mine = ++seq;
    tabs.forEach((b) => b.classList.toggle("on", b.dataset.who === key));
    m.setButtons([{ label: "Close" }]);
    fill(pane, h("p", { class: "muted" }, h("span", { class: "spinner" }), " Loading…"));
    const target = h("div", {});
    const current = () => mine === seq;
    try {
      const fake = { setButtons: (b) => current() && m.setButtons(b) };   // a stale pane can't take the buttons
      if (key === "rekordbox") await rekordboxPane(target, fake);
      else if (key === "logic") await logicPane(target, fake);
      else await djcratePane(target, fake);
      if (current()) fill(pane, target);
    } catch (e) { if (current()) fill(pane, h("p", {}, e.message)); }
  };
  show("rekordbox");
}

// ------------------------------------------------ Rekordbox

// Write the Rekordbox file now and say what happened (also Settings → Rekordbox → Update now).
export async function exportRekordboxNow() {
  const r = await post("/api/rekordbox/export/now");
  if (r.error) toast(r.error, { type: "error", timeout: 8000 });
  else if (r.changed) toast(`Exported: ${r.export.playlists} playlists, ${r.export.songs} songs. In Rekordbox, refresh the rekordbox xml section.`, { type: "success", timeout: 7000 });
  else toast("Already up to date: nothing changed since the last export.", { timeout: 5000 });
  emit("poll");
  return r;
}

// Which libraries go in the Rekordbox file (all ticked unless you untick one): one row each, like picking playlists.
function libraryTicks(libs) {
  if (libs.length < 2) return null;
  return h("div", { class: "field" }, h("label", {}, "Libraries in the file"),
    h("div", { class: "list" }, libs.map((l) => {
      const box = h("input", { type: "checkbox", class: "sel", checked: l.included, disabled: !l.exists, tabindex: -1,
        style: { pointerEvents: "none", flex: "none" } });
      const row = h("div", {
        class: `item${l.included ? " selected" : ""}${l.exists ? "" : " disabled"}`, title: l.path,
        onclick: async () => {
          if (!l.exists) return;
          const on = !box.checked;
          box.checked = on;
          row.classList.toggle("selected", on);
          try { await put("/api/rekordbox/libraries", { path: l.path, included: on }); l.included = on; emit("poll"); }
          catch (e) { errorToast(e); box.checked = !on; row.classList.toggle("selected", !on); }
        },
      }, box, h("div", { class: "grow" },
        h("div", { class: "t-title" }, l.name),
        h("div", { class: "t-sub" }, l.exists ? l.path.replace(/^\/Users\/[^/]+/, "~") : "not found (drive unplugged?)")));
      return row;
    })));
}

async function rekordboxPane(pane, m) {
  const [st, s, rl] = await Promise.all([get("/api/status"), get("/api/settings"), get("/api/rekordbox/libraries")]);
  const ex = st.rekordbox?.export || {};
  const auto = h("input", { type: "checkbox", class: "sel", checked: !!ex.on });
  auto.addEventListener("change", async () => {
    try { await put("/api/rekordbox/export", { on: auto.checked }); emit("poll"); } catch (e) { errorToast(e); auto.checked = !auto.checked; }
  });
  const ago = (t) => { const mins = Math.round((Date.now() / 1000 - t) / 60); return mins < 2 ? "just now" : mins < 60 ? `${mins} min ago` : `${Math.round(mins / 60)} h ago`; };
  fill(pane,
    h("p", {}, "A playlist for every crate, set, artist and scene. Only playlists are sent, never BPM, key, grids, cues or tags."),
    h("p", {}, h("b", {}, "Point Rekordbox at this one file"), " (Preferences → Advanced → rekordbox xml): it holds ",
      h("b", {}, "every library"), " on this Mac, each in its own ", h("code", {}, "DJ Crate · <library>"), " folder, so you never change it when you switch library."),
    h("div", { class: "row gap small" }, h("code", { class: "grow lib-path" }, ex.combined?.path || ""),
      h("button", { class: "btn small", onclick: async () => { await copyText(ex.combined?.path || ""); toast("Path copied."); } }, "Copy path")),
    libraryTicks(rl.libraries),
    ex.combined?.left_out?.length ? h("p", { class: "muted small" }, `Not in it right now: ${ex.combined.left_out.join(", ")} (its drive isn't plugged in, or open it once so DJ Crate can update it).`) : null,
    ex.combined?.error ? h("p", { class: "muted small" }, `⚠ ${ex.combined.error}`) : null,
    h("label", { class: "row gap", style: { cursor: "pointer" } }, auto, "Keep it up to date by itself"),
    skipHiddenToggle(s.artists_skip_hidden),
    hiddenTick(ex.include_hidden, async (on, box) => {
      try { await put("/api/rekordbox/export", { include_hidden: on }); emit("poll"); } catch (e) { errorToast(e); box.checked = !on; }
    }).row,
    ex.at || ex.error ? h("p", { class: "muted small" }, ex.error ? `⚠ ${ex.error}`
      : `Last exported ${ago(ex.at)} · ${ex.playlists} playlists · ${ex.songs} songs${ex.skipped ? ` · ${ex.skipped} not downloaded yet (left out)` : ""}`) : null,
    ex.path ? h("div", { class: "row gap small" },
      h("button", { class: "btn small", onclick: () => post("/api/rekordbox/export/reveal").catch(errorToast) }, "Show in Finder"),
      null) : null,
    h("h4", { style: { marginBottom: "4px" } }, "Copy the songs to a folder"),
    h("p", { class: "muted small", style: { marginTop: 0 } },
      "For another computer or a drive: in the folder you choose, DJ Crate makes a ", h("code", {}, "DJ Crate for Rekordbox"), " folder with copies of the songs and a ",
      h("code", {}, "DJ Crate for Rekordbox.xml"), " next to them that points at those copies, so the folder works on its own. ",
      "Copying into the same folder again only updates what changed."),
    h("button", {
      class: "btn", onclick: async () => {
        const dest = await native.pickFolder("Folder to copy the songs into:");
        if (!dest) return;
        try {
          await post("/api/export/rekordbox_folder", { dest });
          toast("Copying the songs for Rekordbox…", { timeout: 4000 });
          emit("export-started");
        } catch (e) { errorToast(e); }
      },
    }, "Copy to a folder…"));
  m.setButtons([{ label: "Close" }, { label: "Export now", kind: "primary", fn: async () => { await exportRekordboxNow(); return false; } }]);
}

// ------------------------------------------------ DJ Crate

const INCLUDE_LABELS = [["links", "Links (so they can download the songs)"], ["notes", "Your notes"], ["mixes", "Mixes, with their notes"],
  ["samples", "Samples"], ["sets", "Sets"], ["artists", "Artists & scenes"]];
const gb = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1e6))} MB`);

async function djcratePane(pane, m) {
  const { sets } = await get("/api/sets");
  let everything = true;
  const chosenCrates = new Set(), chosenSets = new Set();
  const incl = Object.fromEntries(INCLUDE_LABELS.map(([k]) => [k, h("input", { type: "checkbox", class: "sel", checked: true })]));
  const music = h("input", { type: "checkbox", class: "sel", checked: true });
  const hid = hiddenTick(false, () => refreshSize());
  Object.values(incl).forEach((box) => box.addEventListener("change", () => refreshSize()));
  const size = h("span", { class: "muted small" });
  let sizeSeq = 0;
  const selection = () => (everything ? { crate_ids: null, set_ids: null } : { crate_ids: [...chosenCrates], set_ids: [...chosenSets] });
  const refreshSize = async () => {
    const mine = ++sizeSeq;
    size.textContent = "…";
    try {
      const includes = { ...Object.fromEntries(Object.entries(incl).map(([k, box]) => [k, box.checked])), hidden: hid.box.checked };
      const r = await post("/api/export/djcrate/size", { dest: "", ...selection(), includes });
      if (mine === sizeSeq) size.textContent = `+ ${gb(r.bytes)} · ${r.files} file${r.files === 1 ? "" : "s"}`;
    } catch { if (mine === sizeSeq) size.textContent = ""; }
  };
  const tick = (set, id) => {
    const box = h("input", { type: "checkbox", class: "sel" });
    box.addEventListener("change", () => { box.checked ? set.add(id) : set.delete(id); refreshSize(); });
    return box;
  };
  const list = h("div", { class: "list export-crates", hidden: true },
    h("div", { class: "muted small" }, "Crates"),
    flatCrates().map((c) => h("label", { class: "item", style: { cursor: "pointer" } }, tick(chosenCrates, c.id),
      h("span", { class: "grow" }, c.path), h("span", { class: "muted small" }, c.kind === "folder" ? "folder" : `${c.stats?.total ?? ""}`))),
    sets.length ? h("div", { class: "muted small", style: { marginTop: "6px" } }, "Sets") : null,
    sets.map((x) => h("label", { class: "item", style: { cursor: "pointer" } }, tick(chosenSets, x.id),
      h("span", { class: "grow" }, x.name), h("span", { class: "muted small" }, `${x.items}`))));
  const what = h("div", { class: "seg" },
    h("button", { class: "on", onclick: (e) => pick(true, e) }, "Everything"),
    h("button", { onclick: (e) => pick(false, e) }, "Choose crates and sets…"));
  function pick(all, e) {
    everything = all;
    what.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === e.target));
    list.hidden = all;
    refreshSize();
  }
  fill(pane,
    h("p", {}, "A file another DJ Crate can open, on this Mac or another: to share crates with someone, or to move your whole library to a new Mac. ",
      "Opening it asks whether to make a new library or add to the open one, and shows anything you both have before changing a thing."),
    h("div", { class: "field" }, h("label", {}, "What to export"), what),
    list,
    h("div", { class: "field" }, h("label", {}, "Also include"),
      INCLUDE_LABELS.map(([k, label]) => h("label", { class: "row gap", style: { cursor: "pointer" } }, incl[k], label)), hid.row),
    h("label", { class: "row gap", style: { cursor: "pointer" } }, music, "Include the music files ", size),
    h("p", { class: "muted small" }, "Never included: your logins, Spotify Client ID, cookies or settings."));
  refreshSize();
  m.setButtons([{ label: "Close" }, {
    label: "Export now", kind: "primary", fn: async () => {
      if (!everything && !chosenCrates.size && !chosenSets.size) { toast("Tick at least one crate or set, or choose Everything.", { type: "warn" }); return false; }
      const dest = await native.pickFolder("Folder to save the DJ Crate file in:");
      if (!dest) return false;
      const includes = { ...Object.fromEntries(Object.entries(incl).map(([k, box]) => [k, box.checked])), hidden: hid.box.checked };
      await post("/api/export/djcrate", { dest, ...selection(), includes, music: music.checked });
      toast(music.checked ? "Saving the DJ Crate file (with the music, this takes a moment)…" : "Saving the DJ Crate file…", { timeout: 4000 });
      emit("export-started");
    },
  }]);
}

// ------------------------------------------------ Logic Pro

async function logicPane(pane, m) {
  const s = await get("/api/settings");
  let everything = true;
  const chosen = new Set();
  const crates = flatCrates();
  const artistsBox = h("input", { type: "checkbox", class: "sel", checked: true });
  const scenesBox = h("input", { type: "checkbox", class: "sel", checked: true });
  const aiff = h("input", { type: "checkbox", class: "sel", checked: localStorage.getItem("djc.export.aiff") === "1" });
  aiff.addEventListener("change", () => localStorage.setItem("djc.export.aiff", aiff.checked ? "1" : "0"));
  const hidLogic = hiddenTick(false);
  const list = h("div", { class: "list export-crates", hidden: true }, crates.map((c) => {
    const box = h("input", { type: "checkbox", class: "sel" });
    box.addEventListener("change", () => { box.checked ? chosen.add(c.id) : chosen.delete(c.id); });
    return h("label", { class: "item", style: { cursor: "pointer" } }, box,
      h("span", { class: "grow" }, c.path), h("span", { class: "muted small" }, c.kind === "folder" ? "folder" : `${c.stats?.total ?? ""}`));
  }));
  const what = h("div", { class: "seg" },
    h("button", { class: "on", onclick: (e) => pick(true, e) }, "Everything"),
    h("button", { onclick: (e) => pick(false, e) }, "Choose crates…"));
  function pick(all, e) {
    everything = all;
    what.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === e.target));
    list.hidden = all;
    artistsBox.checked = scenesBox.checked = all;   // with chosen crates, just those crates unless you tick these
  }
  fill(pane,
    h("p", {}, "Your songs as normal folders of real copies, ready to drag into a Logic project: ",
      h("code", {}, "Crates/"), ", ", h("code", {}, "Artists/"), " and ", h("code", {}, "Scenes/"),
      ". Nothing in your library changes, and exporting into the same folder again skips what's already there. Also good for handing music to a friend."),
    h("div", { class: "field" }, h("label", {}, "What to export"), what),
    list,
    h("label", { class: "row gap", style: { cursor: "pointer" } }, artistsBox, "Artists/ (a folder per artist)"),
    h("label", { class: "row gap", style: { cursor: "pointer" } }, scenesBox, "Scenes/ (a folder per scene)"),
    skipHiddenToggle(s.artists_skip_hidden),
    hidLogic.row,
    h("label", { class: "row gap", style: { cursor: "pointer" } }, aiff, "Convert the copies to AIFF (Logic's favourite; your library keeps its files)"));
  m.setButtons([{ label: "Close" }, {
    label: "Export now", kind: "primary", fn: async () => {
      if (!everything && !chosen.size) { toast("Tick at least one crate, or choose Everything.", { type: "warn" }); return false; }
      const dest = await native.pickFolder("Folder to export into:");
      if (!dest) return false;
      await post("/api/export/logic", { dest, crate_ids: everything ? null : [...chosen], artists: artistsBox.checked, scenes: scenesBox.checked, aiff: aiff.checked, include_hidden: hidLogic.box.checked });
      toast(aiff.checked ? "Exporting (converting to AIFF takes a little longer)…" : "Exporting…", { timeout: 4000 });
      emit("export-started");
    },
  }]);
}
