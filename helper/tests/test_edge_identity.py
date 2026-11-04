import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from test_users import assertion, deleted, server, sign_up  # noqa: F401


@pytest.mark.parametrize("path", ["/", "/login", "/web/app.css", "/api/tracks", "/data/song/original.flac", "/api/wake"])
def test_origin_refuses_requests_without_worker_identity(server, deleted, path):
    client = TestClient(server.app, cookies={"mydj_user": "ann.old-signature", "mydj_name": "ann"})
    assert client.get(path).status_code == 401
    assert server._users == {}


@pytest.mark.parametrize("claims", [
    {"exp": 1}, {"exp": int(time.time()) + 300}, {"exp": True},
    {"method": "POST"}, {"path": "/api/tracks?another=1"},
    {"sub": "Ann"}, {"sub": ""}, {"sub": "../ann"}, {"purpose": "admin"},
    {"extra": "ignored"}, {"purpose": "wake", "sub": ""},
])
def test_invalid_or_mismatched_claims_are_refused(server, deleted, claims):
    token = assertion(server.KEY, **claims)
    response = TestClient(server.app).get("/api/tracks", headers={"X-Mydj-Identity": token})
    assert response.status_code == 401
    assert server._users == {}


def test_tampered_and_wrong_secret_assertions_are_refused(server, deleted):
    good = assertion(server.KEY)
    payload, signature = good.split(".")
    tokens = ["ann", "", "bad.payload", payload + "." + "0" * 64,
              payload[:-1] + ("A" if payload[-1] != "A" else "B") + "." + signature,
              assertion("wrong-secret")]
    for token in tokens:
        assert TestClient(server.app).get("/api/tracks", headers={"X-Mydj-Identity": token}).status_code == 401
    assert server._users == {}


def test_query_and_percent_encoding_are_bound_to_request(server, deleted):
    client = TestClient(server.app)
    path = "/api/tracks?name=a%2Fb&order=1"
    headers = {"X-Mydj-Identity": assertion(server.KEY, path=path)}
    assert client.get(path, headers=headers).status_code == 200
    assert client.get(path.replace("%2F", "/"), headers=headers).status_code == 401
    assert client.get("/api/tracks", headers=headers).status_code == 401


def test_provision_is_durable_idempotent_and_keeps_existing_ownership(server, deleted, monkeypatch):
    a, _ = sign_up(server, "ann")
    tid = server._import(b"owned before reload", "Owned.mp3", "ann")["id"]
    saved = json.loads(server.USERS.read_text())
    monkeypatch.setattr(server, "_users", saved)
    monkeypatch.setattr(server.storage, "put", lambda path: pytest.fail("existing membership was rewritten"))
    for _ in range(2):
        assert [song["id"] for song in a.get("/api/tracks").json()] == [tid]
    assert json.loads(server.USERS.read_text()) == saved == {"ann": {"songs": [tid]}}


def test_concurrent_provision_writes_once(server, deleted, monkeypatch):
    writes = []
    monkeypatch.setattr(server.storage, "put", lambda path: writes.append(json.loads(path.read_text())))
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(server._ensure_library_user, ["ann"] * 16))
    assert writes == [{"ann": {"songs": []}}]


def test_required_edge_auth_fails_closed_when_secret_is_missing(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "KEY", "")
    monkeypatch.setattr(server, "EDGE_AUTH", True)
    client = TestClient(server.app)
    assert client.get("/api/tracks").status_code == 503
    assert client.post("/api/wake").status_code == 503
    assert server._users == {}


def test_password_routes_are_absent_even_for_verified_user(server, deleted):
    client, _ = sign_up(server, "ann")
    for path in ("/api/signup", "/api/login", "/api/logout"):
        assert client.post(path, json={"name": "ann", "password": "unused"}).status_code == 404


def test_modal_scope_without_raw_path_accepts_bound_identity(server, deleted):
    async def modal_scope(scope, receive, send):
        scope.pop('raw_path', None)
        await server.app(scope, receive, send)

    client = TestClient(modal_scope)
    token = assertion(server.KEY, method='POST', path='/api/wake', purpose='wake', name='')
    assert client.post('/api/wake', headers={'X-Mydj-Identity': token}).status_code == 200
    assert client.post('/api/library/start', headers={'X-Mydj-Identity': token}).status_code == 401
    assert not server._users


def test_decoded_scope_binds_encoded_filename_without_raw_path(server, deleted):
    async def modal_scope(scope, receive, send):
        scope.pop('raw_path', None)
        await server.app(scope, receive, send)

    client = TestClient(modal_scope)
    path = '/data/song/Caf%C3%A9%20%2B%20%28Live%29.flac'
    canonical = "/data/song/Caf%C3%A9%20%2B%20(Live).flac"
    token = assertion(server.KEY, path=canonical)
    # A valid identity reaches the route's missing-file response, not the auth rejection.
    assert client.get(path, headers={'X-Mydj-Identity': token}).status_code == 404
    assert client.get(path.replace('song/', 'other/'), headers={'X-Mydj-Identity': token}).status_code == 401
