"""FastAPI routes. Every error goes out as {"error": {"code", "message", ...}}
so the UI can always show something useful."""

import datetime as dt
import json
import logging
import os
import shutil
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, artists, autofill, backup, cleancheck, config, cookies, edits, exchange, trash, cutting, db, genius, libraries, library, rekordbox, setboard, spotify, tags, tools, updates, yt_search, ytmusic
from .config import LOG_DIR, get_port, update_config
from .downloader import DownloadManager, valid_link
from .errors import AppError
from .state import DJ_DIR_NAME, state

log = logging.getLogger("djcrate.api")

WEB_DIR = Path(__file__).parent / "web"
COOKIE_BROWSERS = ("", "safari", "chrome", "firefox", "edge", "brave", "chromium", "opera", "vivaldi")

app = FastAPI(title="DJ Crate", docs_url=None, redoc_url=None)
downloads = DownloadManager(state)
search_ahead = yt_search.Prefetcher(state)
clean_checker = cleancheck.Checker(state)
def _autofill_done():
    clean_checker.wake()     # catch up on the songs it just filled
    search_ahead.wake()


auto_filler = autofill.AutoFiller(state, on_fill=lambda: clean_checker.wake(), on_done=_autofill_done)
# While Auto-fill runs, it's the only thing searching YouTube: fewer "YouTube is busy" pauses.
clean_checker.hold = auto_filler.running
search_ahead.hold = auto_filler.running
edits_watcher = edits.EditsWatcher(state)
hooks: dict[str, Any] = {"focus": None}

# Routes that must keep working in read-only mode / without a library.
READ_ONLY_ALLOWED = (
    # Opening, switching and taking over only: restore, rescan, relocate and import change the library.
    "/api/library/choose", "/api/library/new", "/api/library/forget", "/api/library/prefs",
    "/api/library/switch", "/api/library/retry", "/api/library/take_over", "/api/library/open_read_only",
    "/api/library/auto_relocate/preview", "/api/files/peek", "/api/reveal",
    # Exports only read the library (they write outside it).
    "/api/export/", "/api/export_folder", "/api/export_library", "/api/rekordbox/libraries",
    # Opening a DJ Crate file: the review only reads; making a new library from it is fine (adding refuses below).
    "/api/import/djcrate/plan", "/api/import/djcrate/apply", "/api/pick", "/api/rekordbox/export/reveal", "/api/open_url", "/api/focus", "/api/tools/", "/api/spotify/login",
    "/api/spotify/cancel_login", "/api/spotify/logout", "/api/errors/clear",
)


# ---------------------------------------------------------------- plumbing

@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse({"error": {"code": exc.code, "message": exc.message, **exc.extra}}, status_code=exc.status)


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception):
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    state.record_error(f"{request.method} {request.url.path} failed", "".join(traceback.format_exception(exc))[-3000:])
    return JSONResponse(
        {"error": {"code": "internal", "message": "Something went wrong — details in Activity."}}, status_code=500
    )


@app.middleware("http")
async def guards(request: Request, call_next):
    path = request.url.path
    if (
        state.read_only
        and request.method in ("POST", "PATCH", "PUT", "DELETE")
        and path.startswith("/api/")
        and not path.startswith(READ_ONLY_ALLOWED)
    ):
        return JSONResponse(
            {"error": {"code": "read_only", "message": "This library is open read-only. Take over to make changes."}},
            status_code=423,
        )
    response = await call_next(request)
    if not path.startswith("/api/tracks/") or not path.endswith("/audio"):
        response.headers["Cache-Control"] = "no-store"
    return response


def get_conn():
    conn = state.conn()
    try:
        yield conn
    finally:
        conn.close()


def placeholders(items) -> str:
    return ",".join("?" for _ in items)


# ---------------------------------------------------------------- status

@app.get("/api/ping")
def ping():
    return {"app": "djcrate", "version": __version__, "pid": os.getpid()}


@app.post("/api/focus")
def focus():
    if hooks.get("focus"):
        hooks["focus"]()
    return {"ok": True}


@app.get("/api/status")
def status():
    spotify.check_login_timeout()
    state.check_taken_over()
    lib = {
        "status": state.status, "path": str(state.library) if state.library else None, "error": state.error,
        "read_only": state.read_only, "lock_info": state.lock_info, "host": state.host,
        "name": None, "ask_on_launch": libraries.ask_on_launch(),
    }
    if state.status == "ok" and not state.library_reachable():
        state.status = lib["status"] = "library_missing"
    out = {
        "version": __version__,
        "install": "app" if config.BUNDLED else "git",
        "translocated": config.TRANSLOCATED,
        "update": updates.cached(),
        "library": lib,
        "tools": {"ffmpeg": tools.ffmpeg_dir() is not None, "ytdlp": tools.ytdlp_version(), "js": tools.js_runtime()},
        "spotify": {"client_id_set": False, "connected": False, "login": dict(spotify.login_result),
                    "progress": spotify.progress.get("text", "")},
        "queue": {"paused_reason": downloads.paused_reason, "queued": 0, "running": 0, "failed": 0,
                  "interrupted": 0, "outdated": 0},
        "errors_count": len(state.app_errors),
        "search": {"paused_until": search_ahead.paused_until if search_ahead.paused else None},
        "genius": {"configured": False},
    }
    if state.status in ("db_corrupt", "migration_failed"):
        out["backups"] = backup.list_backups(state)
    if state.status == "ok":
        conn = state.conn()
        try:
            client_id = db.get_setting(conn, "spotify_client_id", "")
            lib["name"] = db.get_setting(conn, "library_name") or (state.library.name if state.library else None)
            out["spotify"]["client_id_set"] = bool(client_id)
            out["spotify"]["connected"] = spotify_connected(client_id, db.get_setting(conn, "library_id"))
            out["genius"]["configured"] = genius.configured(db.get_setting(conn, "library_id"))
            out["rekordbox"] = rekordbox.status(conn)
            out["clean"] = cleancheck.status(conn, clean_checker)
            out["autofill"] = auto_filler.status()
            out["edits"] = edits_watcher.counts()
            out["export"] = dict(_export_job)
            out["onboarding"] = _onboarding(conn)
            for row in conn.execute("SELECT status, count(*) n FROM jobs WHERE status IN ('queued','running','failed','interrupted') GROUP BY status"):
                out["queue"][row["status"]] = row["n"]
            out["queue"]["outdated"] = conn.execute(
                "SELECT count(*) FROM jobs WHERE status = 'failed' AND error_code = 'ytdlp_outdated'").fetchone()[0]
            out["queue"]["batch"] = downloads.batch(conn)
            out["queue"]["last_batch"] = downloads.last_batch
            if not out["queue"]["queued"]:
                downloads.paused_reason = None
                out["queue"]["paused_reason"] = None
        finally:
            conn.close()
    return out


def _onboarding(conn) -> dict:
    """How far this library is through the Getting started steps (each library is its own person)."""
    one = lambda q: conn.execute(q).fetchone()[0]
    out = {
        "asked": db.get_setting(conn, "onboarding_asked") == "1",
        "dismissed": db.get_setting(conn, "onboarding_dismissed") == "1",
        "skipped_rekordbox": db.get_setting(conn, "onboarding_skip_rekordbox") == "1",
        "skipped_edits": db.get_setting(conn, "onboarding_skip_edits") == "1",
        "edits": one("SELECT count(*) FROM tracks WHERE is_edit = 1"),
        "playlists": one("SELECT count(*) FROM crates WHERE kind = 'spotify'"),
        "linked": one(f"SELECT count(*) FROM tracks t WHERE coalesce(t.source_url, '') <> '' AND {db.ACTIVE}"),
        "downloaded": one(f"SELECT count(*) FROM tracks t WHERE t.download_status = 'done' AND {db.ACTIVE}"),
    }
    # Only a brand-new library gets asked "want a walkthrough?". One already in use counts as asked
    # (and the guide stays hidden); Settings → About → Setup guide still opens it any time.
    out["fresh"] = not out["playlists"] and not one("SELECT count(*) FROM tracks")
    if not out["asked"] and not out["fresh"]:
        out.update(asked=True, dismissed=True)
    return out


class OnboardingBody(BaseModel):
    dismissed: bool | None = None
    asked: bool | None = None
    skipped_rekordbox: bool | None = None
    skipped_edits: bool | None = None


@app.post("/api/onboarding")
def set_onboarding(body: OnboardingBody, conn=Depends(get_conn)):
    with db.tx(conn):
        if body.dismissed is not None:
            db.set_setting(conn, "onboarding_dismissed", "1" if body.dismissed else "0")
        if body.asked is not None:
            db.set_setting(conn, "onboarding_asked", "1" if body.asked else "0")
        if body.skipped_rekordbox is not None:
            db.set_setting(conn, "onboarding_skip_rekordbox", "1" if body.skipped_rekordbox else "0")
        if body.skipped_edits is not None:
            db.set_setting(conn, "onboarding_skip_edits", "1" if body.skipped_edits else "0")
    return _onboarding(conn)


_connected_cache: dict[tuple, bool] = {}


def spotify_connected(client_id: str, owner: str | None) -> bool:
    if not client_id:
        return False
    key = (client_id, owner)
    if key not in _connected_cache:
        _connected_cache[key] = spotify.load_tokens(client_id, owner) is not None
    return _connected_cache[key]


def _on_library_opened():
    # A different library means a different Spotify login.
    _connected_cache.clear()
    genius._configured.clear()
    spotify._me_cache.clear()
    spotify.cancel_login()
    # Background work belongs to the library it started in.
    downloads.reset_for_library()
    auto_filler.reset()
    search_ahead.reset()
    clean_checker.reset()


state.on_opened.append(_on_library_opened)


# ---------------------------------------------------------------- library lifecycle

class NameBody(BaseModel):
    name: str


class PathBody(BaseModel):
    path: str
    create: bool = False


@app.post("/api/library/choose")
def choose_library(body: PathBody):
    p = Path(body.path).expanduser()
    if not p.exists():
        if not body.create:
            raise AppError("not_found", "That folder doesn't exist.")
        p.mkdir(parents=True)
    if not p.is_dir():
        raise AppError("not_a_folder", "Pick a folder, not a file.")
    state.open(p)
    return status()


@app.get("/api/libraries")
def list_libraries():
    current = state.library if state.status == "ok" else None
    return {"libraries": libraries.describe(current), "ask_on_launch": libraries.ask_on_launch(),
            "libraries_dir": str(libraries.LIBRARIES_DIR)}


@app.post("/api/library/new")
def new_library(body: NameBody):
    folder = libraries.new_library_path(body.name)
    state.open(folder)
    if state.status == "ok":
        conn = state.conn()
        try:
            db.set_setting(conn, "library_name", body.name.strip())
        finally:
            conn.close()
    return status()


class ForgetBody(BaseModel):
    path: str


@app.post("/api/library/forget")
def forget_library(body: ForgetBody):
    """Remove from the list only — never deletes the folder."""
    libraries.forget(body.path)
    return list_libraries()


class LibraryPrefs(BaseModel):
    ask_on_launch: bool


@app.post("/api/library/prefs")
def library_prefs(body: LibraryPrefs):
    libraries.set_ask_on_launch(body.ask_on_launch)
    return {"ask_on_launch": libraries.ask_on_launch()}


class SwitchBody(BaseModel):
    path: str | None = None   # open this library right away; none = back to the library picker


@app.post("/api/library/switch")
def switch_library(body: SwitchBody | None = None):
    """Leave this library. Queued downloads stay queued in it and carry on when you come back;
    only a download that is running right now blocks (it's writing into this library)."""
    target = Path(body.path).expanduser() if body and body.path else None
    if target is not None and not (target / DJ_DIR_NAME).is_dir():
        raise AppError("not_found", "That library folder isn't there anymore (is its drive plugged in?).")
    # Holding the claim lock: no worker can start a download between this check and the switch.
    if target is not None and state.status == "ok" and target.resolve() == state.library.resolve():
        return status()   # already open
    with downloads._claim_lock:
        if state.status == "ok":
            conn = state.conn()
            try:
                running = conn.execute("SELECT count(*) FROM jobs WHERE status = 'running'").fetchone()[0]
            finally:
                conn.close()
            if running:
                raise AppError("busy", f"{running} download{'s are' if running != 1 else ' is'} running right now. Let "
                               f"{'them' if running != 1 else 'it'} finish (or Cancel all in Activity), then switch. "
                               "Queued downloads are fine: they wait in this library.")
        state.close()
    if target is not None:
        state.open(target)     # runs _on_library_opened
    else:
        _on_library_opened()
    return status()


@app.post("/api/library/retry")
def retry_library():
    if state.library:
        state.open(state.library, read_only=state.read_only)
    return status()


@app.post("/api/library/take_over")
def take_over():
    state.open(state.library, take_over=True)
    return status()


@app.post("/api/library/open_read_only")
def open_read_only():
    state.open(state.library, read_only=True)
    return status()


@app.post("/api/library/restore")
def restore(body: NameBody):
    # Closed first, so no background worker has the database open while it's swapped.
    with downloads._claim_lock:
        state.close()
    try:
        backup.restore_backup(state, body.name)
    finally:
        state.open(state.library)
    return status()


@app.post("/api/library/rescan")
def rescan():
    return library.rescan(state)


class RelocateBody(BaseModel):
    track_id: int
    path: str


@app.post("/api/library/relocate")
def relocate(body: RelocateBody, conn=Depends(get_conn)):
    return library.relocate(state, conn, body.track_id, Path(body.path))


class AutoRelocateBody(BaseModel):
    folder: str | None = None
    track_ids: list[int] | None = None


@app.post("/api/library/auto_relocate/preview")
def auto_relocate_preview(body: AutoRelocateBody, conn=Depends(get_conn)):
    folder = Path(body.folder) if body.folder else state.library
    return {"matches": library.auto_relocate_preview(state, conn, folder, body.track_ids)}


class Match(BaseModel):
    track_id: int
    new_path: str


class ApplyBody(BaseModel):
    matches: list[Match]


@app.post("/api/library/auto_relocate/apply")
def auto_relocate_apply(body: ApplyBody, conn=Depends(get_conn)):
    done = 0
    with db.tx(conn):
        for m in body.matches:
            library.relocate(state, conn, m.track_id, Path(m.new_path))
            done += 1
    return {"relinked": done}


class ImportFolderBody(BaseModel):
    path: str
    parent_id: int | None = None   # where the new crate goes
    crate_id: int | None = None    # or: add the songs to this crate instead of making one


@app.post("/api/library/import_folder")
def import_folder(body: ImportFolderBody, conn=Depends(get_conn)):
    folder = Path(body.path).expanduser()
    with db.tx(conn):
        result = library.import_folder(state, conn, folder)
        crate_id = None
        if result["track_ids"]:
            crate_id = body.crate_id or _create_crate(conn, folder.name or "Imported", "crate", body.parent_id)
            db.add_to_crate(conn, crate_id, result["track_ids"])
    result.pop("track_ids")
    return {**result, "crate_id": crate_id}


# ---------------------------------------------------------------- sidebar & crates

@app.get("/api/sidebar")
def sidebar(conn=Depends(get_conn)):
    smart = []
    for key, (label, cond) in db.SMART_CRATES.items():
        n = conn.execute(f"SELECT count(*) FROM tracks t WHERE {db.ACTIVE} AND {cond}").fetchone()[0]
        smart.append({"key": key, "name": label, "count": n})
    bins = [{"key": key, "name": label, "count": conn.execute(f"SELECT count(*) FROM tracks t WHERE {cond}").fetchone()[0]}
            for key, (label, cond) in db.BINS.items()]
    every = [dict(r) for r in conn.execute("SELECT * FROM crates ORDER BY position, id")]
    hidden_ids = {c["id"] for c in every if c["hidden_at"]}
    crates = [c for c in every if not c["hidden_at"]]
    # Hidden crates: listed under Hidden (only the top one of a hidden folder), with how many songs.
    hidden_crates = [{"id": c["id"], "name": c["name"], "kind": c["kind"],
                      "songs": conn.execute("SELECT count(*) FROM crate_tracks WHERE crate_id IN (%s)" % ",".join(
                          str(i) for i in db.crate_descendants(conn, c["id"]))).fetchone()[0]}
                     for c in every if c["hidden_at"] and c["parent_id"] not in hidden_ids]
    members: dict[int, dict[int, tuple]] = {}
    for r in conn.execute(
        "SELECT ct.crate_id, ct.track_id, t.download_status = 'done' d "
        f"FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id WHERE ct.removed_from_source = 0 AND {db.ACTIVE}"
    ):
        members.setdefault(r[0], {})[r[1]] = (r[2],)
    children: dict[int | None, list[dict]] = {}
    for c in crates:
        children.setdefault(c["parent_id"], []).append(c)

    def build(c):
        kids = [build(k) for k in children.get(c["id"], [])]
        tracks = dict(members.get(c["id"], {}))
        for k in kids:
            tracks.update(k.pop("_tracks"))
        flags = list(tracks.values())
        return {
            **c, "children": kids, "_tracks": tracks,
            "stats": {"total": len(flags), "downloaded": sum(f[0] for f in flags)},
        }

    tree = [build(c) for c in children.get(None, [])]

    def strip(nodes):
        for n in nodes:
            n.pop("_tracks", None)
            strip(n["children"])

    strip(tree)
    return {"smart": smart, "bins": bins, "tree": tree, "hidden_crates": hidden_crates}


def _create_crate(conn, name: str, kind: str, parent_id: int | None, spotify_playlist_id: str | None = None) -> int:
    name = (name or "").strip()
    if not name:
        raise AppError("bad_name", "Give it a name.")
    if parent_id is not None:
        parent = conn.execute("SELECT kind FROM crates WHERE id = ?", (parent_id,)).fetchone()
        if not parent or parent["kind"] != "folder":
            raise AppError("bad_parent", "Crates can only go inside folders.")
    pos = conn.execute("SELECT coalesce(max(position), -1) + 1 FROM crates WHERE parent_id IS ?", (parent_id,)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO crates (name, kind, parent_id, position, spotify_playlist_id) VALUES (?, ?, ?, ?, ?)",
        (name, kind, parent_id, pos, spotify_playlist_id),
    )
    return cur.lastrowid


class CrateBody(BaseModel):
    name: str
    kind: str = "crate"
    parent_id: int | None = None


@app.post("/api/crates")
def create_crate(body: CrateBody, conn=Depends(get_conn)):
    if body.kind not in ("folder", "crate"):
        raise AppError("bad_kind", "Unknown kind.")
    with db.tx(conn):
        cid = _create_crate(conn, body.name, body.kind, body.parent_id)
    return {"id": cid}


class CratePatch(BaseModel):
    name: str | None = None
    move: bool = False
    parent_id: int | None = None
    index: int | None = None


@app.patch("/api/crates/{crate_id}")
def update_crate(crate_id: int, body: CratePatch, conn=Depends(get_conn)):
    crate = conn.execute("SELECT * FROM crates WHERE id = ?", (crate_id,)).fetchone()
    if not crate:
        raise AppError("not_found", "That crate doesn't exist anymore.", 404)
    with db.tx(conn):
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise AppError("bad_name", "Give it a name.")
            conn.execute("UPDATE crates SET name = ? WHERE id = ?", (name, crate_id))
        if body.move:
            parent_id = body.parent_id
            if parent_id is not None:
                if parent_id in db.crate_descendants(conn, crate_id):
                    raise AppError("bad_move", "A folder can't go inside itself.")
                parent = conn.execute("SELECT kind FROM crates WHERE id = ?", (parent_id,)).fetchone()
                if not parent or parent["kind"] != "folder":
                    raise AppError("bad_parent", "You can only drop into folders.")
            siblings = [r["id"] for r in conn.execute(
                "SELECT id FROM crates WHERE parent_id IS ? AND id <> ? ORDER BY position, id", (parent_id, crate_id))]
            index = len(siblings) if body.index is None else max(0, min(body.index, len(siblings)))
            siblings.insert(index, crate_id)
            conn.execute("UPDATE crates SET parent_id = ? WHERE id = ?", (parent_id, crate_id))
            for pos, sid in enumerate(siblings):
                conn.execute("UPDATE crates SET position = ? WHERE id = ?", (pos, sid))
    return {"ok": True}


@app.delete("/api/crates/{crate_id}")
def delete_crate(crate_id: int, conn=Depends(get_conn)):
    """Songs that were only in this crate (or folder) go to the Trash; songs in other crates stay."""
    with db.tx(conn):
        moved = trash.before_crate_delete(conn, crate_id)
        conn.execute("DELETE FROM crates WHERE id = ?", (crate_id,))
    _cancel_downloads(conn, moved.get("ids", []))
    return {"ok": True, "trashed": moved["trashed"]}


class IdsBody(BaseModel):
    ids: list[int]


@app.post("/api/crates/{crate_id}/tracks")
def add_tracks_to_crate(crate_id: int, body: IdsBody, conn=Depends(get_conn)):
    crate = conn.execute("SELECT kind FROM crates WHERE id = ?", (crate_id,)).fetchone()
    if not crate:
        raise AppError("not_found", "That crate doesn't exist anymore.", 404)
    if crate["kind"] == "folder":
        raise AppError("is_folder", "Drop songs onto a crate, not a folder.")
    with db.tx(conn):
        added = db.add_to_crate(conn, crate_id, body.ids)
    return {"added": added, "already": len(body.ids) - added}


@app.post("/api/crates/{crate_id}/tracks/remove")
def remove_tracks_from_crate(crate_id: int, body: IdsBody, conn=Depends(get_conn)):
    """Only removes membership. Returns the removed rows so the UI can Undo."""
    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM crate_tracks WHERE crate_id = ? AND track_id IN ({placeholders(body.ids)})", (crate_id, *body.ids))]
    with db.tx(conn):
        conn.execute(f"DELETE FROM crate_tracks WHERE crate_id = ? AND track_id IN ({placeholders(body.ids)})", (crate_id, *body.ids))
    return {"removed": rows}


class RestoreRows(BaseModel):
    rows: list[dict]


@app.post("/api/crates/{crate_id}/tracks/restore")
def restore_tracks_to_crate(crate_id: int, body: RestoreRows, conn=Depends(get_conn)):
    with db.tx(conn):
        for r in body.rows:
            conn.execute(
                "INSERT OR IGNORE INTO crate_tracks (crate_id, track_id, position, removed_from_source, from_source, added_at) VALUES (?, ?, ?, ?, ?, ?)",
                (crate_id, r["track_id"], r.get("position", 0), r.get("removed_from_source", 0), r.get("from_source", 0),
                 r.get("added_at") or dt.datetime.now().isoformat()),
            )
    return {"ok": True}


# ---------------------------------------------------------------- tracks

JOB_JOIN = """
LEFT JOIN (SELECT track_id, id job_id, status job_status, progress job_progress, stage job_stage, error_msg job_error,
                  url job_url, error_detail job_detail
           FROM jobs WHERE id IN (SELECT max(id) FROM jobs WHERE status IN ('queued','running','interrupted','failed') GROUP BY track_id)
          ) j ON j.track_id = t.id
"""


@app.get("/api/tracks")
def list_tracks(view: str = "smart:all", q: str = "", mytag: str = "", conn=Depends(get_conn)):
    params: list = []
    search = ""
    params_search: list = []
    if q.strip():
        like = f"%{q.strip()}%"
        search = (" AND (t.title LIKE ? OR t.artists LIKE ? OR t.album LIKE ? OR t.notes LIKE ? OR t.rekordbox_mytags LIKE ? "
                  "OR t.remixer LIKE ?)")
        params_search = [like] * 6
    if mytag.strip():  # exactly this Rekordbox My Tag (any case)
        search += (" AND t.rekordbox_mytags IS NOT NULL AND EXISTS "
                   "(SELECT 1 FROM json_each(t.rekordbox_mytags) WHERE lower(json_each.value) = lower(?))")
        params_search.append(mytag.strip())
    if view.startswith("crate:"):
        crate_id = int(view.split(":", 1)[1])
        crate = conn.execute("SELECT * FROM crates WHERE id = ?", (crate_id,)).fetchone()
        if not crate:
            raise AppError("not_found", "That crate doesn't exist anymore.", 404)
        if crate["kind"] == "folder":
            ids = db.crate_descendants(conn, crate_id)
            sql = (f"SELECT t.*, j.*, 0 removed_from_source FROM tracks t {JOB_JOIN} WHERE {db.ACTIVE} AND t.id IN "
                   f"(SELECT track_id FROM crate_tracks WHERE removed_from_source = 0 AND crate_id IN ({placeholders(ids)})){search} "
                   "ORDER BY t.title COLLATE NOCASE")
            params = [*ids, *params_search]
        else:
            sql = (f"SELECT t.*, j.*, ct.removed_from_source, ct.position FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id "
                   f"{JOB_JOIN} WHERE ct.crate_id = ? AND ct.removed_from_source = 0 AND {db.ACTIVE}{search} ORDER BY ct.position")
            params = [crate_id, *params_search]
        if conn.execute("SELECT hidden_at FROM crates WHERE id = ?", (crate_id,)).fetchone()[0]:
            sql = sql.replace(db.ACTIVE, "t.trashed_at IS NULL")   # a hidden crate shows its (hidden) songs
    elif view.startswith(("artist:", "scene:")):
        kind, _, ident = view.partition(":")
        if not ident.isdigit():
            raise AppError("not_found", "Unknown view.", 404)
        ids = artists.track_ids(conn, int(ident)) if kind == "artist" else artists.scene_track_ids(conn, int(ident))
        sql = (f"SELECT t.*, j.* FROM tracks t {JOB_JOIN} WHERE {db.ACTIVE} AND t.id IN ({placeholders(ids)}){search} "
               "ORDER BY t.artists COLLATE NOCASE, t.title COLLATE NOCASE")
        params = [*ids, *params_search]
    else:
        key = view.split(":", 1)[1] if ":" in view else "all"
        if key in db.BINS:   # Trash / Hidden: newest first
            cond, order = db.BINS[key][1], "coalesce(t.trashed_at, t.hidden_at) DESC, t.title COLLATE NOCASE"
        elif key in db.SMART_CRATES:
            cond, order = f"{db.ACTIVE} AND {db.SMART_CRATES[key][1]}", "t.title COLLATE NOCASE, t.artists COLLATE NOCASE"
        else:
            raise AppError("not_found", "Unknown view.", 404)
        sql = f"SELECT t.*, j.* FROM tracks t {JOB_JOIN} WHERE {cond}{search} ORDER BY {order}"
        params = params_search
    return {"tracks": [db.track_to_dict(r) for r in conn.execute(sql, params)]}


class NewTrack(BaseModel):
    title: str = ""
    artists: str = ""
    album: str = ""
    source_url: str = ""
    crate_id: int | None = None
    file_path: str = ""   # a file you already have (then no link is needed)


class FileBody(BaseModel):
    path: str


@app.post("/api/files/peek")
def peek_file(body: FileBody):
    """What an audio file's own tags say, to fill in Add track."""
    meta = library.peek_file(Path(body.path))
    return {k: meta.get(k) for k in ("name", "title", "artists", "album", "file_duration_ms", "audio_format")}


class DroppedFiles(BaseModel):
    paths: list[str]
    crate_id: int | None = None


@app.post("/api/tracks/add_files")
def add_files(body: DroppedFiles, conn=Depends(get_conn)):
    """Files dragged in from Finder: each becomes a song (or is matched to one you have), in the crate if given."""
    folders = [Path(x).expanduser() for x in body.paths if Path(x).expanduser().is_dir()]
    files = library.audio_files_in([x for x in body.paths if not Path(x).expanduser().is_dir()])
    added, matched, had, skipped, warnings = [], 0, 0, [], []
    new_crates = []
    for folder in folders:   # a whole folder: its files stay where they are (no copies of a big collection)
        with db.tx(conn):
            r = library.import_folder(state, conn, folder)
            if r["track_ids"]:
                target = body.crate_id or _create_crate(conn, folder.name or "Imported", "crate", None)
                if not body.crate_id:
                    new_crates.append(target)
                db.add_to_crate(conn, target, r["track_ids"])
        added += r["track_ids"]
        had += r["already_known"]
        skipped += [{"file": Path(x["file"]).name, "reason": x["reason"]} for x in r["skipped"]]
    for p in files[:500]:
        try:
            r = library.add_file(state, conn, p, crate_id=body.crate_id)
        except AppError as e:
            skipped.append({"file": p.name, "reason": e.message})
            continue
        added.append(r["track"]["id"])
        matched += r["outcome"] == "attached"
        had += r["outcome"] == "already_had_file"
        if r["warning"]:
            warnings.append(f"{r['track']['title']}: {r['warning']}")
    if not files and not folders:
        skipped.append({"file": ", ".join(Path(x).name for x in body.paths[:3]), "reason": "Not an MP3, AIFF or WAV"})
    return {"track_ids": added, "created": len(added) - matched - had, "attached": matched, "already_had_file": had,
            "skipped": skipped, "warnings": warnings, "new_crates": new_crates}


class LinkBody(BaseModel):
    url: str


@app.post("/api/links/peek")
def peek_link(body: LinkBody):
    """What a YouTube / SoundCloud / Bandcamp link says the song is, to fill in Add track."""
    url = body.url.strip()
    if not valid_link(url):
        raise AppError("invalid_url", "That isn't a YouTube/SoundCloud/Bandcamp link.")
    return yt_search.link_info(url)


@app.post("/api/tracks")
def add_track(body: NewTrack, conn=Depends(get_conn)):
    """A song from an audio source: a file you have, or a link. Everything else is optional: an empty
    title (and artists) comes from the file's tags or name, or from the link's video."""
    if body.file_path.strip():
        r = library.add_file(state, conn, Path(body.file_path.strip()), body.title, body.artists, body.album, body.crate_id)
        return {"track": r["track"], "created": r["outcome"] == "created", "outcome": r["outcome"], "warning": r["warning"]}
    url = body.source_url.strip()
    title, artists_text = body.title.strip(), body.artists.strip()
    if not url and not title:
        raise AppError("no_source", "Add a file or a link: that's where the song comes from.")
    if url and not valid_link(url):
        raise AppError("invalid_url", "That isn't a YouTube/SoundCloud/Bandcamp link.")
    if not title:
        info = yt_search.link_info(url)
        title, artists_text = info["title"] or "Untitled", artists_text or info["artists"]
    with db.tx(conn):
        tid, created = db.upsert_track(conn, {"title": title, "artists": artists_text, "album": body.album.strip(), "is_manual": 1})
        if created:
            artists.auto_link(conn, tid)
        if url:
            conn.execute("UPDATE tracks SET source_url = coalesce(nullif(source_url, ''), ?) WHERE id = ?", (url, tid))
        if body.crate_id:
            db.add_to_crate(conn, body.crate_id, [tid])
    if url:
        clean_checker.wake()
    return {"track": db.get_track(conn, tid), "created": created}


class TrackPatch(BaseModel):
    title: str | None = None
    artists: str | None = None
    album: str | None = None
    release_date: str | None = None
    notes: str | None = None
    source_url: str | None = None
    remixer: str | None = None      # who made an edit/remix ("" clears it)


TAG_FIELDS = ("title", "artists", "album", "release_date", "remixer")


@app.patch("/api/tracks/{track_id}")
def update_track(track_id: int, body: TrackPatch, conn=Depends(get_conn)):
    track = db.get_track(conn, track_id)
    if not track:
        raise AppError("not_found", "That song doesn't exist anymore.", 404)
    changes = body.model_dump(exclude_none=True)
    if "remixer" in changes:
        changes["remixer"] = changes["remixer"].strip() or None
    warnings = []
    if "title" in changes and not changes["title"].strip():
        raise AppError("bad_title", "A song needs a title.")
    if "source_url" in changes:
        url = changes["source_url"].strip()
        if url and not valid_link(url):
            raise AppError("invalid_url", "Not a YouTube/SoundCloud/Bandcamp link.")
        changes["source_url"] = url or None
        changes["link_auto"] = 0   # you set this link yourself
        if url:
            dupe = conn.execute("SELECT title, artists FROM tracks WHERE source_url = ? AND id <> ?", (url, track_id)).fetchone()
            if dupe:
                warnings.append(f"This link is already used by “{dupe['title']} – {dupe['artists']}”. Kept anyway.")
    if not changes:
        return {"track": track, "warnings": warnings}
    with db.tx(conn):
        sets = ", ".join(f"{k} = ?" for k in changes)
        conn.execute(f"UPDATE tracks SET {sets}, updated_at = datetime('now') WHERE id = ?", (*changes.values(), track_id))
        if "title" in changes or "artists" in changes:
            t = conn.execute("SELECT title, artists FROM tracks WHERE id = ?", (track_id,)).fetchone()
            conn.execute("UPDATE tracks SET norm_key = ? WHERE id = ?", (db.norm_key(t["title"], t["artists"]), track_id))
        # Artist links follow your edits, except exact ones from Spotify and ones you set yourself.
        if "artists" in changes and not conn.execute(
                "SELECT 1 FROM track_artists WHERE track_id = ? AND source IN ('spotify', 'manual') AND role <> 'remixer'", (track_id,)).fetchone():
            conn.execute("DELETE FROM track_artists WHERE track_id = ? AND source = 'parsed'", (track_id,))
            artists.auto_link(conn, track_id)
            artists.cleanup(conn)
        elif "remixer" in changes:
            artists.link_remixer(conn, track_id)
            artists.cleanup(conn)
    updated = db.get_track(conn, track_id)
    if changes.get("source_url"):
        clean_checker.wake()
    if any(k in changes for k in TAG_FIELDS):
        warn = _write_file_tags(conn, updated, fetch_cover=False)
        if warn:
            warnings.append(warn)
        updated = db.get_track(conn, track_id)
    return {"track": updated, "warnings": warnings}


def _write_file_tags(conn, track: dict, fetch_cover: bool) -> str | None:
    p = state.abs_path(track.get("file_rel_path"))
    if not p or not p.is_file() or track["download_status"] != "done":
        return None
    try:
        cover, mime = downloads._cover(track.get("cover_url")) if fetch_cover else (None, "image/jpeg")
        # An edit whose file is current: our own tag write isn't a re-bounce. If it was re-bounced and
        # not reviewed yet, leave it flagged so the new length/format still get picked up.
        was_current = bool(track.get("file_signature")) and edits.signature(p) == track["file_signature"]
        tags.write_tags(p, track, cover, mime)
        conn.execute("UPDATE tracks SET tag_error = NULL WHERE id = ?", (track["id"],))
        if was_current:
            conn.execute("UPDATE tracks SET file_signature = ? WHERE id = ?", (edits.signature(p), track["id"]))
        return None
    except Exception as e:
        log.exception("Tag write failed for track %s", track["id"])
        msg = f"Tags couldn't be written: {e}"
        conn.execute("UPDATE tracks SET tag_error = ? WHERE id = ?", (msg, track["id"]))
        return msg


@app.post("/api/tracks/{track_id}/retag")
def retag(track_id: int, conn=Depends(get_conn)):
    track = db.get_track(conn, track_id)
    if not track:
        raise AppError("not_found", "That song doesn't exist anymore.", 404)
    warn = _write_file_tags(conn, track, fetch_cover=True)
    if warn:
        raise AppError("tag_failed", warn)
    return {"track": db.get_track(conn, track_id)}


# ---------------------------------------------------------------- clean versions (YouTube Music's E badge)

@app.get("/api/tracks/{track_id}")
def get_one_track(track_id: int, conn=Depends(get_conn)):
    track = db.get_track(conn, track_id)
    if not track:
        raise AppError("not_found", "That song doesn't exist anymore.", 404)
    return {"track": track}


@app.post("/api/tracks/{track_id}/cleancheck")
def clean_check_now(track_id: int, conn=Depends(get_conn)):
    track = db.get_track(conn, track_id)
    if not track:
        raise AppError("not_found", "That song doesn't exist anymore.", 404)
    if not ytmusic.video_id(track.get("source_url")):
        raise AppError("not_youtube", "Only YouTube links can be checked.")
    try:
        cleancheck.check_track(conn, track)
    except ytmusic.YTMError as e:
        raise AppError("ytmusic_unreachable", f"Couldn't reach YouTube Music right now ({e}). Try again in a few minutes.", 502)
    return {"track": db.get_track(conn, track_id)}


class SwapBody(BaseModel):
    ids: list[int]
    to: str = "explicit"   # or "clean"


def _other_copy(t: dict, to: str) -> dict | None:
    """The copy to swap to, if the song has one."""
    check = (t or {}).get("clean") or {}
    if to == "explicit" and check.get("result") in ("clean", "unofficial"):
        return check.get("twin")   # clean edits, and user uploads where you chose the official explicit copy
    if to == "clean" and check.get("result") == "explicit":
        return check.get("clean_twin")
    return None


@app.post("/api/tracks/swap_version")
def swap_version(body: SwapBody, conn=Depends(get_conn)):
    """Swap songs to their explicit (or clean) copy on YouTube Music.

    A song with a downloaded file keeps its link and label until the other copy has downloaded (same file
    path, so Rekordbox keeps its link); if that download fails, nothing changes, because the file is still the
    old version. A song without a file switches its link right away (and downloads if it was missing or failed)."""
    if body.to not in ("explicit", "clean"):
        raise AppError("bad_request", "Swap to explicit or clean.")
    swapped, to_download, pending = [], [], {}
    with db.tx(conn):
        for tid in body.ids:
            t = db.get_track(conn, tid)
            target = _other_copy(t, body.to)
            if not target:
                continue
            url = ytmusic.watch_url(target["video_id"])
            mine = (t["clean"] or {}).get("video_id")
            mine_info = {"video_id": mine, "title": t["title"], "artists": t["artists"],
                         "album": None, "duration_ms": t.get("file_duration_ms") or t.get("duration_ms")} if mine else None
            # We already know what the other copy is, so record it (with a way back) instead of checking again.
            result = {"result": body.to, "video_id": target["video_id"], "official": True, "checked_at": time.time(),
                      "swapped_from": t["source_url"], "v": ytmusic.RULES}
            if mine_info and (t["clean"] or {}).get("official"):
                result["twin" if body.to == "clean" else "clean_twin"] = mine_info
            swapped.append(tid)
            if t["download_status"] == "done":
                pending[tid] = (url, {"clean_check": result})   # switches once the new file is in
                continue
            conn.execute("UPDATE tracks SET source_url = ?, clean_url = ?, clean_check = ?, clean_checked_at = ?, "
                         "updated_at = datetime('now') WHERE id = ?", (url, url, json.dumps(result), result["checked_at"], tid))
            if t["download_status"] in ("missing", "error"):
                to_download.append(tid)
    queued = downloads.enqueue(conn, to_download, replace=True)["queued"] if to_download else 0
    if pending:
        queued += downloads.enqueue(conn, list(pending), replace=True, swaps=pending)["queued"]
    return {"swapped": len(swapped), "queued": queued, "pending": len(pending),
            "tracks": [db.get_track(conn, tid) for tid in swapped]}


class CleanOnBody(BaseModel):
    on: bool


@app.put("/api/clean/check")
def set_clean_check(body: CleanOnBody, conn=Depends(get_conn)):
    with db.tx(conn):
        db.set_setting(conn, "clean_check_on", "1" if body.on else "0")
    clean_checker.wake()
    return cleancheck.status(conn, clean_checker)


def _cancel_downloads(conn, ids) -> None:
    ids = list(ids)
    if not ids:
        return
    for job in conn.execute(f"SELECT id FROM jobs WHERE track_id IN ({placeholders(ids)}) AND status IN ('queued','running','interrupted')", ids):
        downloads.cancel(conn, job["id"])


@app.post("/api/tracks/trash")
def trash_tracks(body: IdsBody, conn=Depends(get_conn)):
    """Move songs to the Trash. Nothing is deleted until the Trash is emptied."""
    with db.tx(conn):
        n = trash.trash(conn, body.ids, {"kind": "deleted"})
    _cancel_downloads(conn, body.ids)
    return {"trashed": n}


@app.post("/api/tracks/restore")
def restore_tracks(body: IdsBody, conn=Depends(get_conn)):
    with db.tx(conn):
        n = trash.restore(conn, body.ids)
    return {"restored": n}


class HideBody(BaseModel):
    ids: list[int]
    hidden: bool = True


class HideCrateBody(BaseModel):
    hidden: bool = True


@app.post("/api/crates/{crate_id}/hide")
def hide_crate(crate_id: int, body: HideCrateBody, conn=Depends(get_conn)):
    """Hide a crate or folder (its songs go to Hidden, unless they're also in a crate you still see), or show it."""
    if not conn.execute("SELECT 1 FROM crates WHERE id = ?", (crate_id,)).fetchone():
        raise AppError("not_found", "That crate doesn't exist.", 404)
    with db.tx(conn):
        return db.hide_crate(conn, crate_id, body.hidden)


@app.post("/api/tracks/hide")
def hide_tracks(body: HideBody, conn=Depends(get_conn)):
    """Hide songs from every view (or show them again). Nothing is deleted."""
    with db.tx(conn):
        n = trash.set_hidden(conn, body.ids, body.hidden)
    return {"changed": n}


@app.post("/api/trash/empty")
def empty_trash(conn=Depends(get_conn)):
    """Permanently delete every song in the Trash (their MP3s go to the macOS Trash)."""
    ids = [r[0] for r in conn.execute("SELECT id FROM tracks WHERE trashed_at IS NOT NULL")]
    if not ids:
        return {"deleted": 0, "trashed_files": 0, "failed": []}
    return delete_tracks(IdsBody(ids=ids), conn)


@app.post("/api/tracks/delete")
def delete_tracks(body: IdsBody, conn=Depends(get_conn)):
    """Delete from library: MP3s go to the macOS Trash, rows are removed.
    Set Setter rows keep their label so your set notes still read right."""
    rows = conn.execute(f"SELECT id, title, artists, file_rel_path FROM tracks WHERE id IN ({placeholders(body.ids)})", body.ids).fetchall()
    _cancel_downloads(conn, body.ids)
    trashed, failed, failed_ids = 0, [], set()
    for r in rows:
        p = state.abs_path(r["file_rel_path"])
        if p and p.exists():
            try:
                library.trash(p)
                trashed += 1
            except Exception as e:
                log.exception("Trash failed for %s", p)
                failed.append({"title": r["title"], "reason": str(e)})
                failed_ids.add(r["id"])
    with db.tx(conn):
        for r in rows:
            if r["id"] in failed_ids:
                continue
            conn.execute("UPDATE set_items SET label = ? WHERE track_id = ? AND label = ''", (f"{r['title']} — {r['artists']}", r["id"]))
            conn.execute("DELETE FROM tracks WHERE id = ?", (r["id"],))
    return {"deleted": len(rows) - len(failed), "trashed_files": trashed, "failed": failed}


@app.get("/api/tracks/{track_id}/audio")
def track_audio(track_id: int, conn=Depends(get_conn)):
    row = conn.execute("SELECT file_rel_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
    p = state.abs_path(row["file_rel_path"]) if row else None
    if not p or not p.is_file():
        raise AppError("missing_file", "The audio file is missing — Relocate it.", 404)
    # Re-downloads (e.g. a version swap) replace the file at the same path, so never let the player reuse a cached copy.
    return FileResponse(p, media_type=tags.MEDIA_TYPES.get(tags.kind_of(p) or "mp3", "audio/mpeg"), headers={"Cache-Control": "no-cache"})


@app.get("/api/tracks/{track_id}/yt_search")
def track_yt_search(track_id: int, refresh: bool = False, conn=Depends(get_conn)):
    track = db.get_track(conn, track_id)
    if not track:
        raise AppError("not_found", "That song doesn't exist anymore.", 404)
    try:
        out = yt_search.search(track, conn, refresh=refresh)
    except yt_search.RateLimited:
        search_ahead.pause()  # if YouTube is pushing back, don't add background searches on top
        raise
    return out


@app.get("/api/tracks/{track_id}/yt_search/clean")
def track_yt_search_clean(track_id: int, conn=Depends(get_conn)):
    """Which Find results are the clean copy of an explicit song. Asked separately, after Find has shown
    its results, so Find never waits for YouTube Music."""
    track = db.get_track(conn, track_id)
    if not track:
        raise AppError("not_found", "That song doesn't exist anymore.", 404)
    if db.get_setting(conn, "clean_check_on", "1") != "1":
        return {"clean": {}}
    hit = yt_search.cached(conn, track)
    results = yt_search._annotate(track, hit[0]) if hit else []
    marked = ytmusic.annotate_results(track, results, ytmusic.interactive_client())
    return {"clean": {r["url"]: r["clean_of"] for r in marked if r.get("clean_of")}}


def _search_ahead_setting(conn) -> int:
    try:
        return int(db.get_setting(conn, "search_ahead", yt_search.AHEAD_DEFAULT))
    except (TypeError, ValueError):
        return yt_search.AHEAD_DEFAULT


@app.post("/api/yt_search/ahead")
def yt_search_ahead(body: IdsBody, conn=Depends(get_conn)):
    """The next songs in on-screen order; searched quietly in the background."""
    return {"queued": search_ahead.request(body.ids, _search_ahead_setting(conn)),
            "paused_until": search_ahead.paused_until if search_ahead.paused else None}


# ---------------------------------------------------------------- downloads / jobs

class DownloadBody(BaseModel):
    ids: list[int]
    replace: bool = False


@app.post("/api/downloads")
def start_downloads(body: DownloadBody, conn=Depends(get_conn)):
    return downloads.enqueue(conn, body.ids, replace=body.replace)


class ViewBody(BaseModel):
    view: str


@app.post("/api/autofill")
def start_autofill(body: ViewBody, conn=Depends(get_conn)):
    """Auto-fill links for the songs in this view that need one (see autofill.py)."""
    if body.view.split(":", 1)[-1] in db.BINS:
        raise AppError("bad_view", "Restore songs from here first.")
    tracks = list_tracks(body.view, "", conn=conn)["tracks"]
    ids = [t["id"] for t in tracks if not (t["source_url"] or "").strip() and t["download_status"] not in ("done", "missing")]
    return auto_filler.begin(ids, body.view)


@app.post("/api/autofill/stop")
def stop_autofill():
    return auto_filler.stop()


@app.post("/api/autofill/undo")
def undo_autofill(body: ViewBody, conn=Depends(get_conn)):
    """Take back the links Auto-fill added to songs in this view that aren't downloaded or downloading:
    they go back to Needs Link. Links you set yourself, and downloaded songs, are never touched."""
    if body.view.split(":", 1)[-1] in db.BINS:
        return {"undone": 0}
    ids = [t["id"] for t in list_tracks(body.view, "", conn=conn)["tracks"]
           if t.get("link_auto") and t["download_status"] in ("none", "error")]
    with db.tx(conn):
        for tid in ids:
            conn.execute("UPDATE tracks SET source_url = NULL, link_auto = 0, clean_url = NULL, clean_check = NULL, "
                         "clean_checked_at = NULL, download_status = 'none', error_code = NULL, error_msg = NULL, "
                         "updated_at = datetime('now') WHERE id = ? AND link_auto = 1", (tid,))
            conn.execute("UPDATE jobs SET status = 'dismissed' WHERE track_id = ? AND status = 'failed'", (tid,))
    return {"undone": len(ids)}


@app.post("/api/downloads/all")
def download_all(body: ViewBody, conn=Depends(get_conn)):
    if body.view.split(":", 1)[-1] in db.BINS:
        return {"queued": 0, "skipped": []}
    tracks = list_tracks(body.view, "", conn=conn)["tracks"]
    owed = lambda t: t.get("job_status") == "failed" and t.get("job_url") and t["job_url"] != t["source_url"]   # a failed swap
    ids = [t["id"] for t in tracks if ((t["source_url"] or "") and t["download_status"] in ("none", "error")) or owed(t)]
    if not ids:
        return {"queued": 0, "skipped": []}
    return downloads.enqueue(conn, ids)


@app.get("/api/jobs")
def jobs(conn=Depends(get_conn)):
    def fetch(statuses, limit=200):
        return [dict(r) for r in conn.execute(
            f"SELECT j.*, t.title, t.artists FROM jobs j JOIN tracks t ON t.id = j.track_id "
            f"WHERE j.status IN ({placeholders(statuses)}) ORDER BY j.id LIMIT ?", (*statuses, limit))]
    return {"active": fetch(("running", "queued")), "interrupted": fetch(("interrupted",)), "failed": fetch(("failed",)),
            "app_errors": list(state.app_errors), "paused_reason": downloads.paused_reason}


class JobIds(BaseModel):
    ids: list[int] | None = None


@app.post("/api/jobs/retry")
def retry_jobs(body: JobIds, conn=Depends(get_conn)):
    return {"retried": downloads.retry(conn, body.ids)}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: int, conn=Depends(get_conn)):
    downloads.cancel(conn, job_id)
    return {"ok": True}


@app.post("/api/jobs/cancel_all")
def cancel_all(conn=Depends(get_conn)):
    downloads.cancel_all(conn)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/dismiss")
def dismiss_job(job_id: int, conn=Depends(get_conn)):
    downloads.dismiss(conn, job_id)
    return {"ok": True}


class ResumeBody(BaseModel):
    resume: bool


@app.post("/api/jobs/interrupted")
def interrupted(body: ResumeBody, conn=Depends(get_conn)):
    return {"count": downloads.resume_interrupted(conn, body.resume)}


@app.post("/api/errors/clear")
def clear_errors():
    state.app_errors.clear()
    return {"ok": True}


# ---------------------------------------------------------------- spotify

def _client_id(conn) -> str:
    return db.get_setting(conn, "spotify_client_id", "")


def _owner(conn) -> str | None:
    return db.get_setting(conn, "library_id")


@app.post("/api/spotify/login")
def spotify_login(conn=Depends(get_conn)):
    url = spotify.start_login(_client_id(conn), get_port(), _owner(conn))
    tools.open_url(url)
    return {"url": url, "redirect_uri": spotify.redirect_uri(get_port())}


@app.post("/api/spotify/cancel_login")
def spotify_cancel_login():
    spotify.cancel_login()
    return {"ok": True}


@app.get("/callback", response_class=HTMLResponse)
def spotify_callback(request: Request, code: str | None = None, error: str | None = None):
    ok, message = spotify.finish_login(code, request.query_params.get("state"), error)
    _connected_cache.clear()
    color = "#1db954" if ok else "#ff5c5c"
    return f"""<!doctype html><meta charset=utf-8><title>DJ Crate</title>
<body style="background:#111;color:#eee;font:16px -apple-system,sans-serif;display:grid;place-items:center;height:90vh">
<div style="text-align:center"><div style="font-size:48px;color:{color}">{'✓' if ok else '!'}</div><p>{message}</p></div>"""


@app.post("/api/spotify/logout")
def spotify_logout(conn=Depends(get_conn)):
    spotify.clear_tokens(_client_id(conn), _owner(conn))
    _connected_cache.clear()
    spotify.cancel_login()
    return {"ok": True}


def _spotify_client(conn) -> spotify.Client:
    try:
        return spotify.Client(_client_id(conn), _owner(conn))
    except spotify.SpotifyError:
        _connected_cache.clear()
        raise


def _on_spotify_error(e: spotify.SpotifyError):
    if e.code in ("revoked", "not_logged_in"):
        _connected_cache.clear()


@app.get("/api/spotify/playlists")
def spotify_playlists(conn=Depends(get_conn)):
    try:
        with _spotify_client(conn) as client:
            return {"me": client.me(), "playlists": spotify.my_playlists(client)}
    except spotify.SpotifyError as e:
        _on_spotify_error(e)
        raise


class ImportBody(BaseModel):
    ref: str
    parent_id: int | None = None


@app.post("/api/spotify/import")
def spotify_import(body: ImportBody, conn=Depends(get_conn)):
    pid = spotify.parse_playlist_ref(body.ref)
    existing = conn.execute("SELECT id FROM crates WHERE spotify_playlist_id = ?", (pid,)).fetchone()
    if existing:
        result = resync(existing["id"], conn)
        return {**result, "crate_id": existing["id"], "already_imported": True}
    try:
        with _spotify_client(conn) as client:
            data = spotify.fetch_playlist(client, pid)
    except spotify.SpotifyError as e:
        _on_spotify_error(e)
        raise
    with db.tx(conn):
        # Imported meanwhile (a double click, two windows): re-sync that crate instead of making a second one.
        existing = conn.execute("SELECT * FROM crates WHERE spotify_playlist_id IN (?, ?)", (pid, data["playlist_id"])).fetchone()
        if existing:
            result, trashed_ids = _apply_resync(conn, existing, data, force=False)
        else:
            crate_id = _create_crate(conn, data["name"], "spotify", body.parent_id, data["playlist_id"])
    if existing:
        _cancel_downloads(conn, trashed_ids)
        return {**result, "already_imported": True}
    with db.tx(conn):
        ids, new = [], 0
        for meta in data["tracks"]:
            tid, created = db.upsert_track(conn, meta)
            artists.link_spotify(conn, tid, meta.get("artist_list") or [])
            ids.append(tid)
            new += created
        db.add_to_crate(conn, crate_id, ids, from_source=True)
        conn.execute("UPDATE crates SET last_synced = datetime('now') WHERE id = ?", (crate_id,))
    return {"crate_id": crate_id, "name": data["name"], "imported": len(set(ids)), "new_tracks": new,
            "already_known": len(set(ids)) - new, "skipped": data["skipped"]}


@app.post("/api/crates/{crate_id}/resync")
def resync(crate_id: int, conn=Depends(get_conn), force: bool = False):
    """force: flag the gone songs even when that's most (or all) of the crate (see _apply_resync)."""
    crate = conn.execute("SELECT * FROM crates WHERE id = ?", (crate_id,)).fetchone()
    if not crate or not crate["spotify_playlist_id"]:
        raise AppError("not_spotify", "Only crates imported from Spotify can re-sync.")
    try:
        with _spotify_client(conn) as client:
            data = spotify.fetch_playlist(client, crate["spotify_playlist_id"])
    except spotify.SpotifyError as e:
        _on_spotify_error(e)
        raise
    with db.tx(conn):
        result, trashed_ids = _apply_resync(conn, crate, data, force)
    _cancel_downloads(conn, trashed_ids)
    return result


def _apply_resync(conn, crate, data: dict, force: bool) -> tuple[dict, list[int]]:
    """Bring a Spotify crate up to date with a fetched playlist (call inside a transaction).

    Safety: if Spotify sent no songs for a crate that has some, or the songs gone would be more than
    half of the crate, that looks like a Spotify hiccup rather than you emptying the playlist, so
    nothing is flagged or trashed; the result carries a `warning` instead (re-sync with force to apply)."""
    crate_id = crate["id"]
    fetched = []
    for meta in data["tracks"]:
        tid = db.upsert_track(conn, meta)[0]
        artists.link_spotify(conn, tid, meta.get("artist_list") or [])   # exact IDs replace guessed links
        fetched.append(tid)
    artists.cleanup(conn)
    current = {r["track_id"]: (bool(r["removed_from_source"]), bool(r["from_source"])) for r in conn.execute(
        "SELECT track_id, removed_from_source, from_source FROM crate_tracks WHERE crate_id = ?", (crate_id,))}
    plan = spotify.plan_resync(current, fetched)
    on_playlist = sum(1 for was_removed, src in current.values() if src and not was_removed)
    warning, held_back = None, 0
    if plan["removed"] and not force and (not fetched or len(plan["removed"]) * 2 > on_playlist):
        held_back = len(plan["removed"])
        warning = (f"Spotify sent no songs for “{crate['name']}”, so nothing was removed. If you really emptied the playlist, re-sync this crate on its own and confirm."
                   if not fetched else
                   f"{held_back} of {on_playlist} songs in “{crate['name']}” seem gone from Spotify. That's a lot, so nothing was removed. "
                   "If you really took them off the playlist, re-sync this crate on its own and confirm.")
        plan["removed"] = []
    db.add_to_crate(conn, crate_id, plan["add"], from_source=True)
    for tid in plan["claim"]:
        conn.execute("UPDATE crate_tracks SET from_source = 1 WHERE crate_id = ? AND track_id = ?", (crate_id, tid))
    for tid in plan["removed"]:
        conn.execute("UPDATE crate_tracks SET removed_from_source = 1 WHERE crate_id = ? AND track_id = ?", (crate_id, tid))
    for tid in plan["restored"]:
        conn.execute("UPDATE crate_tracks SET removed_from_source = 0 WHERE crate_id = ? AND track_id = ?", (crate_id, tid))
    # Removed from the playlist and in no other crate: to the Trash. Back on the playlist: out of it again.
    trashed_ids = trash.orphans(conn, plan["removed"], [crate_id])
    trashed = trash.trash(conn, trashed_ids, {"kind": "spotify", "crate": crate["name"], "crate_id": crate_id})
    trash.after_spotify_return(conn, crate_id, plan["restored"])
    conn.execute("UPDATE crates SET last_synced = datetime('now') WHERE id = ?", (crate_id,))
    result = {"crate_id": crate_id, "name": crate["name"], "added": len(plan["add"]), "removed": len(plan["removed"]), "trashed": trashed,
              "restored": len(plan["restored"]), "skipped": data["skipped"]}
    if warning:
        result.update(warning=warning, held_back=held_back)
    return result, trashed_ids


# ---------------------------------------------------------------- sets (boards)

@app.get("/api/sets")
def list_sets(conn=Depends(get_conn)):
    return {"sets": [dict(r) for r in conn.execute(
        "SELECT s.*, (SELECT count(*) FROM set_nodes n WHERE n.set_id = s.id AND n.kind = 'song') items "
        "FROM sets s ORDER BY s.updated_at DESC")]}


@app.post("/api/sets")
def create_set(body: NameBody, conn=Depends(get_conn)):
    name = body.name.strip() or "Untitled set"
    with db.tx(conn):
        cur = conn.execute("INSERT INTO sets (name) VALUES (?)", (name,))
    return {"id": cur.lastrowid}


@app.get("/api/sets/{set_id}")
def get_set(set_id: int, conn=Depends(get_conn)):
    return setboard.get_board(conn, set_id)


class SetPatch(BaseModel):
    name: str | None = None
    notes: str | None = None


@app.patch("/api/sets/{set_id}")
def update_set(set_id: int, body: SetPatch, conn=Depends(get_conn)):
    changes = body.model_dump(exclude_none=True)
    if "name" in changes:
        changes["name"] = changes["name"].strip() or "Untitled set"
    if changes:
        with db.tx(conn):
            sets = ", ".join(f"{k} = ?" for k in changes)
            conn.execute(f"UPDATE sets SET {sets}, updated_at = datetime('now') WHERE id = ?", (*changes.values(), set_id))
    return {"ok": True}


class SetBoardBody(BaseModel):
    nodes: list[dict]
    edges: list[dict]


@app.put("/api/sets/{set_id}/board")
def save_set_board(set_id: int, body: SetBoardBody, conn=Depends(get_conn)):
    return setboard.replace_board(conn, set_id, body.nodes, body.edges)


class SetNodePatch(BaseModel):
    cue_time: str | None = None
    length_ms: int | None = None
    text: str | None = None
    clear_length: bool = False


@app.patch("/api/sets/{set_id}/nodes/{node_id}")
def patch_set_node(set_id: int, node_id: int, body: SetNodePatch, conn=Depends(get_conn)):
    changes = body.model_dump(exclude_none=True)
    if changes.pop("clear_length", False):
        changes["length_ms"] = None
    return setboard.patch_node(conn, set_id, node_id, changes)


class TransitionBody(BaseModel):
    after_node: int
    text: str


@app.post("/api/sets/{set_id}/transition")
def add_set_transition(set_id: int, body: TransitionBody, conn=Depends(get_conn)):
    return setboard.add_transition(conn, set_id, body.after_node, body.text)


@app.post("/api/sets/{set_id}/nodes/{node_id}/save_mix")
def save_set_node_as_mix(set_id: int, node_id: int, conn=Depends(get_conn)):
    return setboard.save_mix(conn, set_id, node_id)


class PairBody(BaseModel):
    a_node: int
    b_node: int
    text: str = ""


@app.post("/api/sets/{set_id}/save_pair")
def save_set_pair(set_id: int, body: PairBody, conn=Depends(get_conn)):
    return setboard.save_pair_as_mix(conn, set_id, body.a_node, body.b_node, body.text)


@app.delete("/api/sets/{set_id}")
def delete_set(set_id: int, conn=Depends(get_conn)):
    """Returns a snapshot so the UI can Undo."""
    snap = setboard.snapshot(conn, set_id)
    with db.tx(conn):
        conn.execute("DELETE FROM sets WHERE id = ?", (set_id,))
    return {"snapshot": snap}


class SetSnapshot(BaseModel):
    snapshot: dict


@app.post("/api/sets/restore")
def restore_set(body: SetSnapshot, conn=Depends(get_conn)):
    return {"id": setboard.restore(conn, body.snapshot)}


@app.get("/api/sets/{set_id}/export")
def export_set(set_id: int, conn=Depends(get_conn)):
    return {"text": setboard.set_text(setboard.get_board(conn, set_id))}


@app.post("/api/sets/{set_id}/export_file")
def export_set_file(set_id: int, conn=Depends(get_conn)):
    data = setboard.get_board(conn, set_id)
    downloads_dir = Path.home() / "Downloads"
    downloads_dir.mkdir(exist_ok=True)
    dest = library.unique_path(downloads_dir, library.safe_filename(data["set"]["name"], "") or "Set", ".txt")
    dest.write_text(setboard.set_text(data))
    tools.reveal(dest)
    return {"path": str(dest)}


# ---------------------------------------------------------------- cutting (mixes, samples, song boards)

@app.get("/api/cutting/songs")
def cutting_songs(q: str = "", connected: bool = False, conn=Depends(get_conn)):
    return {"songs": cutting.cutting_songs(conn, q, connected)}


@app.get("/api/cutting/board/{track_id}")
def cutting_board(track_id: int, depth: int = 1, conn=Depends(get_conn)):
    return cutting.board(conn, track_id, depth)


class LayoutBody(BaseModel):
    positions: list[dict]


@app.put("/api/cutting/board/{track_id}/layout")
def cutting_layout(track_id: int, body: LayoutBody, conn=Depends(get_conn)):
    cutting.save_layout(conn, track_id, body.positions)
    return {"ok": True}


class BoardSongBody(BaseModel):
    track_id: int
    x: float | None = None
    y: float | None = None


@app.post("/api/cutting/board/{track_id}/songs")
def cutting_board_add(track_id: int, body: BoardSongBody, conn=Depends(get_conn)):
    at = {"x": body.x, "y": body.y} if body.x is not None and body.y is not None else None
    cutting.add_to_board(conn, track_id, body.track_id, at)
    return {"ok": True}


@app.delete("/api/cutting/board/{track_id}/songs/{song_id}")
def cutting_board_remove(track_id: int, song_id: int, conn=Depends(get_conn)):
    cutting.remove_from_board(conn, track_id, song_id)
    return {"ok": True}


@app.delete("/api/cutting/board/{track_id}/layout")
def cutting_layout_reset(track_id: int, conn=Depends(get_conn)):
    cutting.reset_layout(conn, track_id)
    return {"ok": True}


class MixBody(BaseModel):
    in_ids: list[int]
    out_ids: list[int]
    note: str = ""


@app.post("/api/mixes")
def create_mix(body: MixBody, conn=Depends(get_conn)):
    return cutting.create_mix(conn, body.in_ids, body.out_ids, body.note)


class MixPatch(BaseModel):
    note: str | None = None
    in_ids: list[int] | None = None
    out_ids: list[int] | None = None


@app.patch("/api/mixes/{mix_id}")
def update_mix(mix_id: int, body: MixPatch, conn=Depends(get_conn)):
    return cutting.update_mix(conn, mix_id, body.note, body.in_ids, body.out_ids)


@app.delete("/api/mixes/{mix_id}")
def delete_mix(mix_id: int, conn=Depends(get_conn)):
    return {"snapshot": cutting.delete_mix(conn, mix_id)}


class MixSnapshot(BaseModel):
    snapshot: dict


@app.post("/api/mixes/restore")
def restore_mix(body: MixSnapshot, conn=Depends(get_conn)):
    return cutting.restore_mix(conn, body.snapshot)


@app.get("/api/mixes/from/{track_id}")
def mixes_from(track_id: int, conn=Depends(get_conn)):
    return {"mixes": cutting.mixes_from(conn, track_id)}


class SampleBody(BaseModel):
    sample_track_id: int | None = None
    text: str = ""


@app.post("/api/tracks/{track_id}/samples")
def add_sample(track_id: int, body: SampleBody, conn=Depends(get_conn)):
    return cutting.add_sample(conn, track_id, body.sample_track_id, body.text)


class SamplePatch(BaseModel):
    text: str | None = None
    sample_track_id: int | None = None
    unlink: bool = False


@app.patch("/api/samples/{sample_id}")
def update_sample(sample_id: int, body: SamplePatch, conn=Depends(get_conn)):
    link = None if body.unlink else (body.sample_track_id if body.sample_track_id is not None else cutting.UNSET)
    cutting.update_sample(conn, sample_id, body.text, link)
    return {"ok": True}


@app.get("/api/tracks/{track_id}/samples")
def get_samples(track_id: int, conn=Depends(get_conn)):
    return cutting.samples_of(conn, track_id)


# ---------------------------------------------------------------- rekordbox (BPM & key in, playlists out)

class XmlBody(BaseModel):
    path: str


class RekordboxSendBody(BaseModel):
    on: bool | None = None
    include_hidden: bool | None = None   # also send hidden crates (and the songs they hid)


@app.get("/api/mytags")
def list_mytags(conn=Depends(get_conn)):
    """Every Rekordbox My Tag found in the XML export, with how many songs have it. Read-only."""
    rows = conn.execute(
        "SELECT min(j.value) AS name, count(DISTINCT t.id) AS songs FROM tracks t, json_each(t.rekordbox_mytags) j "
        f"WHERE t.rekordbox_mytags IS NOT NULL AND {db.ACTIVE} GROUP BY lower(j.value) ORDER BY lower(j.value)").fetchall()
    return {"tags": [{"name": r["name"], "songs": r["songs"]} for r in rows]}


@app.put("/api/rekordbox/xml")
def rekordbox_set_xml(body: XmlBody, conn=Depends(get_conn)):
    p = Path(body.path).expanduser()
    if not p.is_file():
        raise AppError("not_found", "That file doesn't exist.", 400)
    try:
        rekordbox._read_xml(p)
    except Exception:
        raise AppError("bad_xml", "That doesn't look like a Rekordbox XML export (File → Export Collection in xml format).", 400)
    db.set_setting(conn, "rekordbox_xml", str(p))
    rekordbox.run_import(conn)
    return rekordbox.status(conn)


@app.post("/api/rekordbox/import")
def rekordbox_import(conn=Depends(get_conn)):
    if not db.get_setting(conn, "rekordbox_xml"):
        raise AppError("no_xml", "Choose your Rekordbox XML file first.", 400)
    rekordbox.run_import(conn)
    return rekordbox.status(conn)


@app.delete("/api/rekordbox/xml")
def rekordbox_forget_xml(conn=Depends(get_conn)):
    with db.tx(conn):
        conn.execute("DELETE FROM settings WHERE key IN ('rekordbox_xml', 'rekordbox_xml_mtime', 'rekordbox_import')")
    return rekordbox.status(conn)


@app.put("/api/rekordbox/export")
def rekordbox_export(body: RekordboxSendBody, conn=Depends(get_conn)):
    if body.on is not None:
        db.set_setting(conn, "rekordbox_export_on", "1" if body.on else "0")
    if body.include_hidden is not None:
        db.set_setting(conn, "rekordbox_include_hidden", "1" if body.include_hidden else "0")
    if db.get_setting(conn, "rekordbox_export_on") == "1":
        rekordbox.write_export(state, conn)
    return rekordbox.status(conn)


@app.get("/api/rekordbox/libraries")
def rekordbox_libraries():
    """The libraries on this Mac, and which go in the Rekordbox file (all, unless unticked)."""
    out = rekordbox.left_out_libraries()
    return {"libraries": [{"path": l["path"], "name": l["name"], "exists": l["exists"], "included": l["path"] not in out}
                          for l in libraries.describe(state.library if state.status == "ok" else None)]}


class IncludeLibraryBody(BaseModel):
    path: str
    included: bool


@app.put("/api/rekordbox/libraries")
def rekordbox_include_library(body: IncludeLibraryBody):
    rekordbox.set_library_included(body.path, body.included)
    if state.status == "ok" and not state.read_only:   # the file follows straight away
        conn = state.conn()
        try:
            rekordbox.write_export(state, conn)
        finally:
            conn.close()
    return rekordbox_libraries()


@app.post("/api/rekordbox/export/now")
def rekordbox_export_now(conn=Depends(get_conn)):
    """Write `DJ Crate for Rekordbox.xml` right now (Export → Rekordbox → Export now). Works whether or not
    "keep it up to date by itself" is on, and doesn't change that switch."""
    result = rekordbox.write_export(state, conn)
    return {**rekordbox.status(conn), "changed": bool(result.get("changed")), "error": result.get("error")}


@app.post("/api/rekordbox/export/reveal")
def rekordbox_export_reveal(conn=Depends(get_conn)):
    p = rekordbox.export_path()
    if not p.exists():
        rekordbox.write_export(state, conn)
    tools.reveal(p)
    return {"ok": True}


# ---------------------------------------------------------------- genius (sample lookup)

@app.get("/api/tracks/{track_id}/genius")
def genius_suggestions(track_id: int, refresh: bool = False, genius_id: int | None = None, conn=Depends(get_conn)):
    owner = _owner(conn)
    return genius.suggestions(conn, lambda: genius.Client(genius.load_token(owner)), track_id,
                              refresh=refresh, genius_id=genius_id)


class GeniusApplyBody(BaseModel):
    items: list[dict]


@app.post("/api/tracks/{track_id}/genius/apply")
def genius_apply(track_id: int, body: GeniusApplyBody, conn=Depends(get_conn)):
    return {"added": genius.apply(conn, track_id, body.items), **cutting.samples_of(conn, track_id)}


class TokenBody(BaseModel):
    token: str


@app.put("/api/genius/token")
def genius_token(body: TokenBody, conn=Depends(get_conn)):
    token = body.token.strip()
    if not token:
        raise AppError("bad_token", "Paste the access token from your Genius API client.")
    genius.check_token(token)
    genius.save_token(_owner(conn), token)
    return {"ok": True}


@app.delete("/api/genius/token")
def genius_logout(conn=Depends(get_conn)):
    genius.clear_token(_owner(conn))
    return {"ok": True}


@app.delete("/api/samples/{sample_id}")
def delete_sample(sample_id: int, conn=Depends(get_conn)):
    cutting.delete_sample(conn, sample_id)
    return {"ok": True}


# ---------------------------------------------------------------- settings & tools

@app.get("/api/settings")
def get_settings(conn=Depends(get_conn)):
    return {
        "spotify_client_id": _client_id(conn),
        "redirect_uri": spotify.redirect_uri(get_port()),
        "port": get_port(),
        "cookies_browser": db.get_setting(conn, "cookies_browser", ""),
        "cookie_browsers": list(COOKIE_BROWSERS),
        "cookies_profile": db.get_setting(conn, "cookies_profile", ""),
        "cookie_profiles": cookies.profiles(db.get_setting(conn, "cookies_browser", "")),
        "library_path": str(state.library),
        "library_name": db.get_setting(conn, "library_name") or state.library.name,
        "ask_on_launch": libraries.ask_on_launch(),
        "log_dir": str(LOG_DIR),
        "ffmpeg": tools.ffmpeg_dir(),
        "ytdlp": tools.ytdlp_version(),
        "search_ahead": _search_ahead_setting(conn),
        "search_ahead_max": yt_search.AHEAD_MAX,
        "js_runtime": tools.js_runtime(),
        "js_runtime_path": tools.which(tools.js_runtime()) if tools.js_runtime() else None,
        "backups": backup.list_backups(state),
        "update_check": updates.enabled(),
        "artists_skip_hidden": artists.skip_hidden(conn),
        "artists_min_songs": artists.min_songs(conn),
        "version": __version__,
        "install": "app" if config.BUNDLED else "git",
    }


# ---------------------------------------------------------------- formats, export to folder, edits

class ConvertBody(BaseModel):
    to: str              # "mp3" (320 kbps, lossy) or "aiff" (from WAV, lossless)
    keep_original: bool = True


@app.post("/api/tracks/{track_id}/convert")
def convert_track(track_id: int, body: ConvertBody, conn=Depends(get_conn)):
    out = library.convert(state, conn, track_id, body.to, body.keep_original)   # its own short transaction
    t = out["track"]
    out["in_rekordbox"] = bool(t.get("bpm") or t.get("musical_key") or t.get("mytags"))   # it came back in your Rekordbox XML
    return out


_export_job: dict = {"running": False}
_export_lock = __import__("threading").Lock()   # so two exports can't both start


class ExportFolderBody(BaseModel):
    crate_id: int
    dest: str


@app.post("/api/export_folder")
def export_folder(body: ExportFolderBody, conn=Depends(get_conn)):
    """Copy a crate's (or folder's) songs into a normal folder, e.g. for Logic or a friend."""
    if _export_job.get("running"):
        raise AppError("busy", "An export is already running.")
    dest = Path(body.dest).expanduser()
    if not dest.is_dir():
        raise AppError("not_found", "Pick a folder to export into.")
    plan = library.export_plan(state, conn, body.crate_id)
    if not plan:
        raise AppError("empty", "Nothing downloaded in this crate yet.")
    return _start_export(plan, dest)


def _start_export(plan, dest: Path, aiff: bool = False, replace_changed: bool = False, after=None) -> dict:
    if not plan:
        raise AppError("empty", "Nothing downloaded to export yet.")
    with _export_lock:
        if _export_job.get("running"):
            raise AppError("busy", "An export is already running.")
        _export_job.clear()
        _export_job.update(running=True, done=0, total=len(plan), result=None, error=None)

    def run():
        try:
            res = library.export_folder(plan, dest, lambda i, n: _export_job.update(done=i, total=n), aiff=aiff,
                                        replace_changed=replace_changed)
            if after:   # e.g. the Rekordbox XML for a folder of copies, once the copies are there
                conn = state.conn()
                try:
                    res = {**res, **after(conn)}
                except Exception as e:   # the copies are there: say what went wrong, keep the counts
                    log.exception("After-export step failed")
                    res = {**res, "after_error": str(e)}
                finally:
                    conn.close()
            _export_job.update(result=res)
        except Exception as e:
            log.exception("Export to folder failed")
            _export_job.update(error=str(e))
        finally:
            _export_job["running"] = False

    import threading
    threading.Thread(target=run, name="export-folder", daemon=True).start()
    return dict(_export_job)


@app.get("/api/music_apps")
def list_music_apps():
    return {"apps": tools.music_apps()}


class OpenInBody(BaseModel):
    app: str      # the app's path, from /api/music_apps


@app.post("/api/tracks/{track_id}/open_in")
def open_track_in(track_id: int, body: OpenInBody, conn=Depends(get_conn)):
    """Open a song in Logic (or another music app) to make an edit."""
    if body.app not in [a["path"] for a in tools.music_apps()]:
        raise AppError("not_found", "That app isn't installed.", 404)
    t = db.get_track(conn, track_id)
    p = state.abs_path(t["file_rel_path"]) if t and t.get("file_rel_path") else None
    if not p or not p.is_file():
        raise AppError("missing_file", "This song has no file to open — download it first.", 404)
    tools.open_with(body.app, p)
    edits.folder(state).mkdir(exist_ok=True)
    return {"ok": True, "edits_folder": str(edits.folder(state))}


@app.get("/api/edits")
def list_edits():
    out = edits_watcher.scan()
    return {**out, "folder": str(edits.folder(state))}


class EditAddBody(BaseModel):
    file: str
    title: str
    artists: str = ""
    album: str = ""
    remixer: str = ""
    crate_id: int | None = None


@app.post("/api/edits/add")
def add_edit(body: EditAddBody, conn=Depends(get_conn)):
    return {"track": edits_watcher.add(conn, body.file, body.title, body.artists, body.album, body.remixer, body.crate_id)}


class EditFileBody(BaseModel):
    file: str | None = None
    track_id: int | None = None
    retag: bool = True


@app.post("/api/edits/refresh")
def refresh_edit(body: EditFileBody, conn=Depends(get_conn)):
    """retag: write the song's tags into the re-bounced file (Update), or just accept it as is (Keep as is)."""
    return {"track": edits_watcher.refresh(conn, body.track_id, retag=body.retag)}


@app.post("/api/edits/ignore")
def ignore_edit(body: EditFileBody, conn=Depends(get_conn)):
    edits_watcher.ignore(conn, body.file)
    return {"ok": True}


@app.post("/api/edits/open")
def open_edits_folder():
    d = edits.folder(state)
    d.mkdir(exist_ok=True)
    tools.reveal(d)
    return {"folder": str(d)}


# ---------------------------------------------------------------- artists & scenes

@app.get("/api/artists")
def list_artists_route(q: str = "", scene: int | None = None, sort: str = "name", conn=Depends(get_conn)):
    no_artist = conn.execute(f"SELECT count(*) FROM tracks t WHERE {db.ACTIVE} AND {db.SMART_CRATES['no_artist'][1]}").fetchone()[0]
    least = artists.min_songs(conn)
    found = artists.list_artists(conn, q, scene, sort)
    for a in found:
        a["hidden"] = a["songs"] < least
    return {"artists": found, "scenes": artists.list_scenes(conn), "min_songs": least, "skip_hidden": artists.skip_hidden(conn),
            "no_artist": no_artist}


class ArtistSettings(BaseModel):
    min_songs: int | None = None
    skip_hidden: bool | None = None      # "Don't export hidden artists" (Rekordbox playlists and Export as folders)


@app.patch("/api/artists/settings")
def artist_settings(body: ArtistSettings, conn=Depends(get_conn)):
    """Min. songs (fewer: hidden in the Artists tab) and whether hidden artists are left out of exports."""
    if body.min_songs is not None and not 1 <= body.min_songs <= 1000:
        raise AppError("bad_number", "Pick a number from 1 up.")
    with db.tx(conn):
        if body.min_songs is not None:
            db.set_setting(conn, "artists_min_songs", str(body.min_songs))
        if body.skip_hidden is not None:
            db.set_setting(conn, "artists_skip_hidden", "1" if body.skip_hidden else "0")
    return {"min_songs": artists.min_songs(conn), "skip_hidden": artists.skip_hidden(conn)}


@app.get("/api/artists/{artist_id}")
def get_artist_route(artist_id: int, conn=Depends(get_conn)):
    return artists.get_artist(conn, artist_id)


class ArtistPatch(BaseModel):
    name: str | None = None
    merge_into: int | None = None    # this artist is the same as that one: move everything there


@app.patch("/api/artists/{artist_id}")
def patch_artist(artist_id: int, body: ArtistPatch, conn=Depends(get_conn)):
    with db.tx(conn):
        if body.name is not None:
            artists.rename(conn, artist_id, body.name)
        if body.merge_into:
            artists.merge(conn, body.merge_into, artist_id)
            return {"artist": artists.get_artist(conn, body.merge_into)}
    return {"artist": artists.get_artist(conn, artist_id)}


@app.get("/api/artists/{artist_id}/spotify_search")
def artist_spotify_search(artist_id: int, q: str = "", conn=Depends(get_conn)):
    """Find on Spotify: candidates for an artist that has no Spotify ID. You pick one."""
    a = artists.get_artist(conn, artist_id)
    try:
        with _spotify_client(conn) as client:
            return {"results": spotify.search_artists(client, q.strip() or a["name"])}
    except spotify.SpotifyError as e:
        _on_spotify_error(e)
        raise


class SpotifyPick(BaseModel):
    id: str
    url: str | None = None
    image_url: str | None = None


@app.post("/api/artists/{artist_id}/spotify")
def artist_spotify_pick(artist_id: int, body: SpotifyPick, conn=Depends(get_conn)):
    with db.tx(conn):
        artists.get_artist(conn, artist_id)
        artists.attach_platform(conn, artist_id, "spotify", body.id, body.url, body.image_url)
    return {"artist": artists.get_artist(conn, artist_id)}


# DJ Crate only talks to Spotify when you do something (log in, import, re-sync, Find on Spotify).
# Nothing runs in the background: a busy app risks Spotify limiting (or flagging) your developer app,
# which is what imports your playlists. Artist pictures come from your songs' covers instead.


@app.get("/api/tracks/{track_id}/artist_suggestions")
def artist_suggestions(track_id: int, conn=Depends(get_conn)):
    return artists.suggestions(conn, track_id)


class ArtistLinks(BaseModel):
    items: list[dict]     # [{"artist_id": 3} | {"name": "New Artist"}], in order (first = main)


@app.put("/api/tracks/{track_id}/artists")
def set_track_artists(track_id: int, body: ArtistLinks, conn=Depends(get_conn)):
    if not body.items:
        raise AppError("no_artists", "Pick at least one artist.")
    with db.tx(conn):
        artists.set_links(conn, track_id, body.items)
    return {"ok": True}


@app.post("/api/artists/link_suggested")
def link_suggested(conn=Depends(get_conn)):
    """Accept all suggestions: songs in No Artist whose names each match exactly one artist."""
    ids = [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {db.ACTIVE} AND {db.SMART_CRATES['no_artist'][1]}")]
    linked = 0
    for tid in ids:
        sug = artists.suggestions(conn, tid)
        if sug["parts"] and all(len(p["matches"]) == 1 for p in sug["parts"]):
            with db.tx(conn):
                artists.set_links(conn, tid, [{"artist_id": p["matches"][0]["id"]} for p in sug["parts"]], source="parsed")
            linked += 1
    return {"linked": linked, "left": len(ids) - linked}


class SceneBody(BaseModel):
    name: str | None = None
    rekordbox: bool | None = None


@app.get("/api/scenes")
def list_scenes_route(conn=Depends(get_conn)):
    return {"scenes": artists.list_scenes(conn)}


@app.post("/api/scenes")
def create_scene_route(body: SceneBody, conn=Depends(get_conn)):
    with db.tx(conn):
        sid = artists.create_scene(conn, body.name or "")
    return {"scenes": artists.list_scenes(conn), "id": sid}


@app.patch("/api/scenes/{scene_id}")
def patch_scene(scene_id: int, body: SceneBody, conn=Depends(get_conn)):
    with db.tx(conn):
        artists.update_scene(conn, scene_id, body.name, body.rekordbox)
    return {"scenes": artists.list_scenes(conn)}


@app.delete("/api/scenes/{scene_id}")
def delete_scene(scene_id: int, conn=Depends(get_conn)):
    with db.tx(conn):
        conn.execute("DELETE FROM scenes WHERE id = ?", (scene_id,))
    return {"scenes": artists.list_scenes(conn)}


class SceneMember(BaseModel):
    artist_id: int
    member: bool = True


@app.post("/api/scenes/{scene_id}/artists")
def scene_member(scene_id: int, body: SceneMember, conn=Depends(get_conn)):
    with db.tx(conn):
        artists.update_scene(conn, scene_id)
        artists.set_scene_artist(conn, scene_id, body.artist_id, body.member)
    return {"artist": artists.get_artist(conn, body.artist_id)}


class LibraryExportBody(BaseModel):
    dest: str


class LogicExportBody(BaseModel):
    dest: str
    crate_ids: list[int] | None = None   # None: everything
    artists: bool = True
    scenes: bool = True
    aiff: bool = False                   # convert the copies to AIFF (the library keeps its files)
    include_hidden: bool = False         # hidden crates (and the songs they hid) too


class DjcrateExportBody(BaseModel):
    dest: str                              # the folder the file goes in
    crate_ids: list[int] | None = None     # both None: everything
    set_ids: list[int] | None = None
    includes: dict[str, bool] = {}
    music: bool = True


def _djcrate_selection(body):
    everything = body.crate_ids is None and body.set_ids is None
    return (None, None) if everything else (body.crate_ids or [], body.set_ids or [])


@app.post("/api/export/djcrate/size")
def djcrate_export_size(body: DjcrateExportBody, conn=Depends(get_conn)):
    crates, sets = _djcrate_selection(body)
    return exchange.music_size(state, conn, crates, sets, body.includes)


@app.post("/api/export/djcrate")
def export_djcrate(body: DjcrateExportBody, conn=Depends(get_conn)):
    """Export → DJ Crate: a `.djcrate` file any other DJ Crate can open (to share, or to move to a new Mac)."""
    folder = Path(body.dest).expanduser()
    if not folder.is_dir():
        raise AppError("not_found", "Pick a folder to save the file in.")
    crates, sets = _djcrate_selection(body)
    name = library.safe_filename(db.get_setting(conn, "library_name") or state.library.name, "") or "DJ Crate"
    dest = library.unique_path(folder, f"{name} {dt.datetime.now():%Y-%m-%d}", exchange.EXT)
    with _export_lock:
        if _export_job.get("running"):
            raise AppError("busy", "An export is already running.")
        _export_job.clear()
        _export_job.update(running=True, done=0, total=0, result=None, error=None, kind="djcrate")

    def run():
        c = None
        try:
            c = state.conn()
            res = exchange.export_djcrate(state, c, dest, crates, sets, body.includes, body.music,
                                          progress=lambda i, n: _export_job.update(done=i, total=n))
            _export_job.update(result={**res, "copied": res["counts"].get("songs", 0), "folder": str(dest)})
        except Exception as e:
            log.exception("DJ Crate export failed")
            _export_job.update(error=str(e))
        finally:
            if c is not None:
                c.close()
            _export_job["running"] = False

    import threading
    threading.Thread(target=run, name="export-djcrate", daemon=True).start()
    return {**_export_job, "path": str(dest)}


class DjcrateFileBody(BaseModel):
    path: str


class DjcrateApplyBody(BaseModel):
    path: str
    target: str = "current"        # "current": add to the open library; "new": make a new library from it
    name: str = ""                 # the new library's name (default: the library the file came from)
    choices: dict = {}             # the review's choices: {"crates": {uid: "merge"}, "crates_all": "merge", "files": …, "notes": …, "sets": …}


@app.post("/api/import/djcrate/plan")
def djcrate_import_plan(body: DjcrateFileBody):
    """Opening a DJ Crate file, step 1: what's in it and what you both have (nothing is changed).
    With no library open yet (the library picker), it can only become a new library."""
    path = Path(body.path).expanduser()
    if state.status != "ok":
        return exchange.plan_import(state, None, path)
    conn = state.conn()
    try:
        return exchange.plan_import(state, conn, path)
    finally:
        conn.close()


@app.post("/api/import/djcrate/apply")
def djcrate_import_apply(body: DjcrateApplyBody):
    path = Path(body.path).expanduser()
    if body.target == "new":
        manifest, _, zf = exchange.read(path)
        zf.close()
        base = body.name.strip() or (manifest.get("source") or {}).get("name") or "Imported library"
        name, n = base, 2
        while True:   # "My Library" is taken? then "My Library 2"
            try:
                folder = libraries.new_library_path(name)
                break
            except AppError as e:
                if e.code != "exists":
                    raise
                name, n = f"{base} {n}", n + 1
        previous = state.library if state.status == "ok" else None
        previous_read_only = state.read_only
        try:
            switch_library(SwitchBody())      # same rules as switching: refused while a download runs
        except AppError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        try:
            state.open(folder)
            if state.status != "ok":
                raise AppError("open_failed", state.error or "Couldn't open the new library.")
            conn = state.conn()
            try:
                db.set_setting(conn, "library_name", name)
                result = exchange.apply_import(state, conn, path, backup_first=False)
            finally:
                conn.close()
        except Exception:
            # Back to where you were, and the half-made library goes again.
            state.close()
            shutil.rmtree(folder, ignore_errors=True)
            libraries.forget(str(folder))
            if previous:
                state.open(previous, read_only=previous_read_only)
            raise
        return {**result, "target": "new", "name": name, "library": str(folder), "status": status()}
    if state.read_only:
        raise AppError("read_only", "This library is open read-only. Take over to add to it, or make a new library from the file.", 423)
    conn = state.conn()
    try:
        result = exchange.apply_import(state, conn, path, body.choices)
    finally:
        conn.close()
    clean_checker.wake()
    return {**result, "target": "current", "status": status()}


class DjcrateUndoBody(BaseModel):
    backup: str
    added_files: list[str] = []
    held: list[list[str]] = []     # [kept aside, where it was]: your files the import replaced


@app.post("/api/import/djcrate/undo")
def djcrate_import_undo(body: DjcrateUndoBody):
    """Undo import: the library as it was just before, and the music files the import added removed."""
    with downloads._claim_lock:
        state.close()   # nothing has the database open while it's swapped
    try:
        exchange.undo_import(state, body.backup, body.added_files, body.held)
    finally:
        state.open(state.library)
    return status()


class RekordboxFolderBody(BaseModel):
    dest: str


@app.post("/api/export/rekordbox_folder")
def export_rekordbox_folder(body: RekordboxFolderBody, conn=Depends(get_conn)):
    """Export → Rekordbox → Copy the songs to a folder: copies of every song the XML includes, in
    <folder>/Music/, and a `DJ Crate for Rekordbox.xml` in the folder that points at those copies, so the
    folder works on its own (another computer, a drive). Again into the same folder: only what changed."""
    dest = Path(body.dest).expanduser()
    if not dest.is_dir():
        raise AppError("not_found", "Pick a folder to copy into.")
    if dest.resolve() == state.library.resolve() or state.library.resolve() in dest.resolve().parents:
        raise AppError("inside_library", "Pick a folder outside your library (that's where the songs already are).")
    # Its own folder inside the one you picked: only DJ Crate's copies are ever replaced, never your files.
    own = dest / rekordbox.COPY_FOLDER
    own.mkdir(exist_ok=True)
    plan, where = rekordbox.folder_copy_plan(state, conn)
    return _start_export(plan, own, replace_changed=True,
                         after=lambda c: {"rekordbox": rekordbox.write_folder_export(state, c, own, where)})


@app.post("/api/export/logic")
def export_logic(body: LogicExportBody, conn=Depends(get_conn)):
    """Export → Logic Pro: songs as folders of real copies (Crates/, Artists/, Scenes/), optionally as AIFF."""
    dest = Path(body.dest).expanduser()
    if not dest.is_dir():
        raise AppError("not_found", "Pick a folder to export into.")
    if body.aiff and not tools.ffmpeg_dir():
        raise AppError("ffmpeg_missing", "Converting to AIFF needs ffmpeg. Export without converting, or reinstall DJ Crate.")
    plan = library.library_export_plan(state, conn, crate_ids=body.crate_ids, with_artists=body.artists, with_scenes=body.scenes,
                                       with_hidden=body.include_hidden)
    return _start_export(plan, dest, aiff=body.aiff)


@app.post("/api/export_library")
def export_library(body: LibraryExportBody, conn=Depends(get_conn)):
    """The whole library as folders: Crates/, Artists/, Scenes/ (real copies)."""
    dest = Path(body.dest).expanduser()
    if not dest.is_dir():
        raise AppError("not_found", "Pick a folder to export into.")
    return _start_export(library.library_export_plan(state, conn), dest)


@app.post("/api/cookies/test")
def test_cookies(conn=Depends(get_conn)):
    """Read the chosen browser's YouTube cookies now (macOS may ask for Keychain access) and say how it went."""
    browser = db.get_setting(conn, "cookies_browser", "")
    if not browser:
        raise AppError("cookies_off", "Pick a browser first.")
    try:
        return cookies.export(browser, db.get_setting(conn, "cookies_profile", ""))
    except cookies.CookieError as e:
        return {"ok": False, "code": e.code, "message": e.message, "output": e.output}


@app.post("/api/update/terminal")
def open_terminal():
    """Open the Terminal app (the user pastes the update command there)."""
    tools.open_app("Terminal")
    return {"ok": True}


@app.post("/api/update/check")
def check_for_update():
    return updates.check(force=True)


class SettingsPatch(BaseModel):
    library_name: str | None = None
    search_ahead: int | None = None
    spotify_client_id: str | None = None
    cookies_browser: str | None = None
    cookies_profile: str | None = None
    port: int | None = None
    update_check: bool | None = None


@app.patch("/api/settings")
def patch_settings(body: SettingsPatch, conn=Depends(get_conn)):
    notes = []
    with db.tx(conn):
        if body.search_ahead is not None:
            if not 0 <= body.search_ahead <= yt_search.AHEAD_MAX:
                raise AppError("too_many", f"{yt_search.AHEAD_MAX} max: searching further ahead makes YouTube rate-limit you "
                               "(it can block downloads too).")
            db.set_setting(conn, "search_ahead", str(body.search_ahead))
        if body.library_name is not None:
            if not body.library_name.strip():
                raise AppError("bad_name", "Give the library a name.")
            db.set_setting(conn, "library_name", body.library_name.strip())
        if body.spotify_client_id is not None:
            cid = body.spotify_client_id.strip()
            if cid and not cid.isalnum():
                raise AppError("bad_client_id", "A Client ID is 32 letters and numbers — copy it from your Spotify app's dashboard.")
            db.set_setting(conn, "spotify_client_id", cid)
            _connected_cache.clear()
        if body.cookies_browser is not None:
            if body.cookies_browser not in COOKIE_BROWSERS:
                raise AppError("bad_browser", "Unknown browser.")
            if body.cookies_browser != db.get_setting(conn, "cookies_browser", ""):
                db.set_setting(conn, "cookies_profile", "")   # profiles belong to one browser
                cookies.forget()
            db.set_setting(conn, "cookies_browser", body.cookies_browser)
        if body.cookies_profile is not None:
            browser = db.get_setting(conn, "cookies_browser", "")
            if body.cookies_profile and body.cookies_profile not in [p["id"] for p in cookies.profiles(browser)]:
                raise AppError("bad_profile", "That profile wasn't found.")
            db.set_setting(conn, "cookies_profile", body.cookies_profile)
            cookies.forget()
    if body.update_check is not None:
        updates.set_enabled(body.update_check)
    if body.port is not None and body.port != get_port():
        if not 1024 <= body.port <= 65535:
            raise AppError("bad_port", "Pick a port between 1024 and 65535.")
        update_config(port=body.port)
        notes.append(f"Restart DJ Crate to use port {body.port}, and add {spotify.redirect_uri(body.port)} as a "
                     "redirect URI in your Spotify dashboard.")
    return {"settings": get_settings(conn), "notes": notes}


@app.post("/api/tools/update_ytdlp")
def update_ytdlp():
    result = tools.update_ytdlp()
    if result["ok"] and state.status == "ok":
        conn = state.conn()
        try:
            ids = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE status = 'failed' AND error_code IN ('ytdlp_outdated', 'forbidden', 'no_formats')")]
            result["retried"] = downloads.retry(conn, ids) if ids else 0
        finally:
            conn.close()
    return result


@app.post("/api/tools/recheck")
def recheck_tools():
    tools.ytdlp_version(refresh=True)
    downloads.paused_reason = None
    downloads.wake()
    return {"ffmpeg": tools.ffmpeg_dir(), "ytdlp": tools.ytdlp_version()}


# ---------------------------------------------------------------- backups

@app.post("/api/backup/now")
def backup_now():
    if state.status != "ok":
        raise AppError("library_unavailable", "The library isn't open.", 409)
    dest = state.backup_dir / f"manual-{dt.datetime.now():%Y-%m-%d-%H%M%S}.db"
    backup._snapshot(state.db_path, dest)
    return {"name": dest.name}


# ---------------------------------------------------------------- misc

class RevealBody(BaseModel):
    track_id: int | None = None
    target: str | None = None  # "library" | "logs" | "export" (the last Export as folder)


class PickBody(BaseModel):
    kind: str = "file"  # "file" | "folder"
    extensions: list[str] = []


@app.post("/api/pick")
def pick(body: PickBody):
    """Finder picker for browser mode (the app window uses pywebview's own)."""
    return {"path": tools.pick_path(body.kind, tuple(e for e in body.extensions if e.isalnum()))}


@app.post("/api/reveal")
def reveal(body: RevealBody):
    if body.track_id:
        conn = state.conn()
        try:
            row = conn.execute("SELECT file_rel_path FROM tracks WHERE id = ?", (body.track_id,)).fetchone()
        finally:
            conn.close()
        p = state.abs_path(row["file_rel_path"]) if row else None
        if not p or not p.exists():
            raise AppError("missing_file", "That file is missing — Relocate it.", 404)
        tools.reveal(p)
    elif body.target == "logs":
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        tools.reveal(LOG_DIR)
    elif body.target == "library" and state.library_reachable():
        tools.reveal(state.library)
    elif body.target == "export" and (_export_job.get("result") or {}).get("folder"):
        tools.reveal(Path(_export_job["result"]["folder"]))
    return {"ok": True}


class UrlBody(BaseModel):
    url: str


@app.post("/api/open_url")
def open_url(body: UrlBody):
    if not body.url.startswith(("https://", "http://")):
        raise AppError("bad_url", "Only web links can be opened.")
    tools.open_url(body.url)
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


app.mount("/", StaticFiles(directory=WEB_DIR), name="web")
