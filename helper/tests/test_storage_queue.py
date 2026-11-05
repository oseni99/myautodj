import importlib
import os
import sys
import threading
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).parents[1]))


class FakeS3:
    def __init__(self, objects):
        self.objects, self.deleted = dict(objects), []

    def get_paginator(self, _):
        return self

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": k, "Size": v} for k, v in self.objects.items() if k.startswith(Prefix)]}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": self.objects[Key]}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = len(Body)

    def upload_file(self, f, Bucket, Key, ExtraArgs):
        self.objects[Key] = Path(f).stat().st_size

    def copy_object(self, Bucket, Key, CopySource):
        self.objects[Key] = self.objects[CopySource["Key"]]

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.deleted.append(o["Key"])
            self.objects.pop(o["Key"], None)
        return {}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    os.environ["R2_BUCKET"] = ""  # imported with R2 off, so no real bucket and no uploader thread
    os.environ.setdefault("MYDJ_DATA", str(tmp_path / "unused"))
    s = importlib.import_module("storage")
    monkeypatch.setattr(s, "ON", True)
    monkeypatch.setattr(s, "DATA", tmp_path)
    monkeypatch.setattr(s, "BUCKET", "test")
    monkeypatch.setattr(s, "_pending", {})
    monkeypatch.setattr(s, "ClientError", ClientError, raising=False)
    return s


def song_files(root, tid):
    files = [root / tid / n for n in ("meta.json", "original.opus", "drums.flac", "vocals.flac", "hits/mid.wav")]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * 10)
    return files


def test_deleted_song_has_nothing_left_to_upload(storage, monkeypatch):
    s3 = FakeS3({"tracks/a/meta.json": 10, "renders/a/stretched/k/drums.flac": 5, "tracks/b/meta.json": 10})
    monkeypatch.setattr(storage, "_s3", raising=False, value=s3)
    for f in song_files(storage.DATA, "a") + song_files(storage.DATA, "b"):
        storage.put_later(f)
    storage.delete("a", storage.DATA / "a" / "original.opus")
    left = [p for p in storage._pending if storage.DATA / "a" in p.parents]
    assert not left, f"a deleted song's files are still queued and would be re-uploaded: {left}"
    assert len(storage._pending) == 5, "another song's queued files must not be dropped"
    assert sorted(s3.deleted) == ["renders/a/stretched/k/drums.flac", "tracks/a/meta.json", "tracks/a/original.opus"], \
        "both of the song's prefixes are emptied"
    assert s3.objects.get("trash/a/original.opus") == 10, "the original is kept in trash/, uploaded first if it was only queued"


def test_always_upload_wins_over_only_if_different(storage):
    f = storage.DATA / "a" / "drums.flac"
    for first, second, expected in ((False, True, False), (True, False, False), (True, True, True)):
        storage._pending.clear()
        storage.put_later(f, check=first)
        storage.put_later(f, check=second)
        assert storage._pending[f] is expected, f"queued check={first} then check={second} should keep check={expected}"


def test_sync_missing_queues_only_files_the_bucket_lacks(storage, monkeypatch):
    a = song_files(storage.DATA, "a")
    monkeypatch.setattr(storage, "_s3", raising=False, value=FakeS3({"tracks/a/meta.json": 10, "tracks/a/original.opus": 10,
                                                "tracks/a/drums.flac": 3}))
    monkeypatch.setattr(storage.threading, "Thread", lambda target, daemon: type("T", (), {"start": staticmethod(target)}))
    storage.sync_missing(a + [storage.DATA / "a" / "bass.flac"])  # bass.flac isn't on disk
    queued = sorted(p.relative_to(storage.DATA).as_posix() for p in storage._pending)
    assert queued == ["a/drums.flac", "a/hits/mid.wav", "a/vocals.flac"], f"only missing or resized files should be queued, got {queued}"


def test_a_direct_upload_takes_the_file_off_the_queue(storage, monkeypatch):
    sent = []
    monkeypatch.setattr(storage, "_s3", raising=False, value=type("S", (), {
        "upload_file": lambda _, f, b, k, ExtraArgs: sent.append(k),
        "put_object": lambda _, Bucket, Key, Body, ContentType: sent.append(Key)})())
    a, meta = storage.DATA / "a" / "original.opus", storage.DATA / "a" / "meta.json"
    for f in (a, meta):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        storage.put_later(f)
    storage.put(a)
    assert sent == ["tracks/a/original.opus"] and list(storage._pending) == [meta], \
        "the file just sent shouldn't be uploaded again; other queued files stay"


def test_a_song_whose_original_never_reached_the_bucket_still_deletes(storage, monkeypatch):
    s3 = FakeS3({"tracks/a/meta.json": 10})
    monkeypatch.setattr(storage, "_s3", raising=False, value=s3)
    storage.delete("a", storage.DATA / "a" / "original.mp3")  # not cached, not in the bucket
    assert s3.deleted == ["tracks/a/meta.json"] and not any(k.startswith("trash/") for k in s3.objects), \
        "the delete should finish without a trash copy"


def test_selected_upload_cannot_restore_a_deleted_song(storage, monkeypatch):
    s3 = FakeS3({"tracks/a/meta.json": 10})
    monkeypatch.setattr(storage, "_s3", s3, raising=False)
    files = song_files(storage.DATA, "a")
    selected, release, finished = threading.Event(), threading.Event(), threading.Event()
    sending = threading.RLock()

    class Sending:
        def __enter__(self):
            if threading.current_thread() is uploader:
                selected.set()
                assert release.wait(5), "delete never released the selected upload"
            sending.acquire()

        def __exit__(self, *args):
            sending.release()
            if threading.current_thread() is uploader:
                finished.set()

    class StopUploader(BaseException):
        pass

    def wait_for(predicate):
        if finished.is_set():
            raise StopUploader
        assert predicate()

    def run():
        try:
            storage._uploader()
        except StopUploader:
            pass

    monkeypatch.setattr(storage, "_sending", Sending())
    monkeypatch.setattr(storage._pending_cv, "wait_for", wait_for)
    monkeypatch.setattr(storage, "_in_flight", None)
    storage.put_later(files[0])
    uploader = threading.Thread(target=run)
    uploader.start()
    try:
        assert selected.wait(5), "uploader never selected the metadata"
        storage.delete("a", storage.DATA / "a" / "original.opus")
    finally:
        release.set()
        uploader.join(5)
    assert not uploader.is_alive(), "uploader did not finish"
    assert not any(k.startswith("tracks/a/") for k in s3.objects), "selected upload restored deleted data"
    assert not (storage.DATA / "a").exists(), "deleted cache must be gone before uploads resume"
    assert s3.objects["trash/a/original.opus"] == 10
    new_meta = storage.DATA / "a" / "meta.json"
    new_meta.parent.mkdir()
    new_meta.write_text('{"reimported": true}')
    storage.put(new_meta)
    assert s3.objects["tracks/a/meta.json"] == new_meta.stat().st_size, "the same song can be imported again"


def test_failed_trash_copy_keeps_the_local_song(storage, monkeypatch):
    s3 = FakeS3({"tracks/a/meta.json": 10})
    monkeypatch.setattr(storage, "_s3", s3, raising=False)
    files = song_files(storage.DATA, "a")

    def fail(**kwargs):
        raise OSError("trash unavailable")

    monkeypatch.setattr(s3, "copy_object", fail)
    with pytest.raises(OSError, match="trash unavailable"):
        storage.delete("a", storage.DATA / "a" / "original.opus")
    assert all(f.exists() for f in files), "failed preservation must leave the local source intact"
    assert not s3.deleted


@pytest.mark.parametrize("failed_key", ["tracks/a/meta.json", "renders/a/stretched/k/map.json"])
def test_partial_bucket_delete_keeps_local_files_and_can_be_retried(storage, monkeypatch, failed_key):
    s3 = FakeS3({"tracks/a/meta.json": 10, "renders/a/stretched/k/map.json": 5})
    monkeypatch.setattr(storage, "_s3", s3, raising=False)
    files = song_files(storage.DATA, "a")
    delete = s3.delete_objects

    def partial_delete(Bucket, Delete):
        delete(Bucket, {"Objects": [o for o in Delete["Objects"] if o["Key"] != failed_key]})
        return {"Errors": [{"Key": failed_key, "Code": "AccessDenied"}]} if any(
            o["Key"] == failed_key for o in Delete["Objects"]) else {}

    monkeypatch.setattr(s3, "delete_objects", partial_delete)
    with pytest.raises(OSError, match="AccessDenied"):
        storage.delete("a", storage.DATA / "a" / "original.opus")
    assert all(f.exists() for f in files), "partial bucket failure must preserve the local song"
    assert failed_key in s3.objects
    assert s3.objects["trash/a/original.opus"] == 10

    monkeypatch.setattr(s3, "delete_objects", delete)
    storage.delete("a", storage.DATA / "a" / "original.opus")
    assert not (storage.DATA / "a").exists()
    assert not any(k.startswith(("tracks/a/", "renders/a/")) for k in s3.objects)


def test_direct_metadata_save_waits_for_an_older_background_upload(storage, monkeypatch):
    import json
    path = storage.DATA / 'song' / 'meta.json'
    path.parent.mkdir()
    path.write_text('{"genre":"old"}')
    started, attempted, release, finished = (threading.Event() for _ in range(4))
    lock, objects, overlaps, errors = threading.RLock(), {}, [], []
    class Sending:
        def __enter__(self):
            if threading.current_thread() is writer:
                attempted.set()
            lock.acquire()
        def __exit__(self, *args):
            lock.release()
    class S3:
        def put_object(self, **kwargs):
            if threading.current_thread() is uploader:
                started.set()
                assert release.wait(5)
                objects[kwargs['Key']] = kwargs['Body']
                finished.set()
            else:
                overlaps.append(not finished.is_set())
                attempted.set()
                objects[kwargs['Key']] = kwargs['Body']
    class Stop(BaseException):
        pass
    def wait(predicate):
        if finished.is_set():
            raise Stop
        assert predicate()
    def upload():
        try:
            storage._uploader()
        except Stop:
            pass
        except BaseException as error:
            errors.append(error)
    def save():
        try:
            storage.put(path)
        except BaseException as error:
            errors.append(error)
    monkeypatch.setattr(storage, '_s3', S3(), raising=False)
    monkeypatch.setattr(storage, '_sending', Sending())
    monkeypatch.setattr(storage._pending_cv, 'wait_for', wait)
    storage.put_later(path)
    uploader, writer = threading.Thread(target=upload), threading.Thread(target=save)
    uploader.start()
    try:
        assert started.wait(5)
        path.write_text('{"genre":"new"}')
        storage.put_later(path)
        writer.start()
        assert attempted.wait(5)
    finally:
        release.set()
        uploader.join(5)
        if writer.ident is not None:
            writer.join(5)
    assert not uploader.is_alive() and not writer.is_alive() and not errors
    assert overlaps == [False], 'new metadata upload overlapped the older network write'
    assert json.loads(objects['tracks/song/meta.json'])['genre'] == 'new'
    assert not storage._pending


def test_failed_direct_metadata_upload_keeps_the_queued_update_for_retry(storage, monkeypatch):
    path = storage.DATA / 'song' / 'meta.json'
    path.parent.mkdir()
    path.write_text('{"genre":"new"}')
    storage.put_later(path)
    class Failing:
        def put_object(self, **kwargs):
            raise OSError('temporary upload failure')
    monkeypatch.setattr(storage, '_s3', Failing(), raising=False)
    with pytest.raises(OSError, match='temporary upload failure'):
        storage.put(path)
    assert path in storage._pending, 'a failed direct save must not discard the pending newer metadata'

    remote = FakeS3({})
    monkeypatch.setattr(storage, '_s3', remote)
    storage.put(path)
    assert remote.objects[storage.key(path)] == path.stat().st_size
    assert path not in storage._pending
