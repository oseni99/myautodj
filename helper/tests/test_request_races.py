import threading
from types import SimpleNamespace

from test_users import deleted, server  # noqa: F401


def test_song_added_after_expiry_check_keeps_its_jam(server, monkeypatch, tmp_path):
    s = server
    monkeypatch.setattr(s, '_jams', {'race': {'songs': [], 'last_added': 0}})
    monkeypatch.setattr(s, 'JAMS', tmp_path / 'jams.json')
    monkeypatch.setattr(s, '_trash_when_done', set())
    checked, release = threading.Event(), threading.Event()
    end = s._end_jam
    result, errors = [], []

    def delayed_end(code, **kwargs):
        checked.set()
        assert release.wait(5)
        return end(code, **kwargs)

    def lookup():
        try:
            result.append(s._live_jam('race'))
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(s, '_end_jam', delayed_end)
    reader = threading.Thread(target=lookup)
    reader.start()
    try:
        assert checked.wait(5)
        assert s._jam_add('race', 'new-song', 'ann', False)
    finally:
        release.set()
        reader.join(5)
    assert not reader.is_alive() and not errors
    assert result == [s._jams.get('race')]
    assert result[0] is not None
    assert [song['id'] for song in result[0]['songs']] == ['new-song']
    assert not s._trash_when_done


def test_simultaneous_duplicate_downloads_share_one_job(server, monkeypatch):
    s = server
    checked, release, second_arrived = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()

    class DownloadLock:
        def __enter__(self):
            if threading.current_thread().name == 'second':
                second_arrived.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    class Downloads(dict):
        def get(self, key, default=None):
            value = super().get(key, default)
            if threading.current_thread().name == 'first':
                checked.set()
                assert release.wait(5)
            else:
                second_arrived.set()
            return value

    monkeypatch.setattr(s, 'downloads', Downloads())
    monkeypatch.setattr(s, '_downloads_lock', DownloadLock(), raising=False)
    monkeypatch.setattr(s, '_wake', lambda *args: None)
    queued, results, errors = [], [], []
    monkeypatch.setattr(s._downloader, 'submit', lambda *args: queued.append(args))
    request = SimpleNamespace(state=SimpleNamespace(user='ann'))

    def download():
        try:
            results.append(s.youtube_download(s.DownloadRequest(id='sameVideo01'), request))
        except BaseException as error:
            errors.append(error)

    first = threading.Thread(target=download, name='first')
    second = threading.Thread(target=download, name='second')
    first.start()
    try:
        assert checked.wait(5)
        second.start()
        assert second_arrived.wait(5)
    finally:
        release.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert not first.is_alive() and not second.is_alive() and not errors
    assert len(queued) == 1
    assert len(results) == 2 and results[0] is results[1]
def test_search_skips_a_song_deleted_after_its_exists_check(server, deleted, monkeypatch):
    from pathlib import Path
    from test_users import sign_up
    client, _ = sign_up(server, 'ann')
    track = server._import(b'search deletion race', 'Song.mp3', 'ann')
    target = server._meta_path(track['id'])
    read = Path.read_text
    def read_after_delete(path, *args, **kwargs):
        if path == target:
            raise FileNotFoundError('deleted after exists check')
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read_after_delete)
    monkeypatch.setattr(server.youtube, 'search', lambda query: [{'id': 'abcdefghijk'}])
    response = client.get('/api/youtube/search?q=song')
    assert response.status_code == 200
    assert response.json() == [{'id': 'abcdefghijk', 'in_library': False}]
