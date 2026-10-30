import importlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("mydj")
    os.environ.setdefault("MYDJ_DATA", str(root / "data"))
    os.environ.setdefault("MYDJ_LIBRARY", str(root / "library"))
    os.environ["R2_BUCKET"] = ""
    return importlib.import_module("server")


class FakeModal:
    def __init__(self):
        self.calls = []

    def __call__(self, name):
        results = {"analyse": {"analysis": {"camelot": "8A"}, "analysis_time": 1.0},
                   "split": {"stems": {"drums": "/data/x/drums.flac"}, "stem_seconds": 200.0},
                   "finish": {"analysis": {"camelot": "8A", "hits": {}}}}
        return type("F", (), {"remote": lambda _, *a: self.calls.append(name) or results[name]})()


def test_a_song_goes_from_queued_to_ready_on_modal_alone(server, monkeypatch):
    fake = FakeModal()
    monkeypatch.setattr(server, "REMOTE", True)
    monkeypatch.setattr(server, "_cloud", fake)
    monkeypatch.setattr(server.stages, "separate", lambda *a: pytest.fail("the Mac split stems with Modal on"))
    monkeypatch.setattr(server.stages, "finish", lambda *a: pytest.fail("the Mac finished a song with Modal on"))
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
    assert fake.calls == ["analyse", "split", "finish"], f"each stage should go to Modal once, got {fake.calls}"
    assert meta["stem_seconds"] == 200.0 and meta["analysis"]["hits"] == {}, "Modal's results should land in meta.json"
