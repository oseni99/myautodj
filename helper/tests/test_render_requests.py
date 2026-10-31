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


def test_deletion_waits_for_render_uploads_and_other_songs_can_render(server, deleted, monkeypatch):
    import threading
    from test_users import sign_up
    a, _ = sign_up(server, 'ann')
    tid = server._import(b'render deletion race', 'Race.opus', 'ann')['id']
    other = server._import(b'independent render', 'Other.opus', 'ann')['id']
    for song in (tid, other):
        server._update(song, status='ready', stem_seconds=30)
    started, release, deleting = threading.Event(), threading.Event(), threading.Event()
    events, responses, errors = [], {}, []
    real_deleting = server._deleting
    def watched_deleting(song):
        if song == tid and started.is_set():
            deleting.set()
        return real_deleting(song)
    def remote(song, *args):
        if song == tid:
            started.set()
            assert release.wait(5)
            folder = server.DATA / tid / 'stretched' / 'test'
            folder.mkdir(parents=True)
            (folder / 'map.json').write_text('{}')
            events.append('uploaded')
        return {'map': [], 'stems': {}}
    monkeypatch.setattr(server, '_deleting', watched_deleting)
    monkeypatch.setattr(server, 'REMOTE', True)
    monkeypatch.setattr(server, '_cloud', lambda _: type('Worker', (), {'remote': staticmethod(remote)})())
    monkeypatch.setattr(server.storage, 'delete', lambda *args: events.append('deleted'))
    body = {'start': 0, 'end': 20, 'curve': [[0, 1]]}
    def run(name, fn):
        try:
            responses[name] = fn()
        except BaseException as error:
            errors.append(error)
    rendering = threading.Thread(target=run, args=('render', lambda: a.post(f'/api/tracks/{tid}/render', json=body)))
    deletion = threading.Thread(target=run, args=('delete', lambda: a.delete(f'/api/tracks/{tid}')))
    rendering.start()
    try:
        assert started.wait(5)
        deletion.start()
        assert deleting.wait(5)
        assert events == []
        assert a.post(f'/api/tracks/{other}/render', json=body).status_code == 200
    finally:
        release.set()
        rendering.join(5)
        if deletion.ident is not None:
            deletion.join(5)
    assert not rendering.is_alive() and not deletion.is_alive()
    assert not errors
    assert responses['render'].status_code == responses['delete'].status_code == 200
    assert events == ['uploaded', 'deleted']
    assert not (server.DATA / tid).exists()
    assert a.post(f'/api/tracks/{tid}/render', json=body).status_code == 404


def test_two_renders_of_one_song_run_side_by_side(server, deleted, monkeypatch):
    import threading
    from test_users import sign_up
    a, _ = sign_up(server, 'ann')
    tid = server._import(b'two curves at once', 'Twice.opus', 'ann')['id']
    server._update(tid, status='ready', stem_seconds=30)
    both = threading.Barrier(2, timeout=5)  # each render waits here until the other one is running too
    def remote(song, *args):
        both.wait()
        return {'map': [], 'stems': {}}
    monkeypatch.setattr(server, 'REMOTE', True)
    monkeypatch.setattr(server, '_cloud', lambda _: type('Worker', (), {'remote': staticmethod(remote)})())
    codes = []
    curves = ([[0, 1], [10, 1.05]], [[0, 1], [10, 0.95]])  # a set change asked for another curve
    threads = [threading.Thread(target=lambda c=c: codes.append(
        a.post(f'/api/tracks/{tid}/render', json={'start': 0, 'end': 20, 'curve': c}).status_code)) for c in curves]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert codes == [200, 200], "neither render waited for the other (one at a time, they'd break the barrier)"
