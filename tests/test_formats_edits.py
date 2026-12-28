"""AIFF/WAV support, converting, exporting a crate as a folder, and the Edits folder."""

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from djcrate import db, edits, library, rekordbox, tags


@pytest.fixture
def make_audio(make_mp3):
    """make_audio(path) for .mp3, .aiff or .wav (a short sine tone)."""
    ffmpeg = shutil.which("ffmpeg", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")

    def make(path: Path, seconds: float = 2.0, bits: int = 16) -> Path:
        if path.suffix == ".mp3":
            return make_mp3(path, seconds)
        path.parent.mkdir(parents=True, exist_ok=True)
        codec = {".aiff": f"pcm_s{bits}be", ".wav": f"pcm_s{bits}le"}[path.suffix]
        subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=duration={seconds}",
                        "-c:a", codec, str(path)], check=True)
        return path
    return make


# ---------------------------------------------------------------- tags & formats

@pytest.mark.parametrize("ext,fmt", [(".aiff", "aiff"), (".wav", "wav"), (".mp3", "mp3 128")])
def test_tags_round_trip_in_every_format(tmp_path, make_audio, ext, fmt):
    p = make_audio(tmp_path / f"song{ext}")
    tags.write_tags(p, {"title": "Song A (Mike Edit)", "artists": "Artist", "album": "Al", "remixer": "Mike"}, b"\xff\xd8x")
    m = tags.read_tags(p)
    assert (m["title"], m["artists"], m["album"], m["remixer"]) == ("Song A (Mike Edit)", "Artist", "Al", "Mike")
    assert m["audio_format"] == fmt and 1900 < m["file_duration_ms"] < 2200
    tags.write_tags(p, {"title": "Song A", "artists": "Artist", "remixer": None})
    assert tags.read_tags(p)["remixer"] is None
    # comments are never written
    assert not [k for k in (tags._open(p).tags or {}).keys() if k.startswith("COMM")]


def test_import_folder_takes_aiff_and_wav(lib, make_audio):
    src = lib.library / "Bought"
    make_audio(src / "Track One - DJ.aiff")
    make_audio(src / "Track Two - DJ.wav")
    (src / "notes.txt").write_text("hi")
    conn = lib.conn()
    with db.tx(conn):
        out = library.import_folder(lib, conn, src)
    assert out["imported"] == 2 and [s["reason"] for s in out["skipped"]] == ["Not an MP3, AIFF or WAV"]
    fmts = sorted(r[0] for r in conn.execute("SELECT audio_format FROM tracks"))
    assert fmts == ["aiff", "wav"]


def test_rekordbox_xml_kind_and_player_type(client, lib, make_audio):
    p = make_audio(lib.library / "Lossless - DJ.aiff")
    conn = lib.conn()
    with db.tx(conn):
        library.import_folder(lib, conn, lib.library)
    tid = conn.execute("SELECT id FROM tracks").fetchone()[0]
    data, _ = rekordbox.build_export(lib, conn)
    assert b'Kind="AIFF File"' in data
    r = client.get(f"/api/tracks/{tid}/audio")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/aiff"
    assert p.exists()


def test_fill_formats_for_old_libraries(lib, make_audio):
    make_audio(lib.library / "Old - Song.mp3")
    conn = lib.conn()
    with db.tx(conn):
        library.import_folder(lib, conn, lib.library)
        conn.execute("UPDATE tracks SET audio_format = NULL")
    assert library.fill_formats(lib) == 1
    assert conn.execute("SELECT audio_format FROM tracks").fetchone()[0].startswith("mp3")


# ---------------------------------------------------------------- converting

def _song(lib, path, **extra):
    conn = lib.conn()
    with db.tx(conn):
        library.import_folder(lib, conn, path.parent)
        tid = conn.execute("SELECT id FROM tracks WHERE file_rel_path = ?", (lib.rel_path(path),)).fetchone()[0]
        if extra:
            conn.execute(f"UPDATE tracks SET {', '.join(f'{k} = ?' for k in extra)} WHERE id = ?", (*extra.values(), tid))
    return conn, tid


def test_wav_to_aiff_is_lossless_and_keeps_the_original(client, lib, make_audio):
    wav = make_audio(lib.library / "Song - DJ.wav", bits=24)
    tags.write_tags(wav, {"title": "Song", "artists": "DJ"}, b"\xff\xd8cover")
    conn, tid = _song(lib, wav, remixer="Mike")
    out = client.post(f"/api/tracks/{tid}/convert", json={"to": "aiff"}).json()
    t = out["track"]
    new = lib.library / t["file_rel_path"]
    assert new.name == "Song - DJ.aiff" and t["audio_format"] == "aiff"
    assert tags._open(new).info.bits_per_sample == 24
    m = tags.read_tags(new)
    assert m["title"] == "Song" and m["remixer"] == "Mike" and library._cover_of(new)[0] == b"\xff\xd8cover"
    assert not wav.exists() and (lib.library / "Originals" / "Song - DJ.wav").exists()


def test_aiff_to_mp3_320(client, lib, make_audio):
    aiff = make_audio(lib.library / "Song - DJ.aiff")
    conn, tid = _song(lib, aiff)
    t = client.post(f"/api/tracks/{tid}/convert", json={"to": "mp3", "keep_original": True}).json()["track"]
    assert t["file_rel_path"] == "Song - DJ.mp3" and t["audio_format"] == "mp3 320"


def test_pointless_conversions_are_refused(client, lib, make_audio):
    mp3 = make_audio(lib.library / "Song - DJ.mp3")
    conn, tid = _song(lib, mp3)
    assert client.post(f"/api/tracks/{tid}/convert", json={"to": "mp3"}).status_code == 400
    assert client.post(f"/api/tracks/{tid}/convert", json={"to": "aiff"}).status_code == 400   # MP3 → AIFF adds nothing


def test_downloading_over_an_aiff_never_loses_it(lib, make_audio, make_mp3, monkeypatch):
    from djcrate.downloader import DownloadManager
    monkeypatch.setattr("djcrate.tools.ffmpeg_dir", lambda: "/opt/homebrew/bin")
    monkeypatch.setattr("djcrate.tools.online", lambda max_age=10: True)
    dm = DownloadManager(lib)
    aiff = make_audio(lib.library / "Song - DJ.aiff")
    conn, tid = _song(lib, aiff)
    conn.execute("UPDATE tracks SET source_url = 'https://www.youtube.com/watch?v=abc' WHERE id = ?", (tid,))
    monkeypatch.setattr(dm, "_fetch", lambda job_id, url, tmp, cookies: make_mp3(tmp / "audio.mp3"))
    dm.enqueue(conn, [tid], replace=True)
    dm._run(dm._claim())
    t = db.get_track(conn, tid)
    assert t["file_rel_path"] == "Song - DJ.mp3" and t["audio_format"].startswith("mp3")
    assert (lib.library / "Originals" / "Song - DJ.aiff").exists()


# ---------------------------------------------------------------- export as folder

def test_export_crate_as_folder(client, lib, make_audio, tmp_path):
    a = make_audio(lib.library / "A - DJ.mp3")
    b = make_audio(lib.library / "B - DJ.aiff")
    conn = lib.conn()
    with db.tx(conn):
        library.import_folder(lib, conn, lib.library)
        top = conn.execute("INSERT INTO crates (name, kind) VALUES ('Party', 'folder')").lastrowid
        sub = conn.execute("INSERT INTO crates (name, kind, parent_id) VALUES ('Warmup', 'crate', ?)", (top,)).lastrowid
        ids = [r[0] for r in conn.execute("SELECT id FROM tracks ORDER BY title")]
        db.add_to_crate(conn, top, ids[:1])
        db.add_to_crate(conn, sub, ids)
    out = tmp_path / "out"
    out.mkdir()
    r = client.post("/api/export_folder", json={"crate_id": top, "dest": str(out)})
    assert r.status_code == 200
    for _ in range(100):
        st = client.get("/api/status").json()["export"]
        if not st["running"]:
            break
        time.sleep(0.05)
    assert st["result"]["copied"] == 3
    files = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())
    assert files == ["Party/A - DJ.mp3", "Party/Warmup/A - DJ.mp3", "Party/Warmup/B - DJ.aiff"]
    assert a.exists() and b.exists()


# ---------------------------------------------------------------- Edits folder

@pytest.fixture
def watcher(lib, monkeypatch):
    monkeypatch.setattr(edits, "SETTLE_S", 0)
    return edits.EditsWatcher(lib)


def settle(w):
    w.scan()        # first sight of a file: wait
    return w.scan()


def test_new_edit_is_listed_then_added_in_place(client, lib, make_audio, watcher):
    f = make_audio(lib.library / "Edits" / "Song A (Mike Edit) - Artist.wav")
    out = settle(watcher)
    assert [(n["title"], n["artists"], n["remixer"], n["format"]) for n in out["new"]] == [("Song A (Mike Edit)", "Artist", "Mike", "WAV")]
    conn = lib.conn()
    t = watcher.add(conn, out["new"][0]["file"], "Song A (Mike Edit)", "Artist", remixer="Mike")
    assert t["is_edit"] and t["remixer"] == "Mike" and t["file_rel_path"] == "Edits/Song A (Mike Edit) - Artist.wav"
    assert f.exists() and tags.read_tags(f)["remixer"] == "Mike"
    assert settle(watcher)["new"] == [] and settle(watcher)["updated"] == []
    assert [x["id"] for x in client.get("/api/tracks?view=smart:edits").json()["tracks"]] == [t["id"]]


def test_same_name_bounced_again_is_an_update(lib, make_audio, watcher):
    f = make_audio(lib.library / "Edits" / "Mix.aiff", seconds=2)
    conn = lib.conn()
    watcher.add(conn, settle(watcher)["new"][0]["file"], "Mix", "DJ", remixer="Mike")
    time.sleep(1.1)
    make_audio(f, seconds=3)          # Logic: "Replace existing file?" → yes
    out = settle(watcher)
    assert out["new"] == [] and [u["title"] for u in out["updated"]] == ["Mix"]
    t = watcher.refresh(conn, out["updated"][0]["track_id"])
    assert 2900 < t["file_duration_ms"] < 3200 and tags.read_tags(f)["title"] == "Mix" and tags.read_tags(f)["remixer"] == "Mike"
    assert settle(watcher)["updated"] == []


def test_new_name_is_a_new_song_and_files_can_be_ignored(lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "Mix v1.aiff")
    make_audio(lib.library / "Edits" / "stem drums.wav")
    (lib.library / "Edits" / "Mix.m4a").write_bytes(b"x")
    out = settle(watcher)
    assert sorted(n["name"] for n in out["new"]) == ["Mix v1.aiff", "stem drums.wav"]
    assert [u["name"] for u in out["unsupported"]] == ["Mix.m4a"]
    conn = lib.conn()
    watcher.ignore(conn, "Edits/stem drums.wav")
    assert [n["name"] for n in settle(watcher)["new"]] == ["Mix v1.aiff"]


def test_renaming_an_edit_in_dj_crate_isnt_a_new_bounce(client, lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "Mix.aiff")
    conn = lib.conn()
    t = watcher.add(conn, settle(watcher)["new"][0]["file"], "Mix", "DJ")
    time.sleep(1.1)
    client.patch(f"/api/tracks/{t['id']}", json={"title": "Mix (Club)", "remixer": "Mike"})
    assert settle(watcher)["updated"] == []
    assert tags.read_tags(lib.library / "Edits" / "Mix.aiff")["remixer"] == "Mike"


def test_edits_api(client, lib, make_audio, monkeypatch):
    monkeypatch.setattr(edits, "SETTLE_S", 0)
    make_audio(lib.library / "Edits" / "Flip - DJ.aiff")
    from djcrate import api
    api.edits_watcher.seen.clear()
    client.get("/api/edits")
    r = client.get("/api/edits").json()
    assert r["folder"].endswith("/Edits") and r["new"][0]["file"] == "Edits/Flip - DJ.aiff"
    t = client.post("/api/edits/add", json={"file": "Edits/Flip - DJ.aiff", "title": "Flip", "artists": "DJ"}).json()["track"]
    assert t["is_edit"]
    assert client.post("/api/edits/add", json={"file": "../secret.aiff", "title": "x"}).status_code == 404


# ---------------------------------------------------------------- regressions from review

def test_one_file_is_one_song_whatever_the_path_spelling(lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "Flip.aiff")
    conn = lib.conn()
    t = watcher.add(conn, "Edits/./Flip.aiff", "Flip", "DJ")
    assert t["file_rel_path"] == "Edits/Flip.aiff"
    for spelling in ("Edits//Flip.aiff", str(lib.library / "Edits" / "Flip.aiff")):
        with pytest.raises(Exception, match="already a song"):
            watcher.add(conn, spelling, "Flip", "DJ")


def test_converted_edit_still_notices_a_rebounce(client, lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "Mix.wav")
    conn = lib.conn()
    t = watcher.add(conn, settle(watcher)["new"][0]["file"], "Mix", "DJ")
    t = client.post(f"/api/tracks/{t['id']}/convert", json={"to": "aiff"}).json()["track"]
    assert t["file_signature"] and settle(watcher)["updated"] == []
    time.sleep(0.05)
    make_audio(lib.library / "Edits" / "Mix.aiff", seconds=3)
    assert [u["title"] for u in settle(watcher)["updated"]] == ["Mix"]


def test_editing_tags_doesnt_swallow_a_pending_rebounce(client, lib, make_audio, watcher):
    f = make_audio(lib.library / "Edits" / "Mix.aiff")
    conn = lib.conn()
    t = watcher.add(conn, settle(watcher)["new"][0]["file"], "Mix", "DJ")
    time.sleep(0.05)
    make_audio(f, seconds=4)                                   # bounced again, not reviewed yet
    client.patch(f"/api/tracks/{t['id']}", json={"title": "Mix (Club)"})
    out = settle(watcher)
    assert [u["track_id"] for u in out["updated"]] == [t["id"]]
    t = watcher.refresh(conn, t["id"], retag=False)            # "Keep as is"
    assert 3900 < t["file_duration_ms"] < 4200 and settle(watcher)["updated"] == []


def test_failed_conversion_leaves_no_temp_file(client, lib, make_audio, monkeypatch):
    aiff = make_audio(lib.library / "L - DJ.aiff")
    conn, tid = _song(lib, aiff)
    monkeypatch.setattr(tags, "write_tags", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    r = client.post(f"/api/tracks/{tid}/convert", json={"to": "mp3"})
    assert r.status_code == 400 and aiff.exists()
    assert [p.name for p in lib.library.iterdir() if "converting" in p.name] == []
    assert db.get_track(conn, tid)["file_rel_path"] == "L - DJ.aiff"


def test_float_wav_isnt_converted_to_aiff(client, lib, tmp_path):
    ffmpeg = shutil.which("ffmpeg", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    wav = lib.library / "Float - DJ.wav"
    subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "pcm_f32le", str(wav)], check=True)
    assert library.is_float_wav(wav)
    conn, tid = _song(lib, wav)
    r = client.post(f"/api/tracks/{tid}/convert", json={"to": "aiff"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "float_wav"


def test_files_outside_the_library_stay_where_they_are(client, lib, make_audio, tmp_path):
    outside = make_audio(tmp_path / "Bought" / "Track - DJ.wav")
    conn = lib.conn()
    with db.tx(conn):
        library.import_folder(lib, conn, outside.parent)
    tid = conn.execute("SELECT id FROM tracks").fetchone()[0]
    out = client.post(f"/api/tracks/{tid}/convert", json={"to": "aiff", "keep_original": True}).json()
    assert outside.exists() and out["kept"] == str(outside)
    assert not (lib.library / "Originals").exists()


def test_relocating_an_edit_isnt_a_rebounce(lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "A.aiff")
    b = make_audio(lib.library / "Edits" / "B.aiff", seconds=3)
    conn = lib.conn()
    t = watcher.add(conn, "Edits/A.aiff", "A", "DJ")
    watcher.ignore(conn, "Edits/B.aiff")
    with db.tx(conn):
        library.relocate(lib, conn, t["id"], b)
    assert settle(watcher)["updated"] == []


def test_a_scan_running_during_add_cant_bring_the_file_back(lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "Flip.aiff")
    settle(watcher)
    conn = lib.conn()
    real_walk = edits.os.walk

    def walk_then_add(*a, **k):
        items = list(real_walk(*a, **k))
        if not conn.execute("SELECT 1 FROM tracks").fetchone():
            watcher.add(conn, "Edits/Flip.aiff", "Flip", "DJ")   # added while this scan is mid-walk
        return iter(items)
    edits.os.walk = walk_then_add
    try:
        out = watcher.scan()
    finally:
        edits.os.walk = real_walk
    assert out["new"] == []


def test_exporting_twice_doesnt_duplicate(client, lib, make_audio, tmp_path):
    make_audio(lib.library / "A - DJ.mp3")
    conn = lib.conn()
    with db.tx(conn):
        library.import_folder(lib, conn, lib.library)
        cid = conn.execute("INSERT INTO crates (name, kind) VALUES ('Party', 'crate')").lastrowid
        db.add_to_crate(conn, cid, [conn.execute("SELECT id FROM tracks").fetchone()[0]])
    plan = library.export_plan(lib, conn, cid)
    library.export_folder(plan, tmp_path)
    second = library.export_folder(plan, tmp_path)
    assert second["copied"] == 0 and second["already_there"] == 1
    assert [p.name for p in (tmp_path / "Party").iterdir()] == ["A - DJ.mp3"]


def test_search_finds_songs_by_made_by(client, lib, make_audio, watcher):
    make_audio(lib.library / "Edits" / "Flip.aiff")
    t = watcher.add(lib.conn(), "Edits/Flip.aiff", "Flip", "DJ", remixer="Mikey B")
    assert [x["id"] for x in client.get("/api/tracks?view=smart:all&q=mikey").json()["tracks"]] == [t["id"]]


def test_running_watcher_picks_up_a_bounce_by_itself(client, lib, make_audio, monkeypatch):
    """The real background thread (not a hand-run scan) notices a file dropped into Edits."""
    monkeypatch.setattr(edits, "POLL_S", 0.1)
    monkeypatch.setattr(edits, "SETTLE_S", 0.2)
    w = edits.EditsWatcher(lib)
    w.start()
    make_audio(lib.library / "Edits" / "Bounce.wav")
    for _ in range(60):
        if w.counts()["new"]:
            break
        time.sleep(0.1)
    assert w.counts()["new"] == 1


def test_open_a_song_in_a_music_app(client, lib, make_audio, monkeypatch, tmp_path):
    from djcrate import tools
    apps = tmp_path / "Applications"
    for name in ("Logic Pro.app", "GarageBand.app", "Notes.app"):
        (apps / name).mkdir(parents=True)
    monkeypatch.setattr(tools, "music_apps", lambda: [{"name": "Logic Pro", "path": str(apps / "Logic Pro.app")}])
    opened = []
    monkeypatch.setattr(tools, "open_with", lambda app, f: opened.append((app, f.name)))
    song = make_audio(lib.library / "Song - DJ.mp3")
    conn, tid = _song(lib, song)
    assert client.get("/api/music_apps").json()["apps"][0]["name"] == "Logic Pro"
    r = client.post(f"/api/tracks/{tid}/open_in", json={"app": str(apps / "Logic Pro.app")})
    assert r.status_code == 200 and opened == [(str(apps / "Logic Pro.app"), "Song - DJ.mp3")]
    assert (lib.library / "Edits").is_dir()
    assert client.post(f"/api/tracks/{tid}/open_in", json={"app": "/Applications/Evil.app"}).status_code == 404


def test_music_apps_finds_daws_logic_first(tmp_path):
    from djcrate import tools
    for name in ("GarageBand.app", "Ableton Live 12 Suite.app", "Logic Pro.app", "Notes.app"):
        (tmp_path / name).mkdir()
    assert [a["name"] for a in tools.music_apps([tmp_path])] == ["Logic Pro", "Ableton Live 12 Suite", "GarageBand"]


def test_tutorial_logic_step_can_be_skipped(client, lib):
    ob = client.post("/api/onboarding", json={"skipped_edits": True}).json()
    assert ob["skipped_edits"] is True and ob["edits"] == 0


def test_same_name_songs_keep_their_names_on_every_export(tmp_path):
    from pathlib import Path
    from djcrate import library
    a, b = tmp_path / "a.mp3", tmp_path / "b.mp3"
    a.write_bytes(b"a" * 10)
    b.write_bytes(b"b" * 20)   # a different song with the same "Song - X" name
    plan = [(a, Path("Crate/Song - X.mp3")), (b, Path("Crate/song - x.mp3")), (a, Path("Crate/Song - X.mp3"))]
    out = tmp_path / "out"
    for _ in range(3):
        library.export_folder(plan, out)
    assert sorted(p.name for p in (out / "Crate").iterdir()) == ["Song - X.mp3", "song - x (2).mp3"]


def test_add_a_file_you_have(client, lib, make_mp3, tmp_path):
    from djcrate import tags
    src = make_mp3(tmp_path / "Downloads" / "Ghost - Somebody.mp3")
    before = src.read_bytes()
    crate = client.post("/api/crates", json={"name": "Peak"}).json()["id"]
    peek = client.post("/api/files/peek", json={"path": str(src)}).json()
    assert peek["name"] == "Ghost - Somebody.mp3"
    r = client.post("/api/tracks", json={"title": "Ghost", "artists": "Somebody", "file_path": str(src), "crate_id": crate}).json()
    t = r["track"]
    assert r["outcome"] == "created" and t["download_status"] == "done"
    copy = lib.library / t["file_rel_path"]
    assert copy.parent == lib.library and copy.name == "Ghost - Somebody.mp3" and copy.is_file()
    assert tags.read_tags(copy)["title"] == "Ghost" and src.read_bytes() == before   # the original isn't touched
    assert [x["id"] for x in client.get(f"/api/tracks?view=crate:{crate}").json()["tracks"]] == [t["id"]]
    # the same song again: nothing is copied, the song you have is used
    again = client.post("/api/tracks", json={"title": "Ghost", "artists": "Somebody", "file_path": str(src)}).json()
    assert again["outcome"] == "already_had_file" and again["track"]["id"] == t["id"]
    assert sorted(p.name for p in lib.library.glob("*.mp3")) == ["Ghost - Somebody.mp3"]


def test_a_file_gives_a_song_that_needs_a_link_its_file(client, lib, make_mp3, tmp_path):
    t = client.post("/api/tracks", json={"title": "Wanted", "artists": "A"}).json()["track"]   # e.g. from Spotify, no link
    conn = lib.conn()
    conn.execute("UPDATE tracks SET duration_ms = 60000 WHERE id = ?", (t["id"],))
    conn.close()
    src = make_mp3(tmp_path / "x" / "Wanted - A.mp3")
    r = client.post("/api/tracks/add_files", json={"paths": [str(src), str(tmp_path / "nope.txt")]}).json()
    assert (r["created"], r["attached"]) == (0, 1) and r["track_ids"] == [t["id"]]
    assert "shorter than the song on Spotify" in r["warnings"][0]
    got = client.get(f"/api/tracks/{t['id']}").json()["track"]
    assert got["download_status"] == "done" and got["file_rel_path"].endswith("Wanted - A.mp3")



def test_a_dropped_folder_stays_where_it_is_and_becomes_a_crate(client, lib, make_mp3, tmp_path):
    music = tmp_path / "Old Mixes"
    make_mp3(music / "One - A.mp3")
    make_mp3(music / "sub" / "Two - B.mp3")
    r = client.post("/api/tracks/add_files", json={"paths": [str(music)]}).json()
    assert r["created"] == 2 and len(r["new_crates"]) == 1
    songs = client.get(f"/api/tracks?view=crate:{r['new_crates'][0]}").json()["tracks"]
    assert sorted(t["title"] for t in songs) == ["One", "Two"]
    assert all(str(music) in t["file_rel_path"] for t in songs) and not list(lib.library.glob("*.mp3"))   # nothing copied
