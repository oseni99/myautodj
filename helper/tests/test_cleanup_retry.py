import json

import pytest

from test_users import deleted, server  # noqa: F401


@pytest.fixture
def cleanup(server, deleted, monkeypatch):
    monkeypatch.setattr(server, '_trash_when_done', set())
    monkeypatch.setattr(server, '_jams', {})
    return server


def test_cleanup_failure_does_not_stop_processing_the_next_song(cleanup, monkeypatch):
    s = cleanup
    s._trash_when_done.add('first')
    processed = []
    jobs = iter(['first', 'second'])
    monkeypatch.setattr(s, '_trash_if_unused', lambda tid: (_ for _ in ()).throw(OSError('bucket down')))
    with pytest.raises(StopIteration):
        s._worker(lambda: next(jobs), processed.append)
    assert processed == ['first', 'second']
    assert 'first' in s._trash_when_done


def test_failed_cleanup_remains_pending_and_retries_without_a_new_song(cleanup, monkeypatch):
    s = cleanup
    folder = s.DATA / 'cleanup-retry'
    folder.mkdir()
    s._write_meta('cleanup-retry', {'id': 'cleanup-retry', 'file': 'original.opus', 'status': 'ready'})
    s._trash_when_done.add('cleanup-retry')
    attempts = []
    def trash(tid, meta):
        attempts.append(tid)
        if len(attempts) == 1:
            raise OSError('bucket down')
    monkeypatch.setattr(s, '_trash', trash)
    with pytest.raises(OSError):
        s._trash_if_unused('cleanup-retry')
    assert 'cleanup-retry' in s._trash_when_done
    s._cleanup_pending()
    assert attempts == ['cleanup-retry', 'cleanup-retry']
    assert not s._trash_when_done


def test_ending_jam_schedules_every_song_and_retries_individual_failures(cleanup, monkeypatch):
    s = cleanup
    s._jams['jam'] = {'songs': [{'id': 'a'}, {'id': 'b'}]}
    monkeypatch.setattr(s, '_save_jams', lambda: None)
    attempted = []
    def trash(tid):
        assert s._trash_when_done == {'a', 'b'}
        attempted.append(tid)
        raise OSError('bucket down')
    monkeypatch.setattr(s, '_trash_if_unused', trash)
    s._end_jam('jam')
    assert set(attempted) == {'a', 'b'}
    assert s._trash_when_done == {'a', 'b'}
    assert 'jam' not in s._jams


def test_failed_jam_save_restores_the_live_jam(cleanup, monkeypatch):
    s = cleanup
    jam = {'songs': [{'id': 'a'}]}
    s._jams['jam'] = jam
    def fail():
        s.JAMS.write_text(json.dumps(s._jams))
        raise OSError('bucket down')
    monkeypatch.setattr(s, '_save_jams', fail)
    with pytest.raises(OSError):
        s._end_jam('jam')
    assert s._jams['jam'] == jam
    assert json.loads(s.JAMS.read_text())['jam'] == jam
    assert not s._trash_when_done


def test_cleanup_worker_retries_while_no_songs_arrive(cleanup):
    from types import FunctionType, SimpleNamespace
    s = cleanup
    ticks = iter([None, None])
    attempts = []
    worker = FunctionType(s._cleanup_worker.__code__, {
        'time': SimpleNamespace(sleep=lambda seconds: next(ticks)),
        '_cleanup_pending': lambda: attempts.append('retry'),
        'downloads': {},
    })
    with pytest.raises(StopIteration):
        worker()
    assert attempts == ['retry', 'retry']
