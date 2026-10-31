import pytest
from fastapi.testclient import TestClient

from test_users import deleted, server  # noqa: F401


@pytest.mark.parametrize('body', [
    {'start': -1e12, 'end': 10, 'curve': [[0, 1], [10, 1]]},
    {'start': 10, 'end': 5, 'curve': [[0, 1], [10, 1]]},
    {'start': 300, 'end': 400, 'curve': [[0, 1], [400, 1]]},
    {'start': 0, 'end': 10, 'curve': []},
    {'start': 0, 'end': 10, 'curve': [[0], [10, 1]]},
    {'start': 0, 'end': 10, 'curve': [[0, 0], [10, 1]]},
    {'start': 0, 'end': 10, 'curve': [[0, 1e-12], [10, 1]]},
    {'start': 0, 'end': 10, 'curve': [[10, 1], [0, 1]]},
    {'start': 0, 'end': 10, 'curve': [[0, 1], [0, 1]]},
    {'start': 0, 'end': 10, 'curve': [[i, 1] for i in range(17)]},
    {'start': 'NaN', 'end': 10, 'curve': [[0, 1]]},
    {'start': 0, 'end': 'Infinity', 'curve': [[0, 1]]},
    {'start': 0, 'end': 10, 'curve': [['Infinity', 1]]},
    {'start': 0, 'end': 10, 'curve': [[0, 'NaN']]},
    {'start': 0, 'end': 10, 'curve': [[0, 'Infinity']]},
])
def test_invalid_render_never_dispatches(server, deleted, monkeypatch, body):
    monkeypatch.setattr(server, 'KEY', '')
    tid = server._import(b'render validation song', 'Render.mp3')['id']
    server._update(tid, status='ready', stem_seconds=270)
    monkeypatch.setattr(server, 'REMOTE', True)
    monkeypatch.setattr(server, '_cloud', lambda _: pytest.fail('invalid render reached cloud worker'))
    response = TestClient(server.app, raise_server_exceptions=False).post(f'/api/tracks/{tid}/render', json=body)
    assert response.status_code in (400, 422)


@pytest.mark.parametrize('stem_seconds, expected_end', [(30, 30), (600, 270)])
def test_render_clamps_to_available_stems(server, deleted, monkeypatch, stem_seconds, expected_end):
    monkeypatch.setattr(server, 'KEY', '')
    tid = server._import(b'clamped render song', 'Render.mp3')['id']
    server._update(tid, status='ready', stem_seconds=stem_seconds)
    calls = []
    worker = type('Worker', (), {'remote': lambda _, *args: calls.append(args) or {'map': [], 'stems': {}}})()
    monkeypatch.setattr(server, 'REMOTE', True)
    monkeypatch.setattr(server, '_cloud', lambda _: worker)
    response = TestClient(server.app).post(f'/api/tracks/{tid}/render', json={
        'start': 0, 'end': 1000, 'curve': [[0, .93], [10, 1], [1000, 1.08]]})
    assert response.status_code == 200
    assert calls[0][2] == expected_end
