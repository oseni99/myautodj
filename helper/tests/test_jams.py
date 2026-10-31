import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_users import deleted, ids, server, sign_up  # noqa: F401  fixtures shared with the sign-in tests


@pytest.fixture
def jam(server, deleted, monkeypatch, tmp_path):
    """ann hosts a jam and bob has opened its link; returns (ann, bob, code)."""
    monkeypatch.setattr(server, "_jams", {})
    monkeypatch.setattr(server, "JAMS", tmp_path / "jams.json")
    monkeypatch.setattr(server, "_trash_when_done", set())
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    code = a.post("/api/jams").json()["code"]
    assert b.get(f"/jam/{code}").status_code == 200
    return a, b, code


def ready(server, body, name="Song.mp3", user=None, jam=None):
    tid = server._import(body, name, user, jam)["id"]
    server._update(tid, status="ready")
    return tid


def test_a_guest_joins_by_the_link_and_adds_a_youtube_song(server, jam, monkeypatch, tmp_path):
    a, b, code = jam
    assert server._jams[code]["guests"] == ["bob"], "opening the link joined bob"

    def fake_download(vid, folder, progress):
        (folder / "Ann's Pick.opus").write_bytes(b"from youtube " + vid.encode())
        return folder / "Ann's Pick.opus"
    monkeypatch.setattr(server.youtube, "download", fake_download)
    monkeypatch.setattr(server.genre, "find", lambda *a: None)
    monkeypatch.setattr(server._downloader, "submit", lambda f, *args: f(*args))
    r = b.post("/api/youtube/download", json={"id": "vid12345678", "title": "Pick", "jam": code})
    assert r.status_code == 200
    tid = server.downloads[("bob", "vid12345678", code)]["track_id"]
    assert ids(b) == [], "a song added to the jam isn't in the adder's library"
    assert [t["id"] for t in a.get("/api/jams/mine").json()["tracks"]] == [tid], "the host's page gets it to play"
    assert [s["id"] for s in b.get(f"/api/jams/{code}").json()["songs"]] == [tid], "bob sees his own song"
    assert a.post("/api/jams").json()["code"] == code, "one jam per host: starting again returns it"


def test_strangers_and_guests_have_limits(server, jam):
    a, b, code = jam
    out = TestClient(server.app, base_url="https://testserver")
    r = out.get(f"/jam/{code}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/login?next=/jam/{code}", "signed out: sign in first"
    assert out.post(f"/api/jams/{code}/songs", json={"id": "x"}).status_code == 401, "signed out can't add"
    c, _ = sign_up(server, "carl")
    assert c.get(f"/api/jams/{code}").status_code == 403, "signed in but never opened the link"
    assert b.delete(f"/api/jams/{code}").status_code == 403, "a guest can't end the jam"
    assert b.get(f"/api/jams/{code}/qr.svg", params={"base": "https://x"}).status_code == 403, "nor get its QR code"
    qr = a.get(f"/api/jams/{code}/qr.svg", params={"base": "https://dj.example.com"})
    assert qr.status_code == 200 and qr.text.startswith("<?xml") and "<svg" in qr.text, "the host gets the QR code"


def test_a_library_song_stays_in_the_library_after_the_jam(server, jam, deleted):
    a, b, code = jam
    tid = b.post("/api/tracks", files={"file": ("Mine.mp3", b"bob's own song")}).json()["id"]
    server._update(tid, status="ready")
    assert b.post(f"/api/jams/{code}/songs", json={"id": tid}).status_code == 200
    assert b.post(f"/api/jams/{code}/songs", json={"id": "notmine12345"}).status_code == 404, "only your own songs"
    assert a.delete(f"/api/jams/{code}").status_code == 200
    assert tid in ids(b) and deleted == [], "ending the jam leaves bob's library alone"
    assert b.get(f"/api/jams/{code}").status_code == 404, "the guest page learns the jam ended"


def test_ending_trashes_only_songs_nobody_else_has(server, jam, deleted):
    a, b, code = jam
    c, _ = sign_up(server, "carl")
    other = c.post("/api/jams").json()["code"]
    only = ready(server, b"jam only", user="bob", jam=code)
    shared = ready(server, b"in two jams", user="bob", jam=code)
    server._jam_add(other, shared, "carl", from_library=False)
    kept = ready(server, b"ann has it", user="bob", jam=code)
    server._add_to("ann", kept)
    preparing = server._import(b"still preparing", "Slow.mp3", "bob", code)["id"]
    a.delete(f"/api/jams/{code}")
    assert deleted == [only], "only the song nobody else has is deleted"
    assert (server.DATA / shared).exists() and (server.DATA / kept).exists()
    server._update(preparing, status="ready")
    server._trash_if_unused(preparing)  # what the worker does after each stage
    assert deleted == [only, preparing], "a song still preparing at the end goes once it's done"


def test_a_jam_with_no_new_song_for_12_hours_ends_itself(server, jam, deleted):
    a, b, code = jam
    tid = ready(server, b"old jam song", user="bob", jam=code)
    server._jams[code]["last_added"] = time.time() - 13 * 3600
    assert b.get(f"/api/jams/{code}").status_code == 404
    assert a.get("/api/jams/mine").json() is None and deleted == [tid]


def test_sign_in_only_goes_back_to_a_jam(server, deleted):
    sign_up(server, "ann")
    c = TestClient(server.app, base_url="https://testserver")
    for asked, went in [("/jam/k7m2qx", "/jam/k7m2qx"), ("", "/"), ("https://evil.example", "/"),
                        ("//evil.example", "/"), ("/jam/../api/x", "/"), ("/jam/k7m2qx/../../x", "/")]:
        r = c.post("/api/login", json={"name": "ann", "password": "secret1", "next": asked})
        assert r.json()["next"] == went, f"next={asked!r}"


def test_same_video_can_be_queued_for_library_and_jam(server, jam, monkeypatch):
    a, b, code = jam
    queued = []
    monkeypatch.setattr(server, 'downloads', {})
    monkeypatch.setattr(server._downloader, 'submit', lambda fn, *args: queued.append((fn, args)))
    monkeypatch.setattr(server.genre, 'find', lambda *args: None)
    def download(vid, folder, progress):
        path = folder / 'Both.opus'
        path.write_bytes(b'both destinations')
        return path
    monkeypatch.setattr(server.youtube, 'download', download)
    first = b.post('/api/youtube/download', json={'id': 'bothVideo01', 'jam': code}).json()
    second = b.post('/api/youtube/download', json={'id': 'bothVideo01'}).json()
    b.post('/api/youtube/download', json={'id': 'bothVideo01'})
    assert first['jam'] == code and second['jam'] == ''
    assert len(queued) == 2
    for fn, args in queued:
        fn(*args)
    tid = ids(b)[0]
    assert [s['id'] for s in server._jams[code]['songs']] == [tid]
    assert [s['jam'] for s in b.get('/api/youtube/downloads').json()] == ['']
    assert [s['jam'] for s in b.get('/api/youtube/downloads', params={'jam': code}).json()] == [code]


def test_a_typed_code_finds_a_running_jam(server, jam):
    a, b, code = jam
    assert b.get(f"/api/jams/{code.upper()}/exists").json() == {"host": "ann"}, "found, whatever the case typed"
    a.delete(f"/api/jams/{code}")
    assert b.get(f"/api/jams/{code}/exists").status_code == 404, "an ended jam isn't found"


def test_a_song_already_in_the_jam_is_not_added_again(server, jam):
    a, b, code = jam
    tid = ready(server, b"everyone's favourite", user="ann")
    server._add_to("bob", tid)  # bob has it in his library too
    assert a.post(f"/api/jams/{code}/songs", json={"id": tid}).json()["already"] is False
    assert b.post(f"/api/jams/{code}/songs", json={"id": tid}).json()["already"] is True, "bob is told it's in"
    assert [s["by"] for s in server._jams[code]["songs"]] == ["ann"], "listed once, by its first adder"
    assert b.get(f"/api/jams/{code}").json()["in_jam"] == [tid], "bob's page sees it's in, so it shows In the jam"


def test_the_host_deletes_a_library_song_the_jam_still_plays(server, jam, deleted):
    a, b, code = jam
    tid = ready(server, b"host's song", user="ann")
    a.post(f"/api/jams/{code}/songs", json={"id": tid})
    assert a.delete(f"/api/tracks/{tid}").status_code == 200
    assert tid not in ids(a), "gone from ann's library"
    assert [t["id"] for t in a.get("/api/jams/mine").json()["tracks"]] == [tid], "still in the jam, still playable"
    assert deleted == [], "its files stay while the jam has it"


def test_the_host_takes_a_song_out_of_the_jam_for_everyone(server, jam, deleted):
    a, b, code = jam
    tid = ready(server, b"bob's pick", jam=code)  # a song only the jam has
    server._jams[code]["songs"][-1]["by"] = "bob"
    assert [s["by"] for s in b.get(f"/api/jams/{code}").json()["songs"]] == ["bob"]
    assert b.delete(f"/api/jams/{code}/songs/{tid}").status_code == 403, "only the host takes songs out"
    assert a.delete(f"/api/jams/{code}/songs/{tid}").status_code == 200
    assert b.get(f"/api/jams/{code}").json()["songs"] == [], "gone for the guest too"
    assert a.get("/api/jams/mine").json()["tracks"] == [], "and from the host's set"
    assert server._unused(tid) is False and deleted == [], "kept aside: Undo still works"
    assert a.post(f"/api/jams/{code}/songs/{tid}/back").status_code == 200
    assert [s["by"] for s in b.get(f"/api/jams/{code}").json()["songs"]] == ["bob"], "back, still bob's"
    a.delete(f"/api/jams/{code}/songs/{tid}")
    a.delete(f"/api/jams/{code}")
    assert deleted == [tid], "a song taken out is cleaned up when the jam ends"


def test_guests_see_everyone_s_songs(server, jam):
    a, b, code = jam
    tid = ready(server, b"ann's own", user="ann")
    a.post(f"/api/jams/{code}/songs", json={"id": tid})
    songs = b.get(f"/api/jams/{code}").json()["songs"]
    assert [(s["by"], s["mine"]) for s in songs] == [("ann", False)], "bob sees ann's song, marked as hers"


def test_undo_puts_a_song_back_where_it_was(server, jam):
    a, b, code = jam
    first, second = (ready(server, body, user="ann") for body in (b"first song", b"second song"))
    for tid in (first, second):
        a.post(f"/api/jams/{code}/songs", json={"id": tid})
    a.delete(f"/api/jams/{code}/songs/{first}")
    a.post(f"/api/jams/{code}/songs/{first}/back")
    assert [s["id"] for s in b.get(f"/api/jams/{code}").json()["songs"]] == [first, second], "not moved to the newest spot"
