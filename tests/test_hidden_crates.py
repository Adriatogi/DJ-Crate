"""Hiding crates: their songs go to Hidden (unless in a crate you still see), and exports leave them out unless asked."""

import xml.etree.ElementTree as ET

from djcrate import db, exchange, library, rekordbox


def song(lib, conn, title):
    p = lib.library / f"{title}.mp3"
    p.write_bytes(title.encode() * 40)
    return conn.execute("INSERT INTO tracks (title, artists, norm_key, file_rel_path, download_status) VALUES (?, 'A', ?, ?, 'done')",
                        (title, db.norm_key(title, "A"), p.name)).lastrowid


def setup(lib):
    conn = lib.conn()
    with db.tx(conn):
        only, both, other = song(lib, conn, "OnlyHere"), song(lib, conn, "AlsoElsewhere"), song(lib, conn, "Other")
        folder = conn.execute("INSERT INTO crates (name, kind) VALUES ('Old', 'folder')").lastrowid
        secret = conn.execute("INSERT INTO crates (name, kind, parent_id) VALUES ('Secret', 'crate', ?)", (folder,)).lastrowid
        visible = conn.execute("INSERT INTO crates (name, kind) VALUES ('Peak', 'crate')").lastrowid
        db.add_to_crate(conn, secret, [only, both])
        db.add_to_crate(conn, visible, [both, other])
    return conn, {"only": only, "both": both, "other": other, "folder": folder, "secret": secret, "visible": visible}


def test_hiding_a_folder_hides_it_and_its_songs_and_showing_brings_them_back(client, lib):
    conn, x = setup(lib)
    r = client.post(f"/api/crates/{x['folder']}/hide", json={"hidden": True}).json()
    assert (r["songs_hidden"], r["songs_kept"]) == (1, 1)                         # AlsoElsewhere stays: Peak still shows it
    sb = client.get("/api/sidebar").json()
    assert [c["name"] for c in sb["tree"]] == ["Peak"]
    assert [(c["name"], c["songs"]) for c in sb["hidden_crates"]] == [("Old", 2)]   # only the top one, with its songs
    all_songs = {t["title"] for t in client.get("/api/tracks?view=smart:all").json()["tracks"]}
    assert all_songs == {"AlsoElsewhere", "Other"}
    assert {t["title"] for t in client.get("/api/tracks?view=smart:hidden").json()["tracks"]} == {"OnlyHere"}
    assert {t["title"] for t in client.get(f"/api/tracks?view=crate:{x['secret']}").json()["tracks"]} == {"OnlyHere", "AlsoElsewhere"}
    client.post("/api/tracks/hide", json={"ids": [x["other"]]})                     # a song you hid yourself…
    client.post(f"/api/crates/{x['folder']}/hide", json={"hidden": False})
    shown = {t["title"] for t in client.get("/api/tracks?view=smart:all").json()["tracks"]}
    assert shown == {"OnlyHere", "AlsoElsewhere"}                                    # …stays hidden; the crate's come back
    assert [c["name"] for c in client.get("/api/sidebar").json()["tree"]] == ["Old", "Peak"]


def test_rekordbox_leaves_hidden_crates_out_unless_asked(client, lib):
    conn, x = setup(lib)
    client.post(f"/api/crates/{x['folder']}/hide", json={"hidden": True})
    names = lambda: [n.get("Name") for n in ET.fromstring(rekordbox.build_export(lib, conn)[0]).iter("NODE")]
    songs = lambda: {t.get("Name") for t in ET.fromstring(rekordbox.build_export(lib, conn)[0]).find("COLLECTION")}
    assert "Secret" not in names() and "OnlyHere" not in songs()
    client.put("/api/rekordbox/export", json={"include_hidden": True})
    assert "Secret" in names() and "OnlyHere" in songs()
    assert client.get("/api/status").json()["rekordbox"]["export"]["include_hidden"] is True


def test_logic_and_djcrate_exports_ask(lib, tmp_path):
    conn, x = setup(lib)
    with db.tx(conn):
        db.hide_crate(conn, x["folder"], True)
    rels = lambda **kw: sorted(str(r) for _, r in library.library_export_plan(lib, conn, with_artists=False, with_scenes=False, **kw))
    assert rels() == ["Crates/Peak/AlsoElsewhere - A.mp3", "Crates/Peak/Other - A.mp3"]
    assert "Crates/Old/Secret/OnlyHere - A.mp3" in rels(with_hidden=True)
    data = exchange.collect(lib, conn)["data"]
    assert {c["name"] for c in data["crates"]} == {"Peak"} and "OnlyHere" not in {s["title"] for s in data["songs"]}
    with_hidden = exchange.collect(lib, conn, includes={"hidden": True})["data"]
    assert {c["name"]: c["hidden"] for c in with_hidden["crates"]} == {"Old": True, "Secret": True, "Peak": False}
    # and a hidden crate arrives hidden in the other library
    path = tmp_path / "x.djcrate"
    exchange.export_djcrate(lib, conn, path, includes={"hidden": True}, music=False)
    lib.release_lock()
    other = tmp_path / "Other"
    other.mkdir()
    lib.open(other)
    c2 = lib.conn()
    exchange.apply_import(lib, c2, path)
    hidden = {r[0] for r in c2.execute("SELECT name FROM crates WHERE hidden_at IS NOT NULL")}
    assert hidden == {"Old", "Secret"} and c2.execute("SELECT hidden_at FROM tracks WHERE title = 'OnlyHere'").fetchone()[0]
