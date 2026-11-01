import json

import pytest
from botocore.exceptions import ClientError

from test_cleanup_retry import cleanup  # noqa: F401
from test_storage_queue import FakeS3
from test_users import deleted, ids, server, sign_up  # noqa: F401
from storage import delete as bucket_delete


def test_partial_bucket_deletion_stays_off_library_and_cleanup_finishes_it(cleanup, monkeypatch):
    s = cleanup
    client, _ = sign_up(s, 'ann')
    body = b'partial bucket deletion'
    tid = s._import(body, 'Song.opus', 'ann', youtube_id='partialVid1')['id']
    s._update(tid, status='ready')
    original = s.DATA / tid / 'original.opus'
    stem = s.DATA / tid / 'drums.flac'
    stem.write_bytes(b'stem')
    files = [s._meta_path(tid), original, stem]
    bucket = FakeS3({s.storage.key(p): p.stat().st_size for p in files})
    delete = bucket.delete_objects
    failed_key = s.storage.key(stem)

    def partial(Bucket, Delete):
        delete(Bucket, {'Objects': [o for o in Delete['Objects'] if o['Key'] != failed_key]})
        return {'Errors': [{'Key': failed_key, 'Code': 'InternalError'}]}

    monkeypatch.setattr(bucket, 'delete_objects', partial)
    monkeypatch.setattr(s.storage, 'ON', True)
    monkeypatch.setattr(s.storage, '_s3', bucket, raising=False)
    monkeypatch.setattr(s.storage, 'ClientError', ClientError, raising=False)
    monkeypatch.setattr(s.storage, '_pending', {})
    monkeypatch.setattr(s.storage, 'delete', bucket_delete)
    put = s.storage.put
    monkeypatch.setattr(s.storage, 'put', lambda p: None if p == s.USERS else put(p))

    assert client.delete(f'/api/tracks/{tid}').status_code == 200
    assert tid not in ids(client)
    assert tid not in json.loads(s.USERS.read_text())['ann']['songs']
    assert s.storage.key(s._meta_path(tid)) not in bucket.objects
    assert failed_key in bucket.objects
    assert all(p.exists() for p in files)
    assert bucket.objects[f'trash/{tid}/original.opus'] == original.stat().st_size
    assert tid in s._trash_when_done

    response = client.post('/api/tracks', files={'file': ('Song.opus', body)})
    assert response.status_code == 409
    assert 'Try again' in response.json()['detail']
    assert tid not in ids(client)
    monkeypatch.setattr(s, 'downloads', {})
    monkeypatch.setattr(s._downloader, 'submit', lambda fn, *args: fn(*args))
    response = client.post('/api/youtube/download', json={'id': 'partialVid1'})
    assert response.json()['status'] == 'error'
    assert 'Try again' in response.json()['error']
    assert tid not in ids(client)

    monkeypatch.setattr(bucket, 'delete_objects', delete)
    s._cleanup_pending()
    assert tid not in s._trash_when_done
    assert not (s.DATA / tid).exists()
    assert not any(k.startswith((f'tracks/{tid}/', f'renders/{tid}/')) for k in bucket.objects)
    assert f'trash/{tid}/original.opus' in bucket.objects

    response = client.post('/api/tracks', files={'file': ('Song.opus', body)})
    assert response.status_code == 200
    assert response.json()['status'] == 'queued'
    assert tid in ids(client)
    assert original.read_bytes() == body


def test_failed_membership_save_keeps_song_and_does_not_schedule_cleanup(cleanup, monkeypatch):
    s = cleanup
    client, _ = sign_up(s, 'ann')
    tid = s._import(b'failed membership save', 'Song.opus', 'ann')['id']
    s._update(tid, status='ready')

    def fail(path):
        raise OSError('bucket down')

    monkeypatch.setattr(s.storage, 'put', fail)
    with pytest.raises(OSError, match='bucket down'):
        client.delete(f'/api/tracks/{tid}')
    assert tid in ids(client)
    assert tid in json.loads(s.USERS.read_text())['ann']['songs']
    assert s._meta_path(tid).exists()
    assert tid not in s._trash_when_done


@pytest.mark.parametrize('source', ['upload', 'youtube'])
def test_preparing_song_can_rejoin_and_stay_reusable_once_ready(cleanup, monkeypatch, source):
    s = cleanup
    client, _ = sign_up(s, 'ann')
    body = b'rejoin preparing ' + source.encode()
    tid = s._import(body, 'Song.opus', 'ann', youtube_id='prepareVid1')['id']
    assert client.delete(f'/api/tracks/{tid}').status_code == 200
    assert tid in s._trash_when_done
    monkeypatch.setattr(s, 'downloads', {})
    monkeypatch.setattr(s._downloader, 'submit', lambda fn, *args: fn(*args))
    if source == 'upload':
        assert client.post('/api/tracks', files={'file': ('Song.opus', body)}).status_code == 200
    else:
        assert client.post('/api/youtube/download', json={'id': 'prepareVid1'}).json()['status'] == 'done'
    assert tid in ids(client)
    s._update(tid, status='ready')
    assert tid in s._trash_when_done
    assert client.post('/api/tracks', files={'file': ('Song.opus', body)}).json()['status'] == 'ready'
    other, _ = sign_up(s, 'bob')
    assert other.post('/api/youtube/download', json={'id': 'prepareVid1'}).json()['status'] == 'done'
    s._cleanup_pending()
    assert tid not in s._trash_when_done
    assert tid in ids(client) and tid in ids(other)
    assert s._meta_path(tid).exists()
