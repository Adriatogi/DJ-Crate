"""Named, additive-aware migrations: older DJ Crates keep opening libraries that only gained
things, branches can't clash on numbers, and real breaking changes still lock out older apps."""

import sqlite3

import pytest

from djcrate import db


def fresh(tmp_path):
    conn = db.connect(tmp_path / "lib.db")
    db.migrate(conn)
    return conn


def test_new_library_records_named_migrations_and_stays_18_for_older_apps(tmp_path):
    conn = fresh(tmp_path)
    assert db.compat_version(conn) == 18                       # what DJ Crate 1.0 checks
    assert db.applied_named(conn) >= {"2026-12-02-logic-formats", "2026-12-03-artists"}
    assert db.current_version(conn) == db.SCHEMA_VERSION


def test_dj_crate_1_0_can_open_it(tmp_path, monkeypatch):
    """Simulate 1.0's own check: it refuses only if schema_version > 18."""
    conn = fresh(tmp_path)
    v = conn.execute("SELECT version FROM schema_version").fetchone()[0]
    assert v <= 18


def test_library_from_numbered_v20_is_adopted(tmp_path):
    conn = fresh(tmp_path)
    with db.tx(conn):    # how a library looked after testing the branches before this change
        conn.execute("DROP TABLE schema_migrations")
        db._set_compat(conn, 20)
    db.migrate(conn)
    assert db.compat_version(conn) == 18 and db.applied_named(conn) >= {"2026-12-02-logic-formats", "2026-12-03-artists"}
    assert db.current_version(conn) == db.SCHEMA_VERSION


def test_a_missing_named_migration_is_applied_whatever_the_order(tmp_path):
    """Branch A added 'artists', branch B added 'logic-formats': each library gets what it lacks."""
    conn = fresh(tmp_path)
    with db.tx(conn):
        conn.execute("DELETE FROM schema_migrations WHERE name = '2026-12-02-logic-formats'")
        for col in ("audio_format", "remixer", "is_edit", "file_signature"):
            conn.execute(f"ALTER TABLE tracks DROP COLUMN {col}")
    db.migrate(conn)
    assert "2026-12-02-logic-formats" in db.applied_named(conn)
    assert "audio_format" in db._columns(conn, "tracks")


def test_unknown_additive_migration_from_a_newer_app_is_fine(tmp_path):
    conn = fresh(tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO schema_migrations (name, additive) VALUES ('from-the-future', 1)")
    db.migrate(conn)      # opens: it only added things
    assert db.compat_version(conn) == 18


def test_breaking_change_from_a_newer_app_is_refused(tmp_path):
    conn = fresh(tmp_path)
    with db.tx(conn):
        conn.execute("INSERT INTO schema_migrations (name, additive) VALUES ('renames-everything', 0)")
        db._set_compat(conn, 19)
    with pytest.raises(RuntimeError, match="newer DJ Crate"):
        db.migrate(conn)


def test_old_1_0_library_upgrades(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "old.db")
    monkeypatch.setattr(db, "SCHEMA_VERSION", 18)   # a library as DJ Crate 1.0 left it
    db.migrate(conn)
    monkeypatch.undo()
    assert db.compat_version(conn) == 18 and not (db.applied_named(conn) & {"2026-12-02-logic-formats", "2026-12-03-artists"})
    backups = []
    db.migrate(conn, backup_fn=backups.append)
    assert backups == [18] and db.applied_named(conn) >= {"2026-12-02-logic-formats", "2026-12-03-artists"}
    assert "artists" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_migration_names_are_unique_and_dated():
    """Two branches picking the same name would make one of their migrations silently skipped."""
    import re
    names = [n for n, _ in db.NAMED.values()]
    assert len(names) == len(set(names)), f"duplicate migration names: {sorted(n for n in names if names.count(n) > 1)}"
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}-[a-z0-9-]+", n) for n in names), names
    assert sorted(db.NAMED) == list(range(db.LEGACY_COUNT + 1, len(db.MIGRATIONS) + 1))   # every later step is named


def test_earlier_undated_names_are_carried_over(tmp_path):
    conn = fresh(tmp_path)
    with db.tx(conn):    # a library that ran the version where names had no date
        conn.execute("DELETE FROM schema_migrations")
        conn.execute("INSERT INTO schema_migrations (name, additive) VALUES ('logic-formats', 1), ('artists', 1)")
    db.migrate(conn)      # nothing re-applied (that would fail: the tables exist)
    assert {r[0] for r in conn.execute("SELECT name FROM schema_migrations")} >= {"2026-12-02-logic-formats", "2026-12-03-artists"}
    assert not {"logic-formats", "artists"} & {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
