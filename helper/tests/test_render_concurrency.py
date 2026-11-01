import importlib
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
