// Settings tab: Spotify, library, downloads/tools, backups, logs.

import { del, get, native, patch, post, put } from "./api.js";
import { openDocsAt } from "./docs.js";
import { skipHiddenToggle } from "./artists.js";
import { showOnboarding } from "./onboarding.js";
import { emit, store } from "./store.js";
import { confirmDialog, copyText, errorToast, fill, h, modal, toast, toolOutput, updateSteps } from "./ui.js";

const root = () => document.getElementById("view-settings");

export async function showSettings() {
  let s;
  try {
    s = await get("/api/settings");
  } catch (e) {
    root().replaceChildren(h("div", { class: "settings" }, h("p", {}, e.message)));
    return;
  }
  const sp = store.status?.spotify || {};
  const card = (title, ...children) => h("div", { class: "card" }, h("h3", {}, title), ...children);

  // ---- Spotify
  const cid = h("input", { value: s.spotify_client_id, placeholder: "Paste your Client ID", spellcheck: false });
  const saveCid = h("button", {
    class: "btn",
    onclick: async () => {
      try {
        await patch("/api/settings", { spotify_client_id: cid.value });
        toast("Client ID saved.", { type: "success" });
        emit("poll");
        setTimeout(showSettings, 300);
      } catch (e) { errorToast(e); }
    },
  }, "Save");
  const loginBtn = sp.connected
    ? h("button", {
      class: "btn", onclick: async () => {
        if (!(await confirmDialog("Log out of Spotify?", "Your crates, links and notes stay. You'll just need to log in again to import or re-sync.", { ok: "Log out" }))) return;
        await post("/api/spotify/logout");
        emit("spotify-logout");
        emit("poll");
        setTimeout(showSettings, 300);
      },
    }, "Log out")
    : h("button", {
      class: "btn spotify", disabled: !s.spotify_client_id,
      onclick: async () => { try { await post("/api/spotify/login"); toast("Finish logging in in your browser, then come back.", { timeout: 8000 }); emit("poll"); } catch (e) { errorToast(e); } },
    }, "Log in to Spotify");

  const spotifyCard = card("Spotify",
    h("p", {}, sp.connected ? "● Connected." : s.spotify_client_id ? "○ Not logged in." : "Not set up yet."),
    h("ol", {},
      h("li", {}, "Go to ", h("a", { href: "#", onclick: (e) => { e.preventDefault(); post("/api/open_url", { url: "https://developer.spotify.com/dashboard" }); } }, "developer.spotify.com/dashboard"),
        " and log in (your account needs Premium)."),
      h("li", {}, "Create app → any name (e.g. “DJ Crate”), tick ", h("b", {}, "Web API"), "."),
      h("li", {}, "Redirect URI: ", h("code", {}, s.redirect_uri), " ",
        h("button", { class: "btn small", onclick: async () => { await copyText(s.redirect_uri); toast("Copied."); } }, "Copy")),
      h("li", {}, "Open the app's Settings, copy the ", h("b", {}, "Client ID"), ", paste it here, Save, then Log in.")),
    h("div", { class: "line" }, cid, saveCid, loginBtn),
    h("p", { class: "muted small" }, "Your login is stored in the macOS Keychain, not in the library folder."),
    h("details", { class: "small" }, h("summary", {}, "Why do I need my own Spotify app?"),
      h("p", { class: "muted" }, "Spotify only lets a hobby app's creator approve about 25 people by hand, and opening an app to everyone is only offered to registered companies with a large user base. So each DJ makes their own free app: it's just for you, takes about 2 minutes, and your login never leaves your Mac."),
      h("p", { class: "muted" }, "DJ Crate only reads your playlists (names, artists, lengths, covers). It never changes anything in your Spotify account.")));

  // ---- Genius (sample lookup)
  const gConnected = !!store.status?.genius?.configured;
  const gToken = h("input", { placeholder: gConnected ? "Saved — paste a new one to replace it" : "Paste your access token", spellcheck: false });
  const saveToken = h("button", { class: "btn" }, "Save");
  saveToken.onclick = async () => {
    saveToken.disabled = true;
    try {
      await put("/api/genius/token", { token: gToken.value });
      toast("Genius connected.", { type: "success" });
      emit("poll");
      setTimeout(showSettings, 300);
    } catch (e) { errorToast(e); } finally { saveToken.disabled = false; }
  };
  const geniusCard = card("Genius (sample lookup)",
    h("p", {}, gConnected ? "● Connected." : "Not set up yet."),
    h("ol", {},
      h("li", {}, "Go to ", h("a", { href: "#", onclick: (e) => { e.preventDefault(); post("/api/open_url", { url: "https://genius.com/api-clients" }); } }, "genius.com/api-clients"),
        " and log in (a free Genius account is fine)."),
      h("li", {}, "New API Client → any name (e.g. “DJ Crate”), App Website URL ", h("code", {}, "http://127.0.0.1"), ", Save."),
      h("li", {}, "Click ", h("b", {}, "Generate Access Token"), ", copy it, paste it here and Save.")),
    h("div", { class: "line" }, gToken, saveToken,
      gConnected ? h("button", {
        class: "btn", onclick: async () => {
          try { await del("/api/genius/token"); emit("poll"); setTimeout(showSettings, 300); } catch (e) { errorToast(e); }
        },
      }, "Disconnect") : null),
    h("p", { class: "muted small" }, "Used by Find samples in Cutting: Genius lists what a song samples and what sampled it. WhoSampled has no public API, so its button just opens the website."),
    h("p", { class: "muted small" }, "Your token is stored in the macOS Keychain, not in the library folder."));

  // ---- Rekordbox
  const rbCard = rekordboxCard(card, store.status?.rekordbox || {});

  // ---- Clean versions
  const cv = store.status?.clean || {};
  const cvToggle = h("input", { type: "checkbox", class: "sel", checked: !!cv.on });
  cvToggle.addEventListener("change", async () => {
    try { await put("/api/clean/check", { on: cvToggle.checked }); emit("poll"); setTimeout(showSettings, 300); } catch (e) { errorToast(e); }
  });
  const cleanCard = card("Clean versions",
    h("p", {}, "YouTube Music lists many albums twice: once marked explicit and once not. DJ Crate checks which copy each song's YouTube link is. Clean copies get a grey ", h("b", {}, "Clean"), " label and show up in ", h("b", {}, "Clean Versions"), ". Nothing is changed for you: swap to the explicit (or clean) copy from the label or the song card."),
    h("label", { class: "row gap", style: { cursor: "pointer" } }, cvToggle, "Check songs' YouTube links on YouTube Music in the background"),
    cv.on ? h("p", {}, cv.paused_until
      ? "⏸ YouTube Music is busy or unreachable — trying again in a few minutes."
      : cv.pending
        ? `Checking… ${cv.checked} done, ${cv.pending} to go.`
        : `Checked ${cv.linked} song${cv.linked === 1 ? "" : "s"} with a YouTube link. ` +
          `${cv.flagged ? `${cv.flagged} clean version${cv.flagged === 1 ? "" : "s"} found.` : "No clean versions found."}` +
          (cv.songs > cv.linked ? ` ${cv.songs - cv.linked} song${cv.songs - cv.linked === 1 ? " doesn't" : "s don't"} have a link yet; they're checked once they get one.` : "")) : null,
    h("p", { class: "muted small" }, "Only official YouTube Music tracks can be checked. User uploads and music videos get no label (their song card offers the official explicit copy if there is one). Re-recorded “radio” lines can't be told apart by any check, so give a new song a listen anyway."));

  // ---- Library
  const libName = h("input", { value: s.library_name, style: { width: "260px" } });
  libName.addEventListener("change", async () => {
    try { await patch("/api/settings", { library_name: libName.value }); toast("Renamed.", { type: "success" }); emit("poll"); } catch (e) { errorToast(e); }
  });
  const askBox = h("input", { type: "checkbox", class: "sel", checked: s.ask_on_launch });
  askBox.addEventListener("change", () => post("/api/library/prefs", { ask_on_launch: askBox.checked }).catch(errorToast));
  const libraryCard = card("Library",
    h("p", {}, "One folder holds every MP3 plus DJ Crate's data (", h("code", {}, ".djcrate/"), "). Import this folder in Rekordbox. To move to a new Mac, copy this folder."),
    h("div", { class: "line" }, "Name: ", libName),
    h("div", { class: "line" }, h("code", {}, s.library_path)),
    h("div", { class: "line" },
      h("button", { class: "btn", onclick: () => post("/api/reveal", { target: "library" }) }, "Show in Finder"),
      h("button", {
        class: "btn", onclick: async () => {
          try { await post("/api/library/switch"); emit("show-tab", "crates"); emit("poll"); } catch (e) { errorToast(e); }
        },
      }, "Switch library…"),
      h("button", { class: "btn", onclick: () => emit("rescan") }, "Rescan for missing files"),
      h("button", { class: "btn", title: "Copy the whole library into folders: Crates/, Artists/ and Scenes/ (real copies, nothing kept in sync)", onclick: async () => {
        const dest = await native.pickFolder("Folder to export the library into:");
        if (!dest) return;
        try { await post("/api/export_library", { dest }); toast("Exporting the library…", { timeout: 4000 }); emit("export-started"); } catch (e) { errorToast(e); }
      } }, "Export library as folders…")),
    h("div", { class: "line" }, skipHiddenToggle(s.artists_skip_hidden),
      h("span", { class: "muted small" }, `(artists with fewer than ${s.artists_min_songs} song${s.artists_min_songs === 1 ? "" : "s"}, set in the Artists tab: no Rekordbox playlist, no Artists/ folder)`)),
    h("label", { class: "row gap", style: { cursor: "pointer", marginTop: "6px" } }, askBox, "Ask which library to open when DJ Crate starts"),
    h("p", { class: "muted small" }, "Each library has its own music, crates, notes and Spotify login — handy when several people share this Mac."));

  // ---- Downloads
  const browser = h("select", {}, s.cookie_browsers.map((b) => h("option", { value: b, selected: b === s.cookies_browser }, b ? b[0].toUpperCase() + b.slice(1) : "Off")));
  const cookieResult = h("div", { class: "cookie-result" });
  const testBtn = h("button", { class: "btn small", hidden: !s.cookies_browser }, "Test");
  // Reads the browser's YouTube cookies now. For Chrome-like browsers macOS asks for Keychain access once.
  const testCookies = async () => {
    testBtn.disabled = true;
    cookieResult.replaceChildren(h("span", { class: "muted small" }, "Reading cookies… if macOS asks for Keychain access, enter your password and choose Always Allow."));
    try {
      const r = await post("/api/cookies/test");
      fill(cookieResult,
        h("span", { class: "small", style: { color: r.ok ? "var(--green)" : "var(--red)" } }, r.ok ? "✓ " : "✗ ", r.message),
        r.output && !r.ok ? toolOutput(r.output, "cookie-test") : null);
    } catch (e) { cookieResult.replaceChildren(); errorToast(e); } finally { testBtn.disabled = false; }
  };
  testBtn.onclick = testCookies;
  const profile = h("select", { hidden: (s.cookie_profiles || []).length < 2 },
    h("option", { value: "", selected: !s.cookies_profile }, "Most recently used profile"),
    (s.cookie_profiles || []).map((p) => h("option", { value: p.id, selected: p.id === s.cookies_profile }, p.name)));
  profile.addEventListener("change", async () => {
    try { await patch("/api/settings", { cookies_profile: profile.value }); testCookies(); } catch (e) { errorToast(e); }
  });
  browser.addEventListener("change", async () => {
    try {
      const r = await patch("/api/settings", { cookies_browser: browser.value });
      const profs = r.settings.cookie_profiles || [];
      fill(profile, h("option", { value: "" }, "Most recently used profile"), profs.map((p) => h("option", { value: p.id }, p.name)));
      profile.hidden = profs.length < 2;
      testBtn.hidden = !browser.value;
      cookieResult.replaceChildren();
      if (browser.value) testCookies(); else toast("Cookies off.", { type: "success" });
    } catch (e) { errorToast(e); }
  });
  const aheadInput = h("input", { type: "number", min: "0", max: String(s.search_ahead_max), value: String(s.search_ahead), style: { width: "70px" } });
  aheadInput.addEventListener("change", async () => {
    const n = Number(aheadInput.value);
    if (!Number.isInteger(n) || n < 0 || n > s.search_ahead_max) {
      aheadInput.classList.add("invalid");
      toast(`${s.search_ahead_max} max — searching further ahead makes YouTube rate-limit you (it can block downloads too). Not saved.`, { type: "error", timeout: 8000 });
      aheadInput.value = String(s.search_ahead);
      setTimeout(() => aheadInput.classList.remove("invalid"), 2500);
      return;
    }
    try { await patch("/api/settings", { search_ahead: n }); s.search_ahead = n; toast(n ? `Searching ${n} song${n === 1 ? "" : "s"} ahead.` : "Searching ahead is off.", { type: "success" }); }
    catch (e) { errorToast(e); aheadInput.value = String(s.search_ahead); }
  });
  const updateBtn = h("button", { class: "btn" }, "Update yt-dlp");
  updateBtn.onclick = () => updateYtdlp(updateBtn).then(showSettings);
  const downloadsCard = card("Downloads",
    h("div", { class: "line" }, "ffmpeg: ", s.ffmpeg ? h("span", { style: { color: "var(--green)" } }, `found (${s.ffmpeg})`) : h("span", { style: { color: "var(--red)" } }, s.install === "app" ? "missing — download DJ Crate again and replace the app" : "not found — run brew install ffmpeg"),
      h("button", { class: "btn small", onclick: async () => { await post("/api/tools/recheck"); showSettings(); } }, "Re-check")),
    h("div", { class: "line" }, "yt-dlp: ", h("code", {}, s.ytdlp || "not working"), updateBtn),
    h("div", { class: "line" }, "JavaScript runtime: ", s.js_runtime
      ? h("span", { style: { color: "var(--green)" } }, `${s.js_runtime} (${s.js_runtime_path})`)
      : h("span", { style: { color: "var(--red)" } }, s.install === "app" ? "missing — download DJ Crate again and replace the app" : "not found — run brew install deno"),
      h("button", { class: "btn small", onclick: async () => { await post("/api/tools/recheck"); showSettings(); } }, "Re-check")),
    h("p", { class: "muted small" }, "YouTube needs yt-dlp to run a bit of JavaScript. Without Deno or Node, some audio formats go missing and downloads fail more often."),
    h("p", { class: "muted small" }, "YouTube changes things often. If downloads start failing, Update yt-dlp usually fixes it."),
    h("div", { class: "line" }, "Search ahead: ", aheadInput, " songs", h("span", { class: "muted small" }, `(0 = off, max ${s.search_ahead_max})`)),
    h("p", { class: "muted small" }, "When you open Find on a song, DJ Crate quietly searches the next few songs too, so theirs open instantly. More than 10 gets you rate-limited by YouTube."),
    h("div", { class: "line" }, "Use cookies from browser: ", browser, profile, testBtn),
    cookieResult,
    h("p", { class: "muted small" }, "Only needed for age-restricted videos or “confirm you're not a bot” errors. Uses your logged-in YouTube session from that browser: DJ Crate reads only its YouTube, Google and SoundCloud cookies, every few hours, and keeps them on this Mac. With SoundCloud Go+, DJ Crate downloads from its better-quality source (still saved as MP3 192)."),
    h("p", { class: "muted small" }, "Files are saved as “Title - Artist.mp3” (MP3, constant 192 kbps — steady cue points on CDJs) in the library folder."));

  // ---- Backups
  const music = h("input", { type: "checkbox", class: "sel" });
  const backupsCard = card("Backups",
    h("p", {}, "DJ Crate saves a copy of its database every day (last 14 kept). Rekordbox has its own backup (File → Library → Backup Library) — do both when moving computers."),
    h("div", { class: "line" },
      h("button", {
        class: "btn primary", onclick: async () => {
          const close = toast("Exporting…", { timeout: 0 });
          try { const r = await post("/api/backup/export", { include_music: music.checked }); close(); toast(`Exported to ${r.path}`, { type: "success", timeout: 8000 }); } catch (e) { close(); errorToast(e); }
        },
      }, "Export crates…"),
      h("label", { class: "row gap" }, music, "include music files"),
      h("button", { class: "btn", onclick: importBackup }, "Import crates…"),
      h("button", { class: "btn", onclick: async () => { try { const r = await post("/api/backup/now"); toast(`Backup saved: ${r.name}`, { type: "success" }); showSettings(); } catch (e) { errorToast(e); } } }, "Back up now")),
    s.backups.length ? h("p", { class: "muted small" }, `Latest: ${s.backups[0].name} (${s.backups[0].modified}) · ${s.backups.length} backups in .djcrate/backups`) : null);

  // ---- Troubleshooting
  const troubleCard = card("Troubleshooting",
    h("div", { class: "line" },
      h("button", { class: "btn", onclick: () => post("/api/reveal", { target: "logs" }) }, "Open logs"),
      h("span", { class: "muted small" }, s.log_dir)),
    h("div", { class: "line" }, `Port: ${s.port}`, h("button", { class: "btn small", onclick: changePort }, "Change…")));

  root().replaceChildren(h("div", { class: "settings" }, spotifyCard, geniusCard, rbCard, cleanCard, libraryCard, downloadsCard, backupsCard, troubleCard, aboutCard(s, card)));
}

// ---- About: version and update check
function aboutCard(s, card) {
  const up = store.status?.update || {};
  const line = h("span", {});
  const describe = (u) => line.replaceChildren(u.offline ? h("span", { class: "muted" }, "Couldn't check: you're offline.") : u.available
    ? h("span", {}, h("b", {}, `${u.latest} is out. `),
      h("button", { class: "btn small primary", onclick: () => post("/api/open_url", { url: u.url }) }, u.install === "app" ? "Download" : "What's new"))
    : h("span", { class: "muted" }, u.latest ? "Up to date." : u.checked_at ? "Up to date (no releases yet)." : "Not checked yet."));
  describe(up);
  const check = h("button", { class: "btn small" }, "Check now");
  check.onclick = async () => {
    check.disabled = true;
    try { const u = await post("/api/update/check"); describe(u); emit("poll"); } catch (e) { errorToast(e); } finally { check.disabled = false; }
  };
  const auto = h("input", { type: "checkbox", class: "sel", checked: s.update_check });
  auto.addEventListener("change", async () => {
    try { await patch("/api/settings", { update_check: auto.checked }); } catch (e) { errorToast(e); auto.checked = !auto.checked; }
  });
  const link = (url, text) => h("a", { href: "#", onclick: (e) => { e.preventDefault(); post("/api/open_url", { url }); } }, text);
  return card("About",
    h("div", { class: "line" }, h("b", {}, `DJ Crate ${s.version || store.status?.version || ""}`), line, check),
    h("label", { class: "row gap", style: { cursor: "pointer" } }, auto, "Check for new versions (once a day, asks GitHub; nothing is sent about you)"),
    s.install === "app"
      ? h("p", { class: "muted small" }, "To update, download the new version and replace the app. Your music, crates and settings live outside the app and are kept.")
      : h("details", { class: "small" }, h("summary", {}, "How to update"), updateSteps(up, post)),
    h("div", { class: "line" }, h("button", { class: "btn small", onclick: () => { showOnboarding(); emit("show-tab", "crates"); } }, "Setup guide"),
      h("button", { class: "btn small", onclick: () => openDocsAt("start") }, "Getting started (Docs)")),
    h("p", { class: "muted small" }, link("https://adriatogi.github.io/DJ-Crate/", "Website"), " · ",
      link("https://github.com/Adriatogi/DJ-Crate", "GitHub"), " · ",
      link("https://github.com/Adriatogi/DJ-Crate/issues", "Report a problem"), " · Free and open source (GPL-3.0)"));
}

export async function updateYtdlp(btn) {
  if (btn) { btn.disabled = true; btn.textContent = "Updating…"; }
  const close = toast("Updating yt-dlp…", { timeout: 0 });
  try {
    const r = await post("/api/tools/update_ytdlp");
    close();
    if (r.ok) {
      toast(r.before === r.after ? `yt-dlp is already the latest (${r.after}).` : `Updated yt-dlp ${r.before} → ${r.after}.${r.retried ? ` Retrying ${r.retried} failed download(s).` : ""}`, { type: "success", timeout: 7000 });
    } else {
      toast(`Update failed — the old version still works.\n${(r.output || "").slice(-300)}`, { type: "error", timeout: 10000 });
    }
    emit("poll");
  } catch (e) {
    close();
    errorToast(e);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Update yt-dlp"; }
  }
}

async function importBackup() {
  const path = await native.pickFile("zip", "Path to a DJ Crate export (.zip):");
  if (!path) return;
  const ok = await confirmDialog("Import crates?",
    "This replaces DJ Crate's crates, links, notes, checkmarks and sets in this library with the ones in the export. " +
    "A backup of the current data is saved first. Music files in the export are added without overwriting existing files.",
    { ok: "Import", danger: true });
  if (!ok) return;
  try {
    const r = await post("/api/backup/import", { path });
    toast(`Imported.${r.music_extracted ? ` ${r.music_extracted} music files added.` : ""}`, { type: "success" });
    setTimeout(() => location.reload(), 600);
  } catch (e) { errorToast(e); }
}

async function changePort() {
  const input = h("input", { type: "number", value: location.port, min: "1024", max: "65535" });
  modal({
    title: "Change port",
    body: h("div", {}, h("p", {}, "Only needed if another app uses this port. After changing it, add the new redirect URI in your Spotify dashboard and restart DJ Crate."), input),
    buttons: [{ label: "Cancel" }, {
      label: "Save", kind: "primary",
      fn: async () => {
        const r = await patch("/api/settings", { port: Number(input.value) });
        r.notes.forEach((n) => toast(n, { type: "warn", timeout: 12000 }));
      },
    }],
  });
}

// ------------------------------------------------ Rekordbox (BPM & key in, crates & sets out)

function ago(seconds) {
  if (!seconds) return "never";
  const d = Math.max(0, Date.now() / 1000 - seconds);
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.round(d / 60)} min ago`;
  if (d < 86400) return `${Math.round(d / 3600)} h ago`;
  return `${Math.round(d / 86400)} d ago`;
}

function rekordboxCard(card, rb) {
  const ex = rb.export || {};
  const again = () => { emit("poll"); setTimeout(showSettings, 300); };
  const run = (fn) => async () => { try { await fn(); again(); } catch (e) { errorToast(e); } };

  const choose = async () => {
    const path = await native.pickFile("xml", "Path to your Rekordbox XML (File → Export Collection in xml format):");
    if (!path) return;
    await put("/api/rekordbox/xml", { path });
  };
  const inLine = rb.path
    ? [h("p", {}, rb.error ? `⚠ ${rb.error}` : `● ${rb.matched} of ${rb.total} downloaded songs matched · updated ${ago(rb.at)}`),
      h("div", { class: "line" }, h("code", {}, rb.path)),
      h("div", { class: "line" },
        h("button", { class: "btn", onclick: run(() => post("/api/rekordbox/import")) }, "Import now"),
        h("button", { class: "btn", onclick: run(choose) }, "Choose a different file…"),
        h("button", { class: "btn", onclick: run(() => del("/api/rekordbox/xml")) }, "Stop using this file")),
      h("p", { class: "muted small" }, "A new export is picked up within about 10 seconds.")]
    : [h("div", { class: "line" }, h("button", { class: "btn primary", onclick: run(choose) }, "Choose XML file…"))];

  const toggle = h("input", { type: "checkbox", class: "sel", checked: !!ex.on });
  toggle.addEventListener("change", run(() => put("/api/rekordbox/export", { on: toggle.checked })));
  const outStatus = !ex.on ? null : ex.error ? `⚠ ${ex.error}`
    : `Updated ${ago(ex.at)} · ${ex.playlists} playlists · ${ex.songs} songs${ex.skipped ? ` · ${ex.skipped} not downloaded yet (left out)` : ""}`;

  const faq = (id, text) => h("a", { href: "#", onclick: (e) => { e.preventDefault(); openDocsAt(id); } }, text);
  return card("Rekordbox",
    h("p", { class: "muted small" }, "Through XML files only. DJ Crate never touches Rekordbox's database. ", faq("faq", "Step by step: Docs → FAQ")),
    h("h4", {}, "From Rekordbox: BPM, key & My Tags"),
    h("p", {}, "In Rekordbox: File → ", h("b", {}, "Export Collection in xml format"), ", then choose that file here. Export again over the same file after changes."),
    ...inLine,
    h("p", {}, rb.mytags ? `● My Tags on ${rb.mytags} song${rb.mytags === 1 ? "" : "s"} (read-only).`
      : ["My Tags: turn on Rekordbox's setting that adds My Tags to Comments, then export again. ", faq("faq-mytags", "How?")]),
    h("h4", {}, "To Rekordbox: crates, sets, artists & scenes"),
    h("label", { class: "row gap", style: { cursor: "pointer" } }, toggle, "Send my crates, sets, artists & scenes to Rekordbox"),
    h("p", { class: "muted small" }, "DJ Crate keeps ", h("code", {}, "DJ Crate for Rekordbox.xml"), " in your library folder up to date by itself: a playlist for every crate, set, artist and scene. In Rekordbox, right-click a folder under rekordbox xml → Import Playlist to import it all at once. Only playlists are sent, never BPM, key, grids, cues or tags. ",
      faq("faq-playlists", "One-time setup in Rekordbox")),
    outStatus ? h("p", {}, outStatus) : null,
    ex.on ? h("div", { class: "line" },
      h("button", { class: "btn", title: "Write the file now instead of waiting for the automatic update", onclick: run(async () => {
        const r = await post("/api/rekordbox/export/now");
        if (r.error) toast(r.error, { type: "error", timeout: 8000 });
        else if (r.changed) toast(`Updated: ${r.export.playlists} playlists, ${r.export.songs} songs. In Rekordbox, refresh the rekordbox xml section.`, { type: "success", timeout: 7000 });
        else toast("Already up to date: nothing changed since the last update.", { timeout: 5000 });
      }) }, "Update now"),
      h("button", { class: "btn", onclick: () => post("/api/rekordbox/export/reveal").catch(errorToast) }, "Show in Finder"),
      h("button", { class: "btn", onclick: async () => { await copyText(ex.path); toast("Path copied."); } }, "Copy path")) : null);
}
