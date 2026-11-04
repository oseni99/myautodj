import copy
import json

import pytest
from fastapi.testclient import TestClient

from test_users import deleted, server, EdgeAuth  # noqa: F401


@pytest.mark.parametrize('kind', ['users', 'jams'])
def test_failed_save_restores_memory_and_local_json_then_retry_persists(server, monkeypatch, tmp_path, kind):
    before = {'ann': {'songs': ['original']}} if kind == 'users' else {
        'shared': {'songs': [], 'removed': [{'id': 'song'}], 'last_added': 10}}
    state = copy.deepcopy(before)
    path = tmp_path / f'{kind}.json'
    path.write_text(json.dumps(before))
    monkeypatch.setattr(server, '_' + kind, state)
    monkeypatch.setattr(server, kind.upper(), path)
    stored = []
    def upload(path):
        if not stored:
            stored.append(None)
            raise OSError('bucket down')
        stored.append(json.loads(path.read_text()))
    monkeypatch.setattr(server.storage, 'put', upload)
    if kind == 'users':
        state['ann']['songs'].append('new')
        save = server._save_users
        retry = lambda: server._add_to('ann', 'new')
    else:
        save = lambda: server._jam_add('shared', 'song', 'ann', False)
        retry = save
    with pytest.raises(OSError, match='bucket down'):
        save()
    assert state == before
    assert json.loads(path.read_text()) == before
    retry()
    assert stored[-1] == state
    assert state != before


@pytest.mark.parametrize("existing", [False, True])
def test_failed_empty_library_provision_is_retryable(server, deleted, monkeypatch, existing):
    if existing:
        server._users["bob"] = {"songs": ["owned-song"]}
        server._save_users()
    client = TestClient(server.app, base_url='https://testserver', raise_server_exceptions=False)
    before = server.USERS.read_bytes() if server.USERS.exists() else None
    attempts = []
    def upload(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise OSError('bucket down')
    monkeypatch.setattr(server.storage, 'put', upload)
    client.auth = EdgeAuth(server)
    assert client.get('/api/tracks').status_code == 503
    assert 'ann' not in server._users
    if existing:
        assert server._users['bob'] == {'songs': ['owned-song']}
    assert (server.USERS.read_bytes() if server.USERS.exists() else None) == before
    assert client.get('/api/tracks').status_code == 200
    assert json.loads(server.USERS.read_text()) == server._users
    assert len(attempts) == 2
