from djcrate import db, tags


def mk(client, **body):
    r = client.post("/api/tracks", json=body)
    assert r.status_code == 200, r.text
    return r.json()["track"]


def test_crates_folders_and_shared_metadata(client):
    folder = client.post("/api/crates", json={"name": "House", "kind": "folder"}).json()["id"]
    a = client.post("/api/crates", json={"name": "Warmup", "parent_id": folder}).json()["id"]
    b = client.post("/api/crates", json={"name": "Peak"}).json()["id"]
    assert client.post("/api/crates", json={"name": "X", "parent_id": a}).status_code == 400  # not into a crate
    t = mk(client, title="Strobe", artists="deadmau5", crate_id=a)
    client.post(f"/api/crates/{b}/tracks", json={"ids": [t["id"]]})
    # A change in one crate shows in the other: it's the same row.
    client.patch(f"/api/tracks/{t['id']}", json={"notes": "drop at 1:04"})
    tb = client.get(f"/api/tracks?view=crate:{b}").json()["tracks"][0]
    assert tb["notes"] == "drop at 1:04"
    # Folder view shows its crates' songs
    assert len(client.get(f"/api/tracks?view=crate:{folder}").json()["tracks"]) == 1
    side = client.get("/api/sidebar").json()
    assert side["smart"][0] == {"key": "all", "name": "All Tracks", "count": 1}
    assert side["tree"][0]["stats"] == {"total": 1, "downloaded": 0}
    # Can't move a folder into itself
    assert client.patch(f"/api/crates/{folder}", json={"move": True, "parent_id": folder}).status_code == 400
    # Deleting a crate never deletes songs
    client.delete(f"/api/crates/{b}")
    assert len(client.get("/api/tracks?view=smart:all").json()["tracks"]) == 1


def test_link_validation_and_duplicate_warning(client):
    t1 = mk(client, title="A", artists="x")
    t2 = mk(client, title="B", artists="y")
    r = client.patch(f"/api/tracks/{t1['id']}", json={"source_url": "https://evil.com/a"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_url"
    url = "https://www.youtube.com/watch?v=abc"
    assert client.patch(f"/api/tracks/{t1['id']}", json={"source_url": url}).json()["warnings"] == []
    r = client.patch(f"/api/tracks/{t2['id']}", json={"source_url": url}).json()
    assert "already used" in r["warnings"][0] and r["track"]["source_url"] == url
    smart = {s["key"]: s["count"] for s in client.get("/api/sidebar").json()["smart"]}
    assert smart["to_download"] == 2 and smart["needs_link"] == 0


def test_remove_from_crate_with_undo(client):
    c = client.post("/api/crates", json={"name": "C"}).json()["id"]
    t = mk(client, title="A", crate_id=c)
    removed = client.post(f"/api/crates/{c}/tracks/remove", json={"ids": [t["id"]]}).json()["removed"]
    assert client.get(f"/api/tracks?view=crate:{c}").json()["tracks"] == []
    client.post(f"/api/crates/{c}/tracks/restore", json={"rows": removed})
    assert len(client.get(f"/api/tracks?view=crate:{c}").json()["tracks"]) == 1


def test_check_version_flags_a_length_mismatch(client, lib, make_mp3):
    t = mk(client, title="Cut", artists="Me")
    mp3 = make_mp3(lib.library / "Cut - Me.mp3", seconds=3)
    conn = lib.conn()
    conn.execute("UPDATE tracks SET duration_ms = 20000, file_rel_path = ?, file_duration_ms = ?, download_status = 'done' WHERE id = ?",
                 (lib.rel_path(mp3), tags.duration_ms(mp3), t["id"]))
    smart = lambda: {s["key"]: s["count"] for s in client.get("/api/sidebar").json()["smart"]}
    assert smart()["check_version"] == 1
    assert client.get("/api/tracks?view=smart:check_version").json()["tracks"][0]["check_version"] is True
    assert not {"ready", "broken"} & set(smart())  # the Ready / Broken smart crates are gone


def test_metadata_edit_rewrites_tags_not_filename(client, lib, make_mp3):
    t = mk(client, title="Old", artists="Me")
    mp3 = make_mp3(lib.library / "Old - Me.mp3")
    conn = lib.conn()
    conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done' WHERE id = ?", (lib.rel_path(mp3), t["id"]))
    from mutagen.id3 import COMM, ID3
    id3 = ID3(mp3)
    id3.add(COMM(encoding=3, lang="eng", desc="", text="from Rekordbox"))  # the DJ's own comment
    id3.save(mp3, v2_version=3)
    client.patch(f"/api/tracks/{t['id']}", json={"title": "New"})
    assert mp3.exists()  # filename unchanged so Rekordbox keeps its link
    assert tags.read_tags(mp3)["title"] == "New"
    assert str(ID3(mp3).getall("COMM")[0].text[0]) == "from Rekordbox"  # comment is never touched
    client.patch(f"/api/tracks/{t['id']}", json={"notes": "big drop"})  # notes stay in DJ Crate only
    assert str(ID3(mp3).getall("COMM")[0].text[0]) == "from Rekordbox"
    assert client.get("/api/tracks?view=smart:all").json()["tracks"][0]["notes"] == "big drop"


def test_missing_files_and_relocate(client, lib, make_mp3):
    t = mk(client, title="Song", artists="A")
    mp3 = make_mp3(lib.library / "Song - A.mp3")
    conn = lib.conn()
    conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done' WHERE id = ?", (lib.rel_path(mp3), t["id"]))
    moved = lib.library / "sub" / "Song - A.mp3"
    moved.parent.mkdir()
    mp3.rename(moved)
    assert client.post("/api/library/rescan").json()["missing"] == 1
    matches = client.post("/api/library/auto_relocate/preview", json={}).json()["matches"]
    assert matches[0]["new_path"] == str(moved)
    assert db.get_track(conn, t["id"])["download_status"] == "missing"  # preview changes nothing
    client.post("/api/library/auto_relocate/apply", json={"matches": matches})
    tr = db.get_track(conn, t["id"])
    assert tr["download_status"] == "done" and tr["file_rel_path"] == "sub/Song - A.mp3"


def test_folder_import(client, lib, make_mp3, tmp_path):
    src = tmp_path / "old"
    make_mp3(src / "One - Artist.mp3")
    (src / "cover.jpg").write_bytes(b"x")
    (src / "broken.mp3").write_bytes(b"not audio")
    r = client.post("/api/library/import_folder", json={"path": str(src)}).json()
    assert r["imported"] == 1 and len(r["skipped"]) == 2
    t = client.get(f"/api/tracks?view=crate:{r['crate_id']}").json()["tracks"][0]
    assert (t["title"], t["artists"], t["download_status"]) == ("One", "Artist", "done")
    again = client.post("/api/library/import_folder", json={"path": str(src)}).json()
    assert again["imported"] == 0 and again["already_known"] == 1




def test_read_only_blocks_writes(client, lib):
    lib.read_only = True
    r = client.post("/api/crates", json={"name": "Nope"})
    assert r.status_code == 423 and r.json()["error"]["code"] == "read_only"
    assert client.get("/api/sidebar").status_code == 200


def test_unexpected_errors_are_reported(client, lib, monkeypatch):
    monkeypatch.setattr("djcrate.setboard.set_text", lambda d: 1 / 0)
    from fastapi.testclient import TestClient
    from djcrate.api import app
    c = TestClient(app, raise_server_exceptions=False)
    sid = c.post("/api/sets", json={"name": "S"}).json()["id"]
    r = c.get(f"/api/sets/{sid}/export")
    assert r.status_code == 500 and "Activity" in r.json()["error"]["message"]
    assert c.get("/api/status").json()["errors_count"] >= 1



def test_upgrade_from_v1_backs_up_first(tmp_path):
    import sqlite3
    from djcrate import db
    from djcrate.state import AppState
    lib = tmp_path / "Old"
    (lib / ".djcrate").mkdir(parents=True)
    conn = sqlite3.connect(lib / ".djcrate" / "djcrate.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for stmt in [s for s in db.MIGRATIONS[0].split(";") if s.strip()]:
        conn.execute(stmt)
    conn.execute("INSERT INTO schema_version VALUES (1)")
    conn.commit()
    conn.close()
    st = AppState()
    st.open(lib)
    assert st.status == "ok"
    assert list((lib / ".djcrate" / "backups").glob("pre-migration-v1-*.db"))
    cols = [r[1] for r in st.conn().execute("PRAGMA table_info(set_items)")]
    assert "length_ms" in cols
    st.release_lock()


def test_multiple_libraries_switch_and_picker(client, lib, tmp_path, monkeypatch):
    from djcrate import libraries
    monkeypatch.setattr(libraries, "LIBRARIES_DIR", tmp_path / "Libraries")
    first = lib.library
    mk(client, title="Mine", artists="A")
    r = client.post("/api/library/new", json={"name": "Sam"}).json()
    assert r["library"]["status"] == "ok" and r["library"]["name"] == "Sam"
    assert client.get("/api/tracks?view=smart:all").json()["tracks"] == []  # Sam's library is empty
    libs = client.get("/api/libraries").json()["libraries"]
    assert [l["name"] for l in libs][:2] == ["Sam", first.name]
    assert next(l for l in libs if l["path"] == str(first))["tracks"] == 1
    # switching goes back to the picker; downloads block it
    assert client.post("/api/library/switch").json()["library"]["status"] == "choose_library"
    assert client.get("/api/sidebar").status_code == 409
    client.post("/api/library/choose", json={"path": str(first)})
    assert [t["title"] for t in client.get("/api/tracks?view=smart:all").json()["tracks"]] == ["Mine"]
    client.post("/api/library/prefs", json={"ask_on_launch": False})
    assert libraries.ask_on_launch() is False and libraries.last_library() == first
    # forgetting removes it from the list but never deletes the folder
    sam = tmp_path / "Libraries" / "Sam"
    client.post("/api/library/forget", json={"path": str(sam)})
    assert sam.is_dir() and all(l["path"] != str(sam) for l in client.get("/api/libraries").json()["libraries"])
    assert client.post("/api/library/new", json={"name": "Sam"}).status_code == 400  # folder already has data


def test_switch_waits_only_for_running_downloads(client, lib, tmp_path):
    t = mk(client, title="A", source_url="https://youtu.be/x")
    client.post("/api/downloads", json={"ids": [t["id"]]})
    conn = lib.conn()
    queued = conn.execute("SELECT id FROM jobs WHERE status = 'queued'").fetchone()
    conn.close()
    assert queued   # queued (a paused queue can stay queued for ever): switching is fine
    other = tmp_path / "Other"
    other.mkdir()
    lib.open(other)
    first = tmp_path / "Library"
    r = client.post("/api/library/switch", json={"path": str(first)}).json()   # straight into a library
    assert r["library"]["status"] == "ok" and r["library"]["path"] == str(first)
    conn = lib.conn()
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (queued[0],)).fetchone()[0] == "queued"   # still waiting
    conn.execute("UPDATE jobs SET status = 'running'")
    conn.commit()
    conn.close()
    r = client.post("/api/library/switch")
    assert r.status_code == 400 and r.json()["error"]["code"] == "busy"
    gone = client.post("/api/library/switch", json={"path": str(tmp_path / "Nope")})
    assert gone.status_code == 400 and gone.json()["error"]["code"] == "not_found"


def test_copied_library_gets_its_own_logins(lib, tmp_path):
    import shutil
    from djcrate import db
    first = lib.library
    lib_id = lib.library_id()
    lib.release_lock()
    copy = tmp_path / "Copy"
    shutil.copytree(first, copy)
    (copy / ".djcrate" / "lock.json").unlink(missing_ok=True)
    lib.open(copy)
    assert lib.library_id() != lib_id    # the original is still there: the copy is its own library
    lib.open(first)
    assert lib.library_id() == lib_id    # and the original keeps its id (and Spotify/Genius logins)
    lib.release_lock()
    moved = tmp_path / "Moved"
    first.rename(moved)
    lib.open(moved)
    assert lib.library_id() == lib_id    # moved, not copied: same library, same logins


def test_old_libraries_upgrade_and_lose_the_old_flag_columns(tmp_path):
    import sqlite3
    from djcrate import db
    from djcrate.state import AppState
    lib = tmp_path / "Old"
    (lib / ".djcrate").mkdir(parents=True)
    conn = sqlite3.connect(lib / ".djcrate" / "djcrate.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for migration in db.MIGRATIONS[:2]:
        for stmt in [x for x in migration.split(";") if x.strip()]:
            conn.execute(stmt)
    conn.execute("INSERT INTO schema_version VALUES (2)")
    conn.execute("INSERT INTO tracks (title, cleaned, verified) VALUES ('A', 1, 1), ('B', 1, 0)")
    conn.commit()
    conn.close()
    st = AppState()
    st.open(lib)
    conn2 = st.conn()
    assert [r[0] for r in conn2.execute("SELECT title FROM tracks ORDER BY title")] == ["A", "B"]
    cols = {r[1] for r in conn2.execute("PRAGMA table_info(tracks)")}
    assert not {"edited", "ready", "broken", "verified", "cleaned"} & cols
    st.release_lock()


def test_auto_relocate_never_guesses_between_same_named_files(client, lib, tmp_path):
    from djcrate import library
    conn = lib.conn()
    ids = []
    for album in ("Album1", "Album2"):
        t = mk(client, title=f"Intro {album}", artists="A")
        conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'missing' WHERE id = ?", (f"{album}/01 Intro.mp3", t["id"]))
        ids.append(t["id"])
    moved = tmp_path / "moved"
    for album in ("Album2", "Album1", "Other"):
        (moved / album).mkdir(parents=True)
        (moved / album / "01 Intro.mp3").write_bytes(b"x")
    found = {m["track_id"]: m["new_path"] for m in library.auto_relocate_preview(lib, conn, moved, None)}
    assert found == {ids[0]: str(moved / "Album1" / "01 Intro.mp3"), ids[1]: str(moved / "Album2" / "01 Intro.mp3")}
    # a file another song already has is never given to a second one
    other = mk(client, title="Other", artists="B")
    library.relocate(lib, conn, ids[0], moved / "Other" / "01 Intro.mp3")
    import pytest
    from djcrate.errors import AppError
    with pytest.raises(AppError):
        library.relocate(lib, conn, other["id"], moved / "Other" / "01 Intro.mp3")


def test_add_track_takes_the_title_from_the_link(client, lib, monkeypatch):
    from djcrate import yt_search
    seen = []

    def fake(url):
        seen.append(url)
        return {"title": "Not Like Us", "artists": "Kendrick Lamar", "duration_ms": 274000}
    monkeypatch.setattr(yt_search, "link_info", fake)
    r = client.post("/api/tracks", json={"source_url": "https://www.youtube.com/watch?v=abcdefghijk"}).json()["track"]
    assert (r["title"], r["artists"]) == ("Not Like Us", "Kendrick Lamar") and seen
    assert client.post("/api/tracks", json={}).json()["error"]["code"] == "no_source"
    typed = client.post("/api/tracks", json={"title": "Mine", "source_url": "https://www.youtube.com/watch?v=bbbbbbbbbbb"}).json()
    assert typed["track"]["title"] == "Mine" and len(seen) == 1   # a typed title wins; no lookup


def test_link_titles_are_cleaned_up(monkeypatch):
    import json as j
    import subprocess
    from djcrate import yt_search

    def run(info):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, j.dumps(info), ""))
        return yt_search.link_info("https://youtu.be/x")
    assert run({"title": "Kendrick Lamar - Not Like Us (Official Video)", "uploader": "KendrickLamarVEVO", "duration": 274}) == \
        {"title": "Not Like Us", "artists": "Kendrick Lamar", "duration_ms": 274000}
    assert run({"title": "whatever", "track": "Saturn", "artists": ["SZA"]})["title"] == "Saturn"
    assert run({"title": "Nokia [Lyrics]", "uploader": "Drake - Topic"}) == {"title": "Nokia", "artists": "Drake", "duration_ms": None}
