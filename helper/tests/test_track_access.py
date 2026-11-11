import io
import json
import time

import numpy as np
import pytest

from test_users import deleted, server, sign_up  # noqa: F401


@pytest.fixture
def audio(server, deleted, monkeypatch, tmp_path):
    monkeypatch.setattr(server, '_jams', {})
    monkeypatch.setattr(server, 'JAMS', tmp_path / 'jams.json')
    owner, _ = sign_up(server, 'ann')
    guest, _ = sign_up(server, 'bob')
    stranger, _ = sign_up(server, 'carl')
    wav = io.BytesIO()
    server.sf.write(wav, np.zeros((4410, 2)), server.SR, format='WAV')
    tid = server._import(wav.getvalue(), 'Private.wav', 'ann')['id']
    server._update(tid, status='ready', stem_seconds=.1)
    folder = server.DATA / tid
    for stem in server.stretch.STEMS:
        server.sf.write(folder / f'{stem}.flac', np.zeros((4410, 2)), server.SR)
    (folder / 'peaks.json').write_text(json.dumps({'duration': .1, 'peaks': [0] * 120}))
    monkeypatch.setattr(server.stretch, 'render', lambda *args: {'map': [], 'stems': {}})
    code = owner.post('/api/jams').json()['code']
    server._jam_add(code, tid, 'ann', from_library=True)
    assert guest.post(f'/api/jams/{code}/join').status_code == 200
    return owner, guest, stranger, tid, code


def response(client, tid, endpoint):
    if endpoint == 'data':
        return client.get(f'/data/{tid}/original.wav', follow_redirects=False)
    if endpoint == 'render':
        return client.post(f'/api/tracks/{tid}/render', json={'start': 0, 'end': .1, 'curve': [[0, 1]]})
    return client.get(f'/api/tracks/{tid}/{endpoint}', params={
        'stem': 'drums', 'start': 0, 'end': .1,
    })


@pytest.mark.parametrize('endpoint', ['data', 'render', 'slice', 'listen', 'peaks'])
@pytest.mark.parametrize('r2', [False, True])
def test_unrelated_account_cannot_read_or_process_a_song(server, audio, monkeypatch, endpoint, r2):
    _, _, stranger, tid, _ = audio
    monkeypatch.setattr(server.storage, 'ON', r2)
    monkeypatch.setattr(server.storage, 'url', lambda *args: pytest.fail('outsider received a bucket link'))
    monkeypatch.setattr(server.stretch, 'render', lambda *args: pytest.fail('outsider dispatched a render'))
    assert response(stranger, tid, endpoint).status_code == 404


@pytest.mark.parametrize('endpoint', ['data', 'render', 'slice', 'listen', 'peaks'])
def test_owner_and_jam_guest_keep_audio_access(server, audio, endpoint):
    owner, guest, _, tid, _ = audio
    assert response(owner, tid, endpoint).status_code == 200
    assert response(guest, tid, endpoint).status_code == 200


@pytest.mark.parametrize('endpoint', ['data', 'render', 'slice', 'listen', 'peaks'])
def test_jam_host_can_play_a_song_outside_their_library(server, audio, endpoint):
    owner, _, _, tid, _ = audio
    server._users['ann']['songs'].remove(tid)
    assert response(owner, tid, endpoint).status_code == 200


@pytest.mark.parametrize('endpoint', ['data', 'render', 'slice', 'listen', 'peaks'])
def test_expired_or_ended_jam_no_longer_grants_audio_access(server, audio, endpoint):
    owner, guest, _, tid, code = audio
    server._jams[code]['last_added'] = time.time() - server.JAM_IDLE - 1
    assert response(guest, tid, endpoint).status_code == 404
    assert response(owner, tid, endpoint).status_code == 200
    server._jams.pop(code)
    assert response(guest, tid, endpoint).status_code == 404


def test_removed_jam_song_remains_available_for_undo(server, audio):
    owner, guest, _, tid, code = audio
    assert owner.delete(f'/api/jams/{code}/songs/{tid}').status_code == 200
    assert response(guest, tid, 'data').status_code == 200
    assert owner.post(f'/api/jams/{code}/songs/{tid}/back').status_code == 200
    assert response(guest, tid, 'data').status_code == 200


def test_audio_only_request_can_authorize_from_persisted_membership(server, audio, monkeypatch):
    owner, _, _, tid, _ = audio
    monkeypatch.setattr(server, '_jams', {})
    assert response(owner, tid, 'data').status_code == 200


def test_authorized_audio_keeps_bucket_redirects(server, audio, monkeypatch):
    owner, _, _, tid, _ = audio
    monkeypatch.setattr(server.storage, 'ON', True)
    monkeypatch.setattr(server.storage, 'url', lambda key: f'https://bucket.test/{key}')
    result = response(owner, tid, 'data')
    assert result.status_code == 302
    assert result.headers['location'] == f'https://bucket.test/tracks/{tid}/original.wav'
