import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_users import deleted, server, sign_up  # noqa: F401


@pytest.fixture
def queue(server, deleted, monkeypatch):
    queued = []
    monkeypatch.setattr(server._downloader, 'submit', lambda fn, *args: queued.append((fn, args)))
    monkeypatch.setattr(server, '_wake', lambda *args: None)
    monkeypatch.setattr(server.genre, 'find', lambda *args: None)
    return queued


def test_acceptance_is_durable_before_submission_and_duplicates_share_one_job(server, queue, monkeypatch):
    client, _ = sign_up(server, 'ann')
    def submit(fn, *args):
        saved = json.loads(server.DOWNLOADS.read_text())
        assert saved[json.dumps(args[:3])] == {'user': 'ann', 'id': 'abcdefghijk', 'title': 'Song', 'jam': ''}
        queue.append((fn, args))
    monkeypatch.setattr(server._downloader, 'submit', submit)
    for _ in range(2):
        assert client.post('/api/youtube/download', json={'id': 'abcdefghijk', 'title': 'Song'}).status_code == 200
    assert len(queue) == 1


def test_failed_acceptance_schedules_nothing_and_retry_works(server, queue, monkeypatch):
    client, _ = sign_up(server, 'ann')
    put = server.storage.put
    def fail(path):
        if path == server.DOWNLOADS:
            raise OSError('bucket unavailable')
        put(path)
    monkeypatch.setattr(server.storage, 'put', fail)
    assert client.post('/api/youtube/download', json={'id': 'abcdefghijk'}).status_code == 503
    assert queue == [] and server.downloads == {} and server._pending_downloads == {}
    monkeypatch.setattr(server.storage, 'put', put)
    assert client.post('/api/youtube/download', json={'id': 'abcdefghijk'}).status_code == 200
    assert len(queue) == 1


def test_recovery_keeps_each_account_and_destination_and_skips_ended_jams(server, queue, monkeypatch):
    import time
    for user in ['ann', 'bob']:
        sign_up(server, user)
    monkeypatch.setattr(server, '_jams', {'shared': {'host': 'ann', 'guests': ['bob'], 'last_added': time.time()}})
    for user, jam in [('ann', ''), ('bob', ''), ('bob', 'shared'), ('ann', 'ended')]:
        server._queue_download(user, server.DownloadRequest(id='abcdefghijk', jam=jam))
    saved = json.loads(server.DOWNLOADS.read_text())
    server.downloads.clear()
    server._pending_downloads = saved
    queue.clear()
    server._resume_downloads()
    assert {args[:3] for _, args in queue} == {('ann', 'abcdefghijk', ''), ('bob', 'abcdefghijk', ''), ('bob', 'abcdefghijk', 'shared')}
    server._resume_downloads()
    assert len(queue) == 3
    assert all(job['jam'] != 'ended' for job in json.loads(server.DOWNLOADS.read_text()).values())


@pytest.mark.parametrize('cached', [True, False])
def test_terminal_downloads_are_retired_on_cached_success_and_failure(server, queue, monkeypatch, cached):
    client, _ = sign_up(server, 'ann')
    vid = 'cached00001' if cached else 'failed00001'
    if cached:
        server._import(b'cached song', 'Cached.opus', 'ann', youtube_id=vid)
    def unavailable(*args):
        raise RuntimeError('unavailable video')
    monkeypatch.setattr(server.youtube, 'download', unavailable)
    client.post('/api/youtube/download', json={'id': vid})
    fn, args = queue.pop()
    fn(*args)
    assert server.downloads[args[:3]]['status'] == ('done' if cached else 'error')
    assert json.loads(server.DOWNLOADS.read_text()) == {}


def test_deletion_cancels_a_stale_completed_request_before_recovery(server, queue):
    client, _ = sign_up(server, 'ann')
    track = server._import(b'cancelled song', 'Cancel.opus', 'ann', youtube_id='abcdefghijk')
    server._update(track['id'], status='ready')
    client.post('/api/youtube/download', json={'id': 'abcdefghijk'})
    assert client.delete('/api/tracks/' + track['id']).status_code == 200
    fn, args = queue.pop()
    fn(*args)
    assert track['id'] not in server._users['ann']['songs']
    assert json.loads(server.DOWNLOADS.read_text()) == {}
    server.downloads.clear()
    server._resume_downloads()
    assert queue == []


def test_old_attempt_cannot_retire_a_new_retry(server, queue):
    client, _ = sign_up(server, 'ann')
    client.post('/api/youtube/download', json={'id': 'abcdefghijk'})
    at = ('ann', 'abcdefghijk', '')
    old = server.downloads[at]
    old['status'] = 'error'
    client.post('/api/youtube/download', json={'id': 'abcdefghijk'})
    server._retire_download(at, old)
    assert json.dumps(at) in json.loads(server.DOWNLOADS.read_text())
    assert server.downloads[at]['status'] == 'queued'


@pytest.mark.parametrize('status', ['done', 'error'])
def test_terminal_progress_expires_after_retirement_but_remains_pollable_first(server, queue, monkeypatch, status):
    clock = [1000.0]
    monkeypatch.setattr(server.time, 'time', lambda: clock[0])
    client, _ = sign_up(server, 'ann')
    server._queue_download('ann', server.DownloadRequest(id='abcdefghijk'))
    at = ('ann', 'abcdefghijk', '')
    state = server.downloads[at]
    state['status'] = status
    if status == 'done':
        track = server._import(b'expiring progress', 'Expiry.opus', 'ann')
        state['track_id'] = track['id']
    server._retire_download(at, state)
    assert not server._pending_downloads
    clock[0] += 14 * 60
    server._retire_download(at, state)
    assert [s['id'] for s in client.get('/api/youtube/downloads').json()] == ['abcdefghijk']
    clock[0] += 60
    server._retire_download(at, state)
    assert at not in server.downloads
    assert client.get('/api/youtube/downloads').json() == []


def test_progress_does_not_expire_until_retirement_is_durable(server, queue, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(server.time, 'time', lambda: clock[0])
    server._queue_download(None, server.DownloadRequest(id='abcdefghijk'))
    at = (None, 'abcdefghijk', '')
    state = server.downloads[at]
    state['status'] = 'error'
    put = server.storage.put
    monkeypatch.setattr(server.storage, 'put', lambda path: (_ for _ in ()).throw(OSError('bucket down')))
    for _ in range(2):
        with pytest.raises(OSError, match='bucket down'):
            server._retire_download(at, state)
        clock[0] += 3600
    assert server.downloads[at] is state
    assert json.dumps(at) in server._pending_downloads
    monkeypatch.setattr(server.storage, 'put', put)
    server._retire_download(at, state)
    assert not server._pending_downloads and server.downloads[at] is state
    clock[0] += 15 * 60
    server._retire_download(at, state)
    assert at not in server.downloads


def test_cancelled_download_cannot_restore_a_deleted_song_after_progress_updates(server, queue, monkeypatch):
    client, _ = sign_up(server, 'ann')
    body = b'cancel during download'
    track = server._import(body, 'Cancel.opus', 'ann', youtube_id='cancelled01')
    server._update(track['id'], status='ready')
    monkeypatch.setattr(server, '_from_video', lambda vid: None)
    def download(vid, folder, progress):
        assert client.delete('/api/tracks/' + track['id']).status_code == 200
        progress(.5)
        path = folder / 'Cancel.opus'
        path.write_bytes(body)
        return path
    monkeypatch.setattr(server.youtube, 'download', download)
    client.post('/api/youtube/download', json={'id': 'cancelled01'})
    fn, args = queue.pop()
    fn(*args)
    assert track['id'] not in server._users['ann']['songs']
    assert not server._meta_path(track['id']).exists()
    assert json.loads(server.DOWNLOADS.read_text()) == {}


def test_actual_process_restart_resumes_without_a_browser(tmp_path):
    helper = Path(__file__).parents[1]
    env = {**os.environ, 'MYDJ_DATA': str(tmp_path / 'data'), 'R2_BUCKET': '', 'PYTHONPATH': str(helper)}
    accept = '''
import server
server._downloader.submit = lambda *args: None
server._queue_download(None, server.DownloadRequest(id='abcdefghijk', title='Restart song'))
'''
    subprocess.run([sys.executable, '-c', accept], env=env, check=True, capture_output=True, text=True, timeout=15)
    resume = '''
import concurrent.futures,threading
threading.Thread.start = lambda self: None
class Immediate:
 def __init__(self,*args):pass
 def submit(self,fn,*args):
  future=concurrent.futures.Future()
  try:future.set_result(fn(*args))
  except BaseException as error:future.set_exception(error)
  return future
concurrent.futures.ThreadPoolExecutor=Immediate
import youtube,genre
from pathlib import Path
calls=[]
def download(vid,folder,progress):
 calls.append(vid)
 path=folder/'Recovered.opus';path.write_bytes(b'recovered audio');return path
youtube.download=download
genre.find=lambda *args:None
import server,json
assert calls==['abcdefghijk'],calls
assert server.downloads[(None,'abcdefghijk','')]['status']=='done'
assert json.loads(server.DOWNLOADS.read_text())=={}
assert len(list(server.DATA.glob('*/meta.json')))==1
print('restart recovered accepted download without browser')
'''
    result = subprocess.run([sys.executable, '-c', resume], env=env, check=True, capture_output=True, text=True, timeout=15)
    assert 'restart recovered accepted download without browser' in result.stdout


def test_failed_retirement_preserves_work_and_delete_requires_durable_cancellation(server, queue, monkeypatch):
    client, _ = sign_up(server, 'ann')
    track = server._import(b'durable cancellation', 'Cancel.opus', 'ann', youtube_id='persisted01')
    server._update(track['id'], status='ready')
    client.post('/api/youtube/download', json={'id': 'persisted01'})
    at = ('ann', 'persisted01', '')
    put = server.storage.put
    def fail(path):
        if path == server.DOWNLOADS:
            raise OSError('bucket unavailable')
        put(path)
    monkeypatch.setattr(server.storage, 'put', fail)
    fn, args = queue.pop()
    fn(*args)
    assert server.downloads[at]['status'] == 'done'
    assert json.dumps(at) in server._pending_downloads
    from fastapi.testclient import TestClient
    from test_users import EdgeAuth
    failed_client = TestClient(server.app, base_url='https://testserver', raise_server_exceptions=False)
    failed_client.auth = EdgeAuth(server)
    assert failed_client.delete('/api/tracks/' + track['id']).status_code == 500
    assert track['id'] in server._users['ann']['songs']
    monkeypatch.setattr(server.storage, 'put', put)
    assert client.delete('/api/tracks/' + track['id']).status_code == 200
    assert json.loads(server.DOWNLOADS.read_text()) == {}


def test_old_queued_callback_cannot_execute_a_replacement_retry(server, queue, monkeypatch):
    client, _ = sign_up(server, 'ann')
    client.post('/api/youtube/download', json={'id': 'replace0001'})
    old_fn, old_args = queue.pop()
    server.downloads[old_args[:3]]['status'] = 'error'
    client.post('/api/youtube/download', json={'id': 'replace0001'})
    monkeypatch.setattr(server.youtube, 'download', lambda *args: pytest.fail('stale callback started a replacement job'))
    old_fn(*old_args)
    assert server.downloads[old_args[:3]]['status'] == 'queued'
    assert len(queue) == 1


def test_deletion_cancels_all_video_aliases_for_deduplicated_audio_after_restart(server, queue):
    client, _ = sign_up(server, 'ann')
    body = b'same audio different videos'
    track = server._import(body, 'Same.opus', 'ann', youtube_id='firstVideo1')
    server._update(track['id'], status='ready')
    client.post('/api/youtube/download', json={'id': 'firstVideo1'})
    server._import(body, 'Same.opus', 'ann', youtube_id='otherVideo1')
    assert server._from_video('firstVideo1')['id'] == track['id']
    saved = json.loads(server.DOWNLOADS.read_text())
    server.downloads.clear()
    server._pending_downloads = saved
    queue.clear()
    server._resume_downloads()
    assert client.delete('/api/tracks/' + track['id']).status_code == 200
    fn, args = queue.pop()
    fn(*args)
    assert track['id'] not in server._users['ann']['songs']
    assert json.loads(server.DOWNLOADS.read_text()) == {}
