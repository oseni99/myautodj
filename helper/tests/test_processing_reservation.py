import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from test_users import server  # noqa: F401


@pytest.fixture
def processing(server, monkeypatch, tmp_path):
    s = server
    monkeypatch.setattr(s, 'DATA', tmp_path)
    monkeypatch.setattr(s, '_processing', set())
    monkeypatch.setattr(s, 'jobs', queue.Queue())
    monkeypatch.setattr(s, '_planned', [])
    monkeypatch.setattr(s, '_stems_cv', threading.Condition())
    monkeypatch.setattr(s, '_finishing', queue.Queue())
    (tmp_path / 'song').mkdir()
    s._write_meta('song', {'id': 'song', 'status': 'ready'})
    monkeypatch.setattr(s, '_mine', lambda user: [tmp_path / 'song' / 'meta.json'])
    return s


def test_concurrent_reanalysis_reserves_one_pipeline_until_terminal(processing):
    s = processing
    request = SimpleNamespace(state=SimpleNamespace(user=None))
    barrier = threading.Barrier(2)
    def ask():
        barrier.wait(timeout=5)
        return s.reanalyse_all(request)['queued']
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: ask(), range(2))) == [0, 1]
    assert list(s.jobs.queue) == ['song']
    for status in ['analysing', 'planned', 'finishing']:
        s._advance('song', status)
        assert s.reanalyse_all(request) == {'queued': 0}
        assert s._read_meta('song')['status'] == status
    s._advance('song', 'ready')
    assert s.reanalyse_all(request) == {'queued': 1}


def test_worker_failure_releases_reservation_for_retry(processing):
    s = processing
    s._advance('song', 'queued')
    jobs = iter(['song'])
    def fail(tid): raise OSError('worker failed')
    with pytest.raises(StopIteration):
        s._worker(lambda: next(jobs), fail)
    assert s._read_meta('song')['status'] == 'error'
    assert s._advance('song', 'queued')
