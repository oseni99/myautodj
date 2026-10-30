import importlib
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parents[1]))

SECRET = b"R2_SECRET_ACCESS_KEY=decoy-must-never-be-served"
BAD = ["../r2.env", "x/../../r2.env", "%2e%2e/r2.env", "x/%2e%2e/%2e%2e/r2.env", "/etc/passwd", "r2.env", "x/./y"]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("mydj")
    os.environ.update(MYDJ_DATA=str(root / "data"), MYDJ_LIBRARY=str(root / "library"), R2_BUCKET="")
    (root / "r2.env").write_bytes(SECRET)
    (root / "data" / "abc").mkdir(parents=True)
    (root / "data" / "abc" / "drums.flac").write_bytes(b"drum bytes")
    return importlib.import_module("server")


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


def test_key_is_required_when_set(server, monkeypatch):
    monkeypatch.setattr(server, "KEY", "k3y")
    c = TestClient(server.app)
    assert c.get("/api/library").status_code == 401, "no key: refused"
    assert c.get("/api/library", headers={"X-Mydj-Key": "wrong"}).status_code == 401, "wrong key: refused"
    assert c.get("/api/library", headers={"X-Mydj-Key": "k3y"}).status_code == 200, "header key: allowed"
    r = c.get("/?key=k3y", follow_redirects=False)
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower() and "secure" in r.headers["set-cookie"].lower(), \
        "the key link sets a secure, HttpOnly cookie"
    assert TestClient(server.app, cookies={"mydj_key": "k3y"}).get("/api/library").status_code == 200, "cookie key: allowed"
