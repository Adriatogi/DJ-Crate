"""Talking to Rekordbox through its official XML files, never its database.

Two files, one per direction:
  * `rekordbox.xml`, exported by Rekordbox: DJ Crate reads BPM, key and
    My Tags from it (My Tags only if Rekordbox is set to add them to Comments).
  * `dj_crate.xml`, written by DJ Crate: crates and sets as
    playlists. Rekordbox matches songs by
    file path, so nothing is duplicated. BPM, key, grids and cues are never sent.
"""

import json
import logging
import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from . import __version__, db, setboard, tags
from .state import state

log = logging.getLogger("djcrate.rekordbox")

EXPORT_NAME = "dj_crate.xml"
OLD_EXPORT_NAME = "DJ Crate for Rekordbox.xml"   # the name before 1.1; removed when exporting
COPY_FOLDER = "DJ Crate for Rekordbox"   # Export → Rekordbox → Copy the songs to a folder: DJ Crate's own folder in the one you pick
WATCH_SECONDS = 10

CAMELOT = {
    "1A": "Abm", "2A": "Ebm", "3A": "Bbm", "4A": "Fm", "5A": "Cm", "6A": "Gm",
    "7A": "Dm", "8A": "Am", "9A": "Em", "10A": "Bm", "11A": "F#m", "12A": "Dbm",
    "1B": "B", "2B": "F#", "3B": "Db", "4B": "Ab", "5B": "Eb", "6B": "Bb",
    "7B": "F", "8B": "C", "9B": "G", "10B": "D", "11B": "A", "12B": "E",
}
_PITCH = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_BY_KEY = {}  # (pitch class, minor?) -> camelot
for _code, _name in CAMELOT.items():
    _minor = _name.endswith("m")
    _root = _name[:-1] if _minor else _name
    _pc = (_PITCH[_root[0]] + {"#": 1, "b": -1, "": 0}[_root[1:]]) % 12
    _BY_KEY[(_pc, _minor)] = _code


def to_camelot(value) -> str | None:
    """Camelot code from either notation ('8A', '08A', 'Am', 'Bbm', 'F♯', 'C maj'); None if unknown."""
    text = (value or "").strip().replace("♯", "#").replace("♭", "b")
    m = re.fullmatch(r"0?(\d{1,2})\s*([ABab])", text)
    if m:
        code = f"{int(m.group(1))}{m.group(2).upper()}"
        return code if code in CAMELOT else None
    m = re.fullmatch(r"([A-Ga-g])([#b]?)\s*(m|min|minor|maj|major|M)?", text)
    if not m:
        return None
    root, acc, quality = m.groups()
    minor = quality in ("m", "min", "minor")  # "M", "maj", "major" or nothing is major
    pc = (_PITCH[root.upper()] + {"#": 1, "b": -1, "": 0}[acc]) % 12
    return _BY_KEY.get((pc, minor))


# ---------------------------------------------------------------- paths

def location_to_path(location: str) -> str | None:
    if not location:
        return None
    u = urlparse(location)
    if u.scheme and u.scheme != "file":
        return None
    path = unquote(u.path if u.scheme else location)
    return path or None


def path_to_location(path) -> str:
    return "file://localhost" + quote(str(path), safe="/")


def _norm(path) -> str:
    return unicodedata.normalize("NFC", str(path)).casefold()


# ---------------------------------------------------------------- Rekordbox -> DJ Crate

_MYTAG_BLOCK = re.compile(r"/\*(.*?)\*/", re.S)


def parse_mytags(comments: str | None) -> list[str]:
    """My Tags from a Comments field. Rekordbox (when set to add My Tags to Comments)
    writes them as `/* Hype / Vocal */`. Read-only: DJ Crate never writes Comments."""
    out, seen = [], set()
    for block in _MYTAG_BLOCK.findall(comments or ""):
        for part in block.split("/"):
            tag = " ".join(part.split())
            if tag and tag.casefold() not in seen:
                seen.add(tag.casefold())
                out.append(tag)
    return out


def parse(path):
    """Yield (absolute path, bpm or None, camelot or None, my tags) for each collection track."""
    for _, el in ET.iterparse(str(path), events=("end",)):
        if el.tag != "TRACK":
            continue
        if "Location" in el.attrib:  # skip the playlist-node TRACK refs, which only have Key
            p = location_to_path(el.get("Location", ""))
            if p:
                try:
                    bpm = float(el.get("AverageBpm") or 0) or None
                except ValueError:
                    bpm = None
                yield p, bpm, to_camelot(el.get("Tonality")), parse_mytags(el.get("Comments"))
        el.clear()


def _read_xml(path) -> list[tuple]:
    return list(parse(path))


def import_xml(conn, xml_path) -> dict:
    """Copy BPM, key and My Tags onto the matching library tracks. Songs not in the XML keep theirs."""
    entries = _read_xml(xml_path)
    by_path = {_norm(p): rest for p, *rest in entries}
    parts = [(_norm(p).split("/"), rest) for p, *rest in entries]
    tails: dict[int, dict] = {}   # n -> {last n path parts: [entries]}, built when first needed

    def by_tail(key: tuple):
        if len(key) not in tails:
            index = tails[len(key)] = {}
            for ps, rest in parts:
                index.setdefault(tuple(ps[-len(key):]), []).append(rest)
        hits = tails[len(key)].get(key, [])
        return hits[0] if len(hits) == 1 else None   # two files fit: neither is trusted

    lib_name = _norm(state.library.name) if state.library else ""
    rows = conn.execute("SELECT id, file_rel_path FROM tracks WHERE file_rel_path IS NOT NULL AND file_rel_path <> ''").fetchall()
    matched = tagged = 0
    with db.tx(conn):
        for r in rows:
            found = by_path.get(_norm(state.abs_path(r["file_rel_path"])))
            if found is None:
                # Library moved since the export: match on the path inside it. A song at the library's top level
                # only matches with the library folder's name too, so "Song.mp3" in Downloads isn't mistaken for it.
                rel = tuple(p for p in _norm(r["file_rel_path"]).split("/") if p)
                found = by_tail(rel) if len(rel) > 1 else (by_tail((lib_name, *rel)) if lib_name else None)
            if found is None:
                continue
            bpm, key, mytags = found
            # My Tags are Rekordbox's own record, replaced each time, so a tag removed in Rekordbox goes away on the next export.
            conn.execute("UPDATE tracks SET bpm = coalesce(?, bpm), musical_key = coalesce(?, musical_key), rekordbox_mytags = ? WHERE id = ?",
                         (bpm, key, json.dumps(mytags), r["id"]))
            matched += 1
            tagged += bool(mytags)
    return {"matched": matched, "total": len(rows), "in_xml": len(entries), "mytags": tagged}


def run_import(conn) -> dict:
    """Import now and remember the outcome. Raises nothing: problems land in `error`."""
    path = db.get_setting(conn, "rekordbox_xml")
    summary = {"at": time.time(), "matched": 0, "total": 0, "in_xml": 0, "error": None}
    try:
        mtime = os.stat(path).st_mtime
        summary.update(import_xml(conn, path))
        db.set_setting(conn, "rekordbox_xml_mtime", str(mtime))
    except FileNotFoundError:
        summary["error"] = "That Rekordbox XML file isn't there anymore."
    except ET.ParseError:
        summary["error"] = "The Rekordbox XML couldn't be read (still being written?). Will retry."
    except Exception as e:  # read-only library, locked database…
        log.exception("Rekordbox import failed")
        summary["error"] = str(e)
    db.set_setting(conn, "rekordbox_import", json.dumps(summary))
    return summary


def check_once(st=None) -> None:
    st = st or state
    if st.status != "ok" or st.read_only:
        return
    conn = st.conn()
    try:
        path = db.get_setting(conn, "rekordbox_xml")
        if path:
            try:
                mtime = str(os.stat(path).st_mtime)
            except OSError:
                mtime = None
            if mtime is not None and mtime != db.get_setting(conn, "rekordbox_xml_mtime"):
                run_import(conn)
        if db.get_setting(conn, "rekordbox_export_on") == "1":
            write_export(st, conn)
    finally:
        conn.close()


def watch_loop() -> None:
    while True:
        try:
            check_once()
        except Exception:
            log.exception("Rekordbox watcher failed")
        time.sleep(WATCH_SECONDS)


# ---------------------------------------------------------------- DJ Crate -> Rekordbox

_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


songs_sql = db.songs_sql   # which songs go out (with hidden crates: also the songs they hid)


def include_hidden(conn) -> bool:
    return db.get_setting(conn, "rekordbox_include_hidden", "0") == "1"


def _tree(conn, parent_id, ids: dict, skipped: list, counts: dict, with_hidden: bool = False) -> list[ET.Element]:
    out = []
    q = "SELECT * FROM crates WHERE parent_id IS ? ORDER BY position, id"
    for c in conn.execute(q, (parent_id,)).fetchall():
        # (a library this version hasn't opened yet has no hidden crates: read for the combined file as it is)
        if "hidden_at" in c.keys() and c["hidden_at"] and not with_hidden:
            continue
        if c["kind"] == "folder":
            kids = _tree(conn, c["id"], ids, skipped, counts, with_hidden)
            node = ET.Element("NODE", Type="0", Name=c["name"], Count=str(len(kids)))
            node.extend(kids)
        else:
            rows = conn.execute(
                """SELECT t.id FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id
                   WHERE ct.crate_id = ? AND ct.removed_from_source = 0 AND """ + songs_sql(with_hidden) + " ORDER BY ct.position", (c["id"],)).fetchall()
            keys = [ids[r["id"]] for r in rows if r["id"] in ids]
            skipped.extend(r["id"] for r in rows if r["id"] not in ids)
            node = _playlist(c["name"], keys)
            counts["playlists"] += 1
        out.append(node)
    return out


def _playlist(name: str, track_ids: list) -> ET.Element:
    node = ET.Element("NODE", Type="1", Name=name, KeyType="0", Entries=str(len(track_ids)))
    for tid in track_ids:
        ET.SubElement(node, "TRACK", Key=str(tid))
    return node


def build_export(st, conn, locations: dict | None = None) -> tuple[bytes, dict]:
    """The whole `dj_crate.xml`: downloaded songs, crates, and sets.
    locations: song id -> the file to point at instead of the library's (a folder of copies)."""
    # Songs in the Trash or hidden aren't sent (DJ Crate treats them as gone), unless hidden crates go too.
    with_hidden = include_hidden(conn)
    tracks = conn.execute(f"SELECT * FROM tracks t WHERE t.download_status = 'done' AND {songs_sql(with_hidden)} ORDER BY t.id").fetchall()
    root = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(root, "PRODUCT", Name="DJ Crate", Version=__version__, Company="")
    coll = ET.SubElement(root, "COLLECTION")
    ids = {}
    for t in tracks:
        p = locations.get(t["id"]) if locations is not None else st.abs_path(t["file_rel_path"])
        if p is None or not p.exists():
            continue
        ids[t["id"]] = t["id"]
        a = {"TrackID": str(t["id"]), "Name": t["title"], "Artist": t["artists"], "Album": t["album"],
             "Kind": tags.KINDS.get(tags.kind_of(p) or "mp3", "MP3 File"), "Location": path_to_location(p)}
        year = (t["release_date"] or "")[:4]
        if year.isdigit():
            a["Year"] = year
        ms = t["file_duration_ms"] or t["duration_ms"]
        if ms:
            a["TotalTime"] = str(round(ms / 1000))
        ET.SubElement(coll, "TRACK", a)
    coll.set("Entries", str(len(ids)))

    counts, skipped = {"playlists": 0}, []
    crates = ET.Element("NODE", Type="0", Name="Crates")
    kids = _tree(conn, None, ids, skipped, counts, with_hidden)
    crates.set("Count", str(len(kids)))
    crates.extend(kids)

    sets = ET.Element("NODE", Type="0", Name="Sets")
    n_sets = 0
    gone = {r[0] for r in conn.execute("SELECT id FROM tracks t WHERE NOT " + db.ACTIVE)}  # trashed / hidden: left out quietly
    for s in conn.execute("SELECT id, name FROM sets ORDER BY name COLLATE NOCASE, id").fetchall():
        path = setboard.get_board(conn, s["id"])["main_path"]
        songs = [r["track_id"] for r in path if r["kind"] == "song" and r["track_id"]]
        skipped.extend(t for t in songs if t not in ids and t not in gone)
        sets.append(_playlist(s["name"], [t for t in songs if t in ids]))
        counts["playlists"] += 1
        n_sets += 1
    sets.set("Count", str(n_sets))

    # Every artist and every scene, automatically (Artists tab): one playlist each, with that artist's or
    # scene's downloaded songs. Artists or scenes with nothing downloaded yet are left out.
    from . import artists
    artist_node = ET.Element("NODE", Type="0", Name="Artists")
    n_artists = 0
    for a in conn.execute("SELECT id, name FROM artists ORDER BY name COLLATE NOCASE").fetchall():
        if not artists.exported(conn, a["id"]):   # hidden in the Artists tab, with "Don't export hidden" on
            continue
        songs = [t for t in artists.track_ids(conn, a["id"]) if t in ids]
        if songs:
            artist_node.append(_playlist(a["name"], songs))
            counts["playlists"] += 1
            n_artists += 1
    artist_node.set("Count", str(n_artists))

    scenes = ET.Element("NODE", Type="0", Name="Scenes")
    n_scenes = 0
    for sc in conn.execute("SELECT id, name FROM scenes ORDER BY position, name COLLATE NOCASE").fetchall():
        songs = [t for t in artists.scene_track_ids(conn, sc["id"]) if t in ids]
        if songs:
            scenes.append(_playlist(sc["name"], songs))
            counts["playlists"] += 1
            n_scenes += 1
    scenes.set("Count", str(n_scenes))

    parts = [crates, sets] + ([artist_node] if n_artists else []) + ([scenes] if n_scenes else [])
    # Named after the library, so two libraries sent to the same Rekordbox land in their own folders.
    top = ET.Element("NODE", Type="0", Name=top_folder_name(st, conn), Count=str(len(parts)))
    top.extend(parts)
    playlists = ET.SubElement(root, "PLAYLISTS")
    r = ET.SubElement(playlists, "NODE", Type="0", Name="ROOT", Count="1")
    r.append(top)

    ET.indent(root)
    # XML 1.0 can't hold control characters (a stray one in a title from Spotify or YouTube would make
    # Rekordbox reject the whole file), so they're dropped from every name.
    for el in root.iter():
        for k, v in el.attrib.items():
            if _XML_BAD.search(v):
                el.set(k, _XML_BAD.sub("", v))
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return xml, {"playlists": counts["playlists"], "songs": len(ids), "skipped": len(set(skipped))}


def top_folder_name(st, conn) -> str:
    name = (db.get_setting(conn, "library_name") or (st.library.name if st.library else "") or "").strip()
    return f"DJ Crate · {name}" if name else "DJ Crate"


def folder_copy_plan(st, conn) -> tuple[list[tuple[Path, Path]], dict]:
    """For Export → Rekordbox → Copy the songs to a folder: (source, path in the folder) for every song
    the XML would include, and song id -> path in the folder. Same names as downloads, settled once."""
    from . import library
    rows = conn.execute(f"SELECT * FROM tracks t WHERE t.download_status = 'done' AND {songs_sql(include_hidden(conn))} ORDER BY t.id").fetchall()
    plan, owners = [], {}
    for t in rows:
        src = st.abs_path(t["file_rel_path"])
        if src is None or not src.is_file():
            continue
        if src not in owners:   # two songs on one file: one copy, both point at it
            plan.append((src, Path("Music") / f"{library.safe_filename(t['title'], t['artists'])}{src.suffix.lower()}"))
        owners.setdefault(src, []).append(t["id"])
    settled = library.settle_names(plan)
    where = {}
    for src, rel in settled:
        for tid in owners.get(src, []):
            where.setdefault(tid, rel)
    return settled, where


def write_folder_export(st, conn, dest: Path, where: dict) -> dict:
    """The XML for a folder of copies, written into that folder, pointing at the copies."""
    data, summary = build_export(st, conn, locations={tid: dest / rel for tid, rel in where.items()})
    path = dest / EXPORT_NAME
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return {**summary, "xml": str(path)}


def export_path(st=None) -> Path:
    """The one file Rekordbox reads: every library on this Mac (see combined_path)."""
    return combined_path()


def _old_own_file(st) -> Path:
    """Where each library used to keep its own copy (before the combined file). Removed when exporting."""
    return st.library / OLD_EXPORT_NAME


def write_export(st, conn) -> dict:
    """Rewrite the file only if it changed. Problems land in the summary, not as exceptions."""
    try:
        data, summary = build_export(st, conn)
        combined = write_combined(st, data)   # the one file for every library, which Rekordbox reads
        summary["combined"] = combined
        if combined["changed"]:
            summary["at"] = time.time()
            summary["changed"] = True
        else:
            prev = json.loads(db.get_setting(conn, "rekordbox_export", "{}") or "{}")
            summary["at"] = prev.get("at") or time.time()
            summary["changed"] = False
        summary["error"] = None
        # Only one file now, so Rekordbox can't read a stale one: the library's old copy, and the old combined name.
        _old_own_file(st).unlink(missing_ok=True)
        combined_path().with_name(OLD_EXPORT_NAME).unlink(missing_ok=True)
    except Exception as e:
        log.exception("Rekordbox export failed")
        prev = json.loads(db.get_setting(conn, "rekordbox_export", "{}") or "{}")
        summary = {**prev, "error": f"Couldn't write {EXPORT_NAME}: {e}"}
    db.set_setting(conn, "rekordbox_export", json.dumps(summary))
    return summary


# ---------------------------------------------------------------- one file for every library

import threading as _threading

_combined_lock = _threading.Lock()


def combined_path() -> Path:
    """`~/Music/DJ Crate/dj_crate.xml`: every library on this Mac in one file, each in its own
    "DJ Crate · <library>" folder, so Rekordbox keeps reading the same file whichever library you're in."""
    from .config import LIBRARIES_DIR
    return LIBRARIES_DIR / EXPORT_NAME


class _Other:
    """Just enough of a library for build_export, for a library that isn't the open one."""
    def __init__(self, folder: Path):
        self.library = folder

    def abs_path(self, rel):
        if not rel:
            return None
        p = Path(rel)
        return p if p.is_absolute() else self.library / p


_other_cache: dict = {}   # folder -> (when its database last changed, its export)


def _other_export(folder: Path) -> bytes:
    """Another library's playlists, read without opening it (read-only, no lock, nothing written).
    Kept until its database changes, so the automatic update doesn't reread every library each time."""
    db_path = folder / ".djcrate" / "djcrate.db"
    stamp = tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in (db_path, db_path.with_name("djcrate.db-wal")))
    hit = _other_cache.get(folder)
    if hit and hit[0] == stamp:
        return hit[1]
    data = _read_other_export(folder)
    _other_cache[folder] = (stamp, data)
    return data


def _read_other_export(folder: Path) -> bytes:
    import sqlite3
    db_path = folder / ".djcrate" / "djcrate.db"
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        return build_export(_Other(folder), conn)[0]
    finally:
        conn.close()


def left_out_libraries() -> set[str]:
    """Libraries you unticked for the Rekordbox file (Export → Rekordbox). Everything else is in it."""
    from .config import load_config
    return set(load_config().get("rekordbox_left_out") or [])


def set_library_included(path: str, included: bool) -> None:
    from .config import update_config
    out = left_out_libraries()
    (out.discard if included else out.add)(str(Path(path).expanduser()))
    update_config(rekordbox_left_out=sorted(out))


def write_combined(st, own: bytes) -> dict:
    """Merge this library's export (`own`) with every other library in the list into combined_path().
    Song numbers are made unique across libraries; a file two libraries share is listed once.
    A library that can't be read (drive unplugged, made by an older DJ Crate) is left out and named."""
    from . import libraries
    unticked = left_out_libraries()
    parts = [] if str(st.library) in unticked else [(st.library, own)]
    left_out = []
    here = st.library.resolve()
    for item in libraries._recent():
        folder = Path(item["path"])
        try:
            if str(folder) in unticked or folder.resolve() == here or not (folder / ".djcrate" / "djcrate.db").exists():
                continue
            parts.append((folder, _other_export(folder)))
        except Exception as e:
            log.warning("Left %s out of the combined Rekordbox file: %s", folder, e)
            left_out.append(folder.name)
    root = ET.Element("DJ_PLAYLISTS", Version="1.0.0")
    ET.SubElement(root, "PRODUCT", Name="DJ Crate", Version=__version__, Company="")
    coll = ET.SubElement(root, "COLLECTION")
    tops, by_location, next_id = [], {}, 1
    for _, data in parts:
        doc = ET.fromstring(data)
        renumber = {}
        for t in doc.find("COLLECTION"):
            loc = t.get("Location")
            if loc in by_location:   # the same file in two libraries: one entry
                renumber[t.get("TrackID")] = by_location[loc]
                continue
            new = str(next_id)
            next_id += 1
            renumber[t.get("TrackID")] = by_location[loc] = new
            t.set("TrackID", new)
            coll.append(t)
        top = doc.find("PLAYLISTS/NODE/NODE")
        if top is None:
            continue
        for ref in top.iter("TRACK"):
            ref.set("Key", renumber.get(ref.get("Key"), ref.get("Key")))
        tops.append(top)
    coll.set("Entries", str(len(coll)))
    playlists = ET.SubElement(root, "PLAYLISTS")
    r = ET.SubElement(playlists, "NODE", Type="0", Name="ROOT", Count=str(len(tops)))
    r.extend(tops)
    ET.indent(root)
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    path = combined_path()
    with _combined_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        changed = not path.exists() or path.read_bytes() != xml
        if changed:
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_bytes(xml)
            os.replace(tmp, path)
    return {"path": str(path), "libraries": len(tops), "left_out": left_out, "changed": changed}


def status(conn) -> dict:
    imp = json.loads(db.get_setting(conn, "rekordbox_import", "{}") or "{}")
    exp = json.loads(db.get_setting(conn, "rekordbox_export", "{}") or "{}")
    return {
        "path": db.get_setting(conn, "rekordbox_xml") or None,
        "at": imp.get("at"), "matched": imp.get("matched", 0), "total": imp.get("total", 0),
        "in_xml": imp.get("in_xml", 0), "error": imp.get("error"),
        "mytags": conn.execute("SELECT count(*) FROM tracks WHERE rekordbox_mytags IS NOT NULL AND rekordbox_mytags <> '[]'").fetchone()[0],
        "export": {"on": db.get_setting(conn, "rekordbox_export_on") == "1", "path": str(export_path()),
                   "include_hidden": include_hidden(conn),
                   "combined": {**(exp.get("combined") or {}), "path": str(combined_path())},
                   "at": exp.get("at"), "playlists": exp.get("playlists", 0), "songs": exp.get("songs", 0),
                   "skipped": exp.get("skipped", 0), "error": exp.get("error")},
    }
