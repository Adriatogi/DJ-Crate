"""Daily database backups, pre-migration backups, restore. (Moving or sharing a library: exchange.py.)

These cover DJ Crate's own data only. Rekordbox backs itself up separately.
"""

import datetime as dt
import os
import logging
import sqlite3
import time
from pathlib import Path

from . import db
from .errors import AppError

log = logging.getLogger("djcrate.backup")

KEEP_DAILY = 14


def _snapshot(src_db: Path, dest: Path) -> None:
    """Consistent copy even while the app is writing (sqlite backup API)."""
    src = sqlite3.connect(src_db)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


def list_backups(state) -> list[dict]:
    if not state.library_reachable() or not state.backup_dir.is_dir():
        return []
    items = []
    for p in sorted(state.backup_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        items.append({
            "name": p.name,
            "size": p.stat().st_size,
            "modified": dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    return items


def daily_backup(state) -> Path | None:
    if state.status != "ok" or state.read_only or not state.db_path.exists():
        return None
    dest = state.backup_dir / f"daily-{dt.date.today().isoformat()}.db"
    if dest.exists():
        return None
    _snapshot(state.db_path, dest)
    dailies = sorted(state.backup_dir.glob("daily-*.db"))
    for old in dailies[:-KEEP_DAILY]:
        old.unlink(missing_ok=True)
    log.info("Daily backup written: %s", dest.name)
    return dest


def premigration_backup(state, from_version: int) -> Path:
    dest = state.backup_dir / f"pre-migration-v{from_version}-{time.strftime('%Y%m%d-%H%M%S')}.db"
    _snapshot(state.db_path, dest)
    log.info("Pre-migration backup written: %s", dest.name)
    return dest


def restore_backup(state, name: str) -> None:
    src = (state.backup_dir / name).resolve()
    if src.parent != state.backup_dir.resolve() or not src.exists():
        raise AppError("not_found", "That backup doesn't exist.", 404)
    check = sqlite3.connect(src)
    try:
        if not db.integrity_ok(check):
            raise AppError("backup_corrupt", "That backup is damaged too. Pick an older one.")
    finally:
        check.close()
    _swap_in(state, src, keep_old=f"djcrate.db.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    log.info("Restored database from %s", name)


def _swap_in(state, src: Path, keep_old: str | None = None) -> None:
    """Put `src` in place of the library's database without ever leaving it with none: the copy is made
    next to it first (a full disk or unplugged drive fails here, with the old one untouched), then swapped
    in one step. `keep_old` keeps the old database under that name."""
    new = state.db_path.with_name("djcrate.db.new")
    new.unlink(missing_ok=True)
    try:
        _snapshot(src, new)
    except Exception:
        new.unlink(missing_ok=True)
        raise
    if keep_old and state.db_path.exists():
        import shutil
        shutil.copy2(state.db_path, state.db_path.with_name(keep_old))   # a plain copy: it may be too damaged to read
    for suffix in ("-wal", "-shm"):
        Path(str(state.db_path) + suffix).unlink(missing_ok=True)
    os.replace(new, state.db_path)
