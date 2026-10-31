import importlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("mydj")
    os.environ.setdefault("MYDJ_DATA", str(root / "data"))
    os.environ["R2_BUCKET"] = ""
    return importlib.import_module("server")


class FakeModal:
    def __init__(self):
        self.calls = []

    def __call__(self, name):
        results = {"analyse": {"analysis": {"camelot": "8A"}, "analysis_time": 1.0},
                   "split": {"stems": {"drums": "/data/x/drums.flac"}, "stem_seconds": 200.0},
                   "finish": {"analysis": {"camelot": "8A", "hits": {}}},
                   "split_and_finish": {"stems": {"drums": "/data/x/drums.flac"}, "stem_seconds": 200.0,
                                        "analysis": {"camelot": "8A", "hits": {}}}}
        return type("F", (), {"remote": lambda _, *a: self.calls.append(name) or results[name]})()


@pytest.mark.parametrize("upload_fails", [False, True])
def test_restart_uploads_original_before_remote_analysis_even_without_a_pending_upload(server, monkeypatch, upload_fails):
    tid = f"restart-before-upload-scan-{upload_fails}"
    original = server.DATA / tid / "song.opus"
    original.parent.mkdir()
    original.write_bytes(b"cached original")
    server._write_meta(tid, {"id": tid, "file": original.name, "title": "Song", "status": "queued",
                             "genre_lookup": ["afrobeats"]})
    assert not server.storage.uploading(original)
    bucket, analysed = {}, []
    monkeypatch.setattr(server, "REMOTE", True)
    monkeypatch.setattr(server.storage, "ON", True)
    monkeypatch.setattr(server.storage, "_size", lambda path: None)
    monkeypatch.setattr(server.storage, "put_later", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "_advance", lambda *args, **kwargs: None)

    def put(path):
        if upload_fails:
            raise OSError("upload failed")
        bucket[server.storage.key(path)] = path.read_bytes()

    def analyse(*args):
        assert bucket[f"tracks/{tid}/song.opus"] == b"cached original"
        analysed.append(tid)
        return {"analysis": {}}

    monkeypatch.setattr(server.storage, "put", put)
    monkeypatch.setattr(server, "_cloud", lambda name: SimpleNamespace(remote=analyse))
    if upload_fails:
        with pytest.raises(OSError, match="upload failed"):
            server._analyse(tid)
        assert not analysed
    else:
        server._analyse(tid)
        assert analysed == [tid]


def test_a_song_goes_from_queued_to_ready_on_modal_alone(server, monkeypatch):
    fake = FakeModal()
    monkeypatch.setattr(server, "REMOTE", True)
    monkeypatch.setattr(server, "_cloud", fake)
    import stages
    monkeypatch.setattr(stages, "separate", lambda *a: pytest.fail("the Mac split stems with Modal on"))
    monkeypatch.setattr(stages, "finish", lambda *a: pytest.fail("the Mac finished a song with Modal on"))
    tid = "remote1"
    (server.DATA / tid).mkdir(parents=True)
    (server.DATA / tid / "song.opus").write_bytes(b"audio")
    server._write_meta(tid, {"id": tid, "file": "song.opus", "title": "song", "status": "queued", "genre_lookup": ["afrobeats"]})
    server._advance(tid, "queued")
    for _ in range(100):
        meta = server._read_meta(tid)
        if meta["status"] in ("ready", "error"):
            break
        time.sleep(0.05)
    assert meta["status"] == "ready", f"song stopped at {meta['status']}: {meta.get('error')}"
    assert fake.calls == ["analyse", "split_and_finish"], f"analysis, then one machine splits and finishes, got {fake.calls}"
    assert meta["stem_seconds"] == 200.0 and meta["analysis"]["hits"] == {}, "Modal's results should land in meta.json"


def test_a_song_whose_stems_exist_only_needs_finishing(server, monkeypatch):
    fake = FakeModal()
    monkeypatch.setattr(server, "REMOTE", True)
    monkeypatch.setattr(server, "_cloud", fake)
    monkeypatch.setattr(server.storage, "exists", lambda f: True)  # its stems are in the bucket already
    tid = "remote2"
    (server.DATA / tid).mkdir(parents=True)
    (server.DATA / tid / "song.opus").write_bytes(b"audio")
    server._write_meta(tid, {"id": tid, "file": "song.opus", "title": "song", "status": "planned", "genre_lookup": ["afrobeats"],
                             "analysis": {"camelot": "8A"}, "stems": {"drums": "/data/remote2/drums.flac"}})
    server._advance(tid, "planned")
    for _ in range(100):
        meta = server._read_meta(tid)
        if meta["status"] in ("ready", "error"):
            break
        time.sleep(0.05)
    assert meta["status"] == "ready", f"song stopped at {meta['status']}: {meta.get('error')}"
    assert fake.calls == ["finish"], f"no second split, got {fake.calls}"


@pytest.fixture(scope="module")
def cloud_worker():
    spec = importlib.util.spec_from_file_location("mydj_worker_tests", Path(__file__).parents[2] / "cloud" / "worker.py")
    worker = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = worker
    spec.loader.exec_module(worker)
    return worker


@pytest.mark.parametrize("failure", [None, "split", "finish"])
def test_combined_worker_returns_split_fields_and_preserves_them_on_finish_failure(cloud_worker, monkeypatch, failure):
    calls = []
    split_result = {"stems": {"drums": "/data/song/drums.flac"}, "stem_seconds": 200.0, "stem_time": 12.0}
    analysis = {"camelot": "8A"}
    lookup = ["afrobeats"]

    def split(tid, file):
        calls.append(("split", tid, file))
        if failure == "split":
            raise OSError("split failed")
        return split_result.copy()

    def finish(tid, file, initial, genres):
        calls.append(("finish", tid, file, initial, genres))
        if failure == "finish":
            raise OSError("hit upload failed")
        return {"analysis": {**initial, "hits": {}}}

    monkeypatch.setattr(cloud_worker, "split", SimpleNamespace(local=split))
    monkeypatch.setattr(cloud_worker, "finish", SimpleNamespace(local=finish))
    if failure == "split":
        with pytest.raises(OSError, match="split failed"):
            cloud_worker.split_and_finish.local("song", "song.opus", analysis, lookup)
        assert calls == [("split", "song", "song.opus")]
        return
    result = cloud_worker.split_and_finish.local("song", "song.opus", analysis, lookup)
    assert calls == [("split", "song", "song.opus"), ("finish", "song", "song.opus", analysis, lookup)]
    expected = {**split_result, "error": "OSError: hit upload failed"} if failure else {**split_result, "analysis": {**analysis, "hits": {}}}
    assert result == expected


def test_finish_failure_keeps_stems_and_retry_finishes_without_resplitting(server, cloud_worker, monkeypatch):
    tid = "remote-retry"
    (server.DATA / tid).mkdir()
    server._write_meta(tid, {"id": tid, "file": "song.opus", "title": "song", "status": "planned",
                             "analysis": {"camelot": "8A"}, "genre_lookup": ["afrobeats"]})
    calls, uploaded = [], set()

    def split(*args):
        calls.append("split")
        uploaded.add(tid)
        return {"stems": {"drums": f"/data/{tid}/drums.flac"}, "stem_seconds": 200.0, "stem_time": 12.0}

    def finish(*args):
        calls.append("finish")
        if calls.count("finish") == 1:
            raise OSError("hit upload failed")
        return {"analysis": {**args[2], "hits": {}}}

    monkeypatch.setattr(cloud_worker, "split", SimpleNamespace(local=split))
    monkeypatch.setattr(cloud_worker, "finish", SimpleNamespace(local=finish))
    monkeypatch.setattr(server, "REMOTE", True)
    monkeypatch.setattr(server.storage, "exists", lambda path: tid in uploaded)
    monkeypatch.setattr(server, "_cloud", lambda name: SimpleNamespace(remote=(cloud_worker.split_and_finish.local if name == "split_and_finish" else finish)))
    monkeypatch.setattr(server, "_advance", lambda tid, status, **fields: server._update(tid, status=status, **fields))
    server._split(tid)
    meta = server._read_meta(tid)
    assert meta["status"] == "error" and meta["error"] == "OSError: hit upload failed"
    assert meta["stem_seconds"] == 200.0 and meta["stem_time"] == 12.0
    assert meta["analysis"] == {"camelot": "8A"}
    server._split(tid)
    assert server._read_meta(tid)["status"] == "finishing"
    server._finish(tid)
    assert server._read_meta(tid)["status"] == "ready"
    assert calls == ["split", "finish", "finish"]


def test_waking_starts_each_machine_once_a_minute_with_a_call_the_worker_skips(server, cloud_worker, monkeypatch):
    spawned = []
    real = {n: getattr(cloud_worker, n) for n in server._WAKE_ARGS}
    monkeypatch.setattr(server, "REMOTE", True)
    monkeypatch.setattr(server, "_woken", {})
    monkeypatch.setattr(server, "_cloud", lambda n: SimpleNamespace(spawn=lambda *a: spawned.append((n, real[n].local(*a)))))
    monkeypatch.setattr(server.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target))
    server._wake("render")
    server._wake("render", "analyse", "split_and_finish")
    assert spawned == [("render", {}), ("analyse", {}), ("split_and_finish", {})], \
        f"each machine woken once, and the worker returns at once on the empty call: {spawned}"
    server._woken["render"] -= 61
    server._wake("render")
    assert spawned[-1] == ("render", {}) and len(spawned) == 4, "a minute later it can be woken again"
