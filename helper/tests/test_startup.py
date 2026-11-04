import time

from fastapi.testclient import TestClient
from test_users import server, deleted, sign_up, EdgeAuth  # noqa: F401


def test_verified_wake_and_identity_do_not_start_audio_workers(server, deleted, monkeypatch):
    calls = []
    monkeypatch.setattr(server, '_wake', lambda kind: calls.append(kind))
    client = TestClient(server.app, base_url='https://testserver')
    assert client.post('/api/wake').status_code == 401
    client.auth = EdgeAuth(server, '', 'wake')
    assert client.post('/api/wake').json() == {'ok': True}
    assert not server._users and not calls
    signed_in, _ = sign_up(server, 'ann')
    assert signed_in.get('/api/me').json()['name'] == 'ann'
    assert not calls
    assert signed_in.post('/api/library/start').status_code == 200
    assert calls == ['render']
    assert client.post('/api/library/start').status_code == 401


def test_stale_tab_cannot_mutate_another_account(server, deleted):
    client, _ = sign_up(server, 'ann')
    response = client.delete('/api/tracks/old-song', headers={'X-Mydj-Account': 'bob'})
    assert response.status_code == 409
    assert response.headers['X-Mydj-User'] == 'ann'


def test_static_guest_join_is_idempotent(server, deleted, monkeypatch, tmp_path):
    client, _ = sign_up(server, 'ann')
    monkeypatch.setattr(server, '_jams', {'abc123': {'host': 'bob', 'guests': [], 'songs': [], 'last_added': time.time()}})
    monkeypatch.setattr(server, 'JAMS', tmp_path/'jams.json')
    for _ in range(2):
        assert client.post('/api/jams/abc123/join').status_code == 200
    assert server._jams['abc123']['guests'] == ['ann']
    assert client.get('/api/jams/mine').headers['X-Mydj-User'] == 'ann'
