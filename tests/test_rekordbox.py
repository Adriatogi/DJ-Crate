import json
import os
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from djcrate import db, rekordbox


def test_to_camelot_all_24_names_and_forms():
    for code, name in rekordbox.CAMELOT.items():
        assert rekordbox.to_camelot(name) == code
        assert rekordbox.to_camelot(code) == code
    assert rekordbox.to_camelot("08A") == "8A"
    assert rekordbox.to_camelot("A#m") == "3A" == rekordbox.to_camelot("Bbm")
    assert rekordbox.to_camelot("F♯") == "2B"
    assert rekordbox.to_camelot("Cmaj") == "8B" and rekordbox.to_camelot("Amin") == "8A"
    assert rekordbox.to_camelot("C#") == "3B" and rekordbox.to_camelot("G#m") == "1A"
    for junk in ("", None, "13A", "0A", "H", "xyz", "8C"):
        assert rekordbox.to_camelot(junk) is None


def test_location_roundtrip():
    for name in ["a b.mp3", "x#y&z.mp3", "Beyoncé – Halo (100%).mp3", "q?=+.mp3"]:
        p = f"/Users/dj/My Music/{name}"
        assert rekordbox.location_to_path(rekordbox.path_to_location(p)) == p
    assert rekordbox.location_to_path("http://x/y.mp3") is None


def add_song(lib, title, rel=None, status="done", notes="", artists="Artist"):
    rel = rel or f"{title}.mp3"
    p = lib.library / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    conn = lib.conn()
    try:
        cur = conn.execute(
            "INSERT INTO tracks (title, artists, file_rel_path, download_status, notes, duration_ms) VALUES (?,?,?,?,?,180000)",
            (title, artists, rel, status, notes))
        return cur.lastrowid
    finally:
        conn.close()


def write_xml(path, tracks):
    body = "".join(
        f'<TRACK TrackID="{i}" Name="n" Location="{rekordbox.path_to_location(loc)}" AverageBpm="{bpm}" Tonality="{key}"/>'
        for i, (loc, bpm, key) in enumerate(tracks, 1))
    Path(path).write_text(f'<?xml version="1.0"?><DJ_PLAYLISTS><COLLECTION Entries="{len(tracks)}">{body}</COLLECTION>'
                          '<PLAYLISTS><NODE Type="0" Name="ROOT"><NODE Type="1" Name="p" KeyType="0"><TRACK Key="1"/></NODE></NODE></PLAYLISTS>'
                          '</DJ_PLAYLISTS>', encoding="utf-8")


def row(lib, tid):
    conn = lib.conn()
    try:
        return conn.execute("SELECT bpm, musical_key FROM tracks WHERE id = ?", (tid,)).fetchone()
    finally:
        conn.close()


def test_import_matches_paths_and_leaves_others(lib, tmp_path):
    a = add_song(lib, "Space Song")
    nfd = unicodedata.normalize("NFD", "Café Del Mar.mp3")
    b = add_song(lib, "Café", rel=unicodedata.normalize("NFC", "Café Del Mar.mp3"))
    c = add_song(lib, "Untouched")
    d = add_song(lib, "Zero")
    conn = lib.conn()
    conn.execute("UPDATE tracks SET bpm = 99, musical_key = '1A' WHERE id = ?", (c,))
    xml = tmp_path / "rb.xml"
    write_xml(xml, [(lib.library / "Space Song.mp3", "93.50", "Am"), (lib.library / nfd, "128.00", "8B"),
                    (lib.library / "Zero.mp3", "0.00", "Fm"), ("/elsewhere/not-mine.mp3", "120", "Cm")])
    s = rekordbox.import_xml(conn, xml)
    assert s == {"matched": 3, "total": 4, "in_xml": 4, "mytags": 0}
    assert tuple(row(lib, a)) == (93.5, "8A") and tuple(row(lib, b)) == (128.0, "8B")
    assert tuple(row(lib, c)) == (99, "1A")  # not in the XML
    assert tuple(row(lib, d)) == (None, "4A")  # BPM 0.00 means unknown


def test_import_moved_library_tail_match(lib, tmp_path):
    a = add_song(lib, "Moved", rel="Artist/Moved.mp3")
    xml = tmp_path / "rb.xml"
    write_xml(xml, [("/Old Mac/Music/Artist/Moved.mp3", "100", "Dm")])
    rekordbox.import_xml(lib.conn(), xml)
    assert tuple(row(lib, a)) == (100.0, "7A")


def test_check_once_mtime_and_broken_xml(lib, tmp_path):
    a = add_song(lib, "Song")
    xml = tmp_path / "rb.xml"
    write_xml(xml, [(lib.library / "Song.mp3", "100", "Am")])
    conn = lib.conn()
    db.set_setting(conn, "rekordbox_xml", str(xml))
    rekordbox.check_once(lib)
    assert row(lib, a)["bpm"] == 100
    conn.execute("UPDATE tracks SET bpm = 1 WHERE id = ?", (a,))
    rekordbox.check_once(lib)  # same mtime: nothing happens
    assert row(lib, a)["bpm"] == 1
    write_xml(xml, [(lib.library / "Song.mp3", "101", "Am")])
    os.utime(xml, (xml.stat().st_atime, xml.stat().st_mtime + 5))
    rekordbox.check_once(lib)
    assert row(lib, a)["bpm"] == 101
    saved = db.get_setting(conn, "rekordbox_xml_mtime")
    xml.write_text("<DJ_PLAYLISTS><COLLECTION>")  # half-written
    os.utime(xml, (xml.stat().st_atime, xml.stat().st_mtime + 5))
    rekordbox.check_once(lib)
    assert db.get_setting(conn, "rekordbox_xml_mtime") == saved  # will retry
    assert "couldn't be read" in json.loads(db.get_setting(conn, "rekordbox_import"))["error"]


def test_api_xml_flow(client, lib, tmp_path):
    a = add_song(lib, "Song")
    assert client.put("/api/rekordbox/xml", json={"path": str(tmp_path / "nope.xml")}).status_code == 400
    bad = tmp_path / "bad.xml"
    bad.write_text("not xml")
    assert client.put("/api/rekordbox/xml", json={"path": str(bad)}).status_code == 400
    xml = tmp_path / "rb.xml"
    write_xml(xml, [(lib.library / "Song.mp3", "90", "Gm")])
    r = client.put("/api/rekordbox/xml", json={"path": str(xml)}).json()
    assert r["matched"] == 1 and r["path"] == str(xml)
    assert client.get("/api/status").json()["rekordbox"]["matched"] == 1
    t = next(x for x in client.get("/api/tracks?crate=smart:all").json()["tracks"] if x["id"] == a)
    assert t["bpm"] == 90 and t["musical_key"] == "6A"
    client.delete("/api/rekordbox/xml")
    assert client.get("/api/status").json()["rekordbox"]["path"] is None
    assert row(lib, a)["bpm"] == 90  # values stay
    assert client.post("/api/rekordbox/import").status_code == 400


def test_migration_from_v6_keeps_tracks(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    with monkeypatch.context() as m:  # a library as an older app left it
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:6])
        m.setattr(db, "SCHEMA_VERSION", 6)
        db.migrate(conn)
    conn.execute("INSERT INTO tracks (title) VALUES ('keep me')")
    db.migrate(conn)
    assert db.current_version(conn) == db.SCHEMA_VERSION
    row = conn.execute("SELECT title, bpm, musical_key FROM tracks").fetchone()
    assert tuple(row) == ("keep me", None, None)


def test_migration_removes_the_genre_rack(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    with monkeypatch.context() as m:  # a library with genres, as v12 left it
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:12])
        m.setattr(db, "SCHEMA_VERSION", 12)
        db.migrate(conn)
    conn.execute("INSERT INTO genres (id, name, norm) VALUES (1, 'House', 'house')")
    conn.execute("INSERT INTO tracks (id, title, rekordbox_genre) VALUES (1, 'song', 'House')")
    conn.execute("INSERT INTO track_genres (track_id, genre_id) VALUES (1, 1)")
    conn.execute("INSERT INTO crates (id, name, kind, position, genre_id) VALUES (1, 'House', 'crate', 0, 1), (2, 'Mine', 'crate', 1, NULL)")
    conn.execute("INSERT INTO crate_tracks (crate_id, track_id, position) VALUES (1, 1, 0), (2, 1, 0)")
    db.set_setting(conn, "genre_lookup_on", "0")
    db.migrate(conn)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not tables & {"genres", "track_genres", "genre_aliases", "genre_ignored", "genre_suggest", "mb_artist_genres"}
    assert [r[0] for r in conn.execute("SELECT name FROM crates")] == ["Mine"]       # the genre crate is gone, the song stays
    assert conn.execute("SELECT title FROM tracks").fetchone()[0] == "song"
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tracks)")} | {r[1] for r in conn.execute("PRAGMA table_info(crates)")}
    assert not cols & {"rekordbox_genre", "file_genre", "genre_id"}
    assert db.get_setting(conn, "genre_lookup_on") is None


# ------------------------------------------------------------ export

def build(lib):
    conn = lib.conn()
    try:
        data, summary = rekordbox.build_export(lib, conn)
    finally:
        conn.close()
    return ET.fromstring(data), summary


def test_export_structure(client, lib):
    a = add_song(lib, "Alpha", notes="loop me", artists="X")
    b = add_song(lib, "Bravo & Co #1", rel="sub dir/Bravo & Co #1.mp3")
    c = add_song(lib, "Charlie")
    pending = add_song(lib, "Pending", status="none")
    removed = add_song(lib, "Removed")
    conn = lib.conn()
    conn.execute("UPDATE tracks SET bpm = 120, musical_key = '8A' WHERE id = ?", (a,))
    folder = client.post("/api/crates", json={"name": "House", "kind": "folder"}).json()["id"]
    warm = client.post("/api/crates", json={"name": "Warmup", "parent_id": folder}).json()["id"]
    peak = client.post("/api/crates", json={"name": "Peak"}).json()["id"]
    client.post(f"/api/crates/{warm}/tracks", json={"ids": [b, a, pending]})
    client.post(f"/api/crates/{peak}/tracks", json={"ids": [c, removed]})
    conn.execute("UPDATE crate_tracks SET removed_from_source = 1 WHERE track_id = ?", (removed,))
    sid = client.post("/api/sets", json={"name": "Friday"}).json()["id"]
    client.put(f"/api/sets/{sid}/board", json={"nodes": [
        {"id": -1, "kind": "song", "track_id": c, "x": 0}, {"id": -2, "kind": "text", "text": "mic", "x": 300},
        {"id": -3, "kind": "song", "track_id": a, "x": 600}, {"id": -4, "kind": "song", "track_id": b, "x": 600, "y": 300},
    ], "edges": [{"from_node": -1, "to_node": -2, "main": True}, {"from_node": -2, "to_node": -3, "main": True},
                 {"from_node": -2, "to_node": -4}]})

    root, summary = build(lib)
    assert summary == {"playlists": 3, "songs": 4, "skipped": 1}  # Pending has no file yet
    tracks = {t.get("Name"): t for t in root.find("COLLECTION")}
    assert set(tracks) == {"Alpha", "Bravo & Co #1", "Charlie", "Removed"}
    assert tracks["Alpha"].get("Kind") == "MP3 File" and "Comments" not in tracks["Alpha"].attrib
    for t in tracks.values():  # never BPM, key, grids or cues
        assert not ({"AverageBpm", "Tonality"} & set(t.attrib))
    assert root.find(".//TEMPO") is None and root.find(".//POSITION_MARK") is None
    assert rekordbox.location_to_path(tracks["Bravo & Co #1"].get("Location")) == str(lib.library / "sub dir/Bravo & Co #1.mp3")
    name = {t.get("TrackID"): t.get("Name") for t in tracks.values()}

    top = root.find("PLAYLISTS/NODE/NODE")
    assert top.get("Name") == f"DJ Crate · {lib.library.name}"   # each library gets its own folder in Rekordbox
    crates, sets = list(top)
    house, peak_n = list(crates)
    assert house.get("Type") == "0" and house[0].get("Name") == "Warmup"
    assert [name[t.get("Key")] for t in house[0]] == ["Bravo & Co #1", "Alpha"]  # crate order, Pending left out
    assert [name[t.get("Key")] for t in peak_n] == ["Charlie"]
    assert [name[t.get("Key")] for t in sets[0]] == ["Charlie", "Alpha"]  # main path only, no text, no branch


def test_write_export_only_when_changed(client, lib):
    add_song(lib, "Alpha")
    conn = lib.conn()
    s = rekordbox.write_export(lib, conn)
    p = rekordbox.export_path(lib)
    assert p.exists() and s["songs"] == 1 and s["error"] is None
    os.utime(p, (1_000_000, 1_000_000))
    rekordbox.write_export(lib, conn)
    assert p.stat().st_mtime == 1_000_000  # unchanged: not rewritten
    client.post("/api/crates", json={"name": "New"})
    rekordbox.write_export(lib, conn)
    assert p.stat().st_mtime != 1_000_000


def test_export_toggle_api_and_watcher(client, lib):
    add_song(lib, "Alpha")
    p = rekordbox.export_path(lib)
    assert not p.exists()
    r = client.put("/api/rekordbox/export", json={"on": True}).json()["export"]
    assert r["on"] and r["songs"] == 1 and p.exists()
    p.unlink()
    rekordbox.check_once(lib)  # watcher restores it
    assert p.exists()
    assert client.put("/api/rekordbox/export", json={"on": False}).json()["export"]["on"] is False
    p.unlink()
    rekordbox.check_once(lib)
    assert not p.exists()


def test_pick_endpoint_uses_finder_picker(client, monkeypatch):
    from djcrate import tools
    seen = {}
    monkeypatch.setattr(tools, "pick_path", lambda kind, ext: seen.update(kind=kind, ext=ext) or "/x/rb.xml")
    assert client.post("/api/pick", json={"kind": "file", "extensions": ["xml", "a;b"]}).json() == {"path": "/x/rb.xml"}
    assert seen == {"kind": "file", "ext": ("xml",)}


# ---------------------------------------------------------------- My Tags (read-only, from Comments)

def test_parse_mytags():
    assert rekordbox.parse_mytags("/* Hype / Vocal */ great opener") == ["Hype", "Vocal"]
    assert rekordbox.parse_mytags("/*Hype/Vocal*/") == ["Hype", "Vocal"]
    assert rekordbox.parse_mytags("note before /* Peak  Time */") == ["Peak Time"]
    assert rekordbox.parse_mytags("/* A / B */ and /* b / C */") == ["A", "B", "C"]
    assert rekordbox.parse_mytags("/* A /  / A */") == ["A"]
    for none in (None, "", "just a comment", "/* */"):
        assert rekordbox.parse_mytags(none) == []


def write_tag_xml(path, tracks):
    """tracks: [(location, comments or None)]"""
    from xml.sax.saxutils import quoteattr
    body = "".join(
        f'<TRACK TrackID="{i}" Name="n" Location="{rekordbox.path_to_location(loc)}"'
        + (f" Comments={quoteattr(c)}" if c is not None else "") + "/>"
        for i, (loc, c) in enumerate(tracks, 1))
    Path(path).write_text(f'<?xml version="1.0"?><DJ_PLAYLISTS><COLLECTION>{body}</COLLECTION></DJ_PLAYLISTS>', encoding="utf-8")


def tags_of(lib, tid):
    conn = lib.conn()
    try:
        return conn.execute("SELECT rekordbox_mytags FROM tracks WHERE id = ?", (tid,)).fetchone()[0]
    finally:
        conn.close()


def test_import_mytags_and_clear_on_reimport(lib, tmp_path):
    a = add_song(lib, "Tagged")
    b = add_song(lib, "Plain")
    c = add_song(lib, "Not In Xml")
    xml = tmp_path / "rb.xml"
    write_tag_xml(xml, [(lib.library / "Tagged.mp3", "/* Hype / Vocal */ opener"), (lib.library / "Plain.mp3", None)])
    s = rekordbox.import_xml(lib.conn(), xml)
    assert s["mytags"] == 1
    assert json.loads(tags_of(lib, a)) == ["Hype", "Vocal"]
    assert json.loads(tags_of(lib, b)) == []
    assert tags_of(lib, c) is None
    write_tag_xml(xml, [(lib.library / "Tagged.mp3", "opener")])  # tags removed in Rekordbox
    rekordbox.import_xml(lib.conn(), xml)
    assert json.loads(tags_of(lib, a)) == []


def test_mytags_api_filter_search_and_list(client, lib, tmp_path):
    a = add_song(lib, "One")
    b = add_song(lib, "Two")
    add_song(lib, "Three")
    xml = tmp_path / "rb.xml"
    write_tag_xml(xml, [(lib.library / "One.mp3", "/* Hype / Vocal */"), (lib.library / "Two.mp3", "/* Hyped / vocal */")])
    client.put("/api/rekordbox/xml", json={"path": str(xml)})
    ids = lambda r: {t["id"] for t in r.json()["tracks"]}
    assert ids(client.get("/api/tracks?mytag=hype")) == {a}          # exact, any case: not "Hyped"
    assert ids(client.get("/api/tracks?mytag=Vocal")) == {a, b}
    assert ids(client.get("/api/tracks?q=hyped")) == {b}             # search finds tags too
    one = next(t for t in client.get("/api/tracks").json()["tracks"] if t["id"] == a)
    assert one["mytags"] == ["Hype", "Vocal"] and "rekordbox_mytags" not in one
    tags = client.get("/api/mytags").json()["tags"]
    assert [(t["name"].lower(), t["songs"]) for t in tags] == [("hype", 1), ("hyped", 1), ("vocal", 2)]
    assert client.get("/api/status").json()["rekordbox"]["mytags"] == 2


def test_export_never_sends_comments_or_mytags(lib, tmp_path):
    a = add_song(lib, "Song", notes="my note")
    conn = lib.conn()
    conn.execute("UPDATE tracks SET rekordbox_mytags = ? WHERE id = ?", (json.dumps(["Hype"]), a))
    data, _ = rekordbox.build_export(lib, conn)
    root = ET.fromstring(data)
    for el in root.iter("TRACK"):
        assert "Comments" not in el.attrib
    assert b"Hype" not in data


def test_migration_from_source_clears_wrong_removed_flags_on_hand_added_songs(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "x.db")
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:9])
        m.setattr(db, "SCHEMA_VERSION", 9)
        db.migrate(conn)
    conn.execute("INSERT INTO crates (id, name, kind, spotify_playlist_id) VALUES (1, 'Mix #1', 'spotify', 'p')")
    conn.execute("INSERT INTO tracks (id, title, spotify_id) VALUES (1, 'gone from Spotify', 'sp1'), (2, 'from YouTube', NULL)")
    conn.execute("INSERT INTO crate_tracks (crate_id, track_id, removed_from_source) VALUES (1, 1, 1), (1, 2, 1)")
    db.migrate(conn)
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT track_id, removed_from_source, from_source FROM crate_tracks")}
    assert rows == {1: (1, 1), 2: (0, 0)}
    # The hand-added song had been sent to the Trash because of the wrong flag: it comes back. The other stays.
    trashed = {r[0] for r in conn.execute("SELECT id FROM tracks WHERE trashed_at IS NOT NULL")}
    assert trashed == {1}


def test_library_from_mains_v10_upgrades_cleanly(tmp_path, monkeypatch):
    """main had from_source as its v10; a library at that version still gets every migration here."""
    conn = db.connect(tmp_path / "x.db")
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:9])
        m.setattr(db, "SCHEMA_VERSION", 9)
        db.migrate(conn)
    for stmt in ("ALTER TABLE crate_tracks ADD COLUMN from_source INTEGER NOT NULL DEFAULT 0",
                 "DELETE FROM schema_version", "INSERT INTO schema_version (version) VALUES (10)"):
        conn.execute(stmt)
    db.migrate(conn)
    assert db.current_version(conn) == db.SCHEMA_VERSION
    assert {"clean_url", "rekordbox_mytags", "trashed_at", "hidden_at"} <= db._columns(conn, "tracks")
    assert "from_source" in db._columns(conn, "crate_tracks") and "url" in db._columns(conn, "jobs")


def test_export_update_now(client, lib):
    from djcrate import rekordbox
    r = client.post("/api/rekordbox/export/now")                               # Export now works with the switch off…
    assert r.status_code == 200 and rekordbox.export_path(lib).exists()
    assert r.json()["export"]["on"] is False                                    # …and doesn't turn it on
    client.put("/api/rekordbox/export", json={"on": True})
    rekordbox.export_path(lib).unlink(missing_ok=True)
    r = client.post("/api/rekordbox/export/now")
    assert r.status_code == 200 and rekordbox.export_path(lib).exists() and r.json()["export"]["at"]
    assert r.json()["changed"] is True
    assert client.post("/api/rekordbox/export/now").json()["changed"] is False     # nothing new: says so


def test_export_drops_characters_xml_cant_hold(client, lib):
    a = add_song(lib, "Bad\x0bTitle", rel="Bad Title.mp3", artists="A\x01B")
    crate = client.post("/api/crates", json={"name": "Peak\x1f"}).json()["id"]
    client.post(f"/api/crates/{crate}/tracks", json={"ids": [a]})
    root, _ = build(lib)   # parses: one stray character no longer breaks the whole file
    t = root.find("COLLECTION/TRACK")
    assert (t.get("Name"), t.get("Artist")) == ("BadTitle", "AB")
    assert any(n.get("Name") == "Peak" for n in root.iter("NODE"))


def test_import_doesnt_take_values_from_an_unrelated_file_with_the_same_name(lib, tmp_path):
    a = add_song(lib, "Song")                    # at the library's top level
    b = add_song(lib, "Deep", rel="Sub/Deep.mp3")
    xml = tmp_path / "rb.xml"
    write_xml(xml, [("/Users/x/Downloads/Song.mp3", "128", "Am"),        # same name, someone else's file
                    ("/A/Sub/Deep.mp3", "100", "Am"), ("/B/Sub/Deep.mp3", "90", "Am")])   # two fit: ambiguous
    rekordbox.import_xml(lib.conn(), xml)
    assert row(lib, a)["bpm"] is None and row(lib, b)["bpm"] is None
    write_xml(xml, [(f"/Old/{lib.library.name}/Song.mp3", "128", "Am")])  # the library itself, moved
    rekordbox.import_xml(lib.conn(), xml)
    assert row(lib, a)["bpm"] == 128


# ---------------------------------------------------------------- Export → Rekordbox → Copy the songs to a folder

def copy_for_rekordbox(lib, dest):
    from djcrate import library
    conn = lib.conn()
    try:
        plan, where = rekordbox.folder_copy_plan(lib, conn)
        out = library.export_folder(plan, dest, replace_changed=True)
        out["rekordbox"] = rekordbox.write_folder_export(lib, conn, dest, where)
    finally:
        conn.close()
    return out, ET.parse(dest / rekordbox.EXPORT_NAME).getroot()


def test_copy_folder_xml_points_at_the_copies(client, lib, tmp_path):
    a = add_song(lib, "R&B #1 été", rel="sub/R&B #1 été.mp3")
    b = add_song(lib, "Plain")
    gone = add_song(lib, "Gone")
    (lib.library / "Gone.mp3").unlink()                       # missing file: left out
    trashed = add_song(lib, "Trashed")
    conn = lib.conn()
    conn.execute("UPDATE tracks SET trashed_at = datetime('now') WHERE id = ?", (trashed,))
    conn.close()
    crate = client.post("/api/crates", json={"name": "Peak"}).json()["id"]
    client.post(f"/api/crates/{crate}/tracks", json={"ids": [a, b, gone]})
    dest = tmp_path / "usb"
    dest.mkdir()
    out, root = copy_for_rekordbox(lib, dest)
    locations = [rekordbox.location_to_path(t.get("Location")) for t in root.find("COLLECTION")]
    assert len(locations) == 2 and all(Path(p).is_file() and str(dest) in p for p in locations)   # every one inside the folder
    assert {Path(p).name for p in locations} == {"R&B #1 été - Artist.mp3", "Plain - Artist.mp3"}  # odd names survive
    names = {t.get("Name") for t in root.find("COLLECTION")}
    assert "Trashed" not in names and "Gone" not in names
    top = root.find("PLAYLISTS/NODE/NODE")
    assert top.get("Name") == f"DJ Crate · {lib.library.name}"                    # same playlists as the normal export
    normal, _ = build(lib)
    assert [n.get("Name") for n in top.iter("NODE")] == [n.get("Name") for n in normal.find("PLAYLISTS/NODE/NODE").iter("NODE")]
    rekordbox.write_export(lib, lib.conn())                                         # the Rekordbox file still points at the library
    own = ET.parse(rekordbox.export_path(lib)).getroot()
    assert all(str(lib.library) in rekordbox.location_to_path(t.get("Location")) for t in own.find("COLLECTION"))


def test_copy_folder_again_copies_only_what_changed(lib, tmp_path):
    import os
    add_song(lib, "One")
    add_song(lib, "Two")
    dest = tmp_path / "usb"
    dest.mkdir()
    first, _ = copy_for_rekordbox(lib, dest)
    assert first["copied"] == 2
    again, _ = copy_for_rekordbox(lib, dest)
    assert (again["copied"], again["already_there"]) == (0, 2)
    src = lib.library / "One.mp3"
    src.write_bytes(b"new version!")                                               # the song changed
    os.utime(src, (src.stat().st_atime, src.stat().st_mtime + 5))
    third, _ = copy_for_rekordbox(lib, dest)
    assert third["copied"] == 1 and (dest / "Music" / "One - Artist.mp3").read_bytes() == b"new version!"
    assert not list((dest / "Music").glob("* (2).mp3"))                             # updated in place, not a second copy


def test_copy_folder_route_refuses_the_library_itself(client, lib):
    r = client.post("/api/export/rekordbox_folder", json={"dest": str(lib.library)})
    assert r.status_code == 400 and r.json()["error"]["code"] == "inside_library"


def test_copy_folder_never_touches_your_own_files(client, lib, tmp_path):
    import time
    add_song(lib, "One")
    home = tmp_path / "home"
    (home / "Music").mkdir(parents=True)
    mine = home / "Music" / "One - Artist.mp3"
    mine.write_bytes(b"my own file, not DJ Crate's")
    client.post("/api/export/rekordbox_folder", json={"dest": str(home)})
    for _ in range(100):
        if not client.get("/api/status").json()["export"].get("running"):
            break
        time.sleep(0.05)
    assert mine.read_bytes() == b"my own file, not DJ Crate's"                     # untouched
    own = home / rekordbox.COPY_FOLDER
    assert (own / "Music" / "One - Artist.mp3").is_file() and (own / rekordbox.EXPORT_NAME).is_file()


def test_two_songs_on_one_file_get_one_copy(lib, tmp_path):
    a = add_song(lib, "One")
    b = add_song(lib, "Two", rel="One.mp3")                                          # the same file
    conn = lib.conn()
    plan, where = rekordbox.folder_copy_plan(lib, conn)
    assert len(plan) == 1 and where[a] == where[b]


def test_one_file_holds_every_library(client, lib, tmp_path, monkeypatch):
    from djcrate import config, libraries
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")    # just these libraries in the list
    monkeypatch.setattr(config, "APP_SUPPORT_DIR", tmp_path)
    first = lib.library
    libraries.remember(first)
    add_song(lib, "Mine")
    shared = add_song(lib, "Shared")
    lib.release_lock()
    second = tmp_path / "Sam"
    second.mkdir()
    lib.open(second)                                                   # a second library with its own song and crate
    b = add_song(lib, "Theirs")
    conn = lib.conn()
    db.set_setting(conn, "library_name", "Sam")
    with db.tx(conn):
        cid = conn.execute("INSERT INTO crates (name, kind) VALUES ('Peak', 'crate')").lastrowid
        db.add_to_crate(conn, cid, [b])
        conn.execute("INSERT INTO tracks (title, artists, file_rel_path, download_status) VALUES ('Shared', 'Artist', ?, 'done')",
                     (str(first / "Shared.mp3"),))                      # the same file as in the first library
    conn.close()
    gone = tmp_path / "Unplugged"
    (gone / ".djcrate").mkdir(parents=True)
    (gone / ".djcrate" / "djcrate.db").write_bytes(b"not a database")
    libraries.remember(gone)
    lib.release_lock()
    lib.open(first)
    r = client.post("/api/rekordbox/export/now").json()
    combined = r["export"]["combined"]
    assert combined["path"] == str(config.LIBRARIES_DIR / rekordbox.EXPORT_NAME) and combined["left_out"] == ["Unplugged"]
    root = ET.parse(combined["path"]).getroot()
    tracks = root.find("COLLECTION")
    ids = [t.get("TrackID") for t in tracks]
    assert len(ids) == len(set(ids)) == 3                              # unique across libraries; the shared file once
    assert sorted(t.get("Name") for t in tracks) == ["Mine", "Shared", "Theirs"]
    folders = [n.get("Name") for n in root.find("PLAYLISTS/NODE")]
    assert folders == [f"DJ Crate · {first.name}", "DJ Crate · Sam"]
    sam_peak = next(n for n in root.iter("NODE") if n.get("Name") == "Peak")
    key = sam_peak.find("TRACK").get("Key")
    assert next(t for t in tracks if t.get("TrackID") == key).get("Name") == "Theirs"   # playlists point at the right songs
    assert shared


def test_a_library_this_version_hasnt_opened_yet_still_goes_in_the_combined_file(lib, tmp_path, monkeypatch):
    import sqlite3
    from djcrate import config, libraries
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(config, "APP_SUPPORT_DIR", tmp_path)
    first = lib.library
    libraries.remember(first)
    lib.release_lock()
    old = tmp_path / "dani_library"
    old.mkdir()
    lib.open(old)
    add_song(lib, "Dani's song")
    lib.release_lock()
    c = sqlite3.connect(old / ".djcrate" / "djcrate.db")
    c.execute("ALTER TABLE crates DROP COLUMN hidden_at")                     # as made by an older DJ Crate
    c.execute("ALTER TABLE tracks DROP COLUMN hidden_by_crate")
    c.commit()
    c.close()
    lib.open(first)
    out = rekordbox.write_combined(lib, rekordbox.build_export(lib, lib.conn())[0])
    assert out["left_out"] == [] and out["libraries"] == 2



def test_only_the_combined_file_is_written(lib):
    add_song(lib, "Alpha")
    old = lib.library / rekordbox.OLD_EXPORT_NAME
    old.write_text("an old copy from before")                                          # what earlier versions left in the library
    old_combined = rekordbox.combined_path().with_name(rekordbox.OLD_EXPORT_NAME)
    old_combined.parent.mkdir(parents=True, exist_ok=True)
    old_combined.write_text("the old combined name")
    rekordbox.write_export(lib, lib.conn())
    assert rekordbox.combined_path().name == "dj_crate.xml" and not old_combined.exists()
    assert not old.exists() and rekordbox.export_path(lib) == rekordbox.combined_path() and rekordbox.combined_path().exists()


def test_libraries_can_be_left_out_of_the_file(client, lib, tmp_path):
    add_song(lib, "Mine")
    first = lib.library
    lib.release_lock()
    test1 = tmp_path / "test-1"
    test1.mkdir()
    lib.open(test1)
    add_song(lib, "Testing")
    lib.release_lock()
    lib.open(first)
    libs = client.get("/api/rekordbox/libraries").json()["libraries"]
    assert all(l["included"] for l in libs) and len(libs) == 2                     # all in, by default
    client.put("/api/rekordbox/libraries", json={"path": str(test1), "included": False})
    names = lambda: {t.get("Name") for t in ET.parse(rekordbox.combined_path()).getroot().find("COLLECTION")}
    assert names() == {"Mine"}                                                     # the file follows straight away
    client.put("/api/rekordbox/libraries", json={"path": str(test1), "included": True})
    assert names() == {"Mine", "Testing"}
