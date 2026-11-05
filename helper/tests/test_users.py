import base64
import hashlib
import hmac
import importlib
import time

import httpx2 as httpx
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote, unquote

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parents[1]))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if "server" not in sys.modules:
        os.environ.update(MYDJ_DATA=str(tmp_path_factory.mktemp("mydj") / "data"), R2_BUCKET="")
    return importlib.import_module("server")


@pytest.fixture
def deleted(server, monkeypatch, tmp_path):
    """Edge identity required; no library memberships yet. Return fully deleted songs."""
    monkeypatch.setattr(server.media, "validate_file", lambda path: None)
    monkeypatch.setattr(server, "KEY", "k3y")
    monkeypatch.setattr(server, "_users", {})
    monkeypatch.setattr(server, "USERS", tmp_path / "users.json")
    monkeypatch.setattr(server, "_advance", lambda tid, status, **f: server._update(tid, status=status, **f))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)  # the Mac's Trash, without touching the real one
    (tmp_path / ".Trash").mkdir()
    calls = []
    monkeypatch.setattr(server.storage, "delete", lambda tid, original: calls.append(tid))
    return calls


def assertion(key, name="ann", method="GET", path="/api/tracks", purpose="user", **overrides):
    claims = {"sub": name, "method": method, "path": path, "purpose": purpose, "exp": int(time.time()) + 120}
    claims.update(overrides)
    payload = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(key.encode(), ("mydj-edge-v1." + payload).encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature


class EdgeAuth(httpx.Auth):
    def __init__(self, server, name="ann", purpose="user"):
        self.server, self.name, self.purpose = server, name, purpose

    def auth_flow(self, request):
        raw_path, separator, query = request.url.raw_path.decode("ascii").partition("?")
        path = quote(unquote(raw_path), safe="/!~*'()") + (separator + query if separator else "")
        request.headers["X-Mydj-Identity"] = assertion(
            self.server.KEY, self.name, request.method, path, self.purpose)
        yield request


def sign_up(server, name):
    c = TestClient(server.app, base_url="https://testserver")
    c.auth = EdgeAuth(server, name.lower())
    return c, c.get("/api/tracks")


def ids(c):
    return [t["id"] for t in c.get("/api/tracks").json()]


def test_first_and_later_accounts_start_empty(server, deleted):
    old = server._import(b"an old song", "Old.mp3")["id"]
    a, response = sign_up(server, "ann")
    assert response.status_code == 200 and ids(a) == []
    b, _ = sign_up(server, "bob")
    assert ids(b) == [] and server._meta_path(old).exists()
    assert json.loads(server.USERS.read_text()) == {"ann": {"songs": []}, "bob": {"songs": []}}


def test_songs_are_shared_but_each_list_is_its_own(server, deleted):
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    tid = a.post("/api/tracks", files={"file": ("Both.mp3", b"same song bytes")}).json()["id"]
    assert tid in ids(a) and tid not in ids(b), "ann's import shows only for ann"
    assert b.post("/api/tracks", files={"file": ("Both.mp3", b"same song bytes")}).json()["id"] == tid, "one song, not two"
    assert tid in ids(b)
    server._update(tid, status="ready")
    assert a.delete(f"/api/tracks/{tid}").status_code == 200
    assert tid not in ids(a) and tid in ids(b) and deleted == [], "ann's delete leaves it for bob"
    assert a.delete(f"/api/tracks/{tid}").status_code == 404, "ann no longer has it"
    assert b.delete(f"/api/tracks/{tid}").status_code == 200
    assert deleted == [tid] and not (server.DATA / tid).exists(), "the last delete removes the song"
    assert json.loads(server.USERS.read_text())["bob"]["songs"] == [], "users.json reflects the delete"


def test_tracks_identify_the_verified_account_not_the_readable_cookie(server, deleted):
    a, _ = sign_up(server, "ann")
    r = a.get("/api/tracks", headers={"Cookie": "mydj_user=bob.old; mydj_name=bob"})
    assert r.status_code == 200
    assert r.headers.get("X-Mydj-User") == "ann"
    assert "set-cookie" not in r.headers
    assert isinstance(r.json(), list)


def test_local_tracks_identify_local_mode_even_with_a_stale_name_cookie(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "KEY", "")
    client = TestClient(server.app, base_url="https://testserver")
    client.cookies.set("mydj_name", "ann", domain="testserver.local", path="/")
    r = client.get("/api/tracks")
    assert r.status_code == 200
    assert r.headers.get("X-Mydj-User") == ""
    assert isinstance(r.json(), list)
    assert client.cookies.get("mydj_name") is None
    assert "mydj_name=" not in client.get("/").request.headers.get("cookie", "")


def test_a_video_someone_already_has_is_not_downloaded_again(server, deleted, monkeypatch):
    monkeypatch.setattr(server.genre, "find", lambda *a: None)
    monkeypatch.setattr(server._downloader, "submit", lambda f, *args: f(*args))
    monkeypatch.setattr(server.youtube, "download", lambda vid, folder, progress: (folder / "Last Last.opus").write_bytes(b"ann's copy") and folder / "Last Last.opus")
    a, _ = sign_up(server, "ann")
    a.post("/api/youtube/download", json={"id": "sameVideo01", "title": "Last Last"})
    tid = server.downloads[("ann", "sameVideo01", "")]["track_id"]

    def must_not_download(*a):
        raise AssertionError("downloaded a video someone already has")
    monkeypatch.setattr(server.youtube, "download", must_not_download)
    b, _ = sign_up(server, "bob")
    b.post("/api/youtube/download", json={"id": "sameVideo01", "title": "Last Last"})
    state = server.downloads[("bob", "sameVideo01", "")]
    assert (state["status"], state.get("track_id")) == ("done", tid), f"bob should get ann's song at once, got {state}"
    assert ids(b) == [tid] and tid in ids(a), "it's on both lists, stored once"


def test_only_admins_open_the_bench(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "ADMINS", {"ann"})
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    assert a.get("/bench").status_code == 200 and a.get("/api/me").json()["admin"], "an admin gets the bench"
    assert b.get("/bench").status_code == 404 and not b.get("/api/me").json()["admin"], "anyone else doesn't"
    out = TestClient(server.app, base_url="https://testserver")
    assert out.get("/bench", follow_redirects=False).status_code == 401


def test_bench_static_address_cannot_bypass_admin_check(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "ADMINS", {"ann"})
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    for path in ("/web/bench.html", "/web/%62ench.html", "/web/./bench.html", "/web/BENCH.html"):
        assert b.get(path).status_code == 404, path
    assert a.get("/bench").status_code == 200


def test_progress_omits_completed_download_after_library_removal(server, deleted, monkeypatch):
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    tid = server._import(b"shared progress", "Shared.mp3", "ann")["id"]
    server._import(b"shared progress", "Shared.mp3", "bob")
    server._update(tid, status="ready")
    monkeypatch.setattr(server, "downloads", {
        ("ann", "video", ""): {"id": "video", "status": "done", "track_id": tid, "jam": ""},
        ("bob", "video", ""): {"id": "video", "status": "done", "track_id": tid, "jam": ""},
        ("ann", "pending", ""): {"id": "pending", "status": "downloading", "jam": ""},
    })
    assert a.delete(f"/api/tracks/{tid}").status_code == 200
    assert [s["id"] for s in a.get("/api/youtube/downloads").json()] == ["pending"]
    assert [s["id"] for s in b.get("/api/youtube/downloads").json()] == ["video"]


def test_downloads_take_only_a_video_id(server, deleted, monkeypatch):
    monkeypatch.setattr(server._downloader, "submit", lambda f, *args: None)
    a, _ = sign_up(server, "ann")
    for bad in ("abc&list=PL0123456789", "https://example.com/x", "short"):
        assert a.post("/api/youtube/download", json={"id": bad}).status_code == 422, f"{bad!r} refused"
    assert a.post("/api/youtube/download", json={"id": "dQw4w9WgXcQ"}).status_code == 200


def test_only_your_own_songs_take_a_genre_fix(server, deleted):
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    tid = server._import(b"ann's song", "Mine.mp3", "ann")["id"]
    assert b.post(f"/api/tracks/{tid}/genre", json={"genre": "amapiano"}).status_code == 404, "not on bob's list"
    assert a.post(f"/api/tracks/{tid}/genre", json={"genre": "amapiano"}).json()["genre"] == "amapiano"


def test_a_youtube_add_records_when_each_step_started(server, deleted, monkeypatch):
    def fake_download(vid, folder, progress):
        progress(0.5)
        progress(1.0)
        (folder / "Timed.opus").write_bytes(b"timed song")
        return folder / "Timed.opus"
    monkeypatch.setattr(server.youtube, "download", fake_download)
    monkeypatch.setattr(server.genre, "find", lambda *a: None)
    monkeypatch.setattr(server._downloader, "submit", lambda f, *args: f(*args))
    a, _ = sign_up(server, "ann")
    a.post("/api/youtube/download", json={"id": "timedVideo1", "title": "Timed"})
    meta = next(t for t in a.get("/api/tracks").json() if t.get("youtube_id") == "timedVideo1")
    assert [s for s, _ in meta["download_timeline"]] == ["asked", "started", "finding", "downloading", "saving"], \
        "each download step once, in order"
    assert [s for s, _ in meta["timeline"]] == ["queued"], "the preparation steps start at queued"
    server._update(meta["id"], status="analysing")
    server._update(meta["id"], status="analysing")  # the same step again isn't a new start
    steps = server._read_meta(meta["id"])["timeline"]
    assert [s for s, _ in steps] == ["queued", "analysing"] and steps[0][1] <= steps[1][1]


def test_a_song_can_be_heard_as_flac_while_it_is_prepared(server, deleted, tmp_path):
    import subprocess
    wav = tmp_path / "beep.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(wav)], check=True)
    a, _ = sign_up(server, "ann")
    tid = server._import(wav.read_bytes(), "Beep.wav", "ann")["id"]  # still queued: not ready yet
    r = a.get(f"/api/tracks/{tid}/listen")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/flac" and r.content[:4] == b"fLaC"
    assert a.get("/api/tracks/nosuchsong/listen").status_code == 404


def test_failed_storage_cleanup_retries_without_restoring_library_membership(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "_trash_when_done", set())
    a, _ = sign_up(server, "ann")
    tid = server._import(b"retry deletion", "Retry.opus", "ann")["id"]
    server._update(tid, status="ready")
    trash = server._trash
    def fail(*args):
        raise OSError("bucket unavailable")
    monkeypatch.setattr(server, "_trash", fail)
    assert a.delete(f"/api/tracks/{tid}").status_code == 200
    assert tid not in ids(a)
    assert tid not in json.loads(server.USERS.read_text())["ann"]["songs"]
    assert tid in server._trash_when_done
    monkeypatch.setattr(server, "_trash", trash)
    server._cleanup_pending()
    assert tid not in server._trash_when_done
    assert not server._meta_path(tid).exists()


@pytest.mark.parametrize("aliases", [False, True])
def test_youtube_search_membership_recognizes_aliases_in_library_and_jam(server, deleted, monkeypatch, tmp_path, aliases):
    monkeypatch.setattr(server, "_jams", {})
    monkeypatch.setattr(server, "JAMS", tmp_path / "jams.json")
    a, _ = sign_up(server, "ann")
    b, _ = sign_up(server, "bob")
    tid = server._import(b"alias membership song", "Song.mp3", "ann", youtube_id="canonical01")["id"]
    if aliases:
        server._update(tid, youtube_ids=["original001", "canonical01"])
    monkeypatch.setattr(server.youtube, "search", lambda q: [{"id": vid} for vid in ("original001", "canonical01", "unrelated01")])
    expected = [aliases, True, False]
    assert [r["in_library"] for r in a.get("/api/youtube/search", params={"q": "aliases"}).json()] == expected
    assert [r["in_library"] for r in b.get("/api/youtube/search", params={"q": "aliases"}).json()] == [False, False, False]
    code = a.post("/api/jams").json()["code"]
    server._jam_add(code, tid, "ann", from_library=True)
    assert [r["in_library"] for r in a.get("/api/youtube/search", params={"q": "aliases", "jam": code}).json()] == expected
