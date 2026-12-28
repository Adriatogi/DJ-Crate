"""The Edits folder: where edits and remixes made in Logic (or anywhere) come into DJ Crate.

<Library>/Edits/ is the edits' permanent home. Bounce into it; DJ Crate notices the new file
and lists it for a quick review (title, artist, who made it). Adding it makes it a song,
and the file stays where it is. Bouncing again with the same name (Logic asks "Replace?")
updates that song in place, so its path, and Rekordbox's entry for it, stay the same.
A new name is a new song. Edits are their own songs, like remixes in the real world.

(Alternative not built: Edits/ as an inbox whose files move into the library once added.)
"""

import logging
import os
import re
import threading
import time
from pathlib import Path

from . import db, library, tags
from .errors import AppError

log = logging.getLogger("djcrate.edits")

POLL_S = 5
SETTLE_S = 3          # a file counts once it hasn't changed for this long (Logic writes big files)
EDIT_WORDS = r"edit|remix|bootleg|flip|rework|mashup|vip|refix|blend|extended mix|extended edit|intro edit|clean edit"
_CREDIT = re.compile(rf"\(\s*([^()]+?)\s+(?:{EDIT_WORDS})\s*\)", re.I)


def folder(state) -> Path:
    return state.library / library.EDITS_DIR


def signature(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def sync_signature(state, conn, track_id: int) -> None:
    """After DJ Crate itself changes a song's file (download, relocate, convert): an edit remembers
    the new file as "current" (so it isn't mistaken for a re-bounce); any other song keeps none."""
    row = conn.execute("SELECT is_edit, file_rel_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    sig = None
    if row and row["is_edit"] and row["file_rel_path"]:
        f = state.abs_path(row["file_rel_path"])
        sig = signature(f) if f and f.is_file() else None
    conn.execute("UPDATE tracks SET file_signature = ? WHERE id = ?", (sig, track_id))


def guess(path: Path) -> dict:
    """What a new file probably is: its own tags if Logic kept any, otherwise the file name
    ("Title - Artist" like DJ Crate's own files, or just the title). "(Mike Edit)" → made by Mike."""
    try:
        meta = tags.read_tags(path)
    except Exception:
        meta = {"title": path.stem, "artists": "", "album": "", "remixer": None}
    title = meta.get("title") or path.stem
    remixer = meta.get("remixer")
    if not remixer:
        m = _CREDIT.search(title)
        if m:
            remixer = m.group(1).strip()
    return {"title": title, "artists": meta.get("artists") or "", "album": meta.get("album") or "", "remixer": remixer or ""}


class EditsWatcher:
    """Polls the Edits folder of the open library. Nothing is added without you confirming."""

    def __init__(self, state):
        self.state = state
        self.lock = threading.Lock()
        self.scan_lock = threading.Lock()   # one scan at a time (the 5 s loop and the Edits list can both ask)
        self.seen: dict[str, tuple[str, float]] = {}   # rel path -> (signature, first seen with it)
        self.pending: dict = {"new": [], "updated": [], "unsupported": []}
        self.generation = 0      # bumped by add/ignore/refresh, so a scan already running can't bring them back
        self.library = None      # the library `seen` belongs to

    def start(self):
        threading.Thread(target=self._loop, name="edits", daemon=True).start()

    def _loop(self):
        while True:
            try:
                if self.state.status == "ok" and not self.state.read_only:
                    self.scan()
            except Exception:
                log.exception("Edits folder scan failed")
            time.sleep(POLL_S)

    def counts(self) -> dict:
        with self.lock:
            return {k: len(v) for k, v in self.pending.items()}

    def scan(self) -> dict:
        with self.scan_lock:
            return self._scan()

    def _scan(self) -> dict:
        root = folder(self.state)
        new, updated, unsupported = [], [], []
        with self.lock:
            gen = self.generation
            if self.library != self.state.library:   # switched library: start over
                self.library, self.seen = self.state.library, {}
                self.pending = {"new": [], "updated": [], "unsupported": []}
        if root.is_dir():
            conn = self.state.conn()
            try:
                known = {r["file_rel_path"]: r for r in conn.execute(
                    "SELECT id, title, artists, file_rel_path, file_signature FROM tracks WHERE file_rel_path IS NOT NULL")}
                ignored = set(db.get_setting(conn, "edits_ignored", "").split("\n")) - {""}
            finally:
                conn.close()
            now = time.time()
            for dirpath, dirs, files in os.walk(root):
                # Skip hidden folders and Logic/GarageBand project bundles saved here by accident.
                dirs[:] = [d for d in dirs if not d.startswith(".") and not d.lower().endswith((".logicx", ".band"))]
                for f in sorted(files):
                    p = Path(dirpath) / f
                    if f.startswith(".") or ".converting." in f:
                        continue
                    rel = self.state.rel_path(p)
                    try:
                        sig = signature(p)
                    except OSError:
                        continue
                    prev = self.seen.get(rel)
                    if not prev or prev[0] != sig:
                        self.seen[rel] = (sig, now)
                        continue                       # changed just now: wait until it settles
                    if now - prev[1] < SETTLE_S:
                        continue
                    if not tags.is_audio(p):
                        unsupported.append({"file": rel, "name": f})
                        continue
                    row = known.get(rel)
                    if row is None:
                        if f"{rel}|{sig}" not in ignored:
                            new.append({"file": rel, "name": f, "format": tags.quality_label(tags.audio_format(p)), **guess(p)})
                    elif row["file_signature"] and row["file_signature"] != sig:
                        updated.append({"track_id": row["id"], "file": rel, "name": f, "title": row["title"], "artists": row["artists"]})
        live = {r for r in self.seen if (self.state.library / r).exists()} if self.state.library else set()
        self.seen = {k: v for k, v in self.seen.items() if k in live}
        with self.lock:
            if gen == self.generation:   # nothing was added/ignored meanwhile; otherwise keep the fresher list
                self.pending = {"new": new, "updated": updated, "unsupported": unsupported}
            return dict(self.pending)

    # ------------------------------------------------------------ actions

    def add(self, conn, rel: str, title: str, artists: str, album: str = "", remixer: str = "", crate_id: int | None = None) -> dict:
        """Make a new song from a file in the Edits folder. The file stays put; its tags are written."""
        p = self._file_in_edits(rel)
        rel = self.state.rel_path(p)      # one spelling of the path, whatever was sent
        if not title.strip():
            raise AppError("bad_title", "Give the edit a title.")
        if crate_id and not conn.execute("SELECT 1 FROM crates WHERE id = ? AND kind <> 'folder'", (crate_id,)).fetchone():
            raise AppError("not_found", "That crate doesn't exist anymore.", 404)
        if conn.execute("SELECT 1 FROM tracks WHERE file_rel_path = ?", (rel,)).fetchone():
            raise AppError("already_added", "That file is already a song in DJ Crate.")
        track = {"title": title.strip(), "artists": artists.strip(), "album": album.strip(), "remixer": remixer.strip() or None}
        tags.write_tags(p, track)
        with db.tx(conn):
            cur = conn.execute(
                "INSERT INTO tracks (title, artists, album, remixer, is_edit, is_manual, file_rel_path, file_duration_ms, "
                "audio_format, download_status, file_signature, norm_key) VALUES (?, ?, ?, ?, 1, 1, ?, ?, ?, 'done', ?, ?)",
                (track["title"], track["artists"], track["album"], track["remixer"], rel, tags.duration_ms(p),
                 tags.audio_format(p), signature(p), db.norm_key(track["title"], track["artists"])))
            tid = cur.lastrowid
            from . import artists as artist_links   # (the `artists` argument is the artist text)
            artist_links.auto_link(conn, tid)
            if crate_id:
                db.add_to_crate(conn, crate_id, [tid])
        self._forget(rel)
        log.info("Added edit %s as track %s", rel, tid)
        return db.get_track(conn, tid)

    def refresh(self, conn, track_id: int, retag: bool = True) -> dict:
        """The file was bounced again under the same name: re-read it and (retag) write the song's tags
        back, since a fresh bounce has none. retag=False ("Keep as is") only accepts the file as it is.
        The path stays the same, so Rekordbox keeps its entry."""
        track = db.get_track(conn, track_id)
        if not track or not track.get("file_rel_path"):
            raise AppError("not_found", "That song is gone.")
        p = self._file_in_edits(track["file_rel_path"])
        if retag:
            tags.write_tags(p, track)
        with db.tx(conn):
            conn.execute("UPDATE tracks SET file_duration_ms = ?, audio_format = ?, file_signature = ?, download_status = 'done', "
                         "updated_at = datetime('now') WHERE id = ?",
                         (tags.duration_ms(p), tags.audio_format(p), signature(p), track_id))
        self._forget(track["file_rel_path"])
        return db.get_track(conn, track_id)

    def ignore(self, conn, rel: str) -> None:
        """Not a song (e.g. a stem or a test bounce): stop listing this file, until it changes."""
        p = self._file_in_edits(rel)
        rel = self.state.rel_path(p)
        items = [x for x in db.get_setting(conn, "edits_ignored", "").split("\n") if x]
        key = f"{rel}|{signature(p)}"
        if key not in items:
            items.append(key)
        with db.tx(conn):
            db.set_setting(conn, "edits_ignored", "\n".join(items[-500:]))   # oldest dropped first
        self._forget(rel)

    def _file_in_edits(self, rel: str) -> Path:
        p = self.state.abs_path(rel)
        root = folder(self.state).resolve()
        if not p or not p.resolve().is_relative_to(root) or not p.is_file():
            raise AppError("not_found", "That file isn't in the Edits folder anymore.", 404)
        return p

    def _forget(self, rel: str):
        with self.lock:
            self.generation += 1
            for k in self.pending:
                self.pending[k] = [x for x in self.pending[k] if x.get("file") != rel]
