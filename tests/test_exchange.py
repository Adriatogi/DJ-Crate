"""DJ Crate files (.djcrate): export (step 3). Import tests come with step 4."""

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from djcrate import artists, cutting, db, exchange


def song(lib, conn, title, artist="DJ", file=True, **extra):
    rel = f"{title} - {artist}.mp3"
    if file:
        (lib.library / rel).write_bytes(f"audio of {title}".encode() * 50)
    cols = {"title": title, "artists": artist, "file_rel_path": rel if file else None, "norm_key": db.norm_key(title, artist),
            "download_status": "done" if file else "none", "audio_format": "mp3 320" if file else None, **extra}
    cur = conn.execute(f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(cols.values()))
    return cur.lastrowid


@pytest.fixture
def stocked(lib):
    """A small library: a folder with a crate, another crate, a set, a mix, a sample, an artist in a scene."""
    conn = lib.conn()
    with db.tx(conn):
        a = song(lib, conn, "Alpha", spotify_id="sp1", isrc="USAAA", source_url="https://youtu.be/aaaaaaaaaaa", notes="loop the intro")
        b = song(lib, conn, "Bravo", notes="")
        c = song(lib, conn, "Charlie", file=False)
        lone = song(lib, conn, "Lonely")
        folder = conn.execute("INSERT INTO crates (name, kind) VALUES ('House', 'folder')").lastrowid
        warm = conn.execute("INSERT INTO crates (name, kind, parent_id) VALUES ('Warmup', 'crate', ?)", (folder,)).lastrowid
        peak = conn.execute("INSERT INTO crates (name, kind) VALUES ('Peak', 'crate')").lastrowid
        db.add_to_crate(conn, warm, [b, a])
        db.add_to_crate(conn, peak, [c])
        sid = conn.execute("INSERT INTO sets (name, notes) VALUES ('Friday', 'start slow')").lastrowid
        n1 = conn.execute("INSERT INTO set_nodes (set_id, kind, track_id) VALUES (?, 'song', ?)", (sid, a)).lastrowid
        n2 = conn.execute("INSERT INTO set_nodes (set_id, kind, track_id) VALUES (?, 'song', ?)", (sid, lone)).lastrowid
        conn.execute("INSERT INTO set_edges (set_id, from_node, to_node, main) VALUES (?, ?, ?, 1)", (sid, n1, n2))
        db.set_setting(conn, "spotify_client_id", "SECRET-CLIENT-ID")
        db.set_setting(conn, "cookies_browser", "chrome")
    cutting.create_mix(conn, [a], [b], "loop 8, reverb")
    cutting.create_mix(conn, [a], [c], "between a and c")
    cutting.add_sample(conn, a, b, "the drums")
    with db.tx(conn):
        artist = conn.execute("INSERT INTO artists (name, norm_name) VALUES ('DJ', 'dj')").lastrowid
        conn.execute("INSERT INTO artist_ids (artist_id, platform, external_id) VALUES (?, 'spotify', 'art1')", (artist,))
        for t in (a, b, c, lone):
            conn.execute("INSERT INTO track_artists (track_id, artist_id) VALUES (?, ?)", (t, artist))
        sc = artists.create_scene(conn, "Bay Area")
        artists.set_scene_artist(conn, sc, artist, True)
    return {"conn": conn, "a": a, "b": b, "c": c, "lone": lone, "folder": folder, "warm": warm, "peak": peak, "set": sid}


def export(lib, conn, tmp_path, **kw):
    dest = tmp_path / "out.djcrate"
    res = exchange.export_djcrate(lib, conn, dest, **kw)
    zf = zipfile.ZipFile(dest)
    return res, json.loads(zf.read("manifest.json")), json.loads(zf.read("library.json")), zf


def test_manifest_and_whole_library(lib, stocked, tmp_path):
    conn = stocked["conn"]
    res, man, data, zf = export(lib, conn, tmp_path)
    assert (man["format"], man["format_version"]) == ("djcrate", exchange.FORMAT_VERSION) and man["app_version"]
    assert man["source"]["name"] == lib.library.name and man["everything"] is True
    assert man["includes"] == {**{k: True for k in exchange.INCLUDES}, "hidden": False, "music": True}
    assert {s["title"] for s in data["songs"]} == {"Alpha", "Bravo", "Charlie", "Lonely"}
    warm = next(c for c in data["crates"] if c["name"] == "Warmup")
    house = next(c for c in data["crates"] if c["name"] == "House")
    assert warm["parent"] == house["uid"] and len(warm["songs"]) == 2               # tree and order kept
    by_uid = {s["uid"]: s["title"] for s in data["songs"]}
    assert [by_uid[u] for u in warm["songs"]] == ["Bravo", "Alpha"]
    assert {m["note"] for m in data["mixes"]} == {"loop 8, reverb", "between a and c"}
    assert data["samples"][0]["text"] == "the drums"
    friday = data["sets"][0]
    assert friday["name"] == "Friday" and friday["edges"] == [{"from": 0, "to": 1, "main": True}]
    assert data["artists"][0]["ids"] == [{"platform": "spotify", "external_id": "art1", "url": None}]
    assert data["scenes"] == [{"name": "Bay Area", "artists": ["DJ"], "artist_refs": [0]}]
    assert man["counts"]["songs"] == 4 and man["counts"]["music_files"] == 3


def test_music_files_with_size_and_fingerprint(lib, stocked, tmp_path):
    conn = stocked["conn"]
    _, _, data, zf = export(lib, conn, tmp_path)
    alpha = next(s for s in data["songs"] if s["title"] == "Alpha")
    blob = zf.read(f"music/{alpha['uid']}.mp3")
    src = (lib.library / "Alpha - DJ.mp3").read_bytes()
    assert blob == src and alpha["file"]["size"] == len(src) and alpha["file"]["sha1"] == hashlib.sha1(src).hexdigest()
    assert "file" not in next(s for s in data["songs"] if s["title"] == "Charlie")    # no file: no music entry
    size = exchange.music_size(lib, conn)
    assert size["bytes"] == sum(p.stat().st_size for p in lib.library.glob("*.mp3")) and size["files"] == 3


def test_music_off_and_a_missing_file(lib, stocked, tmp_path):
    conn = stocked["conn"]
    (lib.library / "Bravo - DJ.mp3").unlink()
    res, man, data, zf = export(lib, conn, tmp_path, music=False)
    assert not [n for n in zf.namelist() if n.startswith("music/")] and man["includes"]["music"] is False
    assert res["missing"] == ["Bravo"]                                                # listed, not fatal


def test_never_included(lib, stocked, tmp_path):
    conn = stocked["conn"]
    lib_id = db.get_setting(conn, "library_id")
    dest = tmp_path / "x.djcrate"
    exchange.export_djcrate(lib, conn, dest)
    everything = b"".join(zipfile.ZipFile(dest).read(n) for n in zipfile.ZipFile(dest).namelist())
    for secret in (b"SECRET-CLIENT-ID", b"chrome", lib_id.encode()):
        assert secret not in everything
    assert exchange.source_id(lib_id) in everything.decode("utf-8", "ignore")       # only the one-way hash


@pytest.mark.parametrize("off,check", [
    ("links", lambda d: all("source_url" not in s for s in d["songs"])),
    ("notes", lambda d: all("notes" not in s for s in d["songs"]) and d["sets"][0]["notes"] == ""),
    ("mixes", lambda d: "mixes" not in d),
    ("samples", lambda d: "samples" not in d),
    ("sets", lambda d: "sets" not in d),
    ("artists", lambda d: "artists" not in d and "scenes" not in d),
])
def test_each_tick_off_leaves_it_out(lib, stocked, tmp_path, off, check):
    _, man, data, _ = export(lib, stocked["conn"], tmp_path, includes={off: False})
    assert man["includes"][off] is False and check(data)


def test_chosen_crates_and_sets(lib, stocked, tmp_path):
    s = stocked
    _, man, data, _ = export(lib, s["conn"], tmp_path, crate_ids=[s["folder"]], set_ids=[s["set"]])
    assert man["everything"] is False
    assert {c["name"] for c in data["crates"]} == {"House", "Warmup"}                 # the folder brings its crate
    assert {x["title"] for x in data["songs"]} == {"Alpha", "Bravo", "Lonely"}         # Lonely comes with the chosen set
    assert [m["note"] for m in data["mixes"]] == ["loop 8, reverb"]                   # a→c left out: Charlie isn't going
    assert len(data["samples"]) == 1


def test_the_migration_gives_everything_an_id(lib, stocked):
    conn = stocked["conn"]
    for table in ("tracks", "crates", "sets"):
        uids = [r[0] for r in conn.execute(f"SELECT uid FROM {table}")]
        assert all(uids) and len(set(uids)) == len(uids)                              # new rows get one, unique
    with db.tx(conn):
        conn.execute("UPDATE tracks SET uid = NULL")
        db._export_ids(conn)                                                          # running it again (or on an old library): fills in
    assert all(r[0] for r in conn.execute("SELECT uid FROM tracks"))


def test_read_refuses_newer_and_damaged_files(tmp_path):
    newer = tmp_path / "newer.djcrate"
    with zipfile.ZipFile(newer, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": "djcrate", "format_version": exchange.FORMAT_VERSION + 1}))
        zf.writestr("library.json", "{}")
    with pytest.raises(Exception) as e:
        exchange.read(newer)
    assert getattr(e.value, "code", "") == "too_new"
    junk = tmp_path / "junk.djcrate"
    junk.write_bytes(b"not a zip")
    with pytest.raises(Exception) as e:
        exchange.read(junk)
    assert getattr(e.value, "code", "") == "bad_file"


def test_export_route_runs_in_the_background(client, lib, stocked, tmp_path):
    import time
    r = client.post("/api/export/djcrate", json={"dest": str(tmp_path), "music": False}).json()
    for _ in range(100):
        job = client.get("/api/status").json()["export"]
        if not job.get("running"):
            break
        time.sleep(0.05)
    assert job["result"]["path"] == r["path"] and r["path"].endswith(".djcrate")
    assert client.post("/api/export/djcrate/size", json={"dest": str(tmp_path)}).json()["files"] == 3


# ---------------------------------------------------------------- import (step 4)

def snapshot(conn):
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() and
            [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]
            for t in ("tracks", "crates", "crate_tracks", "sets", "set_nodes", "set_edges", "mixes", "mix_songs", "samples",
                      "artists", "track_artists", "scenes", "scene_artists", "import_links")}


def other_library(lib, tmp_path, name="Club Laptop"):
    """Switch to a second, empty library (the one that opens the file)."""
    folder = tmp_path / name
    folder.mkdir()
    lib.release_lock()
    lib.open(folder)
    conn = lib.conn()
    db.set_setting(conn, "library_name", name)
    return conn


def make_file(lib, stocked, tmp_path, **kw):
    path = tmp_path / "shared.djcrate"
    exchange.export_djcrate(lib, stocked["conn"], path, **kw)
    return path


def titles(conn):
    return sorted(r[0] for r in conn.execute("SELECT title FROM tracks"))


def test_round_trip_into_an_empty_library(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path)
    conn = other_library(lib, tmp_path)
    res = exchange.apply_import(lib, conn, path)
    assert res["songs_added"] == 4 and titles(conn) == ["Alpha", "Bravo", "Charlie", "Lonely"]
    alpha = conn.execute("SELECT * FROM tracks WHERE title = 'Alpha'").fetchone()
    assert (alpha["spotify_id"], alpha["isrc"], alpha["notes"], alpha["source_url"]) == ("sp1", "USAAA", "loop the intro", "https://youtu.be/aaaaaaaaaaa")
    assert (lib.library / alpha["file_rel_path"]).is_file() and alpha["download_status"] == "done"
    warm = conn.execute("SELECT * FROM crates WHERE name = 'Warmup'").fetchone()
    house = conn.execute("SELECT * FROM crates WHERE name = 'House'").fetchone()
    assert warm["parent_id"] == house["id"] and house["kind"] == "folder"
    order = [r[0] for r in conn.execute("SELECT t.title FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id WHERE ct.crate_id = ? ORDER BY ct.position", (warm["id"],))]
    assert order == ["Bravo", "Alpha"]
    assert sorted(r[0] for r in conn.execute("SELECT note FROM mixes")) == ["between a and c", "loop 8, reverb"]
    assert conn.execute("SELECT text FROM samples").fetchone()[0] == "the drums"
    friday = conn.execute("SELECT * FROM sets WHERE name = 'Friday'").fetchone()
    assert conn.execute("SELECT count(*) FROM set_edges WHERE set_id = ? AND main = 1", (friday["id"],)).fetchone()[0] == 1
    assert conn.execute("SELECT external_id FROM artist_ids").fetchone()[0] == "art1"
    assert conn.execute("SELECT count(*) FROM scene_artists").fetchone()[0] == 1


def test_matching_is_a_fallback_chain(lib, stocked, tmp_path):
    with db.tx(stocked["conn"]):
        stocked["conn"].execute("UPDATE tracks SET spotify_id = 'sp2' WHERE id = ?", (stocked["b"],))
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        song(lib, conn, "ALPHA!", file=False, spotify_id="sp1")              # same Spotify song, another name: matched
        song(lib, conn, "Bravo", file=False, spotify_id="other-version")    # same name, a different Spotify ID: not
    plan = exchange.plan_import(lib, conn, path)
    assert plan["matched_songs"] == 1 and plan["new"]["songs"] == 3
    exchange.apply_import(lib, conn, path)
    assert titles(conn) == ["ALPHA!", "Bravo", "Bravo", "Charlie", "Lonely"]


def test_names_match_when_theres_no_id_to_compare(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        song(lib, conn, "BRAVO", artist="dj", file=False)                    # no IDs on either side: capitals don't matter
    assert exchange.plan_import(lib, conn, path)["matched_songs"] == 1


def test_the_review_changes_nothing(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path)
    conn = other_library(lib, tmp_path)
    exchange.apply_import(lib, conn, path)
    before = snapshot(conn)
    plan = exchange.plan_import(lib, conn, path)
    assert snapshot(conn) == before
    assert {c["name"]: c["default"] for c in plan["conflicts"]["crates"]} == {"House": "merge", "Warmup": "merge", "Peak": "merge"}
    assert plan["conflicts"]["sets"][0]["default"] == "both" and plan["new"]["songs"] == 0


@pytest.mark.parametrize("choice", ["merge", "replace", "both", "skip"])
def test_crate_choices(lib, stocked, tmp_path, choice):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        mine = song(lib, conn, "Mine", file=False)
        peak = conn.execute("INSERT INTO crates (name, kind) VALUES ('Peak', 'crate')").lastrowid
        db.add_to_crate(conn, peak, [mine])
    peak_uid = next(c["uid"] for c in json.loads(zipfile.ZipFile(path).read("library.json"))["crates"] if c["name"] == "Peak")
    exchange.apply_import(lib, conn, path, {"crates": {peak_uid: choice}})
    peaks = {r["name"]: [x[0] for x in conn.execute(
        "SELECT t.title FROM crate_tracks ct JOIN tracks t ON t.id = ct.track_id WHERE ct.crate_id = ? ORDER BY ct.position", (r["id"],))]
        for r in conn.execute("SELECT * FROM crates WHERE name LIKE 'Peak%'")}
    src = exchange.plan_import(lib, conn, path)["source"]["name"]
    assert peaks == {"merge": {"Peak": ["Mine", "Charlie"]}, "replace": {"Peak": ["Charlie"]},
                     "both": {"Peak": ["Mine"], f"Peak ({src})": ["Charlie"]}, "skip": {"Peak": ["Mine"]}}[choice]
    assert "Mine" in titles(conn)                                             # replace: songs only leave the crate


def test_keep_both_names_count_up(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    src = json.loads(zipfile.ZipFile(path).read("manifest.json"))["source"]["name"]
    for _ in range(3):
        exchange.apply_import(lib, conn, path, {"crates_all": "both", "sets_all": "both"})
    names = {r[0] for r in conn.execute("SELECT name FROM crates WHERE name LIKE 'Peak%'")}
    assert names == {"Peak", f"Peak ({src})", f"Peak ({src} 2)"}
    assert {r[0] for r in conn.execute("SELECT name FROM sets")} == {"Friday", f"Friday ({src})", f"Friday ({src} 2)"}


def test_a_spotify_crate_is_matched_by_its_playlist(lib, stocked, tmp_path):
    with db.tx(stocked["conn"]):
        stocked["conn"].execute("UPDATE crates SET kind = 'spotify', spotify_playlist_id = 'pl1' WHERE id = ?", (stocked["peak"],))
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO crates (name, kind, spotify_playlist_id) VALUES ('Renamed here', 'spotify', 'pl1')")
    plan = exchange.plan_import(lib, conn, path)
    assert [c["mine"]["name"] for c in plan["conflicts"]["crates"]] == ["Renamed here"]


@pytest.mark.parametrize("choice", ["keep", "replace", "both", "better"])
def test_song_file_choices(lib, stocked, tmp_path, monkeypatch, choice):
    from djcrate import library
    trashed = []
    monkeypatch.setattr(library, "trash", lambda p: trashed.append(Path(p).name))
    path = make_file(lib, stocked, tmp_path)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        (lib.library / "Alpha - DJ.mp3").write_bytes(b"my own rip" * 10)
        conn.execute("INSERT INTO tracks (title, artists, norm_key, spotify_id, file_rel_path, download_status, audio_format) "
                     "VALUES ('Alpha', 'DJ', 'dj|alpha', 'sp1', 'Alpha - DJ.mp3', 'done', 'mp3 192')")
    plan = exchange.plan_import(lib, conn, path)
    f = plan["conflicts"]["files"][0]
    assert f["title"] == "Alpha" and f["mine"]["format"] == "MP3 192" and f["theirs"]["format"] == "MP3 320" and f["better"] == "theirs"
    res = exchange.apply_import(lib, conn, path, {"files": {f["key"]: choice}})
    alphas = conn.execute("SELECT title, file_rel_path FROM tracks WHERE title LIKE 'Alpha%' ORDER BY id").fetchall()
    if choice == "keep":
        assert [a[1] for a in alphas] == ["Alpha - DJ.mp3"] and not res["held"]
    elif choice in ("replace", "better"):
        assert alphas[0][1] != "Alpha - DJ.mp3"
        held, original = res["held"][0]
        assert original == str(lib.library / "Alpha - DJ.mp3") and not Path(original).exists()
        assert Path(held).read_bytes() == b"my own rip" * 10                         # yours is kept aside, for Undo
        conn.close()
        exchange.undo_import(lib, res["backup"], res["added_files"], res["held"])
        assert Path(original).read_bytes() == b"my own rip" * 10                     # Undo puts it back
        conn = lib.conn()
        assert conn.execute("SELECT file_rel_path FROM tracks WHERE title = 'Alpha'").fetchone()[0] == "Alpha - DJ.mp3"
    else:
        assert [a[0] for a in alphas] == ["Alpha", f"Alpha ({plan['source']['name']})"] and not res["held"]
    assert not trashed                                                                 # nothing straight to the Trash


def test_identical_files_and_songs_without_a_file_need_no_question(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        (lib.library / "Alpha - DJ.mp3").write_bytes(b"audio of Alpha" * 50)   # the very same file
        conn.execute("INSERT INTO tracks (title, artists, spotify_id, file_rel_path, download_status) VALUES ('Alpha', 'DJ', 'sp1', 'Alpha - DJ.mp3', 'done')")
        conn.execute("INSERT INTO tracks (title, artists, norm_key) VALUES ('Bravo', 'DJ', 'dj|bravo')")                 # no file yet
    plan = exchange.plan_import(lib, conn, path)
    assert plan["conflicts"]["files"] == []
    exchange.apply_import(lib, conn, path)
    assert conn.execute("SELECT download_status FROM tracks WHERE title = 'Bravo'").fetchone()[0] == "done"


@pytest.mark.parametrize("choice,expect", [("append", "mine\n\n({src}): loop the intro"), ("mine", "mine"), ("theirs", "loop the intro")])
def test_note_choices(lib, stocked, tmp_path, choice, expect):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO tracks (title, artists, spotify_id, notes) VALUES ('Alpha', 'DJ', 'sp1', 'mine')")
    plan = exchange.plan_import(lib, conn, path)
    assert plan["conflicts"]["notes"][0]["default"] == "append"
    exchange.apply_import(lib, conn, path, {"notes": {plan["conflicts"]["notes"][0]["key"]: choice}})
    got = conn.execute("SELECT notes FROM tracks WHERE spotify_id = 'sp1'").fetchone()[0]
    assert got == expect.format(src=plan["source"]["name"])
    exchange.apply_import(lib, conn, path, {"notes_all": choice})                  # the same note twice isn't added twice
    assert conn.execute("SELECT notes FROM tracks WHERE spotify_id = 'sp1'").fetchone()[0] == got


def test_links_only_fill_and_mixes_arent_doubled(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO tracks (title, artists, spotify_id, source_url) VALUES ('Alpha', 'DJ', 'sp1', 'https://youtu.be/mineeeeeeee')")
    exchange.apply_import(lib, conn, path)
    exchange.apply_import(lib, conn, path)
    assert conn.execute("SELECT source_url FROM tracks WHERE spotify_id = 'sp1'").fetchone()[0] == "https://youtu.be/mineeeeeeee"
    assert conn.execute("SELECT count(*) FROM mixes").fetchone()[0] == 2           # imported twice, still two
    assert conn.execute("SELECT count(*) FROM samples").fetchone()[0] == 1


def test_artists_and_scenes_are_merged(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO artists (name, norm_name) VALUES ('Dj', 'dj')")
        conn.execute("INSERT INTO scenes (name, position) VALUES ('bay area', 1)")
    exchange.apply_import(lib, conn, path)
    assert conn.execute("SELECT count(*) FROM artists").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM scenes").fetchone()[0] == 1 and conn.execute("SELECT count(*) FROM scene_artists").fetchone()[0] == 1


def test_unknown_fields_and_a_missing_music_file_are_fine(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path)
    raw = tmp_path / "edited.djcrate"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(raw, "w") as out:
        data = json.loads(src.read("library.json"))
        data["future_section"] = [1, 2, 3]
        data["songs"][0]["future_field"] = "x"
        out.writestr("manifest.json", src.read("manifest.json"))
        out.writestr("library.json", json.dumps(data))
        for n in src.namelist()[3:]:                                               # drop the first music file
            if n.startswith("music/"):
                out.writestr(n, src.read(n))
    conn = other_library(lib, tmp_path)
    exchange.apply_import(lib, conn, raw)
    assert len(titles(conn)) == 4


def test_undo_and_failures_leave_nothing_behind(lib, stocked, tmp_path, monkeypatch):
    path = make_file(lib, stocked, tmp_path)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        song(lib, conn, "Mine")
    before = snapshot(conn)
    music_before = sorted(p.name for p in lib.library.glob("*.mp3"))
    res = exchange.apply_import(lib, conn, path)
    assert res["backup"] and (lib.backup_dir / res["backup"]).exists()
    conn.close()
    exchange.undo_import(lib, res["backup"], res["added_files"])
    conn = lib.conn()
    assert snapshot(conn) == before and sorted(p.name for p in lib.library.glob("*.mp3")) == music_before
    # an error halfway: nothing changes, and no copied files are left
    from djcrate import exchange as ex
    monkeypatch.setattr(ex, "_ordered_crates", lambda crates: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        ex.apply_import(lib, conn, path)
    assert snapshot(conn) == before and sorted(p.name for p in lib.library.glob("*.mp3")) == music_before


def test_a_second_import_matches_what_the_first_brought(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    exchange.apply_import(lib, conn, path)
    with db.tx(conn):
        conn.execute("UPDATE tracks SET title = 'Renamed here', norm_key = 'x' WHERE title = 'Bravo'")
        conn.execute("UPDATE crates SET name = 'Peak Time' WHERE name = 'Peak'")
    plan = exchange.plan_import(lib, conn, path)
    assert plan["new"]["songs"] == 0 and plan["new"]["crates"] == 0                 # remembered, even renamed
    assert "Peak Time" in [c["mine"]["name"] for c in plan["conflicts"]["crates"]]


def test_import_routes(client, lib, stocked, tmp_path, monkeypatch):
    from djcrate import libraries
    monkeypatch.setattr(libraries, "LIBRARIES_DIR", tmp_path / "Libraries")
    path = make_file(lib, stocked, tmp_path, music=False)
    plan = client.post("/api/import/djcrate/plan", json={"path": str(path)}).json()
    assert plan["default_target"] == "new" and plan["source"]["same_library"] is True
    r = client.post("/api/import/djcrate/apply", json={"path": str(path), "target": "new", "name": "Copy"}).json()
    assert r["target"] == "new" and r["status"]["library"]["path"].endswith("Copy") and r["songs_added"] == 4
    lib.read_only = True
    try:
        refused = client.post("/api/import/djcrate/apply", json={"path": str(path)})
        assert refused.status_code == 423                                            # read-only: no import
    finally:
        lib.read_only = False



def test_two_songs_with_one_name_in_a_file_stay_two(lib, stocked, tmp_path):
    conn = stocked["conn"]
    with db.tx(conn):
        song(lib, conn, "Same", spotify_id="spX")
        (lib.library / "Same - DJ (2).mp3").write_bytes(b"another file" * 30)
        conn.execute("INSERT INTO tracks (title, artists, norm_key, file_rel_path, download_status) VALUES ('Same', 'DJ', 'dj|same', 'Same - DJ (2).mp3', 'done')")
    path = make_file(lib, stocked, tmp_path)
    other = other_library(lib, tmp_path)
    res = exchange.apply_import(lib, other, path)
    assert sum(1 for t in titles(other) if t == "Same") == 2 and res["songs_added"] == 6


def test_a_link_to_a_deleted_crate_doesnt_catch_a_new_one(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    exchange.apply_import(lib, conn, path)
    with db.tx(conn):
        peak = conn.execute("SELECT id FROM crates WHERE name = 'Peak'").fetchone()[0]
        conn.execute("DELETE FROM crate_tracks WHERE crate_id = ?", (peak,))
        conn.execute("DELETE FROM crates WHERE id = ?", (peak,))
        conn.execute("INSERT INTO crates (id, name, kind) VALUES (?, 'My unrelated', 'crate')", (peak,))   # gets the same number
    plan = exchange.plan_import(lib, conn, path)
    assert "My unrelated" not in [c["mine"]["name"] for c in plan["conflicts"]["crates"]]


def test_crates_in_a_new_folder_are_new_in_the_review(lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    conn = other_library(lib, tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO crates (name, kind) VALUES ('Warmup', 'crate')")    # a top-level Warmup, not in a House folder
    plan = exchange.plan_import(lib, conn, path)
    assert "Warmup" not in [c["name"] for c in plan["conflicts"]["crates"]]


def test_a_new_library_gets_a_free_name_and_failure_goes_back(client, lib, stocked, tmp_path, monkeypatch):
    from djcrate import libraries
    monkeypatch.setattr(libraries, "LIBRARIES_DIR", tmp_path / "Libraries")
    path = make_file(lib, stocked, tmp_path, music=False)
    taken = tmp_path / "Libraries" / "Club"
    (taken / ".djcrate").mkdir(parents=True)                                           # a library called Club already exists
    (taken / ".djcrate" / "x").write_text("x")
    first = lib.library
    r = client.post("/api/import/djcrate/apply", json={"path": str(path), "target": "new", "name": "Club"}).json()
    assert r["name"] == "Club 2" and r["library"].endswith("Club 2")
    lib.release_lock()
    lib.open(first)
    monkeypatch.setattr(exchange, "apply_import", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        client.post("/api/import/djcrate/apply", json={"path": str(path), "target": "new", "name": "Broken"})
    assert lib.status == "ok" and lib.library == first                                 # back where you were
    assert not (tmp_path / "Libraries" / "Broken").exists()                            # and nothing half-made left


def test_the_file_can_be_read_before_any_library_is_open(client, lib, stocked, tmp_path):
    path = make_file(lib, stocked, tmp_path, music=False)
    lib.close()
    plan = client.post("/api/import/djcrate/plan", json={"path": str(path)}).json()
    assert plan["library_open"] is False and plan["default_target"] == "new" and plan["new"]["songs"] == 4


def test_a_round_trip_finds_nothing_changed(lib, stocked, tmp_path):
    first = lib.library
    path = make_file(lib, stocked, tmp_path)
    conn = other_library(lib, tmp_path)
    exchange.apply_import(lib, conn, path)
    back = tmp_path / "back.djcrate"
    exchange.export_djcrate(lib, conn, back)                                          # B → A
    conn.close()
    lib.release_lock()
    lib.open(first)
    plan = exchange.plan_import(lib, lib.conn(), back)
    assert plan["conflicts"]["files"] == [] and plan["new"]["songs"] == 0              # untouched songs aren't "different files"


def test_two_copies_here_each_find_their_own(lib, stocked, tmp_path):
    conn = stocked["conn"]
    with db.tx(conn):
        song(lib, conn, "Dup", isrc="USDUP")
        (lib.library / "Dup - DJ (2).mp3").write_bytes(b"second copy" * 40)
        conn.execute("INSERT INTO tracks (title, artists, norm_key, isrc, file_rel_path, download_status) "
                     "VALUES ('Dup', 'DJ', 'dj|dup', 'USDUP', 'Dup - DJ (2).mp3', 'done')")
    path = make_file(lib, stocked, tmp_path, music=False)
    plan = exchange.plan_import(lib, conn, path)                                        # the same library, back again
    assert plan["new"]["songs"] == 0 and plan["matched_songs"] == 6


def test_export_now_is_refused_read_only(client, lib):
    lib.read_only = True
    try:
        assert client.post("/api/rekordbox/export/now").status_code == 423
    finally:
        lib.read_only = False
