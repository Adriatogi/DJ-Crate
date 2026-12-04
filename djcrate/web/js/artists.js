// Artists tab: every artist DJ Crate knows (features count), Scenes of artists, and linking songs
// that have no artist yet. An artist or scene opens in the normal song list (view "artist:<id>" /
// "scene:<id>"), with a header from here on top.

import { del, get, native, patch, post, put } from "./api.js";
import { emit, store } from "./store.js";
import { confirmDialog, debounce, errorToast, fill, h, menu, modal, promptDialog, toast } from "./ui.js";

const state = { q: "", sort: "name", data: null, selected: null, showHidden: false };
const ARTIST_DRAG = "application/x-djcrate-artist";
let extrasBusy = false;
let extrasAt = 0;
store.viewNames = store.viewNames || {};

const initials = (name) => (name || "?").split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
const avatar = (a, size = 44) => a.image_url
  ? h("img", { class: "artist-pic", src: a.image_url, alt: "", style: { width: `${size}px`, height: `${size}px` } })
  : h("div", { class: "artist-pic placeholder", style: { width: `${size}px`, height: `${size}px` } }, initials(a.name));

// The Artists tab borrows the Crates song pane (song list, player, song card): it's moved in here
// while you look at an artist or scene, and back when you leave, so everything works the same.
function mountSongPane(into) {
  const pane = document.getElementById("main-pane");
  const detail = document.getElementById("detail");
  if (pane.parentNode !== into) into.append(pane, detail);
}

export function returnSongPane() {
  const crates = document.getElementById("view-crates");
  const pane = document.getElementById("main-pane");
  if (pane.parentNode !== crates) document.getElementById("sidebar").after(pane, document.getElementById("detail"));
}

export function openArtist(a) {
  store.viewNames[`artist:${a.id}`] = a.name;
  state.selected = `artist:${a.id}`;
  if (!document.getElementById("view-artists").classList.contains("active")) { emit("show-tab", "artists"); return; }
  showSelected();
  renderList();
}

export function openScene(s) {
  store.viewNames[`scene:${s.id}`] = s.name;
  state.selected = `scene:${s.id}`;
  if (!document.getElementById("view-artists").classList.contains("active")) { emit("show-tab", "artists"); return; }
  showSelected();
  renderList();
}

// With a scene open on the right, its song list is a drop target too: drop an artist there to add them.
let paneDropReady = false;
function readyPaneDrop() {
  if (paneDropReady) return;
  const pane = document.getElementById("main-pane");
  if (!pane) return;
  paneDropReady = true;
  const sceneOpen = () => document.getElementById("view-artists")?.classList.contains("active") && store.view.startsWith("scene:");
  pane.addEventListener("dragover", (e) => {
    if (!sceneOpen() || !e.dataTransfer.types.includes(ARTIST_DRAG)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
    pane.classList.add("scene-drop");
  });
  pane.addEventListener("dragleave", (e) => { if (!pane.contains(e.relatedTarget)) pane.classList.remove("scene-drop"); });
  pane.addEventListener("drop", async (e) => {
    pane.classList.remove("scene-drop");
    if (!sceneOpen()) return;
    const id = Number(e.dataTransfer.getData(ARTIST_DRAG));
    if (!id) return;
    e.preventDefault();
    const sceneId = Number(store.view.split(":")[1]);
    const scene = state.data?.scenes.find((x) => x.id === sceneId);
    const a = state.data?.artists.find((x) => x.id === id);
    if (a?.scenes.some((x) => x.id === sceneId)) { toast(`${a.name} is already in ${scene?.name || "this scene"}.`); return; }
    await setMember(sceneId, id, true);
    toast(`Added ${a?.name || "the artist"} to ${scene?.name || "the scene"}.`, { type: "success" });
    await loadList();
    renderArtistHead();
    emit("refresh-tracks");
  });
}

function showSelected() {
  const slot = document.getElementById("artists-main");
  if (!slot) return;
  if (!state.selected) {
    returnSongPane();
    slot.replaceChildren(h("div", { class: "empty" }, h("div", {},
      h("h3", {}, "Pick an artist"), h("p", { class: "muted" }, "All of their songs, from your whole library, show up here."))));
    return;
  }
  // Only the "Pick an artist" placeholder goes: clearing the slot would also detach the song pane
  // (then it can't be found by id anymore) when switching from one artist to another.
  slot.querySelector(":scope > .empty")?.remove();
  mountSongPane(slot);
  readyPaneDrop();
  emit("select-view", state.selected);
}

// ---------------------------------------------------------------- the tab

// While the tab is open and pictures are still coming in, refresh the list now and then.
let picturesTimer = null;
function watchPictures() {
  clearInterval(picturesTimer);
  picturesTimer = setInterval(() => {
    const open = document.getElementById("view-artists")?.classList.contains("active");
    if (!open || !state.data?.pictures?.waiting) { clearInterval(picturesTimer); picturesTimer = null; return; }
    loadList();
  }, 30000);
}

export async function showArtists() {
  const root = document.getElementById("view-artists");
  if (!root.querySelector(".artists-side")) {
    root.replaceChildren(h("aside", { class: "artists-side" }), h("section", { id: "artists-main", class: "artists-main" }));
  }
  await loadList();
  showSelected();
  watchPictures();
  // A small, gentle round each visit (at most every 2 minutes): exact artists and pictures fill in over time.
  if (store.status?.spotify?.connected && !extrasBusy && Date.now() - extrasAt > 120000) {
    extrasBusy = true;
    extrasAt = Date.now();
    // Songs imported before artists existed: get their exact artists from Spotify, then pictures.
    const fail = (e) => toast(`Couldn't get artist info from Spotify: ${e.message}`, { type: "error", timeout: 8000 });
    renderList();
    post("/api/artists/sync_spotify").catch(fail).finally(() => { extrasBusy = false; loadList(); });
  }
}

async function loadList() {
  try {
    const p = new URLSearchParams({ q: state.q, sort: state.sort });
    state.data = await get(`/api/artists?${p}`);
  } catch (e) { errorToast(e); return; }
  renderList();
}

function renderList() {
  const side = document.querySelector("#view-artists .artists-side");
  const d = state.data;
  if (!side || !d) return;
  const search = h("input", { type: "search", placeholder: "Search artists…", value: state.q });
  search.addEventListener("input", debounce(() => { state.q = search.value; loadList().then(() => {
    const el = document.querySelector("#view-artists .artists-side input[type=search]");
    if (el) { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }
  }); }, 200));
  const sort = h("select", {},
    h("option", { value: "name", selected: state.sort === "name" }, "A–Z"),
    h("option", { value: "songs", selected: state.sort === "songs" }, "Most songs"));
  sort.addEventListener("change", () => { state.sort = sort.value; loadList(); });

  // Scenes: their own section, like crates in the Crates tab. Drop an artist on one to add them.
  const sceneRow = (s) => {
    const el = h("div", { class: `nav-item scene-item${state.selected === `scene:${s.id}` ? " active" : ""}`, onclick: () => openScene(s),
      title: "Open this scene's songs. Drag an artist here to add them." },
    h("span", { class: "icon" }, "◎"), h("span", { class: "name" }, s.name), h("span", { class: "count" }, s.artists),
    h("button", { class: "icon-btn small more", title: "Scene options", onclick: (e) => { e.stopPropagation(); sceneMenu(e.currentTarget, s); } }, "⋯"));
    el.addEventListener("dragover", (e) => {
      if (!e.dataTransfer.types.includes(ARTIST_DRAG)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      el.classList.add("drop-target");
    });
    el.addEventListener("dragleave", () => el.classList.remove("drop-target"));
    el.addEventListener("drop", async (e) => {
      el.classList.remove("drop-target");
      const id = Number(e.dataTransfer.getData(ARTIST_DRAG));
      if (!id) return;
      e.preventDefault();
      const a = d.artists.find((x) => x.id === id);
      if (a?.scenes.some((x) => x.id === s.id)) { toast(`${a.name} is already in ${s.name}.`); return; }
      await setMember(s.id, id, true);
      toast(`Added ${a?.name || "the artist"} to ${s.name}.`, { type: "success" });
      await loadList();
      if (state.selected === `scene:${s.id}` || state.selected === `artist:${id}`) { renderArtistHead(); emit("refresh-tracks"); }
    });
    return el;
  };
  const scenesSection = [
    h("div", { class: "side-title" }, h("span", {}, "Scenes"),
      h("button", { class: "icon-btn small", title: "New scene (a group of artists, e.g. Bay Area)", onclick: newScene }, "+")),
    h("div", { class: "artist-list" }, d.scenes.length ? d.scenes.map(sceneRow)
      : h("p", { class: "muted small side-pad", style: { margin: "2px 0 6px" } }, "Group artists, e.g. Bay Area or Houston. Click + to make one, then drag artists onto it.")),
  ];

  const row = (a) => {
    const el = h("div", {
      class: `nav-item artist-item${state.selected === `artist:${a.id}` ? " active" : ""}${a.hidden ? " dim" : ""}`, onclick: () => openArtist(a),
      draggable: "true", title: d.scenes.length ? "Drag onto a scene to add" : "",
    }, avatar(a, 26), h("span", { class: "name" }, a.name), h("span", { class: "count" }, a.songs));
    el.addEventListener("dragstart", (e) => {
      e.dataTransfer.setData(ARTIST_DRAG, String(a.id));
      e.dataTransfer.effectAllowed = "copy";
    });
    return el;
  };
  // Artists below "Min. songs" go to the Hidden section.
  const shown = d.artists.filter((a) => !a.hidden);
  const hidden = d.artists.filter((a) => a.hidden);
  const items = shown.map(row);

  const least = h("input", { type: "number", min: "1", value: String(d.min_songs || 1), class: "min-songs",
    title: "Artists with fewer songs are hidden here and get no Rekordbox playlist" });
  least.addEventListener("change", async () => {
    const n = Number(least.value);
    if (!Number.isInteger(n) || n < 1) { least.value = String(d.min_songs || 1); return; }
    try { await patch("/api/artists/settings", { min_songs: n }); loadList(); } catch (e) { errorToast(e); }
  });
  const hiddenSection = hidden.length ? h("div", { class: "hidden-artists" },
    h("button", { class: "side-title hidden-toggle", onclick: () => { state.showHidden = !state.showHidden; renderList(); } },
      h("span", {}, `${state.showHidden ? "▾" : "▸"} Hidden · ${hidden.length}`),
      h("span", { class: "muted small", style: { textTransform: "none", letterSpacing: 0, fontWeight: 400 } },
        `fewer than ${d.min_songs} song${d.min_songs === 1 ? "" : "s"}`)),
    state.showHidden ? h("div", { class: "artist-list" }, hidden.map(row),
      h("p", { class: "muted small side-pad" }, d.skip_hidden
        ? "Hidden artists aren't exported (no Rekordbox playlist, no Artists/ folder). Their songs still go out in crates, sets and scenes."
        : "Hidden artists are still exported (“Don't export hidden artists” is off).")) : null) : null;

  fill(side,   // fill() skips the empty slots (null) instead of writing "null"
    h("div", { class: "side-actions" }, search, h("div", { class: "row gap" }, sort,
      h("button", { class: "btn small grow", title: "Copy the whole library into folders: Crates/, Artists/ and Scenes/", onclick: exportLibrary }, "Export as folders…")),
      h("label", { class: "row gap small", title: "Artists with fewer songs are hidden here" },
        "Min. songs", least, h("span", { class: "muted" }, "per artist")),
      skipHiddenToggle(d.skip_hidden, () => loadList())),
    d.no_artist ? h("div", { class: "artist-list" }, h("button", { class: "nav-item", title: "Songs not linked to an artist yet", onclick: () => { emit("show-tab", "crates"); emit("select-view", "smart:no_artist"); } },
      h("span", { class: "icon" }, "?"), h("span", { class: "name" }, "No Artist"), h("span", { class: "count" }, d.no_artist))) : null,
    picturesLine(d.pictures),
    ...scenesSection,
    h("div", { class: "side-title" }, h("span", {}, `Artists · ${shown.length}`)),
    h("div", { class: "artist-list" }, items.length ? items
      : h("p", { class: "muted small side-pad" }, state.q ? "No artist matches."
        : hidden.length ? `Every artist has fewer than ${d.min_songs} songs. Lower “Min. songs” or open Hidden.` : "No artists yet.")),
    hiddenSection);
}

// "Don't export hidden artists": one setting for Rekordbox playlists and Export as folders (also in Settings).
export function skipHiddenToggle(on, after) {
  const box = h("input", { type: "checkbox", class: "sel", checked: !!on });
  box.addEventListener("change", async () => {
    try { await patch("/api/artists/settings", { skip_hidden: box.checked }); after && after(); }
    catch (e) { errorToast(e); box.checked = !box.checked; }
  });
  return h("label", { class: "row gap small", style: { cursor: "pointer" },
    title: "Artists below Min. songs get no Rekordbox playlist and no Artists/ folder when you export. Their songs still go out in crates, sets and scenes." },
  box, "Don't export hidden artists");
}

// One line under the search box: how pictures from Spotify are coming along, and why if they aren't.
function picturesLine(p) {
  if (!p) return null;
  let text;
  if (!p.connected) text = "Log in to Spotify (Settings) to get artist pictures.";
  else if (p.paused_until) text = `Pictures paused: Spotify asked DJ Crate to slow down. It tries again after ${new Date(p.paused_until * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}.`;
  else if (p.refused) text = "Spotify doesn't give this app artist pictures, so they stay as initials.";
  else if (extrasBusy) text = "Getting exact artists from your Spotify playlists…";
  else if (p.waiting) text = `${p.with_picture} of ${p.with_picture + p.waiting} pictures so far. One comes in every ${p.every_s} seconds while DJ Crate is open, so Spotify doesn't rate-limit you.`;
  else if (state.data?.guessed_spotify) text = "Some artists are still guessed from names. They're matched exactly each time you open Artists, a few playlists at a time.";
  else return null;
  return h("p", { class: "muted small side-pad", style: { margin: 0 } }, text);
}

async function newScene() {
  const name = await promptDialog("New scene", { label: "A group of artists, e.g. Bay Area or Houston", placeholder: "Scene name", ok: "Create" });
  if (!name) return;
  try {
    await post("/api/scenes", { name });
    await loadList();
    toast(`Made “${name}”. Drag artists onto it to add them.`, { type: "success", timeout: 6000 });
  } catch (e) { errorToast(e); }
}

function sceneMenu(anchor, s) {
  menu(anchor, [
    { label: "Show its songs", fn: () => openScene(s) },
    { label: "Rename…", fn: async () => {
      const name = await promptDialog("Rename scene", { value: s.name, ok: "Rename" });
      if (name) { try { await patch(`/api/scenes/${s.id}`, { name }); loadList(); renderArtistHead(); } catch (e) { errorToast(e); } }
    } },
    "-",
    { label: "Delete scene…", danger: true, fn: async () => {
      if (!(await confirmDialog(`Delete “${s.name}”?`, "Only the scene goes. Its artists and songs stay.", { ok: "Delete", danger: true }))) return;
      try {
        await del(`/api/scenes/${s.id}`);
        if (state.selected === `scene:${s.id}`) state.selected = null;
        await loadList();
        showSelected();
      } catch (e) { errorToast(e); }
    } },
  ]);
}

const setMember = (sceneId, artistId, member) => post(`/api/scenes/${sceneId}/artists`, { artist_id: artistId, member }).catch(errorToast);

async function exportLibrary() {
  const dest = await native.pickFolder("Folder to export the library into:");
  if (!dest) return;
  try {
    await post("/api/export_library", { dest });
    toast("Exporting the library: Crates/, Artists/, Scenes/…", { timeout: 4000 });
    emit("export-started");
  } catch (e) { errorToast(e); }
}

// ---------------------------------------------------------------- header on an artist's / scene's song list

export async function renderArtistHead() {
  const el = document.getElementById("artist-head");
  if (!el) return;
  const v = store.view;
  if (!v.startsWith("artist:") && !v.startsWith("scene:")) { el.hidden = true; el.replaceChildren(); return; }
  el.hidden = false;
  const [kind, ident] = v.split(":");
  const id = Number(ident);
  const stale = () => store.view !== v;   // you moved on while this was loading
  try {
    if (kind === "artist") {
      const a = await get(`/api/artists/${id}`);
      const all = (await get("/api/artists")).scenes;
      if (stale()) return;
      store.viewNames[v] = a.name;
      emit("view-name", a.name);
      const mine = new Set(a.scenes.map((s) => s.id));
      el.replaceChildren(h("div", { class: "artist-head" },
        avatar(a, 56),
        h("div", { class: "grow" },
          h("div", { class: "row gap wrap" },
            a.scenes.map((s) => h("span", { class: "chip scene" }, h("button", { class: "chip-name", onclick: () => openScene(s) }, s.name),
              h("button", { class: "chip-more", title: `Remove from ${s.name}`, onclick: () => setMember(s.id, id, false).then(() => { renderArtistHead(); loadList(); }) }, "✕"))),
            h("button", { class: "chip add", onclick: (e) => menu(e.currentTarget, [
              ...all.filter((s) => !mine.has(s.id)).map((s) => ({ label: s.name, fn: () => setMember(s.id, id, true).then(() => { renderArtistHead(); loadList(); }) })),
              ...(all.length > mine.size ? ["-"] : []),
              { label: "New scene…", fn: async () => {
                const name = await promptDialog("New scene", { placeholder: "Scene name", ok: "Create" });
                if (name) { try { const r = await post("/api/scenes", { name }); await setMember(r.id, id, true); renderArtistHead(); loadList(); } catch (err) { errorToast(err); } }
              } }]) }, "+ Scene")),
          a.crates.length ? h("div", { class: "muted small", style: { marginTop: "4px" } }, "In ",
            a.crates.map((c, i) => [i ? ", " : "", h("a", { href: "#", onclick: (e) => { e.preventDefault(); emit("select-view", `crate:${c.id}`); } }, c.name)])) : null),
        h("div", { class: "row gap" },
          a.on_spotify
            ? h("button", { class: "btn small", onclick: () => post("/api/open_url", { url: a.spotify_url }) }, "Open in Spotify")
            : h("button", { class: "btn small", title: "Connect this artist to Spotify (brings their picture)", onclick: () => findOnSpotify(a) }, "Find on Spotify"),
          h("button", { class: "btn small", onclick: (e) => artistMenu(e.currentTarget, a) }, "⋯"))));
    } else {
      const d = await get(`/api/artists?scene=${id}`);
      if (stale()) return;
      const s = d.scenes.find((x) => x.id === id);
      if (!s) { state.selected = null; showSelected(); return; }
      store.viewNames[v] = s.name;
      emit("view-name", s.name);
      el.replaceChildren(h("div", { class: "artist-head" },
        h("div", { class: "grow" },
          h("div", { class: "muted small" }, `Scene · ${d.artists.length} artist${d.artists.length === 1 ? "" : "s"}`),
          h("div", { class: "row gap wrap", style: { marginTop: "4px" } }, d.artists.map((a) => h("button", { class: "chip", onclick: () => openArtist(a) }, a.name)))),
        h("div", { class: "row gap" }, h("button", { class: "btn small", onclick: (e) => sceneMenu(e.currentTarget, s) }, "⋯"))));
    }
  } catch (e) {
    if (e.status === 404) { state.selected = null; showSelected(); loadList(); return; }
    errorToast(e);
  }
}

function artistMenu(anchor, a) {
  menu(anchor, [
    { label: "Rename…", fn: async () => {
      const name = await promptDialog("Rename artist", { value: a.name, ok: "Rename",
        label: "Only in DJ Crate. The songs' own artist text (and their tags) stay the same." });
      if (name) { try { await patch(`/api/artists/${a.id}`, { name }); renderArtistHead(); loadList(); } catch (e) { errorToast(e); } }
    } },
    { label: "Merge with another artist…", fn: () => mergeDialog(a) },
  ], { align: "right" });
}

async function mergeDialog(a) {
  const { artists } = await get("/api/artists");
  const others = artists.filter((x) => x.id !== a.id);
  const sel = h("select", {}, others.map((x) => h("option", { value: x.id }, `${x.name} (${x.songs})`)));
  modal({
    title: `Merge “${a.name}”`,
    body: h("div", {}, h("p", {}, "Same person under two names? Pick the other one: all songs and scenes go there, and this one disappears."), sel,
      h("p", { class: "muted small" }, "Only in DJ Crate. The songs' own artist text and tags don't change.")),
    buttons: [{ label: "Cancel" }, { label: "Merge", kind: "primary", fn: async () => {
      const r = await patch(`/api/artists/${a.id}`, { merge_into: Number(sel.value) });
      openArtist(r.artist);
    } }],
  });
}

async function findOnSpotify(a) {
  const input = h("input", { value: a.name, style: { width: "100%" } });
  const list = h("div", { class: "spotify-results" });
  const search = async () => {
    list.replaceChildren(h("p", { class: "muted small" }, "Searching…"));
    try {
      const { results } = await get(`/api/artists/${a.id}/spotify_search?q=${encodeURIComponent(input.value)}`);
      list.replaceChildren(...(results.length ? results.map((r) => h("button", { class: "artist-card", onclick: async () => {
        try { await post(`/api/artists/${a.id}/spotify`, r); m.close(); renderArtistHead(); loadList(); }
        catch (e) { errorToast(e); }
      } }, avatar(r, 36), h("div", { class: "artist-info" }, h("div", { class: "artist-name" }, r.name),
        h("div", { class: "muted small" }, (r.genres || []).join(", "))))) : [h("p", { class: "muted small" }, "No artists found.")]));
    } catch (e) { list.replaceChildren(); errorToast(e); }
  };
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
  const m = modal({ title: "Find on Spotify", body: h("div", {}, input, h("p", { class: "muted small" }, "Pick the right one. It connects this artist and brings their picture."), list),
    buttons: [{ label: "Close" }] });
  search();
}

// ---------------------------------------------------------------- No Artist: link a song

export async function linkArtistsDialog(t) {
  let sug;
  try { sug = await get(`/api/tracks/${t.id}/artist_suggestions`); } catch (e) { errorToast(e); return; }
  const { artists } = await get("/api/artists");
  const rows = [];
  const body = h("div", { class: "link-artists" });
  const addRow = (name, matches) => {
    const sel = h("select", {},
      matches.map((m) => h("option", { value: `id:${m.id}` }, `${m.name} (${m.songs} songs)`)),
      name ? h("option", { value: `new:${name}`, selected: !matches.length }, `New artist: ${name}`) : null,
      h("option", { value: "" }, "— skip —"),
      artists.filter((a) => !matches.some((m) => m.id === a.id)).map((a) => h("option", { value: `id:${a.id}` }, a.name)));
    rows.push(sel);
    render();
  };
  let wholeNote = null;
  const render = () => fill(body,
    wholeNote ? h("p", { class: "muted small" }, wholeNote) : null,
    h("p", { class: "muted small" }, `Artist text on the song: “${sug.artists_text || "(none)"}”. The first one is the main artist.`),
    ...rows.map((sel, i) => h("div", { class: "row gap" }, h("span", { class: "muted small", style: { width: "56px" } }, i ? "featuring" : "main"), sel)),
    h("button", { class: "btn small", onclick: () => addRow("", []) }, "+ Another artist"));
  if (sug.parts.length) sug.parts.forEach((p) => addRow(p.name, p.matches)); else addRow("", []);
  if (sug.whole) {   // "Chase & Status" is one act: offer the whole name as a single new artist
    const first = rows[0];
    first.prepend(h("option", { value: `new:${sug.whole}` }, `New artist: ${sug.whole} (one act)`));
    wholeNote = `If “${sug.whole}” is one act, pick “New artist: ${sug.whole}” on the first line and skip the rest.`;
    render();
  }
  modal({
    title: `Who's on “${t.title}”?`, body,
    buttons: [{ label: "Cancel" }, { label: "Link", kind: "primary", fn: async () => {
      const items = rows.map((s) => s.value).filter(Boolean).map((v) => v.startsWith("id:") ? { artist_id: Number(v.slice(3)) } : { name: v.slice(4) });
      if (!items.length) { toast("Pick at least one artist.", { type: "error" }); return false; }
      await put(`/api/tracks/${t.id}/artists`, { items });
      emit("refresh-tracks");
      emit("refresh-sidebar");
    } }],
  });
}

export async function linkAllSuggested() {
  try {
    const r = await post("/api/artists/link_suggested");
    toast(r.linked ? `Linked ${r.linked} song${r.linked === 1 ? "" : "s"}.${r.left ? ` ${r.left} still need you.` : ""}` : "Nothing could be linked automatically: these need you.", { timeout: 6000 });
    emit("refresh-tracks");
    emit("refresh-sidebar");
  } catch (e) { errorToast(e); }
}

export function noArtistToolbar() {
  const b = document.getElementById("btn-link-suggested");
  if (b) b.hidden = store.view !== "smart:no_artist" || !store.tracks.length;
}
