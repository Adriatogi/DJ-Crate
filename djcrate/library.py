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
    other = conn.execute("SELECT title FROM tracks WHERE file_rel_path = ? AND id <> ?",
                         (state.rel_path(new_path), track_id)).fetchone()
    if other:
        raise AppError("file_taken", f"That file already belongs to “{other['title']}”. Pick another one.")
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
    wanted: dict[str, list] = {}
    for r in missing:
        wanted.setdefault(Path(r["file_rel_path"]).name.lower(), []).append(r)
    found: dict[str, list[Path]] = {}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.lower() in wanted:
                found.setdefault(f.lower(), []).append(Path(root) / f)
    taken = {r[0] for r in conn.execute("SELECT file_rel_path FROM tracks WHERE file_rel_path IS NOT NULL")}
    matches = []
    for name, tracks in wanted.items():
        files = [p for p in found.get(name, []) if state.rel_path(p) not in taken]   # never a file another song has
        for r in tracks:
            # One file and one song with that name: a match. Several: only where the folder name matches too
            # (Album1/01 Intro.mp3 vs Album2/01 Intro.mp3); anything still unsure is left for you.
            parent = Path(r["file_rel_path"]).parent.name.lower()
            fits = list(files) if len(files) == 1 and len(tracks) == 1 else [p for p in files if p.parent.name.lower() == parent]
            if len(fits) == 1:
                files.remove(fits[0])
                matches.append({"track_id": r["id"], "title": r["title"], "artists": r["artists"],
                                "old_path": r["file_rel_path"], "new_path": str(fits[0])})
    return matches


# ---------------------------------------------------------------- one file you already have

def _free_name(state, conn, stem: str, ext: str) -> Path:
    """A name in the library folder that no file and no other song has."""
    folder, n = state.library, 2
    used = {r[0] for r in conn.execute("SELECT file_rel_path FROM tracks WHERE file_rel_path IS NOT NULL")}
    candidate = folder / f"{stem}{ext}"
    while candidate.exists() or state.rel_path(candidate) in used:
        candidate, n = folder / f"{stem} ({n}){ext}", n + 1
    return candidate


def peek_file(path: Path) -> dict:
    """What a file says about itself (for filling in Add track)."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise AppError("not_found", "That file doesn't exist.")
    if not tags.is_audio(path):
        raise AppError("not_audio", "Pick an MP3, AIFF or WAV file.")
    try:
        meta = tags.read_tags(path)
    except Exception as e:
        raise AppError("unreadable", f"Couldn't read that file ({type(e).__name__}).")
    return {**meta, "name": path.name}


def add_file(state, conn, path: Path, title: str = "", artists: str = "", album: str = "", crate_id: int | None = None) -> dict:
    """A song from a file you already have. The file is copied into the library folder ("Title - Artist", like downloads)
    with DJ Crate's tags; your original isn't touched. A file already in the library folder stays put.

    If the song is already in your library (same Spotify song by ISRC, or same artists + title):
      - and it has no file yet, this file becomes its file (no link needed);
      - and it already has one, nothing is copied: that song is used (added to the crate).
    """
    import shutil
    from . import artists as artist_links
    src = Path(path).expanduser()
    meta = peek_file(src)
    title = (title or meta["title"] or src.stem).strip()
    artists_text = (artists or meta["artists"] or "").strip()
    album = (album or meta["album"] or "").strip()
    inside = state.library.resolve() in src.resolve().parents

    same_file = conn.execute("SELECT id FROM tracks WHERE file_rel_path = ?", (state.rel_path(src),)).fetchone() if inside else None
    existing = same_file or db.find_existing_track(conn, isrc=meta.get("isrc"), title=title, artists=artists_text)
    has_file = bool(existing and existing["file_rel_path"] and existing["download_status"] == "done"
                    and state.abs_path(existing["file_rel_path"]).is_file())
    if has_file:
        tid, outcome = existing["id"], "already_had_file"
    else:
        if inside:
            dest = src
        else:
            dest = _free_name(state, conn, safe_filename(title, artists_text), src.suffix.lower())
            tmp = dest.with_name(f".{dest.name}.adding")
            shutil.copy2(src, tmp)
            try:
                record = dict(existing) if existing else {}
                tags.write_tags(tmp, {"title": record.get("title") or title, "artists": record.get("artists") or artists_text,
                                      "album": record.get("album") or album, "release_date": record.get("release_date") or meta.get("release_date"),
                                      "isrc": record.get("isrc") or meta.get("isrc")})
                tmp.replace(dest)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        with db.tx(conn):
            if existing:
                tid, outcome = existing["id"], "attached"
            else:
                tid, _ = db.upsert_track(conn, {"title": title, "artists": artists_text, "album": album,
                                                "release_date": meta.get("release_date") or None, "isrc": meta.get("isrc"),
                                                "remixer": meta.get("remixer"), "is_manual": 1})
                outcome = "created"
            conn.execute("UPDATE tracks SET file_rel_path = ?, file_duration_ms = ?, audio_format = ?, download_status = 'done', "
                         "updated_at = datetime('now') WHERE id = ?", (state.rel_path(dest), meta["file_duration_ms"], meta["audio_format"], tid))
            if outcome == "created":
                artist_links.auto_link(conn, tid)
    if crate_id:
        with db.tx(conn):
            db.add_to_crate(conn, crate_id, [tid])
    track = db.get_track(conn, tid)
    warning = None
    if outcome == "attached" and track.get("duration_ms") and abs(meta["file_duration_ms"] - track["duration_ms"]) > 3000:
        diff = round((meta["file_duration_ms"] - track["duration_ms"]) / 1000)
        warning = f"The file is {abs(diff)} s {'longer' if diff > 0 else 'shorter'} than the song on Spotify: check it's the same version."
    return {"track": track, "outcome": outcome, "warning": warning}


def audio_files_in(paths: list[str]) -> list[Path]:
    """The audio files among what was dropped (folders are looked through)."""
    out = []
    for p in map(lambda x: Path(x).expanduser(), paths):
        if p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                out += [Path(root) / f for f in sorted(files) if not f.startswith(".") and tags.is_audio(Path(root) / f)]
        elif p.is_file():
            out.append(p)
    return out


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


def ffmpeg_convert(src: Path, out: Path, to: str, track: dict) -> None:
    """Write `src` as `to` ("mp3" 320 or "aiff", same bit depth) into `out`, with `track`'s tags and the
    source's cover. The source isn't touched. Raises AppError if ffmpeg is missing or fails."""
    from . import tools
    import subprocess
    ffdir = tools.ffmpeg_dir()
    if not ffdir:
        raise AppError("ffmpeg_missing", "ffmpeg is needed to convert.")
    codec = CONVERT_TARGETS[to][1]
    if codec is None:   # AIFF: same bit depth as the source, so nothing is lost
        try:
            bits = getattr(tags._open(src).info, "bits_per_sample", 16) or 16
        except Exception:
            raise AppError("unreadable", "This file couldn't be read (damaged?).")
        codec = ["-c:a", {24: "pcm_s24be", 32: "pcm_s32be"}.get(bits, "pcm_s16be")]
    cover = _cover_of(src)
    res = subprocess.run([str(Path(ffdir) / "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                          "-map", "0:a:0", "-vn", "-map_metadata", "-1", *codec, str(out)], capture_output=True, text=True)
    if res.returncode != 0 or not out.is_file():
        out.unlink(missing_ok=True)
        raise AppError("convert_failed", "Converting failed: " + ((res.stderr or "").strip().splitlines() or ["?"])[-1])
    tags.write_tags(out, track, *(cover or (None,)))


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
    ext = CONVERT_TARGETS[to][0]
    dest = unique_path(src.parent, src.stem, ext)
    tmp = dest.with_name(f".{dest.stem}.converting{ext}")
    try:
        ffmpeg_convert(src, tmp, to, track)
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

def export_plan(state, conn, crate_id: int, with_hidden: bool = False) -> list[tuple[Path, Path]]:
    """(source file, relative destination) for every downloaded song in a crate, folder or set
    folder. Folders become sub-folders. Songs whose file is missing are left out (reported)."""
    crate = conn.execute("SELECT * FROM crates WHERE id = ?", (crate_id,)).fetchone()
    if not crate:
        raise AppError("not_found", "That crate doesn't exist.")
    out = []

    def walk(cid: int, rel: Path):
        rows = conn.execute(
            f"SELECT t.* FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id WHERE ct.crate_id = ? "
            f"AND ct.removed_from_source = 0 AND {db.songs_sql(with_hidden or bool(crate['hidden_at']))} ORDER BY ct.position", (cid,)).fetchall()
        for t in rows:
            if t["download_status"] == "done" and t["file_rel_path"]:
                src = state.abs_path(t["file_rel_path"])
                out.append((src, rel / f"{safe_filename(t['title'], t['artists'])}{src.suffix.lower()}"))
        for child in conn.execute("SELECT id, name, hidden_at FROM crates WHERE parent_id = ? ORDER BY position", (cid,)):
            if child["hidden_at"] and not (with_hidden or crate["hidden_at"]):
                continue
            walk(child["id"], rel / safe_filename(child["name"], ""))

    walk(crate_id, Path(safe_filename(crate["name"], "")))
    return out


def settle_names(plan: list[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
    """Give every song one fixed name in its folder before copying. Two different songs that would share
    a name ("X.mp3") become "X.mp3" and "X (2).mp3" the same way on every export, so exporting again
    finds them already there instead of adding "X (3)". The same song twice in one folder is copied once.
    Names compare without case, like the Mac's disk."""
    taken: dict[str, Path] = {}
    out = []
    for src, rel in plan:
        stem, n = rel.stem, 2
        while (key := str(rel).lower()) in taken and taken[key] != src:
            rel, n = rel.with_name(f"{stem} ({n}){rel.suffix}"), n + 1
        if key in taken:
            continue
        taken[key] = src
        out.append((src, rel))
    return out


def export_folder(plan: list[tuple[Path, Path]], dest_root: Path, progress=None, aiff: bool = False, replace_changed: bool = False) -> dict:
    """Copy the files (real copies, nothing kept in sync). Existing files are never overwritten.
    aiff: MP3 and WAV copies are written as AIFF instead (Logic Pro); the library's files aren't touched.
    A 32-bit float WAV can't become AIFF without clipping, so it's copied as it is (and listed)."""
    import shutil
    kept_as_is = []
    if aiff:
        def as_aiff(src, rel):
            kind = tags.kind_of(src)
            if kind == "aiff" or not kind:
                return rel
            if kind == "wav" and is_float_wav(src):
                kept_as_is.append(str(rel))
                return rel
            return rel.with_suffix(".aiff")
        plan = [(src, as_aiff(src, rel)) for src, rel in plan]
    plan = settle_names(plan)
    copied, skipped, missing, failed = 0, 0, [], []
    for i, (src, rel) in enumerate(plan):
        if progress:
            progress(i, len(plan))
        if not src.is_file():
            missing.append(str(rel))
            continue
        dest = dest_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        converting = dest.suffix == ".aiff" and src.suffix.lower() != ".aiff"
        if dest.exists():
            if converting:   # an AIFF copy carries its source's modified time: same time, same song and version
                same = int(dest.stat().st_mtime) == int(src.stat().st_mtime)
            else:
                same = dest.stat().st_size == src.stat().st_size and (not replace_changed or int(dest.stat().st_mtime) == int(src.stat().st_mtime))
            if same:   # exported before: already there
                skipped += 1
                continue
            if not replace_changed:
                dest = unique_path(dest.parent, dest.stem, dest.suffix)
            # replace_changed (a folder this export owns, e.g. Rekordbox's copies): the song changed, so update its copy
        if converting:
            tmp = dest.with_name(f".{dest.stem}.converting.aiff")
            try:
                meta = tags.read_tags(src)
            except Exception:
                meta = {"title": src.stem, "artists": "", "album": ""}
            try:
                ffmpeg_convert(src, tmp, "aiff", meta)
                tmp.replace(dest)
                st = src.stat()
                os.utime(dest, (st.st_atime, st.st_mtime))   # so the next export knows it's this version
            except Exception as e:   # one bad file doesn't stop the rest
                tmp.unlink(missing_ok=True)
                failed.append({"file": str(rel), "reason": getattr(e, "message", None) or str(e)})
                continue
        else:
            tmp = dest.with_name(f".{dest.name}.copying")
            try:
                shutil.copy2(src, tmp)
                tmp.replace(dest)
            except OSError as e:
                tmp.unlink(missing_ok=True)
                failed.append({"file": str(rel), "reason": str(e)})
                continue
        copied += 1
    if progress:
        progress(len(plan), len(plan))
    tops = {rel.parts[0] for _, rel in plan}
    folder = dest_root / next(iter(tops)) if len(tops) == 1 else dest_root
    return {"copied": copied, "already_there": skipped, "missing": missing, "folder": str(folder), "kept_as_is": kept_as_is, "failed": failed}


def library_export_plan(state, conn, crate_ids: list[int] | None = None, with_artists: bool = True,
                        with_scenes: bool = True, with_hidden: bool = False) -> list[tuple[Path, Path]]:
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

    if crate_ids is None:
        tops = [r for r in conn.execute("SELECT id, name, hidden_at FROM crates WHERE parent_id IS NULL ORDER BY position, id").fetchall()
                if with_hidden or not r["hidden_at"]]
    else:   # chosen crates (and the folders' contents); one inside a chosen folder comes with it already
        chosen = set(crate_ids)
        inside = {d for c in chosen for d in db.crate_descendants(conn, c) if d != c}
        tops = [r for r in conn.execute("SELECT id, name FROM crates ORDER BY position, id").fetchall()
                if r["id"] in chosen and r["id"] not in inside]
    for c in tops:
        top = unique("crates", c["name"])
        plan += [(src, Path("Crates") / top / Path(*rel.parts[1:])) for src, rel in export_plan(state, conn, c["id"], with_hidden)]

    def songs(ids, folder: Path):
        if not ids:
            return
        rows = conn.execute(f"SELECT * FROM tracks t WHERE t.id IN ({','.join('?' * len(ids))}) AND t.download_status = 'done' "
                            f"AND t.file_rel_path IS NOT NULL AND {db.ACTIVE}", ids).fetchall()
        for t in rows:
            src = state.abs_path(t["file_rel_path"])
            plan.append((src, folder / f"{safe_filename(t['title'], t['artists'])}{src.suffix.lower()}"))

    for a in (conn.execute("SELECT id, name FROM artists ORDER BY name COLLATE NOCASE").fetchall() if with_artists else []):
        if artists.exported(conn, a["id"]):   # hidden artists are left out with "Don't export hidden" on
            songs(artists.track_ids(conn, a["id"]), Path("Artists") / unique("artists", a["name"]))
    for sc in (conn.execute("SELECT id, name FROM scenes ORDER BY position, name COLLATE NOCASE").fetchall() if with_scenes else []):
        songs(artists.scene_track_ids(conn, sc["id"]), Path("Scenes") / unique("scenes", sc["name"]))
    return plan
