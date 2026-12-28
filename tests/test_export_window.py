"""Export… → Rekordbox and Logic Pro (step 1 of the Export window)."""

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from djcrate import db, library, rekordbox, tags

FFMPEG = shutil.which("ffmpeg", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


def tone(path: Path, codec: str, seconds: float = 1.5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    args = ["-b:a", "128k"] if codec == "mp3" else ["-c:a", codec]
    subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=duration={seconds}", *args, str(path)], check=True)
    return path


def song(lib, conn, title, file_name, codec="mp3"):
    p = tone(lib.library / file_name, codec)
    tid = conn.execute("INSERT INTO tracks (title, artists, file_rel_path, download_status, audio_format) VALUES (?, 'DJ', ?, 'done', ?)",
                       (title, file_name, tags.audio_format(p))).lastrowid
    return tid, p


def crate(conn, name, ids, kind="crate", parent=None):
    cid = conn.execute("INSERT INTO crates (name, kind, parent_id) VALUES (?, ?, ?)", (name, kind, parent)).lastrowid
    if ids:
        db.add_to_crate(conn, cid, ids)
    return cid


def wait_for_export(client):
    for _ in range(200):
        job = client.get("/api/status").json().get("export") or {}
        if not job.get("running"):
            return job
        time.sleep(0.05)
    raise AssertionError("export didn't finish")


# ---------------------------------------------------------------- Rekordbox

def test_export_now_writes_without_turning_sending_on(client, lib):
    r = client.post("/api/rekordbox/export/now").json()
    assert rekordbox.export_path(lib).exists() and r["export"]["on"] is False and r["changed"] is True
    again = client.post("/api/rekordbox/export/now").json()
    assert again["changed"] is False and again["export"]["on"] is False       # nothing new, still off
    client.put("/api/rekordbox/export", json={"on": True})                     # the switch still works on its own
    assert client.get("/api/status").json()["rekordbox"]["export"]["on"] is True


def test_the_rekordbox_switch_still_takes_its_body(client, lib):
    assert client.put("/api/rekordbox/export", json={"on": True}).status_code == 200
    assert client.put("/api/rekordbox/export", json={"on": False}).json()["export"]["on"] is False


# ---------------------------------------------------------------- Logic Pro

@needs_ffmpeg
def test_logic_everything_has_the_usual_layout(client, lib, tmp_path):
    conn = lib.conn()
    with db.tx(conn):
        a, _ = song(lib, conn, "One", "One - DJ.mp3")
        crate(conn, "Peak", [a])
    dest = tmp_path / "logic"
    dest.mkdir()
    assert client.post("/api/export/logic", json={"dest": str(dest)}).status_code == 200
    job = wait_for_export(client)
    assert job["result"]["copied"] >= 1 and (dest / "Crates" / "Peak" / "One - DJ.mp3").is_file()


@needs_ffmpeg
def test_logic_chosen_crates_only(lib, tmp_path):
    conn = lib.conn()
    with db.tx(conn):
        a, _ = song(lib, conn, "One", "One - DJ.mp3")
        b, _ = song(lib, conn, "Two", "Two - DJ.mp3")
        folder = crate(conn, "House", [], kind="folder")
        inner = crate(conn, "Warmup", [a], parent=folder)
        other = crate(conn, "Peak", [b])
    plan = library.library_export_plan(lib, conn, crate_ids=[folder, inner], with_artists=False, with_scenes=False)
    rels = sorted(str(rel) for _, rel in plan)
    assert rels == ["Crates/House/Warmup/One - DJ.mp3"]          # the folder brings its crate once; Peak isn't chosen
    assert all(not r.startswith(("Artists", "Scenes")) for r in rels)
    assert other


@needs_ffmpeg
def test_logic_aiff_copies_leave_the_library_alone(lib, tmp_path):
    conn = lib.conn()
    with db.tx(conn):
        a, mp3 = song(lib, conn, "One", "One - DJ.mp3")
        b, wav = song(lib, conn, "Two", "Two - DJ.wav", codec="pcm_s24le")
        crate(conn, "Peak", [a, b])
    before = {r["id"]: dict(r) for r in conn.execute("SELECT id, file_rel_path, audio_format, file_signature FROM tracks")}
    mp3_bytes = mp3.read_bytes()
    dest = tmp_path / "logic"
    dest.mkdir()
    plan = library.library_export_plan(lib, conn, with_artists=False, with_scenes=False)
    out = library.export_folder(plan, dest, aiff=True)
    made = sorted(p.name for p in (dest / "Crates" / "Peak").iterdir())
    assert made == ["One - DJ.aiff", "Two - DJ.aiff"] and out["copied"] == 2
    for p in (dest / "Crates" / "Peak").iterdir():
        assert tags.kind_of(p) == "aiff" and abs(tags.duration_ms(p) - 1500) < 100
    assert getattr(tags._open(dest / "Crates" / "Peak" / "Two - DJ.aiff").info, "bits_per_sample", 0) == 24   # WAV → AIFF: no loss
    after = {r["id"]: dict(r) for r in conn.execute("SELECT id, file_rel_path, audio_format, file_signature FROM tracks")}
    assert after == before and mp3.read_bytes() == mp3_bytes and wav.is_file()
    assert not (lib.library / "Originals").exists()
    again = library.export_folder(plan, dest, aiff=True)                # nothing converted twice
    assert (again["copied"], again["already_there"]) == (0, 2)


@needs_ffmpeg
def test_logic_aiff_keeps_a_float_wav_as_it_is(lib, tmp_path):
    conn = lib.conn()
    with db.tx(conn):
        a, wav = song(lib, conn, "Float", "Float - DJ.wav", codec="pcm_f32le")
        crate(conn, "Peak", [a])
    assert library.is_float_wav(wav)
    dest = tmp_path / "logic"
    dest.mkdir()
    out = library.export_folder(library.library_export_plan(lib, conn, with_artists=False, with_scenes=False), dest, aiff=True)
    assert (dest / "Crates" / "Peak" / "Float - DJ.wav").is_file() and out["kept_as_is"] == ["Crates/Peak/Float - DJ.wav"]


def test_logic_needs_a_real_folder(client, lib, tmp_path):
    r = client.post("/api/export/logic", json={"dest": str(tmp_path / "nope")})
    assert r.status_code == 400 and r.json()["error"]["code"] == "not_found"


@needs_ffmpeg
def test_aiff_copy_follows_a_changed_song(lib, tmp_path):
    import os
    conn = lib.conn()
    with db.tx(conn):
        a, mp3 = song(lib, conn, "One", "One - DJ.mp3")
        crate(conn, "Peak", [a])
    dest = tmp_path / "logic"
    dest.mkdir()
    plan = library.library_export_plan(lib, conn, with_artists=False, with_scenes=False)
    library.export_folder(plan, dest, aiff=True)
    tone(mp3, "mp3", seconds=3)                                   # the song's file was replaced (re-download, new bounce)
    os.utime(mp3, (mp3.stat().st_atime, mp3.stat().st_mtime + 10))
    again = library.export_folder(plan, dest, aiff=True)
    assert again["copied"] == 1                                    # not "already there": that copy was the old version


@needs_ffmpeg
def test_one_bad_file_doesnt_stop_an_aiff_export(lib, tmp_path):
    conn = lib.conn()
    with db.tx(conn):
        a, _ = song(lib, conn, "Good", "Good - DJ.mp3")
        bad = lib.library / "Bad - DJ.mp3"
        bad.write_bytes(b"this is not audio" * 100)
        b = conn.execute("INSERT INTO tracks (title, artists, file_rel_path, download_status) VALUES ('Bad', 'DJ', 'Bad - DJ.mp3', 'done')").lastrowid
        crate(conn, "Peak", [b, a])
    dest = tmp_path / "logic"
    dest.mkdir()
    out = library.export_folder(library.library_export_plan(lib, conn, with_artists=False, with_scenes=False), dest, aiff=True)
    assert out["copied"] == 1 and (dest / "Crates" / "Peak" / "Good - DJ.aiff").is_file()
    assert [f["file"] for f in out["failed"]] == ["Crates/Peak/Bad - DJ.aiff"]


def test_aiff_export_without_ffmpeg_says_so_first(client, lib, tmp_path, monkeypatch):
    from djcrate import tools
    monkeypatch.setattr(tools, "ffmpeg_dir", lambda: None)
    r = client.post("/api/export/logic", json={"dest": str(tmp_path), "aiff": True})
    assert r.status_code == 400 and r.json()["error"]["code"] == "ffmpeg_missing"
