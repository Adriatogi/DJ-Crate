import time

import httpx
import pytest

from djcrate import db, spotify

CID = "abc123"


@pytest.fixture
def fake_http(monkeypatch):
    """Route the Spotify client's HTTP through a handler we control."""
    calls = []
    handlers = {}

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        for (method, path), fn in handlers.items():
            if request.method == method and request.url.path == path:
                return fn(request)
        return httpx.Response(404, json={"error": {"status": 404, "message": "nope"}})

    real = httpx.Client
    monkeypatch.setattr(spotify.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    return handlers, calls


def tokens(expired=False):
    spotify.save_tokens(CID, {"access_token": "old", "refresh_token": "r1",
                              "expires_at": time.time() + (-10 if expired else 3600)})


def test_expired_token_refreshes_silently(fake_http):
    handlers, calls = fake_http
    tokens(expired=True)
    handlers[("POST", "/api/token")] = lambda r: httpx.Response(200, json={"access_token": "new", "expires_in": 3600})
    handlers[("GET", "/v1/me")] = lambda r: httpx.Response(200, json={"id": "me", "display_name": "Me"}) \
        if r.headers["Authorization"] == "Bearer new" else httpx.Response(401)
    with spotify.Client(CID) as c:
        assert c.get("/me")["id"] == "me"
    saved = spotify.load_tokens(CID)
    assert saved["access_token"] == "new" and saved["refresh_token"] == "r1"  # refresh token kept


def test_revoked_refresh_logs_out_cleanly(fake_http):
    handlers, _ = fake_http
    tokens(expired=True)
    handlers[("POST", "/api/token")] = lambda r: httpx.Response(400, json={"error": "invalid_grant"})
    with pytest.raises(spotify.SpotifyError) as e:
        with spotify.Client(CID) as c:
            c.get("/me")
    assert e.value.code == "revoked" and "crates are safe" in e.value.message
    assert spotify.load_tokens(CID) is None


def test_not_owned_and_editorial_playlists_explained(fake_http):
    handlers, _ = fake_http
    tokens()
    handlers[("GET", "/v1/playlists/aaaaaaaaaaaaaaaaaaaaaa")] = lambda r: httpx.Response(403, json={"error": {"message": "Forbidden"}})
    with spotify.Client(CID) as c:
        with pytest.raises(spotify.SpotifyError) as e:
            spotify.fetch_playlist(c, "aaaaaaaaaaaaaaaaaaaaaa")
        assert e.value.code == "not_owned"
        with pytest.raises(spotify.SpotifyError) as e:
            spotify.fetch_playlist(c, "37i9dQZF1DXcBWIGoYBM5M")
        assert e.value.code == "editorial"


def test_rate_limit_respects_retry_after(fake_http, monkeypatch):
    handlers, calls = fake_http
    tokens()
    slept = []
    monkeypatch.setattr(spotify.time, "sleep", lambda s: slept.append(s))
    responses = iter([httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200, json={"id": "me"})])
    handlers[("GET", "/v1/me")] = lambda r: next(responses)
    with spotify.Client(CID) as c:
        assert c.get("/me")["id"] == "me"
    assert slept == [3]


def test_fetch_playlist_items_skips_local_and_episodes(fake_http):
    handlers, _ = fake_http
    tokens()
    pid = "bbbbbbbbbbbbbbbbbbbbbb"
    track = {"id": "t1", "type": "track", "name": "Strobe", "duration_ms": 600000, "artists": [{"name": "deadmau5"}],
             "album": {"name": "For Lack", "release_date": "2009-09-22", "images": [{"url": "http://img"}]},
             "external_ids": {"isrc": "CA1"}, "external_urls": {"spotify": "http://sp"}}
    handlers[("GET", f"/v1/playlists/{pid}")] = lambda r: httpx.Response(200, json={"name": "My Mix"})
    handlers[("GET", f"/v1/playlists/{pid}/items")] = lambda r: httpx.Response(200, json={"total": 4, "next": None, "items": [
        {"item": track},
        {"track": {**track, "id": "t2", "name": "Old field name"}},  # deprecated `track` key still handled
        {"is_local": True, "item": {"name": "My bootleg", "is_local": True}},
        {"item": {"type": "episode", "id": "e1", "name": "Podcast"}},
    ]})
    with spotify.Client(CID) as c:
        data = spotify.fetch_playlist(c, f"https://open.spotify.com/playlist/{pid}")
    assert data["name"] == "My Mix"
    assert [t["title"] for t in data["tracks"]] == ["Strobe", "Old field name"]
    assert data["tracks"][0] == {"spotify_id": "t1", "isrc": "CA1", "title": "Strobe", "artists": "deadmau5",
                                 "album": "For Lack", "release_date": "2009-09-22", "duration_ms": 600000,
                                 "cover_url": "http://img", "spotify_url": "http://sp",
                                 "artist_list": [{"name": "deadmau5", "id": None, "url": None}]}
    assert [s["reason"] for s in data["skipped"]] == ["Local file on Spotify (not streamable)", "Podcast episode"]


def test_import_and_resync_through_api(client, lib, monkeypatch):
    conn = lib.conn()
    db.set_setting(conn, "spotify_client_id", CID)
    tokens()
    songs = [{"spotify_id": f"s{i}", "title": f"Song {i}", "artists": "A", "duration_ms": 1000} for i in range(3)]
    payload = {"playlist_id": "cccccccccccccccccccccc", "name": "Gig", "tracks": songs, "skipped": [{"title": "x", "reason": "Local file"}]}
    monkeypatch.setattr(spotify, "fetch_playlist", lambda c, ref: payload)
    r = client.post("/api/spotify/import", json={"ref": "cccccccccccccccccccccc"}).json()
    assert r["imported"] == 3 and len(r["skipped"]) == 1
    crate = r["crate_id"]
    first = client.get(f"/api/tracks?view=crate:{crate}").json()["tracks"][0]
    client.patch(f"/api/tracks/{first['id']}", json={"notes": "keep me", "source_url": "https://youtu.be/x"})
    # Song 0 removed on Spotify, Song 3 added
    payload["tracks"] = songs[1:] + [{"spotify_id": "s3", "title": "Song 3", "artists": "A"}]
    r = client.post(f"/api/crates/{crate}/resync").json()
    assert (r["added"], r["removed"], r["trashed"]) == (1, 1, 1)
    tracks = client.get(f"/api/tracks?view=crate:{crate}").json()["tracks"]
    assert len(tracks) == 3 and first["id"] not in {t["id"] for t in tracks}   # removed on Spotify: out of the crate...
    binned = client.get("/api/tracks?view=smart:trash").json()["tracks"]      # ...and into the Trash, notes and link kept
    assert [t["id"] for t in binned] == [first["id"]] and binned[0]["notes"] == "keep me" and binned[0]["source_url"] == "https://youtu.be/x"
    assert binned[0]["trash"]["kind"] == "spotify" and binned[0]["trash"]["crate"] == "Gig"
    # Back on the playlist: out of the Trash and back in the crate
    payload["tracks"] = songs + [{"spotify_id": "s3", "title": "Song 3", "artists": "A"}]
    r = client.post(f"/api/crates/{crate}/resync").json()
    assert r["restored"] == 1 and not client.get("/api/tracks?view=smart:trash").json()["tracks"]
    assert len(client.get(f"/api/tracks?view=crate:{crate}").json()["tracks"]) == 4
    # Importing the same playlist again re-syncs instead of duplicating
    again = client.post("/api/spotify/import", json={"ref": "cccccccccccccccccccccc"}).json()
    assert again["already_imported"] and again["added"] == 0


def test_resync_leaves_hand_added_songs_alone(client, lib, monkeypatch):
    conn = lib.conn()
    db.set_setting(conn, "spotify_client_id", CID)
    tokens()
    songs = [{"spotify_id": f"s{i}", "title": f"Song {i}", "artists": "A", "duration_ms": 1000} for i in range(2)]
    payload = {"playlist_id": "dddddddddddddddddddddd", "name": "Mix", "tracks": songs, "skipped": []}
    monkeypatch.setattr(spotify, "fetch_playlist", lambda c, ref: payload)
    crate = client.post("/api/spotify/import", json={"ref": payload["playlist_id"]}).json()["crate_id"]
    mine = client.post("/api/tracks", json={"title": "From YouTube", "artists": "B", "source_url": "https://youtu.be/abc", "crate_id": crate}).json()["track"]["id"]
    r = client.post(f"/api/crates/{crate}/resync").json()
    assert (r["added"], r["removed"]) == (0, 0)
    flagged = {t["id"]: t["removed_from_source"] for t in client.get(f"/api/tracks?view=crate:{crate}").json()["tracks"]}
    assert len(flagged) == 3 and flagged[mine] is False
    # Spotify-sourced songs that leave the playlist are still flagged
    payload["tracks"] = songs[1:]
    assert client.post(f"/api/crates/{crate}/resync").json()["removed"] == 1


def test_status_shows_disconnected_without_tokens(client, lib):
    conn = lib.conn()
    db.set_setting(conn, "spotify_client_id", "zzz999")
    s = client.get("/api/status").json()["spotify"]
    assert s["client_id_set"] and not s["connected"]


def test_logins_are_separate_per_library_and_old_login_is_adopted():
    spotify.save_tokens(CID, {"access_token": "legacy", "refresh_token": "r", "expires_at": 0})  # pre-library key
    assert spotify.load_tokens(CID, "libA")["access_token"] == "legacy"   # first library adopts it
    assert spotify.load_tokens(CID, "libB") is None                       # a second person isn't logged in as you
    spotify.save_tokens(CID, {"access_token": "b", "refresh_token": "r", "expires_at": 0}, "libB")
    assert spotify.load_tokens(CID, "libA")["access_token"] == "legacy"
    assert spotify.load_tokens(CID, "libB")["access_token"] == "b"
    spotify.clear_tokens(CID, "libB")
    assert spotify.load_tokens(CID, "libB") is None and spotify.load_tokens(CID, "libA") is not None


def test_import_rechecks_inside_the_transaction(client, lib, monkeypatch):
    """The same playlist imported twice at once (double click, two windows) stays one crate."""
    from djcrate import api
    conn = lib.conn()
    db.set_setting(conn, "spotify_client_id", CID)
    tokens()
    pid = "eeeeeeeeeeeeeeeeeeeeee"
    songs = [{"spotify_id": f"s{i}", "title": f"Song {i}", "artists": "A"} for i in range(2)]
    payload = {"playlist_id": pid, "name": "Twice", "tracks": songs, "skipped": []}

    def fetch_while_another_import_finishes(c, ref):
        other = lib.conn()
        with db.tx(other):
            api._create_crate(other, "Twice", "spotify", None, pid)
        other.close()
        return payload
    monkeypatch.setattr(spotify, "fetch_playlist", fetch_while_another_import_finishes)
    r = client.post("/api/spotify/import", json={"ref": pid}).json()
    assert r["already_imported"] and r["added"] == 2
    assert conn.execute("SELECT count(*) FROM crates WHERE spotify_playlist_id = ?", (pid,)).fetchone()[0] == 1


def test_resync_holds_back_when_most_songs_seem_gone(client, lib, monkeypatch):
    conn = lib.conn()
    db.set_setting(conn, "spotify_client_id", CID)
    tokens()
    songs = [{"spotify_id": f"s{i}", "title": f"Song {i}", "artists": "A"} for i in range(4)]
    payload = {"playlist_id": "ffffffffffffffffffffff", "name": "Safe", "tracks": songs, "skipped": []}
    monkeypatch.setattr(spotify, "fetch_playlist", lambda c, ref: payload)
    crate = client.post("/api/spotify/import", json={"ref": payload["playlist_id"]}).json()["crate_id"]
    in_crate = lambda: len(client.get(f"/api/tracks?view=crate:{crate}").json()["tracks"])
    # Spotify sends nothing: nothing flagged or trashed, a warning instead
    payload["tracks"] = []
    r = client.post(f"/api/crates/{crate}/resync").json()
    assert (r["removed"], r["trashed"], r["held_back"]) == (0, 0, 4) and "nothing was removed" in r["warning"]
    assert in_crate() == 4 and not client.get("/api/tracks?view=smart:trash").json()["tracks"]
    # More than half gone (3 of 4): held back too, but new songs still come in
    payload["tracks"] = songs[:1] + [{"spotify_id": "s9", "title": "New", "artists": "A"}]
    r = client.post(f"/api/crates/{crate}/resync").json()
    assert (r["added"], r["removed"], r["held_back"]) == (1, 0, 3) and in_crate() == 5
    # Half or fewer: removed as usual (no warning)
    payload["tracks"] = songs[:2] + [{"spotify_id": "s9", "title": "New", "artists": "A"}]
    r = client.post(f"/api/crates/{crate}/resync").json()
    assert r["removed"] == 2 and "warning" not in r
    # You confirm: force removes even when it's most of them
    payload["tracks"] = []
    r = client.post(f"/api/crates/{crate}/resync?force=true").json()
    assert r["removed"] == 3 and "warning" not in r and in_crate() == 0


def test_retry_after_accepts_seconds_or_a_date():
    assert spotify._retry_after("3") == 3
    assert spotify._retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0      # a date in the past: no wait
    assert spotify._retry_after("soon") == 5 and spotify._retry_after(None) == 5
