// Boards: song boards (every song's mixes and samples, cutting.js) and sets (sets.js) in one tab.
// It shows one of the two screens under the Songs | Sets switch; the other waits in its hidden view.

import { mountCutting, showCutting } from "./cutting.js";
import { mountSets, showSets } from "./sets.js";
import { emit, on } from "./store.js";
import { h } from "./ui.js";

const MODES = {
  songs: { label: "Songs", about: "Every song has a board: how it mixes into other songs, and what it samples." },
  sets: { label: "Sets", about: "" },
};
let mode = localStorage.getItem("djc.boards.mode") === "sets" ? "sets" : "songs";
const root = () => document.getElementById("view-boards");

function build() {
  const seg = h("div", { class: "seg boards-seg" }, Object.entries(MODES).map(([key, m]) =>
    h("button", { dataset: { mode: key }, onclick: () => setMode(key) }, m.label)));
  root().replaceChildren(
    h("div", { class: "boards-bar" }, seg, h("span", { class: "boards-about muted" }), h("a", { href: "#", class: "boards-other" })),
    h("div", { class: "boards-host" }));
  root().querySelector(".boards-other").addEventListener("click", (e) => { e.preventDefault(); setMode(mode === "songs" ? "sets" : "songs"); });
}

function renderBar() {
  root().querySelectorAll(".boards-seg button").forEach((b) => b.classList.toggle("on", b.dataset.mode === mode));
  root().querySelector(".boards-about").textContent = MODES[mode].about;
  // From Songs, say plainly that sets are here too (and the other way round).
  root().querySelector(".boards-other").textContent = mode === "songs" ? "Planning a set? Open Sets →" : "← Back to song boards";
}

function setMode(m) {
  mode = m;
  localStorage.setItem("djc.boards.mode", m);
  showBoards();
}

// "Open its song board" from a set, or a linked sample on a song card: Boards → Songs on that song.
on("boards-mode", (m) => {
  mode = m;
  localStorage.setItem("djc.boards.mode", m);
  if (root()?.classList.contains("active")) showBoards();
  else emit("show-tab", "boards");
});

export async function showBoards() {
  if (!root().querySelector(".boards-host")) build();
  renderBar();
  const slot = root().querySelector(".boards-host");
  if (mode === "songs") {
    mountSets(null);
    mountCutting(slot);
    await showCutting();
  } else {
    mountCutting(null);
    mountSets(slot);
    await showSets();
  }
}

