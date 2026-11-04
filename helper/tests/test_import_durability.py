import pytest

from test_users import deleted, server  # noqa: F401


def test_original_reaches_bucket_before_import_metadata_is_published(server, deleted, monkeypatch):
    bucket = {}
    def upload(path):
        if path.name == 'meta.json':
            assert server.storage.key(path.parent / 'original.mp3') in bucket
        bucket[server.storage.key(path)] = path.read_bytes()
    def publish(path, *args, **kwargs):
        if path.name == 'meta.json':
            original = path.parent / 'original.mp3'
            assert bucket[server.storage.key(original)] == b'durable audio'
    monkeypatch.setattr(server.storage, 'put', upload)
    monkeypatch.setattr(server.storage, 'put_later', publish)
    track = server._import(b'durable audio', 'Song.mp3')
    assert bucket[f"tracks/{track['id']}/original.mp3"] == b'durable audio'
    assert f"tracks/{track['id']}/meta.json" in bucket


def test_failed_original_upload_does_not_publish_a_song_and_can_be_retried(server, deleted, monkeypatch):
    import hashlib
    body = b'retry durable audio'
    tid = hashlib.sha1(body).hexdigest()[:12]
    def fail(path):
        raise OSError('upload unavailable')
    monkeypatch.setattr(server.storage, 'put', fail)
    with pytest.raises(OSError, match='upload unavailable'):
        server._import(body, 'Retry.mp3')
    assert not server._meta_path(tid).exists()
    monkeypatch.setattr(server.storage, 'put', lambda path: None)
    assert server._import(body, 'Retry.mp3')['id'] == tid


def test_retry_of_a_failed_metadata_upload_persists_the_existing_song(server, deleted, monkeypatch):
    bucket, failed = {}, False
    def upload(path):
        nonlocal failed
        if path.name == 'meta.json' and not failed:
            failed = True
            raise OSError('metadata unavailable')
        bucket[server.storage.key(path)] = path.read_bytes()
    monkeypatch.setattr(server.storage, 'put', upload)
    with pytest.raises(OSError, match='metadata unavailable'):
        server._import(b'metadata retry audio', 'Metadata.mp3')
    track = server._import(b'metadata retry audio', 'Metadata.mp3')
    assert bucket[f"tracks/{track['id']}/original.mp3"] == b'metadata retry audio'
    assert f"tracks/{track['id']}/meta.json" in bucket
