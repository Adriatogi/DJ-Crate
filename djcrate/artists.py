"""Artists: who is on each song, so you can browse by artist (features count) and group artists
into Scenes.

A song's `tracks.artists` text ("Hit-Boy, SOB X RBE") stays exactly as it is: it's what goes into
the MP3 tags and Rekordbox. Artists are linked to songs on the side, in `track_artists`:

  * Spotify imports/re-syncs link by Spotify's artist IDs: exact, in order (first = main,
    the rest = featured).
  * Songs without Spotify info (Add track, Import folder, edits) link by name: a name that matches
    exactly one artist links; one that matches several, or that looks like several artists
    ("A & B", "A x B"), waits in No Artist for you to confirm. A new single name becomes a new artist.
  * Songs from before artists existed were split on ", " (how DJ Crate joined Spotify's names);
    those links are marked 'parsed' and a Spotify re-sync replaces them with exact ones.
  * "(feat. X)" in a title links X as featured when X is an artist you already have.
  * An edit's Made by links as its remixer.

Artists are not tied to Spotify: each can have one ID per platform (`artist_ids`), so other
importers (SoundCloud…) can plug in later. Renaming or merging changes DJ Crate only.
"""

import re

import logging

from . import db
from .errors import AppError

log = logging.getLogger("djcrate.artists")

FEAT_IN_TITLE = re.compile(r"[(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^)\]]+)[)\]]", re.I)
# Word separators need spaces around them, and " x " needs a name after it ("Lil Nas X & Drake" keeps its X).
SEPARATORS = re.compile(r"\s*(?:,|&|\+|/)\s*|\s+(?:feat\.?|ft\.?|featuring|with|and)\s+|\s+x\s+(?=[^\s,&+/])", re.I)
MULTI = re.compile(r",|&|\+|/|\s(?:x|feat\.?|ft\.?|featuring|with|and)\s", re.I)


# Names that contain a comma themselves. Songs from before artists existed only have the joined text
# ("A, B"), so these are kept whole instead of being split at the comma.
COMMA_NAMES = ("Tyler, The Creator", "Earth, Wind & Fire", "Crosby, Stills & Nash", "Crosby, Stills, Nash & Young",
               "Peter, Paul and Mary", "Emerson, Lake & Palmer", "Blood, Sweat & Tears")


def split_joined(text: str) -> list[str]:
    """Split DJ Crate's own ", "-joined Spotify names, keeping names that have a comma in them whole."""
    keep = {n.lower(): n for n in COMMA_NAMES}
    parts, rest = [], text
    while rest:
        for low, name in keep.items():
            if rest.lower().startswith(low) and (len(rest) == len(name) or rest[len(name):].startswith(", ")):
                parts.append(rest[:len(name)])
                rest = rest[len(name) + 2:]
                break
        else:
            # (No "X, The Y" rule: "Jay Worthy, The Alchemist" or "Drake, The Weeknd" are two artists.)
            head, _, tail = rest.partition(", ")
            parts.append(head)
            rest = tail
    return [p.strip() for p in parts if p.strip()]


def norm(name: str) -> str:
    """Matching key. Names made only of punctuation ("!!!", "???") normalize to nothing, so they
    keep their own (lowercased) text: otherwise they'd all be one artist."""
    return db.normalize(name) or (name or "").strip().lower()


# ---------------------------------------------------------------- artists

def by_name(conn, name: str) -> list:
    key = norm(name)
    # (Artists saved before the fallback above have an empty norm_name: match those by their text.)
    return conn.execute("SELECT * FROM artists WHERE norm_name = ? OR (norm_name = '' AND lower(trim(name)) = ?)",
                        (key, key)).fetchall()


def create(conn, name: str) -> int:
    name = (name or "").strip()
    if not name:
        raise AppError("bad_name", "Give the artist a name.")
    return conn.execute("INSERT INTO artists (name, norm_name) VALUES (?, ?)", (name, norm(name))).lastrowid


def platform_ids(conn, artist_id: int) -> dict:
    # Several IDs on one platform (merged entries): the newest one (e.g. picked with Find on Spotify) wins.
    return {r["platform"]: {"id": r["external_id"], "url": r["url"]}
            for r in conn.execute("SELECT * FROM artist_ids WHERE artist_id = ? ORDER BY rowid", (artist_id,))}


def get_or_create_platform(conn, platform: str, external_id: str, name: str, url: str | None = None) -> int:
    """The artist with this platform ID. A same-name artist with no ID on that platform is the same
    artist (it gets the ID); a same-name artist with a *different* ID there is someone else."""
    row = conn.execute("SELECT artist_id FROM artist_ids WHERE platform = ? AND external_id = ?", (platform, external_id)).fetchone()
    if row:
        return row["artist_id"]
    candidates = [a for a in by_name(conn, name) if platform not in platform_ids(conn, a["id"])]
    aid = candidates[0]["id"] if len(candidates) == 1 else create(conn, name)
    conn.execute("INSERT OR IGNORE INTO artist_ids (artist_id, platform, external_id, url) VALUES (?, ?, ?, ?)",
                 (aid, platform, external_id, url))
    return aid


def link(conn, track_id: int, artist_id: int, role: str = "main", position: int = 0, source: str = "manual") -> None:
    conn.execute("INSERT OR IGNORE INTO track_artists (track_id, artist_id, position, role, source) VALUES (?, ?, ?, ?, ?)",
                 (track_id, artist_id, position, role, source))


def cleanup(conn) -> int:
    """Remove artists left with no songs, no platform ID and no scene (e.g. guessed splits that a
    re-sync replaced). Artists you can still find on a platform or put in a scene stay."""
    return conn.execute(
        "DELETE FROM artists WHERE id NOT IN (SELECT artist_id FROM track_artists) "
        "AND id NOT IN (SELECT artist_id FROM artist_ids) AND id NOT IN (SELECT artist_id FROM scene_artists)").rowcount


# ---------------------------------------------------------------- linking songs

def link_spotify(conn, track_id: int, artist_list: list[dict]) -> None:
    """Spotify told us exactly who's on the song: replace guessed/older Spotify links (yours stay)."""
    if not artist_list:
        return
    if conn.execute("SELECT 1 FROM track_artists WHERE track_id = ? AND source = 'manual' AND role <> 'remixer'", (track_id,)).fetchone():
        return   # you set this song's artists yourself: Spotify doesn't override that
    conn.execute("DELETE FROM track_artists WHERE track_id = ? AND source IN ('spotify', 'parsed') AND role <> 'remixer'", (track_id,))
    for i, a in enumerate(artist_list):
        if not a.get("name"):
            continue
        aid = get_or_create_platform(conn, "spotify", a["id"], a["name"], a.get("url")) if a.get("id") else _single_or_new(conn, a["name"])
        if aid:
            link(conn, track_id, aid, "main" if i == 0 else "featured", i, "spotify")
    link_title_features(conn, track_id)


def _single_or_new(conn, name: str) -> int | None:
    """One artist with this name → them; none → a new artist; several → None (ask)."""
    found = by_name(conn, name)
    if len(found) == 1:
        return found[0]["id"]
    if not found:
        return create(conn, name)
    return None


def link_title_features(conn, track_id: int) -> None:
    """'Song (feat. X & Y)': link X and Y as featured, if they're artists you already have."""
    row = conn.execute("SELECT title FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if not row:
        return
    for m in FEAT_IN_TITLE.finditer(row["title"] or ""):
        for part in split(m.group(1)):
            found = by_name(conn, part)
            if len(found) == 1:
                link(conn, track_id, found[0]["id"], "featured", 50, "parsed")


COMMA_NAME_RE = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(COMMA_NAMES, key=len, reverse=True)) + r")(?!\w)", re.I)


def split(text: str) -> list[str]:
    """Split typed artist text ("A & B", "A x B", "A feat. B"), keeping COMMA_NAMES whole."""
    kept = []

    def hold(m):   # stand-in with no separator in it, put back after splitting
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"
    held = COMMA_NAME_RE.sub(hold, text or "")
    parts = [p.strip() for p in SEPARATORS.split(held) if p and p.strip()]
    return [re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], p) for p in parts]


def link_remixer(conn, track_id: int) -> None:
    """An edit's Made by is an artist too (you typed the name, so a new one is created if needed)."""
    row = conn.execute("SELECT remixer FROM tracks WHERE id = ?", (track_id,)).fetchone()
    conn.execute("DELETE FROM track_artists WHERE track_id = ? AND role = 'remixer'", (track_id,))
    if row and (row["remixer"] or "").strip():
        aid = _single_or_new(conn, row["remixer"].strip())
        if aid:
            link(conn, track_id, aid, "remixer", 90, "manual")


def auto_link(conn, track_id: int) -> bool:
    """Link a song that has no Spotify artist info, by name. True if it's linked now; False leaves it
    in No Artist with suggestions."""
    t = conn.execute("SELECT artists, spotify_id FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if not t:
        return False
    link_remixer(conn, track_id)
    text = (t["artists"] or "").strip()
    if not text:
        return False
    whole = by_name(conn, text)
    if len(whole) == 1:                                # "Tyler, The Creator" stays one artist when known
        link(conn, track_id, whole[0]["id"], "main", 0, "parsed")
    elif len(whole) > 1:
        return False                                   # same name, different artists: you pick
    elif t["spotify_id"]:
        # From Spotify, before artists existed: DJ Crate joined Spotify's names with ", ".
        for i, part in enumerate(split_joined(text)):
            aid = _single_or_new(conn, part)
            if aid is None:
                conn.execute("DELETE FROM track_artists WHERE track_id = ? AND source = 'parsed'", (track_id,))
                return False
            link(conn, track_id, aid, "main" if i == 0 else "featured", i, "parsed")
    elif MULTI.search(text) and len(split(text)) > 1:   # (one comma name, e.g. "Tyler, The Creator", is one artist)
        parts = split(text)
        found = [by_name(conn, p) for p in parts]
        if not all(len(f) == 1 for f in found):        # looks like several artists: confirm in No Artist
            return False
        for i, f in enumerate(found):
            link(conn, track_id, f[0]["id"], "main" if i == 0 else "featured", i, "parsed")
    else:
        link(conn, track_id, create(conn, text), "main", 0, "parsed")
    link_title_features(conn, track_id)
    return True


def repair_comma_names(conn) -> int:
    """Libraries linked before split_joined() knew about names with commas: songs whose artists were
    guessed (source 'parsed') and that credit a known comma name ("Tyler, The Creator") are re-linked
    whole, and the wrong halves ("Tyler", "The Creator") go if nothing else uses them. Songs whose
    artists you set yourself, or that Spotify linked exactly, are never touched."""
    likes = " OR ".join("t.artists LIKE ?" for _ in COMMA_NAMES)
    rows = conn.execute(
        f"SELECT t.id FROM tracks t WHERE ({likes}) AND EXISTS (SELECT 1 FROM track_artists ta WHERE ta.track_id = t.id AND ta.source = 'parsed') "
        "AND NOT EXISTS (SELECT 1 FROM track_artists ta WHERE ta.track_id = t.id AND ta.source IN ('spotify', 'manual') AND ta.role <> 'remixer')",
        [f"%{n}%" for n in COMMA_NAMES]).fetchall()
    fixed = 0
    for r in rows:
        before = [x[0] for x in conn.execute("SELECT artist_id FROM track_artists WHERE track_id = ? AND source = 'parsed' ORDER BY position", (r["id"],))]
        conn.execute("DELETE FROM track_artists WHERE track_id = ? AND source = 'parsed'", (r["id"],))
        auto_link(conn, r["id"])
        after = [x[0] for x in conn.execute("SELECT artist_id FROM track_artists WHERE track_id = ? AND source = 'parsed' ORDER BY position", (r["id"],))]
        fixed += before != after
    if rows:
        cleanup(conn)
    return fixed


def backfill(state) -> int:
    """Link every song that has no artists yet (libraries from before artists existed). Spotify songs
    first, so their artists are known when manual songs are matched by name."""
    conn = state.conn()
    try:
        try:
            with db.tx(conn):
                if repair_comma_names(conn):
                    log.info("Re-linked songs crediting artists with a comma in their name (e.g. Tyler, The Creator)")
        except Exception:
            log.exception("Repairing comma names failed")
        rows = conn.execute("SELECT id FROM tracks t WHERE NOT EXISTS (SELECT 1 FROM track_artists ta WHERE ta.track_id = t.id) "
                            "ORDER BY (t.spotify_id IS NULL), t.id").fetchall()
        n = 0
        for r in rows:
            try:
                with db.tx(conn):
                    if conn.execute("SELECT 1 FROM track_artists WHERE track_id = ?", (r["id"],)).fetchone():
                        continue   # linked meanwhile (an import, or you)
                    n += auto_link(conn, r["id"])
            except Exception:
                log.exception("Linking artists for song %s failed", r["id"])
        return n
    finally:
        conn.close()


def suggestions(conn, track_id: int) -> dict:
    """For No Artist: the song's artist text split into names, and who each could be."""
    t = db.get_track(conn, track_id)
    if not t:
        raise AppError("not_found", "That song is gone.", 404)
    text = (t["artists"] or "").strip()
    parts = [text] if text and len(by_name(conn, text)) else (split(text) if text else [])
    out = []
    for p in parts:
        matches = [{"id": a["id"], "name": a["name"], "songs": song_count(conn, a["id"])} for a in by_name(conn, p)]
        out.append({"name": p, "matches": matches})
    whole = text if text and len(parts) > 1 and not by_name(conn, text) else None
    return {"track_id": track_id, "artists_text": text, "parts": out, "whole": whole}


def set_links(conn, track_id: int, items: list[dict], source: str = "manual") -> None:
    """You confirmed who's on a song: items = [{"artist_id": 3} or {"name": "New Artist"}], in order.
    source 'parsed' for automatic suggestions accepted in bulk (so they still follow edits and re-syncs)."""
    conn.execute("DELETE FROM track_artists WHERE track_id = ? AND role <> 'remixer'", (track_id,))
    for i, it in enumerate(items):
        aid = it.get("artist_id")
        if aid and not conn.execute("SELECT 1 FROM artists WHERE id = ?", (aid,)).fetchone():
            raise AppError("not_found", "That artist doesn't exist anymore.", 404)
        if not aid:
            aid = create(conn, it.get("name") or "")
        link(conn, track_id, aid, "main" if i == 0 else "featured", i, source)
    cleanup(conn)


# ---------------------------------------------------------------- listing

def song_count(conn, artist_id: int) -> int:
    return conn.execute(f"SELECT count(DISTINCT ta.track_id) FROM track_artists ta JOIN tracks t ON t.id = ta.track_id "
                        f"WHERE ta.artist_id = ? AND {db.ACTIVE}", (artist_id,)).fetchone()[0]


# An artist's picture: the one you picked with Find on Spotify, else the cover of one of their songs
# (one they lead first, then the newest). No request to anyone: DJ Crate already has the covers.
COVER_SQL = """coalesce(nullif(a.image_url, ''), (SELECT t.cover_url FROM track_artists ta JOIN tracks t ON t.id = ta.track_id
    WHERE ta.artist_id = a.id AND coalesce(t.cover_url, '') <> '' ORDER BY (ta.role = 'main') DESC, t.release_date DESC, t.id DESC LIMIT 1))"""


def list_artists(conn, q: str = "", scene_id: int | None = None, sort: str = "name") -> list[dict]:
    where, params = [], []
    if q.strip():
        where.append("a.norm_name LIKE ?")
        params.append(f"%{norm(q)}%")
    if scene_id:
        where.append("a.id IN (SELECT artist_id FROM scene_artists WHERE scene_id = ?)")
        params.append(scene_id)
    rows = conn.execute(
        f"""SELECT a.*, {COVER_SQL} AS picture, (SELECT count(DISTINCT ta.track_id) FROM track_artists ta JOIN tracks t ON t.id = ta.track_id
                         WHERE ta.artist_id = a.id AND {db.ACTIVE}) AS songs
            FROM artists a {"WHERE " + " AND ".join(where) if where else ""}""", params).fetchall()
    scenes = {}
    for r in conn.execute("SELECT sa.artist_id, s.id, s.name FROM scene_artists sa JOIN scenes s ON s.id = sa.scene_id ORDER BY s.position, s.name"):
        scenes.setdefault(r["artist_id"], []).append({"id": r["id"], "name": r["name"]})
    spotify = {r["artist_id"]: r["url"] for r in conn.execute("SELECT artist_id, url FROM artist_ids WHERE platform = 'spotify' ORDER BY rowid")}
    out = [{"id": r["id"], "name": r["name"], "image_url": r["picture"], "songs": r["songs"], "scenes": scenes.get(r["id"], []),
            "spotify_url": spotify.get(r["id"]), "on_spotify": r["id"] in spotify} for r in rows if r["songs"] or scene_id]
    key = (lambda a: (-a["songs"], a["name"].lower())) if sort == "songs" else (lambda a: a["name"].lower())
    return sorted(out, key=key)


def min_songs(conn) -> int:
    """Artists with fewer songs than this are hidden in the Artists tab and get no Rekordbox playlist."""
    try:
        return max(1, int(db.get_setting(conn, "artists_min_songs", "1") or 1))
    except ValueError:
        return 1


def skip_hidden(conn) -> bool:
    """"Don't export hidden artists" (on by default): hidden artists get no Rekordbox playlist and no
    Artists/ folder in Export as folders. Their songs still go out in crates, sets and scenes."""
    return db.get_setting(conn, "artists_skip_hidden", "1") != "0"


def exported(conn, artist_id: int) -> bool:
    return not skip_hidden(conn) or song_count(conn, artist_id) >= min_songs(conn)


def get_artist(conn, artist_id: int) -> dict:
    a = conn.execute(f"SELECT a.*, {COVER_SQL} AS picture FROM artists a WHERE a.id = ?", (artist_id,)).fetchone()
    if not a:
        raise AppError("not_found", "That artist doesn't exist anymore.", 404)
    crates = [dict(r) for r in conn.execute(
        "SELECT DISTINCT c.id, c.name, c.kind FROM crate_tracks ct JOIN crates c ON c.id = ct.crate_id "
        f"JOIN track_artists ta ON ta.track_id = ct.track_id JOIN tracks t ON t.id = ct.track_id "
        f"WHERE ta.artist_id = ? AND ct.removed_from_source = 0 AND {db.ACTIVE} "
        "ORDER BY c.name COLLATE NOCASE", (artist_id,))]
    scenes = [dict(r) for r in conn.execute(
        "SELECT s.id, s.name FROM scene_artists sa JOIN scenes s ON s.id = sa.scene_id WHERE sa.artist_id = ? ORDER BY s.name",
        (artist_id,))]
    ids = platform_ids(conn, artist_id)
    return {"id": a["id"], "name": a["name"], "image_url": a["picture"], "crates": crates, "scenes": scenes,
            "spotify_url": (ids.get("spotify") or {}).get("url"), "on_spotify": "spotify" in ids,
            "songs": song_count(conn, artist_id)}


def track_ids(conn, artist_id: int) -> list[int]:
    return [r[0] for r in conn.execute(
        f"SELECT DISTINCT ta.track_id FROM track_artists ta JOIN tracks t ON t.id = ta.track_id WHERE ta.artist_id = ? AND {db.ACTIVE} "
        "ORDER BY t.title COLLATE NOCASE", (artist_id,))]


def scene_track_ids(conn, scene_id: int) -> list[int]:
    return [r[0] for r in conn.execute(
        f"SELECT DISTINCT ta.track_id FROM scene_artists sa JOIN track_artists ta ON ta.artist_id = sa.artist_id "
        f"JOIN tracks t ON t.id = ta.track_id WHERE sa.scene_id = ? AND {db.ACTIVE} ORDER BY t.artists COLLATE NOCASE, t.title COLLATE NOCASE",
        (scene_id,))]


# ---------------------------------------------------------------- editing artists

def rename(conn, artist_id: int, name: str) -> None:
    name = (name or "").strip()
    if not name:
        raise AppError("bad_name", "Give the artist a name.")
    conn.execute("UPDATE artists SET name = ?, norm_name = ? WHERE id = ?", (name, norm(name), artist_id))


def merge(conn, keep_id: int, drop_id: int) -> None:
    """Same artist twice (spellings, a manual one and a Spotify one…): everything moves to `keep`."""
    if keep_id == drop_id:
        raise AppError("same_artist", "Pick a different artist to merge with.")
    for aid in (keep_id, drop_id):
        if not conn.execute("SELECT 1 FROM artists WHERE id = ?", (aid,)).fetchone():
            raise AppError("not_found", "That artist doesn't exist anymore.", 404)
    # On a song both are on (keep as main, drop as featured…): keep stays once, as main if either was.
    both = "track_id IN (SELECT track_id FROM track_artists WHERE artist_id = ? AND role <> 'remixer')"
    conn.execute("UPDATE OR IGNORE track_artists SET role = 'main', position = 0 WHERE artist_id = ? AND role = 'featured' "
                 "AND track_id IN (SELECT track_id FROM track_artists WHERE artist_id = ? AND role = 'main')", (keep_id, drop_id))
    conn.execute(f"DELETE FROM track_artists WHERE artist_id = ? AND role <> 'remixer' AND {both}", (drop_id, keep_id))
    conn.execute("INSERT OR IGNORE INTO track_artists (track_id, artist_id, position, role, source) "
                 "SELECT track_id, ?, position, role, source FROM track_artists WHERE artist_id = ?", (keep_id, drop_id))
    conn.execute("INSERT OR IGNORE INTO scene_artists (scene_id, artist_id) SELECT scene_id, ? FROM scene_artists WHERE artist_id = ?",
                 (keep_id, drop_id))
    # All of its platform IDs move too (one artist can have two Spotify entries), so a re-sync keeps the merge.
    conn.execute("UPDATE artist_ids SET artist_id = ? WHERE artist_id = ?", (keep_id, drop_id))
    keep = conn.execute("SELECT image_url FROM artists WHERE id = ?", (keep_id,)).fetchone()
    if not keep["image_url"]:
        conn.execute("UPDATE artists SET image_url = (SELECT image_url FROM artists WHERE id = ?) WHERE id = ?", (drop_id, keep_id))
    conn.execute("DELETE FROM artists WHERE id = ?", (drop_id,))


def attach_platform(conn, artist_id: int, platform: str, external_id: str, url: str | None, image_url: str | None) -> None:
    """You picked who this artist is on a platform (Find on Spotify)."""
    other = conn.execute("SELECT artist_id FROM artist_ids WHERE platform = ? AND external_id = ?", (platform, external_id)).fetchone()
    if other and other["artist_id"] != artist_id:
        merge(conn, artist_id, other["artist_id"])     # that Spotify artist was already here under another entry
    # IDs it already has (from merges) stay, so a re-sync still finds this artist under any of them.
    # REPLACE gives the pick the newest rowid: it's the one platform_ids() shows (link, Open in Spotify).
    conn.execute("INSERT OR REPLACE INTO artist_ids (artist_id, platform, external_id, url) VALUES (?, ?, ?, ?)",
                 (artist_id, platform, external_id, url))
    if image_url:
        conn.execute("UPDATE artists SET image_url = ? WHERE id = ?", (image_url, artist_id))


# ---------------------------------------------------------------- scenes

def list_scenes(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT s.*, (SELECT count(*) FROM scene_artists sa WHERE sa.scene_id = s.id) AS artists FROM scenes s ORDER BY s.position, s.name COLLATE NOCASE")]


def create_scene(conn, name: str) -> int:
    name = (name or "").strip()
    if not name:
        raise AppError("bad_name", "Give the scene a name.")
    pos = conn.execute("SELECT coalesce(max(position), 0) + 1 FROM scenes").fetchone()[0]
    return conn.execute("INSERT INTO scenes (name, position) VALUES (?, ?)", (name, pos)).lastrowid


def update_scene(conn, scene_id: int, name: str | None = None, rekordbox: bool | None = None) -> None:
    if not conn.execute("SELECT 1 FROM scenes WHERE id = ?", (scene_id,)).fetchone():
        raise AppError("not_found", "That scene doesn't exist anymore.", 404)
    if name is not None:
        if not name.strip():
            raise AppError("bad_name", "Give the scene a name.")
        conn.execute("UPDATE scenes SET name = ? WHERE id = ?", (name.strip(), scene_id))
    if rekordbox is not None:
        conn.execute("UPDATE scenes SET rekordbox = ? WHERE id = ?", (1 if rekordbox else 0, scene_id))


def set_scene_artist(conn, scene_id: int, artist_id: int, member: bool) -> None:
    if member:
        conn.execute("INSERT OR IGNORE INTO scene_artists (scene_id, artist_id) VALUES (?, ?)", (scene_id, artist_id))
    else:
        conn.execute("DELETE FROM scene_artists WHERE scene_id = ? AND artist_id = ?", (scene_id, artist_id))
