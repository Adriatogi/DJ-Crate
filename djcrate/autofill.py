"""Auto-fill links: for the songs in a view that need a link, use the top Find result
that is fully green (length within CLOSE_MS of Spotify's and no version warnings like
"Remix", "Live" or "Clean"). Songs without one stay in Needs Link for you to pick.

Runs only when you click it, one fresh search at a time (it never relies on saved results),
pauses when YouTube rate-limits, never touches a song that already has a link, and
never downloads: filled songs get an "Auto" marker until you download or edit them.
"""

import logging
import re
import threading
import time

from . import db, yt_search
from .errors import AppError

log = logging.getLogger("djcrate.autofill")

GAP_S = 1.0   # between two YouTube searches (the clean check and search-ahead wait while a run goes)

# A song that needs a link: no link, and nothing downloaded for it.
NEEDS_LINK = "coalesce(t.source_url, '') = '' AND t.download_status NOT IN ('done', 'missing')"


def source_rank(track: dict, result: dict) -> int:
    """Prefer the official upload: the artist's Topic channel, then the artist's own channel,
    then an "Official Audio/Video" title, then anything else (fan re-uploads are fine, just last)."""
    artists = [db.normalize(a) for a in re.split(r",|&", track.get("artists") or "") if db.normalize(a)]
    channel = db.normalize(result.get("channel"))
    title = db.normalize(result.get("title"))
    mine = any(f" {a} " in f" {channel} " for a in artists)
    if mine and channel.endswith(" topic"):
        return 0
    if mine:
        return 1
    if "official audio" in title or "official video" in title:
        return 2
    return 3


def pick(results: list[dict], track: dict | None = None) -> dict | None:
    """The best fully green result (official first, then YouTube's order), or None if none is."""
    green = [r for r in results if r.get("close") and not r.get("flags")]
    if not green:
        return None
    return min(green, key=lambda r: source_rank(track or {}, r)) if track else green[0]


def _mmss(ms: int) -> str:
    return f"{ms // 60000}:{ms // 1000 % 60:02d}"


def why_not(results: list[dict], track: dict) -> str:
    """Why no result was safe to pick, in words (shown after a run, for each song left)."""
    if not results:
        return "YouTube found nothing for it."
    if not track.get("duration_ms"):
        return "It has no length from Spotify to check the results against."
    close = [r for r in results if r.get("close")]
    if close:
        return f"The results with the right length look like a different version ({close[0]['flags'][0]})."
    timed = [r for r in results if r.get("diff_ms") is not None]
    if not timed:
        return "None of the results showed a length."
    best = min(timed, key=lambda r: abs(r["diff_ms"]))
    return (f"No result is the same length: the closest is {_mmss(best['duration_ms'])}, "
            f"Spotify's is {_mmss(track['duration_ms'])}.")


class AutoFiller:
    def __init__(self, state, on_fill=None, on_done=None):
        self.state = state
        self.on_fill = on_fill            # called after a link is filled (wakes the clean check)
        self.on_done = on_done            # called when a run ends (the clean check and search-ahead carry on)
        self.lock = threading.Lock()
        self.wake_event = threading.Event()
        self.queue: list[int] = []
        self.run: dict | None = None      # the current (or last) run
        self.paused_until = 0.0
        self.gen = None                   # state.generation of the library the queue belongs to
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="autofill", daemon=True)
        self.thread.start()

    # ------------------------------------------------------------ control

    def begin(self, track_ids: list[int], view: str) -> dict:
        with self.lock:
            if self.run and self.run["running"]:
                raise AppError("autofill_busy", "Auto-fill is already running. Stop it first, or wait for it to finish.", 409)
            self.queue = list(dict.fromkeys(track_ids))
            self.gen = self.state.generation
            self.run = {"running": bool(self.queue), "view": view, "total": len(self.queue), "done": 0, "filled": 0,
                        "unsure": 0, "failed": 0, "started_at": time.time(), "finished_at": None if self.queue else time.time(),
                        "stopped": False, "left": []}   # left: the songs it couldn't fill, and why
        self.wake_event.set()
        return self.status()

    def stop(self) -> dict:
        with self.lock:
            self.queue = []
            if self.run and self.run["running"]:
                self.run.update(running=False, stopped=True, finished_at=time.time())
        self._done()
        return self.status()

    def _done(self) -> None:
        if self.on_done:
            try:
                self.on_done()
            except Exception:
                log.exception("Auto-fill on_done failed")

    def reset(self) -> None:
        """Another library opened: its song ids mean nothing here, so drop the queue and the run.
        (The rate-limit pause stays: that's about YouTube, not the library.)"""
        with self.lock:
            self.queue = []
            self.run = None
            self.gen = None

    def status(self) -> dict | None:
        with self.lock:
            if not self.run:
                return None
            out = {**self.run, "paused_until": self.paused_until if time.time() < self.paused_until else None}
        if out["running"] and out["done"]:
            # From the pace so far (pauses included, so it's honest after YouTube pushes back).
            per_song = (time.time() - out["started_at"]) / out["done"]
            out["eta_s"] = round(per_song * (out["total"] - out["done"]))
        return out

    def running(self) -> bool:
        with self.lock:
            return bool(self.run and self.run["running"])

    # ------------------------------------------------------------ work

    def step(self) -> bool:
        """Handle the next song. True if it did something, False if idle or paused."""
        if time.time() < self.paused_until or self.state.status != "ok" or self.state.read_only:
            return False
        with self.lock:
            if not self.queue:
                return False
            tid, gen = self.queue[0], self.gen
        conn = self.state.conn()
        searched = False
        if gen != self.state.generation:
            # The library changed since this run began: these ids belong to the other one.
            conn.close()
            log.info("Auto-fill dropped: the library changed")
            self.reset()
            return False
        try:
            row = conn.execute(f"SELECT t.* FROM tracks t WHERE t.id = ? AND {NEEDS_LINK} AND {db.ACTIVE}", (tid,)).fetchone()
            outcome = "skipped"
            if row:
                track = dict(row)
                searched = True
                try:
                    # Always a fresh search, never saved results: running it again (e.g. after Undo) looks again.
                    # The fresh results are saved, so Find opens instantly afterwards.
                    results = yt_search.search(track, conn, refresh=True)["results"]
                    found = pick(results, track)
                    reason = None if found else why_not(results, track)
                except yt_search.RateLimited:
                    self.paused_until = time.time() + yt_search.RATE_LIMIT_PAUSE_S
                    log.warning("Auto-fill paused for %ss (YouTube is rate-limiting searches)", yt_search.RATE_LIMIT_PAUSE_S)
                    return False   # same song again after the pause
                except AppError as e:
                    log.info("Auto-fill couldn't search %s: %s", tid, e.message)
                    found, outcome, reason = None, "failed", f"The search didn't work: {e.message}"
                if found and self.state.generation != gen:
                    found, outcome = None, "skipped"   # switched mid-search: write nothing
                if found:
                    with db.tx(conn):
                        cur = conn.execute(
                            "UPDATE tracks SET source_url = ?, link_auto = 1, updated_at = datetime('now') "
                            "WHERE id = ? AND coalesce(source_url, '') = ''", (found["url"], tid))
                    outcome = "filled" if cur.rowcount else "skipped"
                    if cur.rowcount:
                        log.info("Auto-filled %s – %s: %s", track["artists"], track["title"], found["url"])
                        if self.on_fill:
                            self.on_fill()
                elif outcome != "failed":
                    outcome = "unsure"
        finally:
            conn.close()
        with self.lock:
            if self.gen != gen:
                return True   # reset meanwhile: the queue and run are the new library's now
            if self.queue and self.queue[0] == tid:
                self.queue.pop(0)
            if self.run and self.run["running"]:
                self.run["done"] += 1
                if outcome in ("filled", "unsure", "failed"):
                    self.run[outcome] += 1
                if outcome in ("unsure", "failed") and len(self.run["left"]) < 500:
                    self.run["left"].append({"id": tid, "title": track["title"], "artists": track["artists"],
                                             "reason": reason, "failed": outcome == "failed"})
                if not self.queue:
                    self.run.update(running=False, finished_at=time.time())
            ended = not (self.run and self.run["running"])
        if ended:
            self._done()
        elif searched:
            time.sleep(GAP_S)
        return True

    def _loop(self):
        while True:
            try:
                if self.step():
                    continue
            except Exception:
                log.exception("Auto-fill error")
                with self.lock:   # don't get stuck on one song
                    if self.queue:
                        self.queue.pop(0)
            self.wake_event.wait(5)
            self.wake_event.clear()
