import importlib
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))


@pytest.fixture
def render_case(tmp_path, monkeypatch):
    stretch = importlib.import_module('stretch')
    monkeypatch.setattr(stretch.storage, 'ON', False)
    folder = tmp_path / 'song'
    folder.mkdir()
    return stretch, folder


def test_same_render_waits_for_one_writer_and_returns_complete_files(render_case, monkeypatch):
    stretch, folder = render_case
    started, release, second_entered = threading.Event(), threading.Event(), threading.Event()
    writes = []
    guard = threading.Lock()

    def write(src, dst, *args):
        with guard:
            writes.append(dst)
            first_drums = dst.stem == 'drums' and writes.count(dst) == 1
        with dst.open('wb') as f:
            if first_drums:
                started.set()
                assert release.wait(5)
            f.write(b'complete audio')

    monkeypatch.setattr(stretch, '_render_stem', write)
    def render(second=False):
        if second:
            second_entered.set()
        result = stretch.render(folder, '/data/song', 0, 10, [[0, 1], [10, 1]])
        paths = [folder.parent / u.removeprefix('/data/') for u in result['stems'].values()]
        assert all(p.read_bytes() == b'complete audio' for p in paths)
        return result

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(render)
        try:
            assert started.wait(5)
            second = pool.submit(render, True)
            assert second_entered.wait(5)
            with pytest.raises(TimeoutError):
                second.result(timeout=.1)
        finally:
            release.set()
        assert first.result(timeout=5) == second.result(timeout=5)
    assert len(writes) == len(stretch.STEMS)


def test_different_render_keys_proceed_independently(render_case, monkeypatch):
    stretch, folder = render_case
    started, release = threading.Event(), threading.Event()

    def write(src, dst, start, end, curve):
        if curve[0][1] == 1 and dst.stem == 'drums':
            started.set()
            assert release.wait(5)
        dst.write_bytes(b'complete audio')

    monkeypatch.setattr(stretch, '_render_stem', write)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(stretch.render, folder, '/data/song', 0, 10, [[0, 1], [10, 1]])
        try:
            assert started.wait(5)
            other = pool.submit(stretch.render, folder, '/data/song', 0, 10, [[0, .95], [10, 1]])
            result = other.result(timeout=5)
            assert all((folder.parent / u.removeprefix('/data/')).read_bytes() == b'complete audio'
                       for u in result['stems'].values())
        finally:
            release.set()
        first.result(timeout=5)


def test_failed_render_can_be_retried(render_case, monkeypatch):
    stretch, folder = render_case
    def fail(*args):
        raise OSError('render failed')
    monkeypatch.setattr(stretch, '_render_stem', fail)
    with pytest.raises(OSError, match='render failed'):
        stretch.render(folder, '/data/song', 0, 10, [[0, 1], [10, 1]])
    monkeypatch.setattr(stretch, '_render_stem', lambda src, dst, *args: dst.write_bytes(b'complete audio'))
    result = stretch.render(folder, '/data/song', 0, 10, [[0, 1], [10, 1]])
    assert all((folder.parent / u.removeprefix('/data/')).read_bytes() == b'complete audio'
               for u in result['stems'].values())


def test_concurrent_eviction_does_not_fail_a_completed_render(render_case, monkeypatch):
    stretch, folder = render_case
    old = folder.parent / 'old-song' / 'stretched' / 'cached'
    old.mkdir(parents=True)
    (old / 'map.json').write_text('{}')
    (old / 'drums.flac').write_bytes(b'x' * 8192)
    started, release = threading.Event(), threading.Event()
    first_thread = []
    iterdir, prune = Path.iterdir, stretch.prune

    def scan(path):
        if path == old and threading.get_ident() == first_thread[0]:
            started.set()
            assert release.wait(5)
        return iterdir(path)

    def render(first):
        if first:
            first_thread.append(threading.get_ident())
        return stretch.render(folder, '/data/song', 0, 10, [[0, 1 if first else .95], [10, 1]])

    monkeypatch.setattr(Path, 'iterdir', scan)
    monkeypatch.setattr(stretch, 'prune', lambda data: prune(data, cap=4096))
    monkeypatch.setattr(stretch, '_render_stem', lambda src, dst, *args: dst.write_bytes(b'complete audio'))
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(render, True)
        try:
            assert started.wait(5)
            second = pool.submit(render, False).result(timeout=5)
            assert not old.exists()
        finally:
            release.set()
        results = [first.result(timeout=5), second]
    for result in results:
        assert all((folder.parent / u.removeprefix('/data/')).read_bytes() == b'complete audio'
                   for u in result['stems'].values())


@pytest.mark.parametrize('vanishes', ['map', 'directory', 'stem'])
def test_prune_handles_disappearing_entries_and_still_evicts_old_files(render_case, monkeypatch, vanishes):
    stretch, folder = render_case
    cached = folder / 'stretched' / 'cached'
    stable = folder / 'stretched' / 'stable'
    incomplete = folder / 'stretched' / 'incomplete'
    for directory in (cached, stable, incomplete):
        directory.mkdir(parents=True)
        (directory / 'drums.flac').write_bytes(b'audio')
        if directory != incomplete:
            (directory / 'map.json').write_text('{}')
    matches = list(folder.parent.glob('*/stretched/*/map.json'))
    monkeypatch.setattr(Path, 'glob', lambda path, pattern: iter(matches))
    stat, iterdir = Path.stat, Path.iterdir
    target = cached / ('map.json' if vanishes == 'map' else 'drums.flac')

    def remove_before_stat(path, *args, **kwargs):
        if vanishes != 'directory' and path == target:
            path.unlink(missing_ok=True)
        return stat(path, *args, **kwargs)

    def remove_before_scan(path):
        if vanishes == 'directory' and path == cached:
            shutil.rmtree(path)
        return iterdir(path)

    monkeypatch.setattr(Path, 'stat', remove_before_stat)
    monkeypatch.setattr(Path, 'iterdir', remove_before_scan)
    stretch.prune(folder.parent, cap=0)
    assert not stable.exists()
    assert (incomplete / 'drums.flac').read_bytes() == b'audio'
    if vanishes == 'map':
        assert (cached / 'drums.flac').read_bytes() == b'audio'
    else:
        assert not cached.exists()


@pytest.mark.parametrize('failure', [PermissionError, OSError])
def test_prune_does_not_hide_other_filesystem_errors(render_case, monkeypatch, failure):
    stretch, folder = render_case
    cached = folder / 'stretched' / 'cached'
    cached.mkdir(parents=True)
    meta = cached / 'map.json'
    meta.write_text('{}')
    monkeypatch.setattr(Path, 'glob', lambda path, pattern: iter([meta]))
    stat = Path.stat

    def fail(path, *args, **kwargs):
        if path == meta:
            raise failure('cannot inspect cache')
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', fail)
    with pytest.raises(failure, match='cannot inspect cache'):
        stretch.prune(folder.parent)
