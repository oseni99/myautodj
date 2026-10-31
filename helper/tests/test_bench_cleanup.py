import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "cloud"))
    return importlib.import_module("bench_worker")


class Bucket:
    def __init__(self, fail=False):
        self.objects = {"tracks/bench-song/original.opus", "renders/bench-song/stretched/key/map.json",
                        "tracks/song/original.opus", "tracks/bench-other/original.opus"}
        self.fail = fail

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": key} for key in self.objects if key.startswith(Prefix)]}

    def delete_objects(self, Bucket, Delete):
        if self.fail:
            return {"Errors": [{"Key": Delete["Objects"][0]["Key"], "Code": "AccessDenied"}]}
        for obj in Delete["Objects"]:
            self.objects.remove(obj["Key"])
        return {}


@pytest.mark.parametrize("fail", [False, True])
def test_cleanup_deletes_only_requested_scratch_prefixes_and_reports_errors(bench, monkeypatch, fail):
    import storage
    bucket = Bucket(fail)
    monkeypatch.setattr(storage, "_s3", bucket, raising=False)
    monkeypatch.setattr(storage, "BUCKET", "test")
    if fail:
        with pytest.raises(OSError, match="AccessDenied"):
            bench.clean_up.local(["bench-song"])
        assert "tracks/bench-song/original.opus" in bucket.objects
        return
    assert bench.clean_up.local(["bench-song"]) == ["tracks/bench-other/original.opus"]
    assert bucket.objects == {"tracks/song/original.opus", "tracks/bench-other/original.opus"}


def test_cleanup_refuses_real_song_ids(bench):
    with pytest.raises(ValueError, match="scratch"):
        bench.clean_up.local(["song"])


def test_benchmark_failure_is_preserved_and_results_saved_when_cleanup_fails(bench, monkeypatch, tmp_path):
    song = tmp_path / "song"
    song.mkdir()
    (song / "meta.json").write_text(json.dumps({"file": "original.opus"}))
    monkeypatch.setattr(bench, "SONGS", ["song"])
    monkeypatch.setattr(bench, "LOCAL", tmp_path)
    monkeypatch.setattr(bench, "__file__", str(tmp_path / "bench_worker.py"))

    def failed_copy(*args):
        raise OSError("benchmark failed")

    def failed_cleanup(*args):
        raise OSError("cleanup failed")

    monkeypatch.setattr(bench, "copy_in", SimpleNamespace(remote=failed_copy))
    monkeypatch.setattr(bench, "clean_up", SimpleNamespace(remote=failed_cleanup))
    with pytest.raises(OSError, match="benchmark failed"):
        bench.main()
    result = json.loads((tmp_path / "bench-results.json").read_text())
    assert result["cleanup_error"] == "OSError: cleanup failed"
