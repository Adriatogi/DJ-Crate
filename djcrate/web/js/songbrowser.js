// The song list on the left of Boards (song boards and sets): pick where to look (All Songs, songs
// with mixes, a crate or folder, a scene), search, then click, double-click or drag a song onto the board.

import { get } from "./api.js";
import { store } from "./store.js";
import { fill, fmtMs, h } from "./ui.js";

export const DRAG_TYPE = "application/x-djcrate-song";   // the song's id, for drops on a board
const SHOWN = 400;   // rows at most; search narrows it down

const sourceKey = "djc.browse.source";

// opts: onOpen(track) on click, onAdd(track) on double-click, activeId() for the highlighted song,
//       emptyMixes: what to say when no song has mixes yet.
export function songBrowser(opts) {
  let source = localStorage.getItem(sourceKey) || "smart:all";
  let seq = 0;
  const openFolders = new Set(JSON.parse(localStorage.getItem("djc.browse.open") || "[]"));
  const search = h("input", { type: "search", placeholder: "Search songs…" });
  const sources = h("div", { class: "browse-sources" });
  const title = h("div", { class: "browse-title" });
  const songs = h("div", { class: "browse-songs" });
  const el = h("aside", { class: "song-browser" }, h("div", { class: "browse-head" }, search), sources, title, songs);
  let scenes = [], scenesFailed = false;
  let timer = null;
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(loadSongs, 200); });

  const pick = (key) => {
    source = key;
    localStorage.setItem(sourceKey, key);
    renderSources();
    loadSongs();
  };

  function row(key, icon, name, count = null, depth = 0, extra = null) {
    return h("div", {
      class: `nav-item browse-src${source === key ? " active" : ""}`, style: { paddingLeft: `${8 + depth * 14}px` },
      onclick: () => pick(key),
    }, extra, h("span", { class: "icon" }, icon), h("span", { class: "name" }, name), count != null ? h("span", { class: "count" }, count) : null);
  }

  function crateRows(nodes, depth) {
    const out = [];
    for (const c of nodes) {
      const folder = c.kind === "folder";
      const open = openFolders.has(c.id);
      const caret = folder ? h("span", {
        class: "caret", onclick: (e) => {
          e.stopPropagation();
          open ? openFolders.delete(c.id) : openFolders.add(c.id);
          localStorage.setItem("djc.browse.open", JSON.stringify([...openFolders]));
          renderSources();
        },
      }, open ? "▼" : "▶") : h("span", { class: "caret" });
      out.push(row(`crate:${c.id}`, folder ? (open ? "📂" : "📁") : "♪", c.name, c.stats?.total ?? null, depth, caret));
      if (folder && open) out.push(...crateRows(c.children || [], depth + 1));
    }
    return out;
  }

  function renderSources() {
    const all = store.sidebar?.smart?.find((s) => s.key === "smart:all");
    const tree = store.sidebar?.tree || [];
    fill(sources,
      row("smart:all", "♫", "All Songs", all?.count ?? null),
      row("mixes", "◇", "Has mixes"),
      tree.length ? h("div", { class: "browse-group" }, "Crates") : null,
      crateRows(tree, 0),
      h("div", { class: "browse-group" }, "Scenes"),
      scenes.length ? scenes.map((s) => row(`scene:${s.id}`, "◎", s.name))
        : h("div", { class: "muted small browse-empty" }, scenesFailed
          ? "Couldn't load your scenes. Quit and reopen DJ Crate."
          : "No scenes yet. Make them in the Artists tab (Bay Area, Houston…)."));
  }

  function sourceName() {
    if (source === "smart:all") return "All Songs";
    if (source === "mixes") return "Has mixes";
    if (source.startsWith("scene:")) return scenes.find((s) => `scene:${s.id}` === source)?.name || "Scene";
    const find = (nodes) => { for (const c of nodes) { if (`crate:${c.id}` === source) return c; const k = find(c.children || []); if (k) return k; } return null; };
    return find(store.sidebar?.tree || [])?.name || "Crate";
  }

  async function loadSongs() {
    const mine = ++seq;
    const q = search.value.trim();
    let list;
    try {
      list = source === "mixes"
        ? (await get(`/api/cutting/songs?q=${encodeURIComponent(q)}&connected=1`)).songs
        : (await get(`/api/tracks?view=${encodeURIComponent(source)}&q=${encodeURIComponent(q)}`)).tracks;
    } catch (e) {
      if (mine !== seq) return;
      if (source !== "smart:all" && e.status === 404) return pick("smart:all");   // that crate or scene is gone
      fill(songs, h("div", { class: "muted small browse-empty" }, e.message));
      return;
    }
    if (mine !== seq) return;   // a newer search or source won
    title.textContent = `${sourceName()} · ${list.length} song${list.length === 1 ? "" : "s"}`;
    if (!list.length) {
      fill(songs, h("div", { class: "muted small browse-empty" },
        q ? `No songs match “${q}” here.` : source === "mixes" ? opts.emptyMixes || "No mixes yet." : "No songs here."));
      return;
    }
    const active = opts.activeId?.();
    fill(songs, list.slice(0, SHOWN).map((t) => h("div", {
      class: `nav-item browse-song${t.id === active ? " active" : ""}`, draggable: "true",
      title: opts.hint || "",
      onclick: (e) => opts.onOpen?.(t, e.currentTarget),
      ondblclick: (e) => { e.preventDefault(); opts.onAdd?.(t); },
      ondragstart: (e) => { e.dataTransfer.setData(DRAG_TYPE, String(t.id)); e.dataTransfer.effectAllowed = "copy"; },
    },
      t.cover_url ? h("img", { class: "cover", src: t.cover_url, alt: "" }) : h("div", { class: "cover placeholder" }, "♪"),
      h("div", { class: "name" },
        h("div", { class: "name" }, t.title),
        h("div", { class: "stats" }, [t.artists, t.mixes ? `${t.mixes} mix${t.mixes === 1 ? "" : "es"}` : null,
          (t.file_duration_ms ?? t.duration_ms) ? fmtMs(t.file_duration_ms ?? t.duration_ms) : null].filter(Boolean).join(" · "))))),
    list.length > SHOWN ? h("div", { class: "muted small browse-empty" }, `Showing ${SHOWN} of ${list.length}. Search to narrow it down.`) : null);
  }

  async function refresh() {
    if (!store.sidebar) { try { store.sidebar = await get("/api/sidebar"); } catch { /* shown below */ } }
    try { scenes = (await get("/api/scenes")).scenes; scenesFailed = false; } catch { scenes = []; scenesFailed = true; }
    renderSources();
    await loadSongs();
  }

  return { el, refresh, reload: loadSongs };
}
