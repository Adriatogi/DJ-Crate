"""Artists: linking songs (Spotify IDs, names, features, Made by), No Artist, merge, scenes,
the Rekordbox scenes playlists and the library export."""

import pytest

from djcrate import artists, db, library, rekordbox


def spotify_song(conn, sid, title, names, ids=None):
    ids = ids or [f"sp-{n.lower().replace(' ', '')}" for n in names]
    meta = {"spotify_id": sid, "title": title, "artists": ", ".join(names),
            "artist_list": [{"name": n, "id": i, "url": f"https://open.spotify.com/artist/{i}"} for n, i in zip(names, ids)]}
    with db.tx(conn):
        tid, _ = db.upsert_track(conn, meta)
        artists.link_spotify(conn, tid, meta["artist_list"])
    return tid


def manual_song(conn, title, artists_text, **extra):
    with db.tx(conn):
        tid, _ = db.upsert_track(conn, {"title": title, "artists": artists_text, "is_manual": 1, **extra})
        artists.auto_link(conn, tid)
    return tid


def names_on(conn, tid):
    return [(r["name"], r["role"]) for r in conn.execute(
        "SELECT a.name, ta.role FROM track_artists ta JOIN artists a ON a.id = ta.artist_id WHERE ta.track_id = ? ORDER BY ta.position", (tid,))]


def test_spotify_links_by_id_in_order_with_features(lib):
    conn = lib.conn()
    tid = spotify_song(conn, "s1", "Stuck In The Streets", ["Hit-Boy", "SOB X RBE"])
    assert names_on(conn, tid) == [("Hit-Boy", "main"), ("SOB X RBE", "featured")]
    tid2 = spotify_song(conn, "s2", "Paid", ["SOB X RBE"])
    assert conn.execute("SELECT count(*) FROM artists WHERE name = 'SOB X RBE'").fetchone()[0] == 1   # same ID → same artist
    assert {a["name"]: a["songs"] for a in artists.list_artists(conn)} == {"Hit-Boy": 1, "SOB X RBE": 2}
    assert tid2


def test_names_with_commas_stay_whole_from_spotify(lib):
    conn = lib.conn()
    tid = spotify_song(conn, "s1", "EARFQUAKE", ["Tyler, The Creator"])
    assert names_on(conn, tid) == [("Tyler, The Creator", "main")]
    # a manual song with that exact text links to the same artist, not split
    assert names_on(conn, manual_song(conn, "Edit", "Tyler, The Creator")) == [("Tyler, The Creator", "main")]


def test_same_name_different_spotify_ids_are_different_artists(lib):
    conn = lib.conn()
    spotify_song(conn, "s1", "A", ["Future"], ["id-1"])
    spotify_song(conn, "s2", "B", ["Future"], ["id-2"])
    assert conn.execute("SELECT count(*) FROM artists WHERE name = 'Future'").fetchone()[0] == 2
    # a manual "Future" is ambiguous: it waits in No Artist for you to pick
    tid = manual_song(conn, "C", "Future")
    assert names_on(conn, tid) == []
    sug = artists.suggestions(conn, tid)
    assert [len(p["matches"]) for p in sug["parts"]] == [2]


def test_manual_songs_link_by_name(lib):
    conn = lib.conn()
    spotify_song(conn, "s1", "Paid", ["Remble"])
    assert names_on(conn, manual_song(conn, "Bounce", "Remble")) == [("Remble", "main")]          # one match
    assert names_on(conn, manual_song(conn, "Solo", "New Person")) == [("New Person", "main")]    # new single name
    assert names_on(conn, manual_song(conn, "Collab", "Remble x Unknown")) == []                  # looks like several: confirm
    spotify_song(conn, "s2", "Other", ["Unknown"])
    assert names_on(conn, manual_song(conn, "Collab 2", "Remble x Unknown")) == [("Remble", "main"), ("Unknown", "featured")]


def test_features_in_titles_link_known_artists(lib):
    conn = lib.conn()
    spotify_song(conn, "s0", "x", ["YG"])
    tid = manual_song(conn, "How Many Liccs (feat. YG)", "TeeCee4800")
    assert ("YG", "featured") in names_on(conn, tid)
    tid2 = manual_song(conn, "Song (feat. Nobody Known)", "TeeCee4800")
    assert [n for n, _ in names_on(conn, tid2)] == ["TeeCee4800"]


def test_made_by_is_an_artist(lib):
    conn = lib.conn()
    tid = manual_song(conn, "Song A (Mike Edit)", "Artist", remixer="Mike", is_edit=1)
    assert ("Mike", "remixer") in names_on(conn, tid)


def test_backfill_old_libraries_and_resync_fixes_guesses(lib):
    conn = lib.conn()
    with db.tx(conn):   # songs from before artists existed: only the joined text
        old = db.upsert_track(conn, {"spotify_id": "s1", "title": "Song", "artists": "Nate, The Great"})[0]
        man = db.upsert_track(conn, {"title": "Mine", "artists": "Nate", "is_manual": 1})[0]
    artists.backfill(lib)
    assert names_on(conn, old) == [("Nate", "main"), ("The Great", "featured")]   # a guess (", " split)
    assert names_on(conn, man) == [("Nate", "main")]
    with db.tx(conn):   # Re-sync: Spotify says who it really is
        artists.link_spotify(conn, old, [{"name": "Nate, The Great", "id": "nate"}])
        artists.cleanup(conn)
    assert names_on(conn, old) == [("Nate, The Great", "main")]
    assert not conn.execute("SELECT 1 FROM artists WHERE name = 'The Great'").fetchone()   # orphaned guess removed


def test_no_artist_view_and_linking(client, lib):
    conn = lib.conn()
    spotify_song(conn, "s1", "Paid", ["Remble"])
    tid = manual_song(conn, "Collab", "Remble & Somebody")
    assert [t["id"] for t in client.get("/api/tracks?view=smart:no_artist").json()["tracks"]] == [tid]
    sug = client.get(f"/api/tracks/{tid}/artist_suggestions").json()
    assert [(p["name"], len(p["matches"])) for p in sug["parts"]] == [("Remble", 1), ("Somebody", 0)]
    remble = sug["parts"][0]["matches"][0]["id"]
    assert client.put(f"/api/tracks/{tid}/artists", json={"items": [{"artist_id": remble}, {"name": "Somebody"}]}).status_code == 200
    assert names_on(conn, tid) == [("Remble", "main"), ("Somebody", "featured")]
    assert client.get("/api/tracks?view=smart:no_artist").json()["tracks"] == []


def test_accept_all_suggestions(client, lib):
    conn = lib.conn()
    spotify_song(conn, "s1", "a", ["A"])
    spotify_song(conn, "s2", "b", ["B"])
    clean = manual_song(conn, "clean", "A & B")
    messy = manual_song(conn, "messy", "A & Stranger")
    assert names_on(conn, clean) == [("A", "main"), ("B", "featured")]   # already linked automatically
    out = client.post("/api/artists/link_suggested").json()
    assert out == {"linked": 0, "left": 1} and names_on(conn, messy) == []


def test_merge_and_rename_change_dj_crate_only(client, lib):
    conn = lib.conn()
    a = spotify_song(conn, "s1", "One", ["Lil Pete"])
    b = manual_song(conn, "Two", "Lil Pete Official")
    ids = {x["name"]: x["id"] for x in client.get("/api/artists").json()["artists"]}
    r = client.patch(f"/api/artists/{ids['Lil Pete Official']}", json={"merge_into": ids["Lil Pete"]}).json()
    assert r["artist"]["songs"] == 2 and r["artist"]["on_spotify"]
    client.patch(f"/api/artists/{ids['Lil Pete']}", json={"name": "Lil Pete (Bay)"})
    assert db.get_track(conn, b)["artists"] == "Lil Pete Official"    # song text and tags untouched
    assert [x["name"] for x in client.get("/api/artists").json()["artists"]] == ["Lil Pete (Bay)"]
    assert a


def test_artist_and_scene_views_of_the_song_list(client, lib):
    conn = lib.conn()
    t1 = spotify_song(conn, "s1", "A", ["Remble"])
    t2 = spotify_song(conn, "s2", "B", ["SOB X RBE", "Remble"])
    spotify_song(conn, "s3", "C", ["03 Greedo"])
    ids = {x["name"]: x["id"] for x in client.get("/api/artists").json()["artists"]}
    assert sorted(t["id"] for t in client.get(f"/api/tracks?view=artist:{ids['Remble']}").json()["tracks"]) == [t1, t2]
    sid = client.post("/api/scenes", json={"name": "Bay Area"}).json()["id"]
    other = client.post("/api/scenes", json={"name": "Hyphy"}).json()["id"]
    for name in ("Remble", "SOB X RBE"):
        client.post(f"/api/scenes/{sid}/artists", json={"artist_id": ids[name]})
    client.post(f"/api/scenes/{other}/artists", json={"artist_id": ids["Remble"]})   # in two scenes
    assert sorted(t["id"] for t in client.get(f"/api/tracks?view=scene:{sid}").json()["tracks"]) == [t1, t2]
    assert [s["name"] for s in client.get(f"/api/artists/{ids['Remble']}").json()["scenes"]] == ["Bay Area", "Hyphy"]
    assert [a["name"] for a in client.get(f"/api/artists?scene={sid}").json()["artists"]] == ["Remble", "SOB X RBE"]


def test_artists_and_scenes_go_to_rekordbox_automatically(client, lib, make_mp3):
    conn = lib.conn()
    t = spotify_song(conn, "s1", "Song", ["Remble", "1stplas"])
    spotify_song(conn, "s2", "Not downloaded", ["Nobody"])
    make_mp3(lib.library / "Song - Remble.mp3")
    conn.execute("UPDATE tracks SET file_rel_path = 'Song - Remble.mp3', download_status = 'done' WHERE id = ?", (t,))
    ids = {a["name"]: a["id"] for a in client.get("/api/artists").json()["artists"]}
    sid = client.post("/api/scenes", json={"name": "Bay Area"}).json()["id"]
    client.post(f"/api/scenes/{sid}/artists", json={"artist_id": ids["Remble"]})
    client.post("/api/scenes", json={"name": "Empty Scene"})
    xml = rekordbox.build_export(lib, conn)[0]
    for name in (b'Name="Artists"', b'Name="Remble"', b'Name="1stplas"', b'Name="Scenes"', b'Name="Bay Area"'):
        assert name in xml, name
    assert b'Name="Nobody"' not in xml and b'Name="Empty Scene"' not in xml   # nothing downloaded: left out
    import xml.etree.ElementTree as ET
    top = ET.fromstring(xml).find("PLAYLISTS/NODE/NODE")
    assert top.get("Name").startswith("DJ Crate · ") and top.get("Count") == str(len(list(top)))

def test_library_export_layout(lib, make_mp3, tmp_path):
    conn = lib.conn()
    t1 = spotify_song(conn, "s1", "A", ["Remble"])
    t2 = spotify_song(conn, "s2", "B", ["SOB X RBE", "Remble"])
    for tid, name in ((t1, "A - Remble.mp3"), (t2, "B - SOB X RBE, Remble.mp3")):
        make_mp3(lib.library / name)
        conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done' WHERE id = ?", (name, tid))
    with db.tx(conn):
        cid = conn.execute("INSERT INTO crates (name, kind) VALUES ('Party', 'crate')").lastrowid
        db.add_to_crate(conn, cid, [t1, t2])
        sid = artists.create_scene(conn, "Bay Area")
        for a in conn.execute("SELECT id FROM artists").fetchall():
            artists.set_scene_artist(conn, sid, a["id"], True)
    plan = library.library_export_plan(lib, conn)
    dest = tmp_path / "export"
    dest.mkdir()
    out = library.export_folder(plan, dest)
    files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*.mp3"))
    assert files == ["Artists/Remble/A - Remble.mp3", "Artists/Remble/B - SOB X RBE, Remble.mp3",
                     "Artists/SOB X RBE/B - SOB X RBE, Remble.mp3",
                     "Crates/Party/A - Remble.mp3", "Crates/Party/B - SOB X RBE, Remble.mp3",
                     "Scenes/Bay Area/A - Remble.mp3", "Scenes/Bay Area/B - SOB X RBE, Remble.mp3"]
    assert out["folder"] == str(dest)
    assert library.export_folder(plan, dest)["copied"] == 0     # again: nothing duplicated


def test_resync_doesnt_undo_your_fix(client, lib):
    conn = lib.conn()
    tid = spotify_song(conn, "s1", "Song", ["Dave"], ["dave-us"])
    uk = artists.create(conn, "Dave UK")
    client.put(f"/api/tracks/{tid}/artists", json={"items": [{"artist_id": uk}]})
    with db.tx(conn):
        artists.link_spotify(conn, tid, [{"name": "Dave", "id": "dave-us"}])   # re-sync
    assert names_on(conn, tid) == [("Dave UK", "main")]


def test_merge_survives_a_resync(client, lib):
    conn = lib.conn()
    t1 = spotify_song(conn, "s1", "A", ["Lil Uzi Vert"], ["uzi-1"])
    t2 = spotify_song(conn, "s2", "B", ["Lil Uzi"], ["uzi-2"])
    ids = {a["name"]: a["id"] for a in client.get("/api/artists").json()["artists"]}
    client.patch(f"/api/artists/{ids['Lil Uzi']}", json={"merge_into": ids["Lil Uzi Vert"]})
    with db.tx(conn):
        artists.link_spotify(conn, t2, [{"name": "Lil Uzi", "id": "uzi-2"}])
    assert [a["name"] for a in client.get("/api/artists").json()["artists"]] == ["Lil Uzi Vert"]
    assert names_on(conn, t2) == [("Lil Uzi Vert", "main")] and t1


@pytest.mark.parametrize("text,parts", [
    ("Featherstone & Drake", ["Featherstone", "Drake"]), ("Ftampa, Drake", ["Ftampa", "Drake"]),
    ("Lil Nas X & Drake", ["Lil Nas X", "Drake"]), ("Jojo2Faded x YB Ea$e", ["Jojo2Faded", "YB Ea$e"]),
    ("A feat. B", ["A", "B"]), ("Above & Beyond", ["Above", "Beyond"])])
def test_split_doesnt_cut_names(text, parts):
    assert artists.split(text) == parts


def test_link_dialog_offers_the_whole_name_for_one_act(client, lib):
    conn = lib.conn()
    tid = manual_song(conn, "Song", "Chase & Status")
    sug = client.get(f"/api/tracks/{tid}/artist_suggestions").json()
    assert sug["whole"] == "Chase & Status"
    client.put(f"/api/tracks/{tid}/artists", json={"items": [{"name": "Chase & Status"}]})
    assert names_on(conn, tid) == [("Chase & Status", "main")]


def test_backfill_skips_songs_linked_meanwhile(lib):
    conn = lib.conn()
    with db.tx(conn):
        tid = db.upsert_track(conn, {"title": "x", "artists": "Some One", "is_manual": 1})[0]
    real = artists.auto_link
    calls = []

    def link_first_then(conn_, t):
        calls.append(t)
        return real(conn_, t)
    with db.tx(conn):   # you linked it by hand before the background pass got there
        artists.set_links(conn, tid, [{"name": "Someone Else"}])
    artists.auto_link, saved = link_first_then, artists.auto_link
    try:
        artists.backfill(lib)
    finally:
        artists.auto_link = saved
    assert calls == [] and names_on(conn, tid) == [("Someone Else", "main")]


def test_bad_artist_view_is_a_404(client, lib):
    assert client.get("/api/tracks?view=artist:abc").status_code == 404


def test_same_name_artists_get_their_own_export_folders(lib, make_mp3, tmp_path):
    conn = lib.conn()
    a = spotify_song(conn, "s1", "A", ["Future"], ["f1"])
    b = spotify_song(conn, "s2", "B", ["Future"], ["f2"])
    for tid, name in ((a, "A - Future.mp3"), (b, "B - Future.mp3")):
        make_mp3(lib.library / name)
        conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done' WHERE id = ?", (name, tid))
    folders = sorted({str(rel.parent) for _, rel in library.library_export_plan(lib, conn)})
    assert folders == ["Artists/Future", "Artists/Future (2)"]


class FakeClient:
    def __enter__(self): return self
    def __exit__(self, *a): pass


def fake_spotify(monkeypatch):
    from djcrate import api
    monkeypatch.setattr(api, "_spotify_client", lambda conn: FakeClient())
    monkeypatch.setattr(api, "spotify_connected", lambda *a: True)


def test_find_on_spotify_brings_the_picture(client, lib, monkeypatch):
    from djcrate import spotify
    conn = lib.conn()
    manual_song(conn, "B", "Lil Pete")
    fake_spotify(monkeypatch)
    monkeypatch.setattr(spotify, "search_artists", lambda c, q: [{"id": "pete", "name": "Lil Pete", "url": "u", "image_url": "https://img/p.jpg"}])
    aid = client.get("/api/artists").json()["artists"][0]["id"]
    found = client.get(f"/api/artists/{aid}/spotify_search").json()["results"]
    r = client.post(f"/api/artists/{aid}/spotify", json=found[0]).json()["artist"]
    assert r["on_spotify"] and r["image_url"] == "https://img/p.jpg"



def test_min_songs_hides_artists_and_keeps_them_out_of_rekordbox(client, lib, make_mp3):
    conn = lib.conn()
    a1 = spotify_song(conn, "s1", "One", ["Remble"])
    a2 = spotify_song(conn, "s2", "Two", ["Remble"])
    solo = spotify_song(conn, "s3", "Solo", ["One Timer"])
    for tid, name in ((a1, "One.mp3"), (a2, "Two.mp3"), (solo, "Solo.mp3")):
        make_mp3(lib.library / name)
        conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done' WHERE id = ?", (name, tid))
    ids = {a["name"]: a["id"] for a in client.get("/api/artists").json()["artists"]}
    sid = client.post("/api/scenes", json={"name": "Bay Area"}).json()["id"]
    client.post(f"/api/scenes/{sid}/artists", json={"artist_id": ids["One Timer"]})
    assert b'Name="One Timer"' in rekordbox.build_export(lib, conn)[0]          # default 1: nothing hidden

    assert client.patch("/api/artists/settings", json={"min_songs": 0}).status_code == 400
    client.patch("/api/artists/settings", json={"min_songs": 2})
    r = client.get("/api/artists").json()
    assert r["min_songs"] == 2
    assert {a["name"]: a["hidden"] for a in r["artists"]} == {"Remble": False, "One Timer": True}
    xml = rekordbox.build_export(lib, conn)[0]
    assert b'Name="Remble"' in xml and b'Name="One Timer"' not in xml           # hidden: no artist playlist
    assert b'Name="Bay Area"' in xml                                             # but its scene still goes out


def test_dont_export_hidden_artists_toggle(client, lib, make_mp3):
    """On by default: hidden artists get no Rekordbox playlist and no Artists/ folder. Off: they do."""
    conn = lib.conn()
    a1 = spotify_song(conn, "s1", "One", ["Remble"])
    a2 = spotify_song(conn, "s2", "Two", ["Remble"])
    solo = spotify_song(conn, "s3", "Solo", ["One Timer"])
    for tid, name in ((a1, "One - Remble.mp3"), (a2, "Two - Remble.mp3"), (solo, "Solo - One Timer.mp3")):
        make_mp3(lib.library / name)
        conn.execute("UPDATE tracks SET file_rel_path = ?, download_status = 'done' WHERE id = ?", (name, tid))
    with db.tx(conn):
        cid = conn.execute("INSERT INTO crates (name, kind) VALUES ('Mix', 'crate')").lastrowid
        db.add_to_crate(conn, cid, [a1, a2, solo])
    client.patch("/api/artists/settings", json={"min_songs": 2})

    def folders():
        return sorted({str(rel.parent) for _, rel in library.library_export_plan(lib, conn)})

    assert client.get("/api/artists").json()["skip_hidden"] is True and client.get("/api/settings").json()["artists_skip_hidden"] is True
    assert folders() == ["Artists/Remble", "Crates/Mix"]                      # One Timer hidden: no folder
    assert b'Name="One Timer"' not in rekordbox.build_export(lib, conn)[0]

    assert client.patch("/api/artists/settings", json={"skip_hidden": False}).json() == {"min_songs": 2, "skip_hidden": False}
    assert folders() == ["Artists/One Timer", "Artists/Remble", "Crates/Mix"]   # off: hidden artists exported too
    assert b'Name="One Timer"' in rekordbox.build_export(lib, conn)[0]
    assert client.get("/api/artists").json()["min_songs"] == 2               # changing the toggle keeps Min. songs


def test_pictures_come_from_song_covers_without_any_request(client, lib, monkeypatch):
    from djcrate import api
    monkeypatch.setattr(api, "_spotify_client", lambda conn: pytest.fail("no Spotify request for pictures"))
    conn = lib.conn()
    t1 = spotify_song(conn, "s1", "Old Feature", ["Somebody", "Remble"])
    t2 = spotify_song(conn, "s2", "Remble Single", ["Remble"])
    conn.execute("UPDATE tracks SET cover_url = 'https://i.scdn.co/feature.jpg', release_date = '2025-01-01' WHERE id = ?", (t1,))
    conn.execute("UPDATE tracks SET cover_url = 'https://i.scdn.co/single.jpg', release_date = '2020-01-01' WHERE id = ?", (t2,))
    pics = {a["name"]: a["image_url"] for a in client.get("/api/artists").json()["artists"]}
    assert pics["Remble"] == "https://i.scdn.co/single.jpg"        # a song they lead beats a newer feature
    assert pics["Somebody"] == "https://i.scdn.co/feature.jpg"
    rid = next(a["id"] for a in client.get("/api/artists").json()["artists"] if a["name"] == "Remble")
    assert client.get(f"/api/artists/{rid}").json()["image_url"] == "https://i.scdn.co/single.jpg"


def test_nothing_talks_to_spotify_in_the_background(client):
    for route in ("/api/artists/sync_spotify", "/api/artists/pictures"):
        assert client.post(route).status_code in (404, 405)
    from djcrate import api
    assert not hasattr(api, "picture_trickle")



@pytest.mark.parametrize("text,parts", [
    ("Tyler, The Creator", ["Tyler, The Creator"]),
    ("Kali Uchis, Tyler, The Creator", ["Kali Uchis", "Tyler, The Creator"]),
    ("Jay Worthy, The Alchemist, Westside Gunn", ["Jay Worthy", "The Alchemist", "Westside Gunn"]),
    ("Drake, The Weeknd", ["Drake", "The Weeknd"]),
    ("Earth, Wind & Fire, Drake", ["Earth, Wind & Fire", "Drake"])])
def test_old_spotify_text_keeps_comma_names_whole(text, parts):
    assert artists.split_joined(text) == parts


def test_backfill_keeps_tyler_the_creator_whole(lib):
    conn = lib.conn()
    with db.tx(conn):
        tid = db.upsert_track(conn, {"spotify_id": "x1", "title": "See You Again", "artists": "Tyler, The Creator, Kali Uchis"})[0]
    artists.backfill(lib)
    assert names_on(conn, tid) == [("Tyler, The Creator", "main"), ("Kali Uchis", "featured")]


def test_existing_comma_split_is_repaired_on_open(lib):
    """A library linked before the fix: "Tyler" + "The Creator" become "Tyler, The Creator" again."""
    conn = lib.conn()
    with db.tx(conn):
        tid = db.upsert_track(conn, {"spotify_id": "x1", "title": "EARFQUAKE", "artists": "Tyler, The Creator"})[0]
        mine = db.upsert_track(conn, {"spotify_id": "x2", "title": "Set by me", "artists": "Tyler, The Creator, Playboi Carti"})[0]
        t, c = artists.create(conn, "Tyler"), artists.create(conn, "The Creator")
        artists.link(conn, tid, t, "main", 0, "parsed")
        artists.link(conn, tid, c, "featured", 1, "parsed")
        artists.link(conn, mine, t, "main", 0, "manual")          # you set this one yourself: left alone
    artists.backfill(lib)
    assert names_on(conn, tid) == [("Tyler, The Creator", "main")]
    assert names_on(conn, mine) == [("Tyler", "main")]
    assert not conn.execute("SELECT 1 FROM artists WHERE name = 'The Creator'").fetchone()   # leftover half removed
    assert conn.execute("SELECT 1 FROM artists WHERE name = 'Tyler'").fetchone()             # still used by your song
    artists.backfill(lib)                                                                     # running again changes nothing
    assert names_on(conn, tid) == [("Tyler, The Creator", "main")]


def test_find_on_spotify_keeps_ids_from_earlier_merges(client, lib, monkeypatch):
    conn = lib.conn()
    t1 = spotify_song(conn, "s1", "A", ["Lil Uzi Vert"], ["uzi-1"])
    t2 = spotify_song(conn, "s2", "B", ["Lil Uzi"], ["uzi-2"])
    ids = {a["name"]: a["id"] for a in client.get("/api/artists").json()["artists"]}
    keep = ids["Lil Uzi Vert"]
    client.patch(f"/api/artists/{ids['Lil Uzi']}", json={"merge_into": keep})
    fake_spotify(monkeypatch)
    r = client.post(f"/api/artists/{keep}/spotify", json={"id": "uzi-3", "url": "https://open.spotify.com/artist/uzi-3"}).json()["artist"]
    assert r["spotify_url"] == "https://open.spotify.com/artist/uzi-3"        # the pick is the one shown
    assert {x["external_id"] for x in conn.execute("SELECT external_id FROM artist_ids WHERE artist_id = ?", (keep,))} == {"uzi-1", "uzi-2", "uzi-3"}
    with db.tx(conn):   # a re-sync of the merged-in song still finds the same artist
        artists.link_spotify(conn, t2, [{"name": "Lil Uzi", "id": "uzi-2"}])
    assert [a["name"] for a in client.get("/api/artists").json()["artists"]] == ["Lil Uzi Vert"] and t1


def test_merge_doesnt_put_an_artist_twice_on_a_song(lib):
    conn = lib.conn()
    tid = spotify_song(conn, "s1", "Song", ["Dave", "Santan Dave"], ["d1", "d2"])
    keep, drop = [r["artist_id"] for r in conn.execute("SELECT artist_id FROM track_artists WHERE track_id = ? ORDER BY position", (tid,))]
    with db.tx(conn):
        artists.merge(conn, keep, drop)
    assert names_on(conn, tid) == [("Dave", "main")]
    # the other way round too: keep was featured, drop was main → keep stays once, as main
    tid2 = spotify_song(conn, "s2", "Song 2", ["Central Cee", "Dave"], ["cc", "d1"])
    cc = conn.execute("SELECT artist_id FROM artist_ids WHERE external_id = 'cc'").fetchone()[0]
    with db.tx(conn):
        artists.merge(conn, keep, cc)
    assert names_on(conn, tid2) == [("Dave", "main")]


@pytest.mark.parametrize("text,parts", [
    ("Tyler, The Creator & Kali Uchis", ["Tyler, The Creator", "Kali Uchis"]),
    ("Kali Uchis x Tyler, The Creator", ["Kali Uchis", "Tyler, The Creator"]),
    ("Earth, Wind & Fire", ["Earth, Wind & Fire"])])
def test_typed_text_keeps_comma_names_whole(text, parts):
    assert artists.split(text) == parts


def test_manual_songs_keep_comma_names_whole(lib):
    conn = lib.conn()
    assert names_on(conn, manual_song(conn, "Edit", "Earth, Wind & Fire")) == [("Earth, Wind & Fire", "main")]   # new: one artist
    spotify_song(conn, "s1", "EARFQUAKE", ["Tyler, The Creator"])
    spotify_song(conn, "s2", "After The Storm", ["Kali Uchis"])
    tid = manual_song(conn, "See You Again (Edit)", "Tyler, The Creator & Kali Uchis")
    assert names_on(conn, tid) == [("Tyler, The Creator", "main"), ("Kali Uchis", "featured")]
    tid2 = manual_song(conn, "Other", "Tyler, The Creator & Someone New")
    assert [p["name"] for p in artists.suggestions(conn, tid2)["parts"]] == ["Tyler, The Creator", "Someone New"]


def test_punctuation_only_names_are_different_artists(lib):
    conn = lib.conn()
    a = manual_song(conn, "One", "!!!")
    b = manual_song(conn, "Two", "???")
    assert names_on(conn, a) == [("!!!", "main")] and names_on(conn, b) == [("???", "main")]
    assert names_on(conn, manual_song(conn, "Three", "!!!")) == [("!!!", "main")]
    assert conn.execute("SELECT count(*) FROM artists").fetchone()[0] == 2
    # an artist saved before the fix (empty norm_name) is still found by its name
    conn.execute("UPDATE artists SET norm_name = '' WHERE name = '!!!'")
    assert [x["name"] for x in artists.by_name(conn, "!!!")] == ["!!!"] and not artists.by_name(conn, "...")


def test_artist_crates_leave_out_trashed_songs(client, lib):
    conn = lib.conn()
    tid = spotify_song(conn, "s1", "Paid", ["Remble"])
    crate = client.post("/api/crates", json={"name": "Old", "kind": "crate"}).json()["id"]
    db.add_to_crate(conn, crate, [tid])
    aid = conn.execute("SELECT artist_id FROM track_artists WHERE track_id = ?", (tid,)).fetchone()[0]
    assert [c["name"] for c in artists.get_artist(conn, aid)["crates"]] == ["Old"]
    conn.execute("UPDATE tracks SET trashed_at = datetime('now') WHERE id = ?", (tid,))
    assert artists.get_artist(conn, aid)["crates"] == []


def test_scenes_are_listed_on_their_own(client, lib):
    sid = client.post("/api/scenes", json={"name": "Bay Area"}).json()["id"]
    assert [(s["id"], s["name"]) for s in client.get("/api/scenes").json()["scenes"]] == [(sid, "Bay Area")]
