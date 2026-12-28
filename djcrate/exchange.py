"""DJ Crate files (`.djcrate`): a library, or some crates and sets, that any other DJ Crate can open.

A zip with `manifest.json`, `library.json` (plain JSON, not a copy of the database, so it doesn't depend
on either side's database) and optionally `music/<song uid>.<ext>`. Songs, crates and sets carry stable
ids (`uid`), so importing from the same library again matches them even after renames.

Never in the file: logins, the Spotify Client ID, cookies, the library's own id (only a one-way hash of it,
so the other side can recognise "the same library" next time), or any setting.
"""

import datetime as dt
import hashlib
import json
import logging
import os
import zipfile
from pathlib import Path

from . import __version__, db
from .errors import AppError

log = logging.getLogger("djcrate.exchange")

FORMAT = "djcrate"
FORMAT_VERSION = 1
EXT = ".djcrate"
INCLUDES = ("links", "notes", "mixes", "samples", "sets", "artists")   # all on by default; songs and crates always go
# "hidden" (hidden crates and the songs they hid) is off unless asked for.
SONG_FIELDS = ("uid", "title", "artists", "album", "release_date", "isrc", "spotify_id", "spotify_url", "duration_ms",
               "cover_url", "remixer", "is_edit", "is_manual", "bpm", "musical_key")


def source_id(library_id: str) -> str:
    """The library as the other side sees it: stable, but not the id itself (that one keys the Keychain)."""
    return hashlib.sha256(f"djcrate-export:{library_id}".encode()).hexdigest()[:24]


def _sha1(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- what goes in

def _selection(conn, crate_ids: list[int] | None, set_ids: list[int] | None, includes: dict):
    """(crate rows, set rows, song ids). None for both lists: everything."""
    everything = crate_ids is None and set_ids is None
    with_hidden = bool(includes.get("hidden"))
    songs_ok = db.songs_sql(with_hidden)
    hidden = set() if with_hidden else {r[0] for r in conn.execute("SELECT id FROM crates WHERE hidden_at IS NOT NULL")}
    if everything:
        crates = [r for r in conn.execute("SELECT * FROM crates ORDER BY parent_id IS NOT NULL, position, id").fetchall() if r["id"] not in hidden]
        sets = conn.execute("SELECT * FROM sets ORDER BY name COLLATE NOCASE, id").fetchall() if includes["sets"] else []
        songs = [r[0] for r in conn.execute(f"SELECT t.id FROM tracks t WHERE {songs_ok} ORDER BY t.id")]
        return crates, sets, songs
    wanted = set()
    for cid in crate_ids or []:
        wanted.update(d for d in db.crate_descendants(conn, cid) if d not in hidden)
    crates = [r for r in conn.execute("SELECT * FROM crates ORDER BY parent_id IS NOT NULL, position, id").fetchall() if r["id"] in wanted]
    sets = [r for r in conn.execute("SELECT * FROM sets ORDER BY name COLLATE NOCASE, id").fetchall()
            if r["id"] in set(set_ids or [])] if includes["sets"] else []
    songs = set()
    if wanted:
        songs.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT ct.track_id FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id WHERE ct.crate_id IN "
            f"({','.join('?' * len(wanted))}) AND ct.removed_from_source = 0 AND {songs_ok}", list(wanted)))
    for s in sets:   # a chosen set brings its songs, even ones in no chosen crate (not ones in the Trash or hidden)
        songs.update(r[0] for r in conn.execute(
            f"SELECT n.track_id FROM set_nodes n JOIN tracks t ON t.id = n.track_id WHERE n.set_id = ? AND {songs_ok}", (s["id"],)))
    return crates, sets, sorted(songs)


def collect(state, conn, crate_ids=None, set_ids=None, includes: dict | None = None, music: bool = True, progress=None) -> dict:
    """Everything that goes into library.json, plus the files to put in music/ ({uid: Path})."""
    inc = {k: True for k in INCLUDES} | {"hidden": False} | (includes or {})
    crates, sets, song_ids = _selection(conn, crate_ids, set_ids, inc)
    rows = {r["id"]: r for r in conn.execute(f"SELECT * FROM tracks WHERE id IN ({','.join('?' * len(song_ids))})", song_ids)} if song_ids else {}
    uid = {tid: r["uid"] for tid, r in rows.items()}
    songs, files, missing = [], {}, []
    for i, tid in enumerate(song_ids):
        if progress and music:
            progress(i, len(song_ids) * 2)   # first half: reading the files; second half: writing them
        r = rows.get(tid)
        if not r:
            continue
        s = {k: r[k] for k in SONG_FIELDS}
        if inc["links"]:
            s["source_url"] = r["source_url"]
        if inc["notes"]:
            s["notes"] = r["notes"] or ""
        p = state.abs_path(r["file_rel_path"]) if r["file_rel_path"] and r["download_status"] == "done" else None
        if p is not None and p.is_file():
            s["file"] = {"name": p.name, "size": p.stat().st_size, "format": r["audio_format"]}
            if music:
                s["file"]["sha1"] = _sha1(p)
                files[r["uid"]] = p
        elif p is not None:
            missing.append(r["title"])
        songs.append(s)

    crate_uid = {c["id"]: c["uid"] for c in crates}
    out_crates = []
    for c in _ordered_rows(crates):   # parents before children
        order = [uid[t] for (t,) in conn.execute(
            "SELECT track_id FROM crate_tracks WHERE crate_id = ? AND removed_from_source = 0 ORDER BY position", (c["id"],)) if t in uid]
        out_crates.append({"uid": c["uid"], "name": c["name"], "kind": c["kind"], "parent": crate_uid.get(c["parent_id"]),
                           "spotify_playlist_id": c["spotify_playlist_id"], "songs": order, "hidden": bool(c["hidden_at"])})

    data = {"songs": songs, "crates": out_crates}
    mix_ids = set()
    if inc["mixes"]:
        mixes = []
        for m in conn.execute("SELECT * FROM mixes ORDER BY id").fetchall():
            parts = conn.execute("SELECT * FROM mix_songs WHERE mix_id = ? ORDER BY side, position", (m["id"],)).fetchall()
            if not parts or any(p["track_id"] and p["track_id"] not in uid for p in parts) or not any(p["track_id"] for p in parts):
                continue   # only mixes between songs that go along
            side = lambda name: [{"song": uid.get(p["track_id"]), "label": p["label"]} for p in parts if p["side"] == name]
            mixes.append({"ref": f"m{m['id']}", "note": m["note"], "ins": side("in"), "outs": side("out")})
            mix_ids.add(m["id"])
        data["mixes"] = mixes
    if inc["samples"]:
        data["samples"] = [
            {"song": uid[s["track_id"]], "sample": uid.get(s["sample_track_id"]), "label": s["sample_label"], "text": s["text"],
             "position": s["position"], "url": s["url"], "relation": s["relation"], "direction": s["direction"]}
            for s in conn.execute("SELECT * FROM samples ORDER BY track_id, position, id").fetchall()
            if s["track_id"] in uid and (s["sample_track_id"] in uid or s["sample_label"] or s["text"] or not s["sample_track_id"])]
    if inc["sets"]:
        out_sets = []
        for st in sets:
            nodes = conn.execute("SELECT * FROM set_nodes WHERE set_id = ? ORDER BY id", (st["id"],)).fetchall()
            index = {n["id"]: i for i, n in enumerate(nodes)}
            out_sets.append({
                "uid": st["uid"], "name": st["name"], "notes": st["notes"] if inc["notes"] else "",
                "nodes": [{"kind": n["kind"], "song": uid.get(n["track_id"]), "mix": f"m{n['mix_id']}" if n["mix_id"] in mix_ids else None,
                           "text": n["text"], "label": n["label"], "cue_time": n["cue_time"], "length_ms": n["length_ms"], "x": n["x"], "y": n["y"]}
                          for n in nodes],
                "edges": [{"from": index[e["from_node"]], "to": index[e["to_node"]], "main": bool(e["main"])}
                          for e in conn.execute("SELECT * FROM set_edges WHERE set_id = ? ORDER BY id", (st["id"],))
                          if e["from_node"] in index and e["to_node"] in index],
            })
        data["sets"] = out_sets
    if inc["artists"]:
        links = conn.execute(f"SELECT * FROM track_artists WHERE track_id IN ({','.join('?' * len(uid))}) ORDER BY track_id, position",
                             list(uid)).fetchall() if uid else []
        by_artist: dict[int, list] = {}
        for ln in links:
            by_artist.setdefault(ln["artist_id"], []).append({"song": uid[ln["track_id"]], "role": ln["role"], "position": ln["position"], "source": ln["source"]})
        artists = []
        names = {}
        for a in conn.execute("SELECT * FROM artists ORDER BY id").fetchall():
            if a["id"] not in by_artist:
                continue
            names[a["id"]] = len(artists)
            artists.append({"ref": len(artists), "name": a["name"], "image_url": a["image_url"], "songs": by_artist[a["id"]],
                            "ids": [dict(i) for i in conn.execute("SELECT platform, external_id, url FROM artist_ids WHERE artist_id = ?", (a["id"],))]})
        data["artists"] = artists
        data["scenes"] = [{"name": sc["name"], "artists": [artists[names[r[0]]]["name"] for r in conn.execute(
            "SELECT artist_id FROM scene_artists WHERE scene_id = ?", (sc["id"],)) if r[0] in names],
            "artist_refs": [names[r[0]] for r in conn.execute("SELECT artist_id FROM scene_artists WHERE scene_id = ?", (sc["id"],)) if r[0] in names]}
            for sc in conn.execute("SELECT * FROM scenes ORDER BY position, name").fetchall()]
        data["scenes"] = [sc for sc in data["scenes"] if sc["artists"]]
    return {"data": data, "files": files, "missing": missing, "includes": inc,
            "everything": crate_ids is None and set_ids is None}


def music_size(state, conn, crate_ids=None, set_ids=None, includes: dict | None = None) -> dict:
    """How big the music files are (for "Include the music files (+ 3.2 GB)")."""
    _, _, song_ids = _selection(conn, crate_ids, set_ids, {k: True for k in INCLUDES} | {"hidden": False} | (includes or {}))
    size = count = 0
    for tid in song_ids:
        r = conn.execute("SELECT file_rel_path, download_status FROM tracks WHERE id = ?", (tid,)).fetchone()
        p = state.abs_path(r["file_rel_path"]) if r and r["file_rel_path"] and r["download_status"] == "done" else None
        if p is not None and p.is_file():
            size += p.stat().st_size
            count += 1
    return {"bytes": size, "files": count, "songs": len(song_ids)}


# ---------------------------------------------------------------- writing the file

def export_djcrate(state, conn, dest: Path, crate_ids=None, set_ids=None, includes=None, music=True, progress=None) -> dict:
    """Write the `.djcrate` file at `dest`. Returns {path, counts, missing}."""
    got = collect(state, conn, crate_ids, set_ids, includes, music, progress)
    data, files = got["data"], got["files"]
    name = db.get_setting(conn, "library_name") or (state.library.name if state.library else "DJ Crate")
    counts = {k: len(v) for k, v in data.items()}
    counts["music_files"] = len(files)
    manifest = {
        "format": FORMAT, "format_version": FORMAT_VERSION, "app_version": __version__,
        "source": {"id": source_id(db.get_setting(conn, "library_id") or ""), "name": name},
        "created": dt.datetime.now().isoformat(timespec="seconds"),
        "everything": got["everything"], "includes": {**got["includes"], "music": bool(music)}, "counts": counts,
    }
    dest = Path(dest)
    tmp = dest.with_name(f".{dest.name}.writing")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
            zf.writestr("library.json", json.dumps(data, ensure_ascii=False))
            for i, (u, p) in enumerate(files.items()):
                if progress:
                    progress(len(files) + i, len(files) * 2)
                zf.write(p, f"music/{u}{p.suffix.lower()}", compress_type=zipfile.ZIP_STORED)   # audio doesn't shrink
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    if progress:
        progress(1, 1)
    return {"path": str(dest), "counts": counts, "missing": got["missing"]}


def read(path: Path) -> tuple[dict, dict, zipfile.ZipFile]:
    """(manifest, library data, the open zip) of a `.djcrate` file, or a clear error. The caller closes the zip."""
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        raise AppError("bad_file", f"That isn't a DJ Crate file ({e}).")
    try:
        manifest = json.loads(zf.read("manifest.json"))
        data = json.loads(zf.read("library.json"))
    except (KeyError, json.JSONDecodeError, UnicodeDecodeError):
        zf.close()
        raise AppError("bad_file", "That DJ Crate file is damaged (its contents couldn't be read).")
    if manifest.get("format") != FORMAT:
        zf.close()
        raise AppError("bad_file", "That isn't a DJ Crate file.")
    if int(manifest.get("format_version", 0)) > FORMAT_VERSION:
        zf.close()
        raise AppError("too_new", "Made by a newer DJ Crate. Update DJ Crate to open it.")
    return manifest, data, zf


# ---------------------------------------------------------------- opening a file: matching

def _match_song(conn, source: str, s: dict, fresh: set | frozenset = frozenset()):
    # `fresh`: songs this import added, and songs another song in the file already matched (a file with two
    # copies of a song, or your library with two: each finds its own).
    """The song here that is theirs, or None. A fallback chain: the first that finds one decides.
    Different Spotify IDs (or ISRCs) on both sides mean different songs, whatever the names say."""
    link = conn.execute("SELECT t.* FROM import_links l JOIN tracks t ON t.id = l.local_id AND t.uid = l.local_uid "
                        "WHERE l.source_library_id = ? AND l.kind = 'track' AND l.source_uid = ?", (source, s["uid"])).fetchone()
    if link:
        return link
    if s.get("spotify_id"):
        row = conn.execute("SELECT * FROM tracks WHERE spotify_id = ?", (s["spotify_id"],)).fetchone()
        if row:
            return row
    differs = lambda row: ((row["spotify_id"] and s.get("spotify_id") and row["spotify_id"] != s["spotify_id"])
                           or (row["isrc"] and s.get("isrc") and row["isrc"].upper() != s["isrc"].upper()))
    # `fresh`: songs this same import just added. Two songs in one file are two songs (same name or not).
    if s.get("isrc"):
        for row in conn.execute("SELECT * FROM tracks WHERE isrc = ? ORDER BY id", (s["isrc"].upper(),)):
            if row["id"] not in fresh and not differs(row):
                return row
    key = db.norm_key(s.get("title", ""), s.get("artists", ""))
    if key != "|":
        for row in conn.execute("SELECT * FROM tracks WHERE norm_key = ? ORDER BY id", (key,)):
            if row["id"] not in fresh and not differs(row):
                return row
    return None


def _ordered_rows(rows) -> list:
    """Crate rows, parents before their children (for writing the file)."""
    by_id = {r["id"]: r for r in rows}
    out, seen = [], set()

    def visit(r):
        if r["id"] in seen:
            return
        if r["parent_id"] in by_id:
            visit(by_id[r["parent_id"]])
        seen.add(r["id"])
        out.append(r)
    for r in rows:
        visit(r)
    return out


def _ordered_crates(crates: list[dict]) -> list[dict]:
    """Parents before their children."""
    by_uid = {c["uid"]: c for c in crates}
    out, seen = [], set()

    def visit(c):
        if c["uid"] in seen:
            return
        parent = by_uid.get(c.get("parent"))
        if parent:
            visit(parent)
        seen.add(c["uid"])
        out.append(c)
    for c in crates:
        visit(c)
    return out


def _match_crate(conn, source: str, c: dict, parent_id):
    link = conn.execute("SELECT cr.* FROM import_links l JOIN crates cr ON cr.id = l.local_id AND cr.uid = l.local_uid "
                        "WHERE l.source_library_id = ? AND l.kind = 'crate' AND l.source_uid = ?", (source, c["uid"])).fetchone()
    if link:
        return link
    if c.get("spotify_playlist_id"):
        row = conn.execute("SELECT * FROM crates WHERE spotify_playlist_id = ?", (c["spotify_playlist_id"],)).fetchone()
        if row:
            return row
    return conn.execute("SELECT * FROM crates WHERE parent_id IS ? AND kind = ? AND lower(name) = lower(?)",
                        (parent_id, c["kind"], c["name"])).fetchone()


def _match_set(conn, source: str, st: dict):
    link = conn.execute("SELECT s.* FROM import_links l JOIN sets s ON s.id = l.local_id AND s.uid = l.local_uid "
                        "WHERE l.source_library_id = ? AND l.kind = 'set' AND l.source_uid = ?", (source, st["uid"])).fetchone()
    return link or conn.execute("SELECT * FROM sets WHERE lower(name) = lower(?)", (st["name"],)).fetchone()


def _file_of(state, row):
    if not row or not row["file_rel_path"] or row["download_status"] != "done":
        return None
    p = state.abs_path(row["file_rel_path"])
    return p if p.is_file() else None


def _same_file(local: Path, theirs: dict) -> bool:
    return local.stat().st_size == theirs.get("size") and (not theirs.get("sha1") or _sha1(local) == theirs["sha1"])


QUALITY = {"wav": 4, "aiff": 4, "mp3 320": 3, "mp3 256": 2, "mp3 192": 1}


def _fmt(fmt, size, ms):
    return {"format": (fmt or "?").upper(), "size": size, "length_ms": ms}


# ---------------------------------------------------------------- opening a file: the review

def plan_import(state, conn, path: Path) -> dict:
    """What opening the file would do, for the review screen. Changes nothing.
    conn None (no library open yet): only "make a new library" is possible, so there's nothing to compare."""
    manifest, data, zf = read(path)
    names = set(zf.namelist())
    zf.close()
    if conn is None:
        counts = manifest.get("counts") or {}
        return {"source": {"name": manifest.get("source", {}).get("name") or "Other library", "same_library": False},
                "manifest": {k: manifest.get(k) for k in ("app_version", "created", "everything", "includes", "counts")},
                "default_target": "new", "library_open": False,
                "new": {"songs": counts.get("songs", 0), "crates": counts.get("crates", 0), "sets": counts.get("sets", 0),
                        "mixes": counts.get("mixes", 0), "samples": counts.get("samples", 0)},
                "matched_songs": 0, "conflicts": {"crates": [], "sets": [], "files": [], "notes": []}}
    source = manifest.get("source", {}).get("id") or ""
    src_name = manifest.get("source", {}).get("name") or "Other library"
    has_music = lambda s: bool(s.get("file")) and f"music/{s['uid']}{Path(s['file']['name']).suffix.lower()}" in names
    new_songs, matched, files, notes = 0, 0, [], []
    claimed = set()
    for s in data.get("songs", []):
        row = _match_song(conn, source, s, claimed)
        if not row:
            new_songs += 1
            continue
        claimed.add(row["id"])
        matched += 1
        mine = _file_of(state, row)
        if has_music(s) and mine and not _same_file(mine, s["file"]):
            theirs_q, mine_q = QUALITY.get((s["file"].get("format") or "").lower(), 0), QUALITY.get((row["audio_format"] or "").lower(), 0)
            files.append({"key": s["uid"], "title": row["title"], "artists": row["artists"],
                          "mine": _fmt(row["audio_format"], mine.stat().st_size, row["file_duration_ms"]),
                          "theirs": _fmt(s["file"].get("format"), s["file"].get("size"), s.get("duration_ms")),
                          "better": "theirs" if theirs_q > mine_q else "mine", "default": "keep"})
        mine_note, their_note = (row["notes"] or "").strip(), (s.get("notes") or "").strip()
        if mine_note and their_note and mine_note != their_note and their_note not in mine_note:
            notes.append({"key": s["uid"], "title": row["title"], "mine": mine_note, "theirs": their_note, "default": "append"})
    crates, new_crates, mapped = [], 0, {}
    for c in _ordered_crates(data.get("crates", [])):
        if c.get("parent") and c["parent"] not in mapped:   # inside a folder that's new here: new as well
            new_crates += 1
            continue
        parent = mapped.get(c.get("parent")) if c.get("parent") else None
        row = _match_crate(conn, source, c, parent)
        if row:
            mapped[c["uid"]] = row["id"]
            crates.append({"key": c["uid"], "name": c["name"], "kind": c["kind"], "songs": len(c.get("songs", [])),
                           "mine": {"id": row["id"], "name": row["name"]}, "default": "merge"})
        else:
            new_crates += 1
    sets, new_sets = [], 0
    for st in data.get("sets", []):
        row = _match_set(conn, source, st)
        if row:
            sets.append({"key": st["uid"], "name": st["name"], "mine": {"id": row["id"], "name": row["name"]}, "default": "both"})
        else:
            new_sets += 1
    return {
        "source": {"name": src_name, "same_library": source == source_id(db.get_setting(conn, "library_id") or "")},
        "manifest": {k: manifest.get(k) for k in ("app_version", "created", "everything", "includes", "counts")},
        "default_target": "new" if manifest.get("everything") else "current", "library_open": True,
        "new": {"songs": new_songs, "crates": new_crates, "sets": new_sets,
                "mixes": len(data.get("mixes", [])), "samples": len(data.get("samples", []))},
        "matched_songs": matched,
        "conflicts": {"crates": crates, "sets": sets, "files": files, "notes": notes},
    }


# ---------------------------------------------------------------- opening a file: doing it

def _labelled(name: str, source: str, taken) -> str:
    """"Peak (My Library)", then "Peak (My Library 2)"… until `taken(name)` is False."""
    out, n = f"{name} ({source})", 2
    while taken(out):
        out, n = f"{name} ({source} {n})", n + 1
    return out


def apply_import(state, conn, path: Path, choices: dict | None = None, backup_first: bool = True) -> dict:
    """Open a `.djcrate` file into this library, with the review's choices (anything not chosen: the default).
    All database changes happen in one transaction; music is copied in first and removed again if it fails.
    Returns a summary with the backup to restore for Undo, and the files it added (Undo removes them)."""
    from . import artists as artist_mod, backup, library, tags
    choices = choices or {}
    pick = lambda group, key, default: (choices.get(group) or {}).get(key) or (choices.get(f"{group}_all") or default)
    manifest, data, zf = read(path)
    source = manifest.get("source", {}).get("id") or ""
    src_name = (manifest.get("source", {}).get("name") or "Other library").strip()
    names = set(zf.namelist())
    backup_name = None
    if backup_first and state.db_path.exists():
        backup_name = f"before-import-{dt.datetime.now():%Y%m%d-%H%M%S}.db"
        backup._snapshot(state.db_path, state.backup_dir / backup_name)
        prune_import_backups(state)
    added_files, replaced = [], []
    trash_old_held(state)
    # The music first, outside the transaction (it can take a while): unpacked into .djcrate/importing,
    # then moved into place (instant) while the database is written. Whatever's left goes again at the end.
    staging = state.dj_dir / "importing"
    import shutil
    shutil.rmtree(staging, ignore_errors=True)
    staged = {}

    def unpack():
        staging.mkdir(parents=True)
        for s in data.get("songs", []):
            if not s.get("file"):
                continue
            member = f"music/{s['uid']}{Path(s['file']['name']).suffix.lower()}"
            if member in names:
                out = staging / Path(member).name
                with zf.open(member) as src, open(out, "wb") as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
                staged[s["uid"]] = out
    summary = {"songs_added": 0, "songs_matched": 0, "files_added": 0, "crates_added": 0, "crates_updated": 0,
               "sets_added": 0, "mixes_added": 0, "samples_added": 0, "artists_added": 0}

    def bring_file(s: dict, record: dict) -> Path | None:
        """Copy their file in as "Title - Artist" with the song's tags. None if the file has no music for it."""
        src = staged.pop(s["uid"], None)
        if src is None:
            return None
        dest = library._free_name(state, conn, library.safe_filename(record["title"], record["artists"]), src.suffix)
        os.replace(src, dest)   # same disk: instant
        added_files.append(dest)
        # Used as it is: it already carries DJ Crate's tags from the other library, and leaving the bytes alone
        # means an unchanged song is recognised as the same file next time (and nothing slow runs in here).
        return dest

    def attach(tid: int, p: Path, s: dict):
        conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done', audio_format = ?, file_duration_ms = ?, "
                     "updated_at = datetime('now') WHERE id = ?",
                     (state.rel_path(p), s["file"].get("format") or tags.audio_format(p), tags.duration_ms(p) or s.get("duration_ms"), tid))
        summary["files_added"] += 1

    def link(kind, uid, local_id):
        table = {"track": "tracks", "crate": "crates", "set": "sets"}[kind]
        conn.execute("INSERT OR REPLACE INTO import_links (source_library_id, kind, source_uid, local_id, local_uid) "
                     f"VALUES (?, ?, ?, ?, (SELECT uid FROM {table} WHERE id = ?))", (source, kind, uid, local_id, local_id))

    def new_song(s: dict, title: str | None = None, keep_ids: bool = True) -> int:
        meta = {k: s.get(k) for k in SONG_FIELDS if k != "uid"}
        meta.update(title=title or s.get("title") or "Untitled", source_url=s.get("source_url"), notes=s.get("notes") or "")
        if not keep_ids:
            meta.update(spotify_id=None, isrc=None)   # a second copy of a song you have: the ids stay with yours
        if meta.get("isrc"):
            meta["isrc"] = meta["isrc"].upper()
        cols = [k for k, v in meta.items() if v is not None]
        vals = [meta[k] for k in cols]
        cur = conn.execute(f"INSERT INTO tracks ({', '.join(cols)}, norm_key) VALUES ({', '.join('?' * (len(cols) + 1))})",
                           (*vals, db.norm_key(meta["title"], meta.get("artists") or "")))
        summary["songs_added"] += 1
        return cur.lastrowid

    try:
        unpack()   # a full disk or a damaged zip lands in the clean-up below
        with db.tx(conn):
            # Songs
            song, fresh = {}, set()
            for s in data.get("songs", []):
                row = _match_song(conn, source, s, fresh)
                if row is None:
                    tid = new_song(s)
                    fresh.add(tid)
                    p = bring_file(s, {**s, "title": s.get("title") or "Untitled"})
                    if p:
                        attach(tid, p, s)
                    song[s["uid"]] = tid
                    link("track", s["uid"], tid)
                    continue
                tid = row["id"]
                fresh.add(tid)   # claimed: another song in the file won't land on it too
                summary["songs_matched"] += 1
                fills = {}
                for f in ("album", "release_date", "duration_ms", "cover_url", "spotify_url", "remixer"):
                    if s.get(f) and not row[f]:
                        fills[f] = s[f]
                if s.get("source_url") and not (row["source_url"] or "").strip():   # theirs only fills a song with no link
                    fills["source_url"] = s["source_url"]
                for f in ("spotify_id", "isrc"):
                    v = (s.get(f) or "").upper() if f == "isrc" else s.get(f)
                    if v and not row[f] and not conn.execute(f"SELECT 1 FROM tracks WHERE {f} = ?", (v,)).fetchone():
                        fills[f] = v
                mine_note, their_note = (row["notes"] or "").strip(), (s.get("notes") or "").strip()
                if their_note and their_note != mine_note and their_note not in mine_note:
                    if not mine_note:
                        fills["notes"] = their_note
                    else:
                        choice = pick("notes", s["uid"], "append")
                        if choice == "append":
                            fills["notes"] = f"{mine_note}\n\n({src_name}): {their_note}"
                        elif choice == "theirs":
                            fills["notes"] = their_note
                if fills:
                    conn.execute(f"UPDATE tracks SET {', '.join(f'{k} = ?' for k in fills)}, updated_at = datetime('now') WHERE id = ?",
                                 (*fills.values(), tid))
                mine = _file_of(state, row)
                has_theirs = s["uid"] in staged
                kept = tid
                if has_theirs and not mine:
                    p = bring_file(s, dict(row))
                    if p:
                        attach(tid, p, s)
                elif has_theirs and not _same_file(mine, s["file"]):
                    choice = pick("files", s["uid"], "keep")
                    if choice == "better":
                        choice = "replace" if QUALITY.get((s["file"].get("format") or "").lower(), 0) > QUALITY.get((row["audio_format"] or "").lower(), 0) else "keep"
                    if choice == "replace":
                        p = bring_file(s, dict(row))
                        if p:
                            attach(tid, p, s)
                            if not conn.execute("SELECT 1 FROM tracks WHERE file_rel_path = ? AND id <> ?",
                                                (state.rel_path(mine), tid)).fetchone():
                                replaced.append(mine)   # (a file another song still uses stays where it is)
                    elif choice == "both":
                        title = _labelled(row["title"], src_name, lambda t: conn.execute(
                            "SELECT 1 FROM tracks WHERE norm_key = ?", (db.norm_key(t, row["artists"]),)).fetchone() is not None)
                        kept = new_song({**s, "artists": row["artists"]}, title=title, keep_ids=False)
                        p = bring_file(s, {**s, "title": title, "artists": row["artists"]})
                        if p:
                            attach(kept, p, s)
                song[s["uid"]] = kept
                link("track", s["uid"], kept)

            # Crates and folders (parents first)
            crate_map, skipped, hide_after = {}, set(), []
            hidden_in_file = {c["uid"] for c in data.get("crates", []) if c.get("hidden")}
            for c in _ordered_crates(data.get("crates", [])):
                if c.get("parent") in skipped:
                    skipped.add(c["uid"])
                    continue
                parent = crate_map.get(c.get("parent")) if c.get("parent") else None
                row = _match_crate(conn, source, c, parent)
                ids = [song[u] for u in c.get("songs", []) if u in song]
                choice = pick("crates", c["uid"], "merge") if row else "new"
                if choice == "skip":
                    skipped.add(c["uid"])
                    continue
                if choice in ("new", "both"):
                    name = c["name"] if choice == "new" else _labelled(c["name"], src_name, lambda n: conn.execute(
                        "SELECT 1 FROM crates WHERE parent_id IS ? AND lower(name) = lower(?)", (parent, n)).fetchone() is not None)
                    pos = conn.execute("SELECT coalesce(max(position), -1) + 1 FROM crates WHERE parent_id IS ?", (parent,)).fetchone()[0]
                    playlist = c.get("spotify_playlist_id") if choice == "new" else None
                    kind = c["kind"] if playlist or c["kind"] != "spotify" else "crate"
                    cid = conn.execute("INSERT INTO crates (name, kind, parent_id, position, spotify_playlist_id) VALUES (?, ?, ?, ?, ?)",
                                       (name, kind, parent, pos, playlist)).lastrowid
                    summary["crates_added"] += 1
                else:
                    cid = row["id"]
                    if choice == "replace" and c["kind"] != "folder":   # their songs, in their order (songs only leave the crate)
                        conn.execute("DELETE FROM crate_tracks WHERE crate_id = ?", (cid,))
                    summary["crates_updated"] += 1
                if c["kind"] != "folder" and ids:
                    db.add_to_crate(conn, cid, ids)
                crate_map[c["uid"]] = cid
                link("crate", c["uid"], cid)
                if c.get("hidden") and choice in ("new", "both") and c.get("parent") not in hidden_in_file:
                    hide_after.append(cid)   # (the top one: hiding it covers what's inside)

            for cid in hide_after:   # hidden there: hidden here too (its songs go to Hidden unless in a crate you see)
                db.hide_crate(conn, cid, True)

            # Mixes (between songs that came along; the same pair with the same note isn't added twice)
            mix_map = {}
            for m in data.get("mixes", []):
                parts = [(side, x) for side in ("ins", "outs") for x in m.get(side, [])]
                if any(x.get("song") and x["song"] not in song for _, x in parts):
                    continue
                ins = sorted(song[x["song"]] for x in m.get("ins", []) if x.get("song"))
                outs = sorted(song[x["song"]] for x in m.get("outs", []) if x.get("song"))
                if not ins and not outs:
                    continue
                same = None
                labels = sorted((x.get("label") or "") for side in ("ins", "outs") for x in m.get(side, []) if not x.get("song"))
                for (mid,) in conn.execute("SELECT id FROM mixes WHERE note = ?", ((m.get("note") or "").strip(),)):
                    have = conn.execute("SELECT side, track_id, label FROM mix_songs WHERE mix_id = ?", (mid,)).fetchall()
                    if (sorted(r[1] for r in have if r[0] == "in" and r[1]) == ins and sorted(r[1] for r in have if r[0] == "out" and r[1]) == outs
                            and sorted(r[2] or "" for r in have if not r[1]) == labels):
                        same = mid
                        break
                if same is None:
                    same = conn.execute("INSERT INTO mixes (note) VALUES (?)", ((m.get("note") or "").strip(),)).lastrowid
                    for side, key in (("in", "ins"), ("out", "outs")):
                        for pos, x in enumerate(m.get(key, [])):
                            conn.execute("INSERT INTO mix_songs (mix_id, track_id, label, side, position) VALUES (?, ?, ?, ?, ?)",
                                         (same, song.get(x.get("song")), x.get("label") or "", side, pos))
                    summary["mixes_added"] += 1
                mix_map[m.get("ref")] = same

            # Samples
            for sm in data.get("samples", []):
                tid, sid = song.get(sm.get("song")), song.get(sm.get("sample")) if sm.get("sample") else None
                if not tid or (sm.get("sample") and not sid):
                    continue
                if conn.execute("SELECT 1 FROM samples WHERE track_id = ? AND sample_track_id IS ? AND sample_label = ? AND text = ?",
                                (tid, sid, sm.get("label") or "", sm.get("text") or "")).fetchone():
                    continue
                conn.execute("INSERT INTO samples (track_id, sample_track_id, sample_label, text, position, url, relation, direction) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (tid, sid, sm.get("label") or "", sm.get("text") or "", sm.get("position") or 0, sm.get("url") or "",
                              sm.get("relation") or "sample", sm.get("direction") or "out"))
                summary["samples_added"] += 1

            # Sets
            for st in data.get("sets", []):
                row = _match_set(conn, source, st)
                choice = pick("sets", st["uid"], "both") if row else "new"
                if choice == "skip":
                    continue
                if choice == "replace":
                    set_id = row["id"]
                    conn.execute("DELETE FROM set_edges WHERE set_id = ?", (set_id,))
                    conn.execute("DELETE FROM set_nodes WHERE set_id = ?", (set_id,))
                else:
                    name = st["name"] if choice == "new" else _labelled(st["name"], src_name, lambda n: conn.execute(
                        "SELECT 1 FROM sets WHERE lower(name) = lower(?)", (n,)).fetchone() is not None)
                    set_id = conn.execute("INSERT INTO sets (name, notes) VALUES (?, ?)", (name, st.get("notes") or "")).lastrowid
                    summary["sets_added"] += 1
                node_ids = []
                for n in st.get("nodes", []):
                    node_ids.append(conn.execute(
                        "INSERT INTO set_nodes (set_id, kind, track_id, mix_id, text, label, cue_time, length_ms, x, y) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (set_id, n["kind"], song.get(n.get("song")), mix_map.get(n.get("mix")), n.get("text") or "", n.get("label") or "",
                         n.get("cue_time") or "", n.get("length_ms"), n.get("x") or 0, n.get("y") or 0)).lastrowid)
                for e in st.get("edges", []):
                    if 0 <= e["from"] < len(node_ids) and 0 <= e["to"] < len(node_ids):
                        conn.execute("INSERT INTO set_edges (set_id, from_node, to_node, main) VALUES (?, ?, ?, ?)",
                                     (set_id, node_ids[e["from"]], node_ids[e["to"]], int(bool(e.get("main")))))
                link("set", st["uid"], set_id)

            # Artists and scenes
            artist_ids = {}
            for a in data.get("artists", []):
                aid = None
                for i in a.get("ids", []):
                    r = conn.execute("SELECT artist_id FROM artist_ids WHERE platform = ? AND external_id = ?", (i["platform"], i["external_id"])).fetchone()
                    if r:
                        aid = r[0]
                        break
                if aid is None:
                    r = conn.execute("SELECT id FROM artists WHERE norm_name = ? ORDER BY id", (artist_mod.norm(a["name"]),)).fetchone()
                    aid = r[0] if r else None
                if aid is None:
                    aid = conn.execute("INSERT INTO artists (name, norm_name, image_url) VALUES (?, ?, ?)",
                                       (a["name"], artist_mod.norm(a["name"]), a.get("image_url"))).lastrowid
                    summary["artists_added"] += 1
                for i in a.get("ids", []):
                    conn.execute("INSERT OR IGNORE INTO artist_ids (artist_id, platform, external_id, url) VALUES (?, ?, ?, ?)",
                                 (aid, i["platform"], i["external_id"], i.get("url")))
                for ln in a.get("songs", []):
                    if ln.get("song") in song:
                        conn.execute("INSERT OR IGNORE INTO track_artists (track_id, artist_id, position, role, source) VALUES (?, ?, ?, ?, ?)",
                                     (song[ln["song"]], aid, ln.get("position") or 0, ln.get("role") or "main", ln.get("source") or "manual"))
                artist_ids[a["name"]] = aid
                artist_ids[("ref", a.get("ref"))] = aid
            for sc in data.get("scenes", []):
                r = conn.execute("SELECT id FROM scenes WHERE lower(name) = lower(?)", (sc["name"],)).fetchone()
                scene = r[0] if r else conn.execute(
                    "INSERT INTO scenes (name, position) VALUES (?, (SELECT coalesce(max(position), 0) + 1 FROM scenes))", (sc["name"],)).lastrowid
                members = [artist_ids.get(("ref", r)) for r in sc["artist_refs"]] if "artist_refs" in sc else [artist_ids.get(n) for n in sc.get("artists", [])]
                for aid in filter(None, members):
                    conn.execute("INSERT OR IGNORE INTO scene_artists (scene_id, artist_id) VALUES (?, ?)", (scene, aid))
    except Exception:
        for p in added_files:   # nothing half-imported: the copies go again
            p.unlink(missing_ok=True)
        raise
    finally:
        zf.close()
        shutil.rmtree(staging, ignore_errors=True)
    # Your files that theirs replaced: held aside (so Undo import can put them back), then to the Trash after a day.
    held = []
    if replaced:
        box = state.dj_dir / "replaced" / (backup_name or f"import-{dt.datetime.now():%Y%m%d-%H%M%S}")
        box.mkdir(parents=True, exist_ok=True)
        for p in replaced:
            target = library.unique_path(box, p.stem, p.suffix)
            try:
                os.replace(p, target)
                held.append([str(target), str(p)])
            except OSError:
                log.warning("Couldn't set %s aside", p)
    return {**summary, "source": src_name, "backup": backup_name, "added_files": [str(p) for p in added_files], "held": held}


def trash_old_held(state, days: float = 1) -> None:
    """Files an import replaced, kept for Undo: after a day they go to the Trash (where you can still get them)."""
    from . import library
    import time
    root = state.dj_dir / "replaced"
    if not root.is_dir():
        return
    for box in root.iterdir():
        if box.is_dir() and time.time() - box.stat().st_mtime > days * 86400:
            try:
                library.trash(box)
            except Exception:
                log.warning("Couldn't move %s to the Trash", box)


def undo_import(state, backup_name: str, added_files: list[str], held: list | None = None) -> None:
    """Put the library back as it was before an import: the database, the music files it added removed,
    and your files it replaced back where they were."""
    from . import backup
    backup.restore_backup(state, backup_name)
    lib = state.library.resolve()
    for f in added_files:
        p = Path(f)
        if lib in p.resolve().parents:   # only files inside the library
            p.unlink(missing_ok=True)
    for kept, original in held or []:
        k, o = Path(kept), Path(original)
        if k.is_file() and lib in o.resolve().parents and not o.exists():
            os.replace(k, o)
    prune_import_backups(state)


def prune_import_backups(state, keep: int = 5) -> None:
    """Only the last few before-import backups are kept."""
    old = sorted(state.backup_dir.glob("before-import-*.db"))[:-keep]
    for p in old:
        p.unlink(missing_ok=True)
