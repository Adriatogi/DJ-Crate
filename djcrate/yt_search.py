"""'Find YouTube link': top results with length match and mix-label warnings.
It only suggests; you always pick the link."""

import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
from urllib.parse import quote_plus

from . import db, tools
from .downloader import classify_error, friendly
from .errors import AppError

log = logging.getLogger("djcrate.yt_search")

CLOSE_MS = 3000
RESULTS = 5
CACHE_DAYS = 7
AHEAD_DEFAULT = 3
AHEAD_MAX = 10
AHEAD_GAP_S = 2.0          # pause between background searches
RATE_LIMIT_PAUSE_S = 180   # stop searching ahead this long after YouTube pushes back

# Version words that mean "a different recording/edit than the one on Spotify".
MIX_LABELS = [
    "extended mix", "extended", "radio edit", "club mix", "original mix", "remix", "vip", "bootleg", "edit",
    "live", "acoustic", "instrumental", "acapella", "a cappella", "sped up", "slowed", "nightcore", "reverb",
    "8d", "cover", "karaoke", "bass boosted", "remastered", "remaster", "clean", "dirty", "music video",
    # live performances that happen to match the length (e.g. "We Outside | A COLORS SHOW")
    "colors show", "tiny desk", "live session", "live performance", "performance", "concert", "unplugged",
    # fan edits that keep the length
    "dance video", "432hz", "432 hz",
]


def _labels(text: str) -> set[str]:
    low = (text or "").lower()
    found = set()
    for label in sorted(MIX_LABELS, key=len, reverse=True):
        pattern = r"\b" + re.escape(label) + r"\b"
        if re.search(pattern, low) and not any(label in f for f in found):
            found.add(label)
    return found


def mix_flags(spotify_title: str, result_title: str) -> list[str]:
    want, got = _labels(spotify_title), _labels(result_title)
    flags = [f"Says “{l.title()}” — not in the Spotify title" for l in sorted(got - want)]
    flags += [f"Missing “{l.title()}”" for l in sorted(want - got)]
    return flags


def match_flags(track: dict, result: dict) -> list[str]:
    """Is this result even the same song? Same length is not enough (e.g. another song by the same artist)."""
    from . import cutting
    flags = []
    text = f" {db.normalize(result.get('title'))} "
    want = cutting.clean_title(track.get("title"))
    if want and f" {want} " not in text:
        flags.append(f"Title doesn't say “{track.get('title')}”")
    artists = [db.normalize(a) for a in re.split(r",|&", track.get("artists") or "")]
    where = f"{text}{db.normalize(result.get('channel'))} "
    if artists and not any(a and f" {a} " in where for a in artists):
        flags.append("Artist isn't in the title or channel")
    return flags


def query_for(track: dict) -> str:
    return f"{track.get('artists', '')} - {track.get('title', '')}".strip(" -")


def search_url(track: dict) -> str:
    return "https://www.youtube.com/results?search_query=" + quote_plus(query_for(track))


def rate_limited(stderr: str) -> bool:
    low = (stderr or "").lower()
    return classify_error(stderr) == "rate_limited" or "not a bot" in low or "not a robot" in low


class RateLimited(AppError):
    pass


def _run_search(track: dict) -> list[dict]:
    q = query_for(track)
    cmd = [*tools.ytdlp_cmd(), "--flat-playlist", "-J", "--no-warnings", "--socket-timeout", "20", f"ytsearch{RESULTS}:{q}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise AppError("search_failed", "YouTube search timed out.", 502, search_url=search_url(track))
    if out.returncode != 0:
        if rate_limited(out.stderr):
            log.warning("Search rate-limited: %s", out.stderr[-300:])
            raise RateLimited("rate_limited", "YouTube is rate-limiting searches right now — wait a few minutes, or open the search in your browser.",
                              429, search_url=search_url(track), reason="rate_limited")
        code = classify_error(out.stderr)
        log.warning("Search failed (%s): %s", code, out.stderr[-500:])
        msg = friendly(code) if code != "unknown" else "YouTube search failed."
        raise AppError("search_failed", msg, 502, search_url=search_url(track), reason=code)
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError:
        raise AppError("search_failed", "YouTube search returned something unexpected.", 502, search_url=search_url(track))
    results = []
    for e in data.get("entries") or []:
        if not e or not e.get("id"):
            continue
        results.append({
            "url": e.get("url") if str(e.get("url", "")).startswith("http") else f"https://www.youtube.com/watch?v={e['id']}",
            "title": e.get("title") or "",
            "channel": e.get("channel") or e.get("uploader") or "",
            "duration_ms": int(e["duration"] * 1000) if e.get("duration") else None,
        })
    return results


# Upload labels that aren't part of the song's title: "(Official Video)", "[Lyrics]", "| 4K"…
_UPLOAD_NOISE = re.compile(
    r"\s*[(\[]\s*(official\s*)?(music\s*)?(video|audio|visuali[sz]er|lyrics?|lyric\s*video|hd|hq|4k|explicit|clean)"
    r"(\s*(video|version))?\s*[)\]]|\s*\|\s*[^|]*$", re.I)


def _channel_artist(name: str) -> str:
    """A channel's name as an artist: "Kendrick Lamar - Topic" or "KendrickLamarVEVO" -> the artist."""
    name = re.sub(r"\s*-\s*topic$", "", name or "", flags=re.I)
    name = re.sub(r"vevo$|\s*\(?official\)?$", "", name, flags=re.I)
    return name.strip()


def link_info(url: str) -> dict:
    """What a link says the song is (for Add track with just a link): title, artists, length.
    YouTube music uploads usually name the track and artist; otherwise "Artist - Title (Official Video)"."""
    cmd = [*tools.ytdlp_cmd(), "-J", "--no-playlist", "--skip-download", "--no-warnings", "--socket-timeout", "20", url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise AppError("link_failed", "Looking up that link timed out.", 502)
    if out.returncode != 0:
        if rate_limited(out.stderr):
            raise RateLimited("rate_limited", "YouTube is rate-limiting right now. Try again in a few minutes, or type the title.", 429)
        code = classify_error(out.stderr)
        raise AppError("link_failed", friendly(code) if code != "unknown" else "Couldn't read that link.", 502, reason=code)
    try:
        d = json.loads(out.stdout)
    except json.JSONDecodeError:
        raise AppError("link_failed", "That link returned something unexpected.", 502)
    listed = d.get("artists") or ([d["artist"]] if d.get("artist") else [])
    title, artists = (d.get("track") or "").strip(), ", ".join(dict.fromkeys(a.strip() for a in listed if a and a.strip()))
    if not title:
        raw = _UPLOAD_NOISE.sub("", d.get("title") or "").strip()
        if " - " in raw:      # the usual upload title: "Artist - Title"
            guess, _, title = raw.partition(" - ")
            artists = artists or guess.strip()
        else:
            title = raw
        title = _UPLOAD_NOISE.sub("", title).strip()
    if not artists:
        artists = _channel_artist(d.get("uploader") or d.get("channel") or "")
    return {"title": title or (d.get("title") or "").strip(), "artists": artists,
            "duration_ms": int(d["duration"] * 1000) if d.get("duration") else None}


def _annotate(track: dict, raw: list[dict]) -> list[dict]:
    """Length match + mix-label warnings, computed fresh so they follow the song's current info."""
    target = track.get("duration_ms")
    out = []
    for r in raw:
        diff = (r["duration_ms"] - target) if (r.get("duration_ms") is not None and target) else None
        out.append({**r, "diff_ms": diff, "close": diff is not None and abs(diff) <= CLOSE_MS,
                    "flags": mix_flags(track.get("title", ""), r.get("title") or "") + match_flags(track, r)})
    return out


def cached(conn, track: dict) -> tuple[list[dict], float] | None:
    row = conn.execute("SELECT * FROM yt_search_cache WHERE track_id = ?", (track["id"],)).fetchone()
    if not row or row["query"] != query_for(track) or time.time() - row["fetched_at"] > CACHE_DAYS * 86400:
        return None
    return json.loads(row["results_json"]), row["fetched_at"]


def _store(conn, track: dict, raw: list[dict]) -> float:
    now = time.time()
    try:
        conn.execute(
            "INSERT INTO yt_search_cache (track_id, query, results_json, fetched_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(track_id) DO UPDATE SET query = excluded.query, results_json = excluded.results_json, fetched_at = excluded.fetched_at",
            (track["id"], query_for(track), json.dumps(raw), now),
        )
    except sqlite3.OperationalError:
        log.info("Couldn't save the search (read-only library); showing it anyway")
    return now


def search(track: dict, conn=None, refresh: bool = False) -> dict:
    """Saved results if we have fresh ones (same artist/title, under a week old), else search."""
    hit = cached(conn, track) if conn is not None and not refresh else None
    if hit:
        raw, fetched_at = hit
    else:
        raw = _run_search(track)
        fetched_at = _store(conn, track, raw) if conn is not None else time.time()
    return {"query": query_for(track), "search_url": search_url(track), "results": _annotate(track, raw),
            "cached_at": fetched_at if hit else None}


class Prefetcher:
    """Searches the next few songs in the background so Find opens instantly.

    One search at a time with a gap between them; skips songs that already have
    a link or saved results; stops for a few minutes if YouTube rate-limits."""

    def __init__(self, state):
        self.state = state
        self.queue: list[int] = []
        self.cond = threading.Condition()
        self.paused_until = 0.0
        self.ytm_paused_until = 0.0   # YouTube Music pushed back: skip its pre-load (YouTube searches go on)
        self.gen = None               # state.generation of the library the queued ids belong to
        self.thread = None
        self.hold = lambda: False     # True while Auto-fill runs: it does the searching then

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="search-ahead", daemon=True)
        self.thread.start()

    @property
    def paused(self) -> bool:
        return time.time() < self.paused_until

    def request(self, track_ids: list[int], limit: int) -> int:
        if self.paused or limit <= 0:
            return 0
        ids = [t for t in track_ids if t][:limit]
        with self.cond:
            self.queue = ids  # newest request wins: you've moved on down the list
            self.gen = self.state.generation
            self.cond.notify()
        return len(ids)

    def reset(self) -> None:
        """Another library opened: the queued ids are the old library's. (The rate-limit pause stays.)"""
        with self.cond:
            self.queue = []
            self.gen = None

    def wake(self):
        with self.cond:
            self.cond.notify()

    def pause(self):
        self.paused_until = time.time() + RATE_LIMIT_PAUSE_S
        with self.cond:
            self.queue = []
        log.warning("Search-ahead paused for %ss (rate-limited)", RATE_LIMIT_PAUSE_S)

    def step(self) -> bool:
        """Search the next queued song. Returns False when there was nothing to do."""
        with self.cond:
            if not self.queue or self.paused or self.hold():
                return False
            tid, gen = self.queue.pop(0), self.gen
        if self.state.status != "ok":
            return False
        conn = self.state.conn()
        try:
            if gen != self.state.generation:
                self.reset()   # queued in another library
                return False
            row = conn.execute("SELECT * FROM tracks WHERE id = ?", (tid,)).fetchone()
            if not row or (row["source_url"] or "").strip():
                return True
            track = dict(row)
            if cached(conn, track):
                return True
            try:
                raw = _run_search(track)
                if gen != self.state.generation:
                    return True   # switched libraries mid-search: save nothing
                _store(conn, track, raw)
                log.info("Searched ahead: %s", query_for(track))
                if time.time() >= self.ytm_paused_until and db.get_setting(conn, "clean_check_on", "1") == "1":
                    # Also pre-load YouTube Music's answer, so Find can mark clean versions without waiting.
                    from . import ytmusic
                    try:
                        ytmusic.search_songs(ytmusic.find_query(track))
                    except ytmusic.YTMError as e:
                        self.ytm_paused_until = time.time() + RATE_LIMIT_PAUSE_S
                        log.info("Couldn't pre-load YouTube Music for %s (not trying for %ss): %s",
                                 query_for(track), RATE_LIMIT_PAUSE_S, e)
            except RateLimited:
                self.pause()
            except AppError as e:
                log.info("Search-ahead skipped %s: %s", tid, e.message)
        finally:
            conn.close()
        return True

    def _loop(self):
        while True:
            with self.cond:
                while not self.queue or self.paused or self.hold():
                    self.cond.wait(timeout=5)
            try:
                if self.step():
                    time.sleep(AHEAD_GAP_S)
            except Exception:
                log.exception("Search-ahead error")
