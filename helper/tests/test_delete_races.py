"""Deleting a song while something else uses it: an Add to jam, a library refresh, its preparation."""
from contextlib import contextmanager

from test_jams import jam, ready  # noqa: F401  fixtures
from test_users import deleted, ids, server  # noqa: F401


def test_a_song_deleted_just_before_add_to_jam_is_not_added(server, jam, monkeypatch):
    a, b, code = jam
    tid = ready(server, b"bob's song", user="bob")
    real = server._import_lock

    @contextmanager
    def delete_first():  # bob's other tab deletes it while this Add waits for the lock
        with real:
            server._users["bob"]["songs"].remove(tid)
            server._trash(tid, server._read_meta(tid))
        with real:
            yield
    monkeypatch.setattr(server, "_import_lock", delete_first())
    r = b.post(f"/api/jams/{code}/songs", json={"id": tid})
    assert r.status_code == 404, f"the song is gone, so Add must say so, got {r.status_code}"
    assert server._jams[code]["songs"] == [], "and the jam must not point at its missing files"


def test_a_song_still_preparing_can_be_deleted_and_its_files_go_once_it_is_done(server, jam, deleted):
    a, b, code = jam
    tid = ready(server, b"half ready", user="bob")
    server._update(tid, status="analysing")
    assert b.delete(f"/api/tracks/{tid}").status_code == 200, "Delete works while it's being prepared"
    assert tid not in ids(b), "it's off bob's list straight away"
    assert server._meta_path(tid).exists() and deleted == [], "but its files stay while the worker uses them"
    server._update(tid, status="ready")
    server._cleanup_pending()
    assert not server._meta_path(tid).exists() and deleted == [tid], "once it's done, the clean-up deletes it"


def test_the_library_list_skips_a_song_deleted_while_it_is_read(server, jam, monkeypatch):
    a, b, code = jam
    keep, gone = ready(server, b"stays", "Stays.mp3", user="bob"), ready(server, b"goes", "Goes.mp3", user="bob")
    real_getmtime, real_mine = server.os.path.getmtime, server._mine

    def getmtime(path):  # a delete removes one song between the folder listing and reading its date
        if str(path).startswith(str(server.DATA / gone)):
            raise FileNotFoundError(path)
        return real_getmtime(path)
    monkeypatch.setattr(server.os.path, "getmtime", getmtime)
    r = b.get("/api/tracks")
    assert r.status_code == 200 and [t["id"] for t in r.json()] == [keep], f"the rest of the list, got {r.status_code}"

    monkeypatch.setattr(server.os.path, "getmtime", real_getmtime)
    monkeypatch.setattr(server, "_mine", lambda user: real_mine(user) + [server.DATA / "vanished00" / "meta.json"])
    r = b.get("/api/tracks")
    assert r.status_code == 200 and {t["id"] for t in r.json()} == {keep, gone}, "a file gone before it's read is skipped"
