"""Files on disk: naming, missing-file scan, relocate, folder import, trash, converting
between formats, and exporting a crate as a plain folder."""

import logging
import os
import re
import unicodedata
from pathlib import Path

from send2trash import send2trash

from . import db, tags
from .errors import AppError

log = logging.getLogger("djcrate.library")

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
MAX_NAME_BYTES = 200


def safe_filename(title: str, artists: str) -> str:
    """`Title - Artist1, Artist2` with characters macOS/USB filesystems dislike removed."""
    def clean(s: str) -> str:
        s = unicodedata.normalize("NFC", s or "")
        s = _BAD_CHARS.sub(" ", s)
        return re.sub(r"\s+", " ", s).strip()

    title, artists = clean(title), clean(artists)
    name = f"{title} - {artists}" if artists else title
    name = name.strip(" .") or "Untitled"
    while len(name.encode("utf-8")) > MAX_NAME_BYTES:
        name = name[:-1]
    return name.rstrip(" .")


def unique_path(folder: Path, stem: str, ext: str = ".mp3") -> Path:
    candidate = folder / f"{stem}{ext}"
    n = 2
    while candidate.exists():
        candidate = folder / f"{stem} ({n}){ext}"
        n += 1
    return candidate


def trash(path: Path) -> None:
    if path.exists():
        send2trash(str(path))


# ---------------------------------------------------------------- missing files

def rescan(state) -> dict:
    """Mark downloaded tracks whose file is gone as missing, and un-mark ones
    that came back. Like Rekordbox's red "!"."""
    conn = state.conn()
    try:
        rows = conn.execute(
            "SELECT id, file_rel_path, download_status FROM tracks WHERE file_rel_path IS NOT NULL AND download_status IN ('done', 'missing')"
        ).fetchall()
        newly_missing = found_again = 0
        with db.tx(conn):
            for r in rows:
                exists = state.abs_path(r["file_rel_path"]).is_file()
                if not exists and r["download_status"] == "done":
                    conn.execute("UPDATE tracks SET download_status = 'missing' WHERE id = ?", (r["id"],))
                    newly_missing += 1
                elif exists and r["download_status"] == "missing":
                    conn.execute("UPDATE tracks SET download_status = 'done' WHERE id = ?", (r["id"],))
                    found_again += 1
        total = conn.execute("SELECT count(*) FROM tracks WHERE download_status = 'missing'").fetchone()[0]
    finally:
        conn.close()
    return {"missing": total, "newly_missing": newly_missing, "found_again": found_again}


def relocate(state, conn, track_id: int, new_path: Path) -> dict:
    new_path = Path(new_path).expanduser()
    if not new_path.is_file():
        raise AppError("not_found", "That file doesn't exist.")
    if not tags.is_audio(new_path):
        raise AppError("not_audio", "Pick an MP3, AIFF or WAV file.")
    dur = tags.duration_ms(new_path)
    conn.execute(
        "UPDATE tracks SET file_rel_path = ?, file_duration_ms = ?, audio_format = ?, download_status = 'done', "
        "updated_at = datetime('now') WHERE id = ?",
        (state.rel_path(new_path), dur, tags.audio_format(new_path), track_id),
    )
    from . import edits
    edits.sync_signature(state, conn, track_id)
    return db.get_track(conn, track_id)


def auto_relocate_preview(state, conn, folder: Path, track_ids: list[int] | None) -> list[dict]:
    """Find files with the same name as missing tracks. Nothing is changed here;
    the UI shows the matches and you confirm."""
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise AppError("not_found", "That folder doesn't exist.")
    q = "SELECT id, title, artists, file_rel_path FROM tracks WHERE download_status = 'missing' AND file_rel_path IS NOT NULL"
    params: list = []
    if track_ids:
        q += f" AND id IN ({','.join('?' for _ in track_ids)})"
        params = track_ids
    missing = conn.execute(q, params).fetchall()
    if not missing:
        return []
    wanted = {Path(r["file_rel_path"]).name.lower(): r for r in missing}
    matches: dict[int, dict] = {}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            r = wanted.get(f.lower())
            if r and r["id"] not in matches:
                matches[r["id"]] = {"track_id": r["id"], "title": r["title"], "artists": r["artists"],
                                    "old_path": r["file_rel_path"], "new_path": str(Path(root) / f)}
    return list(matches.values())


# ---------------------------------------------------------------- folder import

def import_folder(state, conn, folder: Path) -> dict:
    """Add MP3s, AIFFs and WAVs you already have as downloaded tracks (deduped). Files stay where
    they are; anything unreadable is skipped and listed."""
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise AppError("not_found", "That folder doesn't exist.")
    imported, existing, skipped = [], 0, []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in sorted(files):
            if f.startswith("."):
                continue
            p = Path(root) / f
            if not tags.is_audio(p):
                skipped.append({"file": str(p), "reason": "Not an MP3, AIFF or WAV"})
                continue
            try:
                meta = tags.read_tags(p)
            except Exception as e:
                skipped.append({"file": str(p), "reason": f"Unreadable ({type(e).__name__})"})
                continue
            rel = state.rel_path(p)
            same_file = conn.execute("SELECT id FROM tracks WHERE file_rel_path = ?", (rel,)).fetchone()
            if same_file:
                imported.append(same_file["id"])
                existing += 1
                continue
            tid, created = db.upsert_track(conn, {**{k: v for k, v in meta.items() if k != "audio_format"}, "is_manual": 1})
            if created:
                from . import artists
                artists.auto_link(conn, tid)
            row = conn.execute("SELECT file_rel_path, download_status FROM tracks WHERE id = ?", (tid,)).fetchone()
            if created or not row["file_rel_path"] or row["download_status"] == "missing":
                conn.execute(
                    "UPDATE tracks SET file_rel_path = ?, file_duration_ms = ?, audio_format = ?, download_status = 'done' WHERE id = ?",
                    (rel, meta["file_duration_ms"], meta["audio_format"], tid),
                )
            if not created:
                existing += 1
            imported.append(tid)
    return {"track_ids": imported, "imported": len(imported) - existing, "already_known": existing, "skipped": skipped}


# ---------------------------------------------------------------- formats & converting

ORIGINALS_DIR = "Originals"   # lossless files kept after converting (not in crates or Rekordbox export)
EDITS_DIR = "Edits"           # where edits from Logic & co. live (see edits.py)


def keep_original(state, path: Path) -> Path:
    """Move a file into <Library>/Originals/ instead of deleting it. A file outside the library
    (imported from your own folders) is simply left where it is: it's already yours to keep."""
    if not path.resolve().is_relative_to(state.library.resolve()):
        return path
    folder = state.library / ORIGINALS_DIR
    folder.mkdir(exist_ok=True)
    dest = unique_path(folder, path.stem, path.suffix)
    path.replace(dest)
    log.info("Kept original %s → %s", path.name, dest)
    return dest


def fill_formats(state) -> int:
    """Fill in the format/quality of songs that don't have it yet (libraries from before v19).
    Only reads file headers; nothing is changed on disk."""
    root = state.library
    conn = state.conn()
    try:
        rows = conn.execute("SELECT id, file_rel_path FROM tracks WHERE audio_format IS NULL AND file_rel_path IS NOT NULL "
                            "AND download_status = 'done'").fetchall()
        done = 0
        for r in rows:
            if state.library != root:   # switched library meanwhile: stop (it runs again on next open)
                break
            rel = Path(r["file_rel_path"])
            p = rel if rel.is_absolute() else root / rel
            fmt = tags.audio_format(p) if p.is_file() else None
            if fmt:
                conn.execute("UPDATE tracks SET audio_format = ? WHERE id = ?", (fmt, r["id"]))
                done += 1
        return done
    finally:
        conn.close()


CONVERT_TARGETS = {"mp3": (".mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]), "aiff": (".aiff", None)}


def is_float_wav(path: Path) -> bool:
    """32-bit float WAV (Logic can bounce these). AIFF can't hold float, so converting would clip."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
        i = head.find(b"fmt ")
        if i < 0:
            return False
        fmt = int.from_bytes(head[i + 8:i + 10], "little")
        if fmt == 0xFFFE:   # WAVE_FORMAT_EXTENSIBLE: the real format is the first 2 bytes of the sub-format GUID
            fmt = int.from_bytes(head[i + 32:i + 34], "little")
        return fmt == 3
    except OSError:
        return False


def convert(state, conn, track_id: int, to: str, keep: bool = True) -> dict:
    """Convert a song's file: WAV/AIFF → MP3 320 (smaller, lossy), or WAV → AIFF (lossless; tags
    work everywhere). Same folder and name with the new extension; tags and cover carried over.
    The old file goes to Originals/ (keep) or the macOS Trash, only once the song points at the new one.
    Runs ffmpeg outside any database transaction (long files take a while)."""
    from . import edits, tools
    import subprocess
    track = db.get_track(conn, track_id)
    if not track or not track.get("file_rel_path"):
        raise AppError("no_file", "This song has no file to convert.")
    src = state.abs_path(track["file_rel_path"])
    if not src.is_file():
        raise AppError("missing_file", "That file is missing — Relocate it first.")
    kind = tags.kind_of(src)
    if to not in CONVERT_TARGETS or kind == to or (to == "aiff" and kind != "wav") or (to == "mp3" and kind == "mp3"):
        raise AppError("bad_convert", "That conversion isn't available for this file.")
    if to == "aiff" and is_float_wav(src):
        raise AppError("float_wav", "This WAV is 32-bit float, which AIFF can't hold without clipping. Keep it as WAV, "
                       "or convert to MP3 320.")
    ffdir = tools.ffmpeg_dir()
    if not ffdir:
        raise AppError("ffmpeg_missing", "ffmpeg is needed to convert.")
    ext, codec = CONVERT_TARGETS[to]
    if codec is None:   # AIFF: same bit depth as the WAV, so nothing is lost
        bits = getattr(tags._open(src).info, "bits_per_sample", 16) or 16
        codec = ["-c:a", {24: "pcm_s24be", 32: "pcm_s32be"}.get(bits, "pcm_s16be")]
    dest = unique_path(src.parent, src.stem, ext)
    tmp = dest.with_name(f".{dest.stem}.converting{ext}")
    cover = _cover_of(src)
    try:
        out = subprocess.run([str(Path(ffdir) / "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                              "-map", "0:a:0", "-vn", "-map_metadata", "-1", *codec, str(tmp)], capture_output=True, text=True)
        if out.returncode != 0 or not tmp.is_file():
            raise AppError("convert_failed", "Converting failed: " + ((out.stderr or "").strip().splitlines() or ["?"])[-1])
        tags.write_tags(tmp, track, *(cover or (None,)))
        tmp.replace(dest)
    except AppError:
        tmp.unlink(missing_ok=True)
        raise
    except Exception as e:
        tmp.unlink(missing_ok=True)
        log.exception("Converting track %s failed", track_id)
        raise AppError("convert_failed", f"Converting failed: {e}")
    try:
        with db.tx(conn):
            conn.execute("UPDATE tracks SET file_rel_path = ?, audio_format = ?, file_duration_ms = ?, updated_at = datetime('now') "
                         "WHERE id = ?", (state.rel_path(dest), tags.audio_format(dest), tags.duration_ms(dest), track_id))
            edits.sync_signature(state, conn, track_id)
    except Exception:
        dest.unlink(missing_ok=True)   # the song still points at the original, which hasn't moved
        raise
    kept = None
    if keep:
        kept = keep_original(state, src)
    else:
        trash(src)
    return {"track": db.get_track(conn, track_id), "kept": str(kept) if kept else None}


def _cover_of(path: Path):
    """(bytes, mime) of the file's cover art, or None."""
    try:
        audio = tags._open(path)
        for frame in (audio.tags or {}).values():
            if getattr(frame, "FrameID", "") == "APIC":
                return frame.data, frame.mime
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- export a crate as a folder

def export_plan(state, conn, crate_id: int) -> list[tuple[Path, Path]]:
    """(source file, relative destination) for every downloaded song in a crate, folder or set
    folder. Folders become sub-folders. Songs whose file is missing are left out (reported)."""
    crate = conn.execute("SELECT * FROM crates WHERE id = ?", (crate_id,)).fetchone()
    if not crate:
        raise AppError("not_found", "That crate doesn't exist.")
    out = []

    def walk(cid: int, rel: Path):
        rows = conn.execute(
            f"SELECT t.* FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id WHERE ct.crate_id = ? "
            f"AND ct.removed_from_source = 0 AND {db.ACTIVE} ORDER BY ct.position", (cid,)).fetchall()
        for t in rows:
            if t["download_status"] == "done" and t["file_rel_path"]:
                src = state.abs_path(t["file_rel_path"])
                out.append((src, rel / f"{safe_filename(t['title'], t['artists'])}{src.suffix.lower()}"))
        for child in conn.execute("SELECT id, name FROM crates WHERE parent_id = ? ORDER BY position", (cid,)):
            walk(child["id"], rel / safe_filename(child["name"], ""))

    walk(crate_id, Path(safe_filename(crate["name"], "")))
    return out


def export_folder(plan: list[tuple[Path, Path]], dest_root: Path, progress=None) -> dict:
    """Copy the files (real copies, nothing kept in sync). Existing files are never overwritten."""
    import shutil
    copied, skipped, missing = 0, 0, []
    for i, (src, rel) in enumerate(plan):
        if progress:
            progress(i, len(plan))
        if not src.is_file():
            missing.append(str(rel))
            continue
        dest = dest_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if dest.stat().st_size == src.stat().st_size:   # exported before: already there
                skipped += 1
                continue
            dest = unique_path(dest.parent, dest.stem, dest.suffix)
        shutil.copy2(src, dest)
        copied += 1
    if progress:
        progress(len(plan), len(plan))
    tops = {rel.parts[0] for _, rel in plan}
    folder = dest_root / next(iter(tops)) if len(tops) == 1 else dest_root
    return {"copied": copied, "already_there": skipped, "missing": missing, "folder": str(folder)}


def library_export_plan(state, conn) -> list[tuple[Path, Path]]:
    """The whole library as folders, for Export library as folders…:
         Crates/<crate>/…    every crate (DJ Crate folders become sub-folders)
         Artists/<artist>/…  each artist's songs (a featured song is in each of its artists)
         Scenes/<scene>/…    each scene's songs, flat
    Only downloaded songs that aren't in the Trash or hidden."""
    from . import artists
    plan = []
    used: dict[str, set] = {}

    def unique(kind: str, name: str) -> str:
        """Two artists (or scenes, or crates) with the same name get their own folders: "Future (2)"."""
        taken = used.setdefault(kind, set())
        base = safe_filename(name, "")
        out, n = base, 2
        while out.lower() in taken:
            out, n = f"{base} ({n})", n + 1
        taken.add(out.lower())
        return out

    for c in conn.execute("SELECT id, name FROM crates WHERE parent_id IS NULL ORDER BY position, id").fetchall():
        top = unique("crates", c["name"])
        plan += [(src, Path("Crates") / top / Path(*rel.parts[1:])) for src, rel in export_plan(state, conn, c["id"])]

    def songs(ids, folder: Path):
        if not ids:
            return
        rows = conn.execute(f"SELECT * FROM tracks t WHERE t.id IN ({','.join('?' * len(ids))}) AND t.download_status = 'done' "
                            f"AND t.file_rel_path IS NOT NULL AND {db.ACTIVE}", ids).fetchall()
        for t in rows:
            src = state.abs_path(t["file_rel_path"])
            plan.append((src, folder / f"{safe_filename(t['title'], t['artists'])}{src.suffix.lower()}"))

    for a in conn.execute("SELECT id, name FROM artists ORDER BY name COLLATE NOCASE").fetchall():
        if artists.exported(conn, a["id"]):   # hidden artists are left out with "Don't export hidden" on
            songs(artists.track_ids(conn, a["id"]), Path("Artists") / unique("artists", a["name"]))
    for sc in conn.execute("SELECT id, name FROM scenes ORDER BY position, name COLLATE NOCASE").fetchall():
        songs(artists.scene_track_ids(conn, sc["id"]), Path("Scenes") / unique("scenes", sc["name"]))
    return plan
