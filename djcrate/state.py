"""The currently open library: path, database, lock, and its health.

Everything that touches the library asks `state` for a connection, so when the
library is missing / locked by another Mac / corrupt, every route fails the same
clear way and the UI can show the right dialog.
"""

import collections
import json
import logging
import os
import platform
import shutil
import subprocess
import threading
import time
import sqlite3
import uuid
from pathlib import Path

from . import backup, db
from .errors import AppError

log = logging.getLogger("djcrate.state")

DJ_DIR_NAME = ".djcrate"


def computer_name() -> str:
    try:
        out = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=2)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return platform.node() or "this Mac"


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _same_folder(a: str, b: str) -> bool:
    """The same folder, even typed with different capitals (Mac disks ignore case)."""
    try:
        return a == b or os.path.samefile(a, b)
    except OSError:
        return False


def _still_owned(owner: Path, lib_id: str) -> bool:
    """Does the folder that had this id still have it? If its drive is unplugged we can't tell,
    so it counts as still there: the copy opened now gets its own id rather than taking the logins."""
    parts = owner.parts
    if len(parts) > 2 and parts[1] == "Volumes" and not Path("/Volumes", parts[2]).is_dir():
        return True
    return _holds_library_id(owner, lib_id)


def _holds_library_id(folder: Path, lib_id: str) -> bool:
    """Is `folder` still a library with this id? (read-only peek; unsure counts as no)"""
    path = folder / DJ_DIR_NAME / "djcrate.db"
    if not path.exists():
        return False
    try:
        c = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            row = c.execute("SELECT value FROM settings WHERE key = 'library_id'").fetchone()
        finally:
            c.close()
        return bool(row) and row[0] == lib_id
    except Exception:
        return False


class AppState:
    def __init__(self):
        self.library: Path | None = None
        self.status = "needs_library"
        self.error = ""
        self.read_only = False
        self.lock_info: dict | None = None
        self.interrupted_jobs = 0
        self.host = computer_name()
        self.app_errors: collections.deque = collections.deque(maxlen=50)
        self._lock = threading.RLock()
        self.on_opened = []  # callbacks run after a library opens successfully
        # Bumped every time a library opens or closes. Background work notes it when it starts and
        # drops its result if it changed, so nothing from library A is ever written into library B.
        self.generation = 0
        self._lock_checked = 0.0

    # ------------------------------------------------------------ paths

    @property
    def dj_dir(self) -> Path:
        return self.library / DJ_DIR_NAME

    @property
    def db_path(self) -> Path:
        return self.dj_dir / "djcrate.db"

    @property
    def tmp_dir(self) -> Path:
        return self.dj_dir / "tmp"

    @property
    def backup_dir(self) -> Path:
        return self.dj_dir / "backups"

    @property
    def lock_path(self) -> Path:
        return self.dj_dir / "lock.json"

    def abs_path(self, rel: str | None) -> Path | None:
        if not rel:
            return None
        p = Path(rel)
        return p if p.is_absolute() else self.library / p

    def rel_path(self, p: Path) -> str:
        """Paths inside the library are stored relative so the folder can move."""
        try:
            return str(Path(p).resolve().relative_to(self.library.resolve()))
        except ValueError:
            return str(Path(p).resolve())

    def library_reachable(self) -> bool:
        return self.library is not None and self.library.is_dir()

    # ------------------------------------------------------------ open/close

    def open(self, path: Path, *, take_over=False, read_only=False) -> None:
        with self._lock:
            self.release_lock()
            self.generation += 1
            path = Path(path).expanduser()
            self.library = path
            self.read_only = read_only
            self.lock_info = None
            self.error = ""
            if not path.is_dir():
                self.status = "library_missing"
                return
            new_library = not (path / DJ_DIR_NAME / "djcrate.db").exists()
            try:
                self.dj_dir.mkdir(exist_ok=True)
                self.tmp_dir.mkdir(exist_ok=True)
                self.backup_dir.mkdir(exist_ok=True)
            except OSError as e:
                self.status = "library_missing"
                self.error = f"Can't write to the library folder: {e}"
                return

            if not read_only and not take_over:
                other = self._foreign_lock()
                if other:
                    self.status = "lock_conflict"
                    self.lock_info = other
                    return

            if not new_library:
                # Not SQLite at all, empty (a failed copy, a cloud placeholder) or damaged: offer the backups,
                # never open it as a fresh empty library.
                try:
                    conn = db.connect(self.db_path)
                    try:
                        ok = db.integrity_ok(conn) and db.has_tracks_table(conn)
                    finally:
                        conn.close()
                except sqlite3.DatabaseError:
                    ok = False
                if not ok:
                    self.status = "db_corrupt"
                    self.error = "The DJ Crate database in this library is damaged."
                    return

            if read_only:
                # Read-only never writes: no upgrade under the Mac that has it open.
                try:
                    conn = db.connect(self.db_path)
                    try:
                        behind = db.needs_migration(conn)
                        newer = db.too_new(conn)
                    finally:
                        conn.close()
                except sqlite3.DatabaseError as e:
                    self.status, self.error = "db_corrupt", str(e)
                    return
                if newer:
                    self.status, self.read_only = "migration_failed", False
                    self.error = ("This library was changed by a newer DJ Crate in a way this version can't read. "
                                  "Update the app.")
                    return
                if behind:
                    self.status = "lock_conflict"
                    self.lock_info = self._foreign_lock()
                    self.read_only = False
                    self.error = ("This version of DJ Crate needs to update the library first, which it can't do read-only. "
                                  "Quit DJ Crate on the other Mac and open it here, or Take over.")
                    return
                self.status = "ok"
                from .libraries import remember
                remember(path)
                log.info("Opened library %s (read_only=True)", path)
            else:
                if not self._open_for_writing(path):
                    return
        self._run_opened()

    def _open_for_writing(self, path: Path) -> bool:
        """Migrate, lock, recover, id. False (with the status set) if it couldn't be opened."""
        try:
            conn = db.connect(self.db_path)
        except sqlite3.DatabaseError as e:
            self.status, self.error = "db_corrupt", str(e)
            return False
        try:
            db.migrate(conn, backup_fn=lambda v: backup.premigration_backup(self, v))
        except Exception as e:
            log.exception("Migration failed")
            self.status = "migration_failed"
            self.error = str(e)
            return False
        finally:
            conn.close()
        self._write_lock()
        try:
            self._recover_interrupted()
            self._ensure_library_id()
        except sqlite3.DatabaseError as e:
            log.exception("Library open failed")
            self.release_lock()
            self.status, self.error = "db_corrupt", str(e)
            return False
        self.status = "ok"
        from .libraries import remember
        remember(path)
        log.info("Opened library %s (read_only=False)", path)
        return True

    def _run_opened(self) -> None:
        for cb in self.on_opened:
            try:
                cb()
            except Exception:
                log.exception("on_opened callback failed")

    def close(self) -> None:
        """Back to the library picker (switching libraries)."""
        with self._lock:
            self.release_lock()
            self.generation += 1
            self.status = "choose_library"
            self.read_only = False
            self.lock_info = None
            self.error = ""
            self.interrupted_jobs = 0

    def _ensure_library_id(self) -> None:
        """A stable id per library, used to keep Spotify and Genius logins (Keychain) separate.

        A copied library folder carries the same id, so this Mac remembers which folder owns each id:
        if the folder that owns it is still there, the copy is a separate library and gets its own id
        (and logs in again). If the owner is gone, the library was moved, so it keeps its id and logins."""
        from .config import load_config, update_config
        conn = db.connect(self.db_path)
        try:
            lib_id = db.get_setting(conn, "library_id")
            owners = dict(load_config().get("library_ids") or {})
            here = str(self.library.resolve())
            owner = owners.get(lib_id) if lib_id else None
            if lib_id and owner and not _same_folder(owner, here) and _still_owned(Path(owner), lib_id):
                log.info("Library %s is a copy of %s: giving it its own id (separate logins)", here, owner)
                lib_id = None
            if not lib_id:
                lib_id = uuid.uuid4().hex
                db.set_setting(conn, "library_id", lib_id)
            if owners.get(lib_id) != here:
                owners[lib_id] = here
                update_config(library_ids=owners)
        finally:
            conn.close()

    def library_id(self) -> str | None:
        if self.status != "ok":
            return None
        conn = db.connect(self.db_path)
        try:
            return db.get_setting(conn, "library_id")
        finally:
            conn.close()

    def _foreign_lock(self) -> dict | None:
        try:
            info = json.loads(self.lock_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        if info.get("host") == self.host:
            if info.get("pid") == os.getpid() or not pid_alive(int(info.get("pid", 0))):
                return None  # ours, or stale from a crash
        return info

    def _write_lock(self) -> None:
        info = {"host": self.host, "pid": os.getpid(), "since": time.strftime("%Y-%m-%d %H:%M")}
        try:
            self.lock_path.write_text(json.dumps(info))
        except OSError:
            log.exception("Couldn't write lock file")

    def release_lock(self) -> None:
        if self.library is None or self.read_only:
            return
        try:
            info = json.loads(self.lock_path.read_text())
            if info.get("host") == self.host and info.get("pid") == os.getpid():
                self.lock_path.unlink()
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass

    def _recover_interrupted(self) -> None:
        """After a crash/quit mid-download: clear temp files, park running jobs."""
        try:
            for child in self.tmp_dir.iterdir():
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
        except OSError:
            log.exception("Couldn't clean tmp dir")
        conn = db.connect(self.db_path)
        try:
            with db.tx(conn):
                cur = conn.execute(
                    "UPDATE jobs SET status = 'interrupted', progress = 0, stage = '' WHERE status = 'running'"
                )
                conn.execute(
                    "UPDATE tracks SET download_status = 'queued' WHERE id IN (SELECT track_id FROM jobs WHERE status = 'interrupted')"
                )
            self.interrupted_jobs = conn.execute("SELECT count(*) FROM jobs WHERE status = 'interrupted'").fetchone()[0]
            if cur.rowcount:
                log.info("%d downloads were interrupted", cur.rowcount)
        finally:
            conn.close()

    # ------------------------------------------------------------ access

    def conn(self):
        if self.status != "ok":
            raise AppError("library_unavailable", "The library isn't open.", 409)
        if not self.library_reachable():
            self.status = "library_missing"
            raise AppError("library_missing", "Library not found — reconnect the drive or choose the folder.", 409)
        conn = db.connect(self.db_path)
        if self.read_only:
            conn.execute("PRAGMA query_only = ON")   # a safety net: nothing can write while another Mac owns it
        return conn

    def check_taken_over(self) -> bool:
        """Did another Mac take this library over while it's open here? (checked at most every 15 s)
        Then stop writing to it: back to the "open somewhere else" screen."""
        if self.status != "ok" or self.read_only or time.time() - self._lock_checked < 15:
            return False
        self._lock_checked = time.time()
        try:
            info = json.loads(self.lock_path.read_text())
        except FileNotFoundError:
            self._write_lock()   # ours went missing (e.g. a sync tool): put it back
            return False
        except (json.JSONDecodeError, OSError):
            return False
        if info.get("host") == self.host and info.get("pid") == os.getpid():
            return False
        with self._lock:
            log.warning("Library %s was taken over by %s", self.library, info.get("host"))
            self.generation += 1
            self.status = "lock_conflict"
            self.lock_info = info
            self.error = f"“{info.get('host') or 'Another Mac'}” took over this library, so this Mac stopped changing it."
        return True

    def record_error(self, message: str, detail: str = "") -> None:
        self.app_errors.appendleft({"time": time.strftime("%H:%M:%S"), "message": message, "detail": detail})


state = AppState()
