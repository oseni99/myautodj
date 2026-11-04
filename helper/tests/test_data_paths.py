import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parents[1]))

SECRET = b"R2_SECRET_ACCESS_KEY=decoy-must-never-be-served"
BAD = ["../r2.env", "x/../../r2.env", "%2e%2e/r2.env", "x/%2e%2e/%2e%2e/r2.env", "/etc/passwd", "r2.env", "x/./y"]


@pytest.fixture(scope="module")
def server():
    module = importlib.import_module("server")
    (module.DATA.parent / "r2.env").write_bytes(SECRET)
    (module.DATA / "abc").mkdir(parents=True, exist_ok=True)
    (module.DATA / "abc" / "drums.flac").write_bytes(b"drum bytes")
    return module


def get(client, path):
    # httpx drops literal "." and ".." segments before sending; %2e reaches the handler as "." unchanged.
    return client.get("/data/" + path.replace(".", "%2e"), follow_redirects=False)


@pytest.mark.parametrize("path", BAD)
def test_r2_off_rejects_escapes(server, path):
    r = get(TestClient(server.app), path)
    assert r.status_code == 404, f"{path!r} should be refused with R2 off, got {r.status_code}"
    assert SECRET not in r.content, f"{path!r} served the r2.env decoy"


@pytest.mark.parametrize("path", BAD)
def test_r2_on_rejects_escapes(server, monkeypatch, path):
    monkeypatch.setattr(server.storage, "ON", True)
    monkeypatch.setattr(server.storage, "url", lambda k: f"https://r2.test/{k}")
    r = get(TestClient(server.app), path)
    assert r.status_code == 404, f"{path!r} should be refused with R2 on, got {r.status_code} -> {r.headers.get('location')}"


def test_r2_off_serves_a_song_file(server):
    r = get(TestClient(server.app), "abc/drums.flac")
    assert (r.status_code, r.content) == (200, b"drum bytes"), "a valid song path should return the file"


def test_r2_on_redirects_to_the_track_key(server, monkeypatch):
    monkeypatch.setattr(server.storage, "ON", True)
    monkeypatch.setattr(server.storage, "url", lambda k: f"https://r2.test/{k}")
    r = get(TestClient(server.app), "abc/drums.flac")
    assert (r.status_code, r.headers["location"]) == (302, "https://r2.test/tracks/abc/drums.flac"), \
        "a valid song path should redirect to its tracks/ key"


def test_sign_in_is_required_when_key_set(server, monkeypatch):
    monkeypatch.setattr(server, "KEY", "k3y")
    c = TestClient(server.app, base_url="https://testserver")
    assert c.get("/api/tracks").status_code == 401, "no cookie: refused"
    assert c.get("/api/tracks", headers={"X-Mydj-Key": "k3y"}).status_code == 401, "the old key header is gone"
    assert c.get("/?key=k3y", follow_redirects=False).status_code == 401, "the old key link is gone"
    assert c.get("/login").status_code == 401, "Cloudflare serves the public sign-in page"


def test_a_dropped_song_is_imported_once(server, monkeypatch):
    monkeypatch.setattr(server.media, "validate_file", lambda path: None)
    monkeypatch.setattr(server, "_advance", lambda tid, status, **f: server._update(tid, status=status, **f))  # no analysis
    c = TestClient(server.app)
    ids = [c.post("/api/tracks", files={"file": ("Song.MP3", b"same bytes")}).json()["id"] for _ in range(2)]
    assert ids[0] == ids[1], "the same file dropped twice should be one song"
    listed = [t for t in c.get("/api/tracks").json() if t["id"] == ids[0]]
    assert len(listed) == 1 and listed[0]["file"] == "original.mp3", f"it should be listed once, got {listed}"


def test_two_quick_deletes_give_one_delete_and_one_not_found(server, monkeypatch, tmp_path):
    import threading, time
    monkeypatch.setattr(server.media, "validate_file", lambda path: None)
    monkeypatch.setattr(server, "_advance", lambda tid, status, **f: server._update(tid, status=status, **f))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)  # the Mac's Trash, without touching the real one
    (tmp_path / ".Trash").mkdir()
    monkeypatch.setattr(server.storage, "delete", lambda tid, original: time.sleep(0.2))  # the bucket's slow part
    c = TestClient(server.app)
    tid = c.post("/api/tracks", files={"file": ("Twice.mp3", b"pressed twice")}).json()["id"]
    server._update(tid, status="ready")
    codes = []
    presses = [threading.Thread(target=lambda: codes.append(c.delete(f"/api/tracks/{tid}").status_code)) for _ in range(2)]
    for p in presses:
        p.start()
    for p in presses:
        p.join()
    assert sorted(codes) == [200, 404], f"the second press should find it gone, not fail: {codes}"
    assert (tmp_path / ".Trash" / "Twice.mp3").exists(), "with R2 off the original goes to the Mac's Trash"


def test_page_scripts_carry_a_fingerprint(server):
    page = TestClient(server.app).get("/").text
    assert f'/web/mix.js?v={server._SCRIPTS}"' in page and 'src="/web/mix.js"' not in page, \
        "a new page must never load an old saved script"
