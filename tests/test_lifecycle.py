"""Opening libraries safely: damaged files, read-only, take-over, odd names, swapping the database."""

import json
from pathlib import Path

import pytest

from djcrate import backup, db, libraries
from djcrate.state import AppState, _still_owned


def make_lib(tmp_path, name="Lib"):
    (tmp_path / name).mkdir(exist_ok=True)
    st = AppState()
    st.open(tmp_path / name)
    assert st.status == "ok", st.error
    return st


@pytest.mark.parametrize("content", [b"this is not a database at all, just some bytes" * 50, b""])
def test_a_database_that_isnt_one_shows_the_damaged_screen(tmp_path, content):
    lib = tmp_path / "Lib"
    (lib / ".djcrate").mkdir(parents=True)
    (lib / ".djcrate" / "djcrate.db").write_bytes(content)
    st = AppState()
    st.open(lib)   # no crash, and never a fresh empty library
    assert st.status == "db_corrupt"


def test_read_only_never_writes(tmp_path):
    st = make_lib(tmp_path)
    st.release_lock()
    other = AppState()
    other.open(st.library, read_only=True)
    assert other.status == "ok" and other.read_only
    conn = other.conn()
    with pytest.raises(Exception):
        conn.execute("UPDATE settings SET value = 'x' WHERE key = 'library_name'")
    conn.close()
    # a library this version would need to upgrade isn't upgraded read-only
    conn = db.connect(st.db_path)
    conn.execute("DELETE FROM schema_migrations")
    conn.close()
    other.open(st.library, read_only=True)
    assert other.status == "lock_conflict" and "update" in other.error
    conn = db.connect(st.db_path)
    assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 0   # untouched
    conn.close()


def test_a_take_over_from_another_mac_is_noticed(tmp_path):
    st = make_lib(tmp_path)
    gen = st.generation
    st.lock_path.write_text(json.dumps({"host": "Other Mac", "pid": 1, "since": "now"}))
    st._lock_checked = 0
    assert st.check_taken_over() and st.status == "lock_conflict" and st.generation > gen
    assert "Other Mac" in st.error


def test_library_names_with_odd_characters_are_listed(tmp_path):
    st = make_lib(tmp_path, "DJ #1 ?100%")
    name, count = libraries._peek(st.library)
    assert count == 0 and not (tmp_path / "DJ ").exists()


def test_a_failed_import_copy_keeps_the_old_database(tmp_path, monkeypatch):
    st = make_lib(tmp_path)
    conn = st.conn()
    db.set_setting(conn, "library_name", "Mine")
    conn.close()
    real = backup._snapshot

    def full_disk(src, dest):
        if Path(dest).name == "djcrate.db.new":
            raise OSError("No space left on device")
        return real(src, dest)
    monkeypatch.setattr(backup, "_snapshot", full_disk)
    with pytest.raises(OSError):
        backup._swap_in(st, st.db_path)
    conn = st.conn()
    assert db.get_setting(conn, "library_name") == "Mine"
    conn.close()


def test_an_unplugged_drive_still_owns_its_library_id():
    assert _still_owned(Path("/Volumes/No Such Drive DJC/My Library"), "abc")


def test_read_only_find_works_and_newer_libraries_say_update(tmp_path):
    from djcrate import yt_search
    st = make_lib(tmp_path)
    st.release_lock()
    ro = AppState()
    ro.open(st.library, read_only=True)
    conn = ro.conn()
    yt_search._store(conn, {"id": 1, "title": "T", "artists": "A"}, [])   # can't save the search: still fine
    conn.close()
    conn = db.connect(st.db_path)
    conn.execute("UPDATE schema_version SET version = ?", (db.MAX_COMPAT + 1,))
    conn.close()
    ro.open(st.library, read_only=True)
    assert ro.status == "migration_failed" and "newer DJ Crate" in ro.error and not ro.read_only
