import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from test_users import deleted, server  # noqa: F401


def tone(seconds_quiet, seconds_loud, rate=8000):
    t = np.arange(int(rate * (seconds_quiet + seconds_loud))) / rate
    level = np.where(t < seconds_quiet, 0.05, 0.8)
    buf = io.BytesIO()
    sf.write(buf, (level * np.sin(2 * np.pi * 220 * t)).astype(np.float32), rate, format="WAV")
    return buf.getvalue()


def test_peaks_follow_the_song_and_are_read_once(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "KEY", "")
    tid = server._import(tone(2, 2), "Quiet then loud.wav")["id"]
    c = TestClient(server.app)
    r = c.get(f"/api/tracks/{tid}/peaks")
    assert r.status_code == 200
    body = r.json()
    assert len(body["peaks"]) == 120 and body["duration"] == pytest.approx(4, abs=0.05)
    first, second = body["peaks"][:58], body["peaks"][62:]  # the bars at the jump blend the two
    assert max(first) < 0.2 and min(second) > 0.8, "quiet half low, loud half near the top"
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: pytest.fail("decoded again instead of kept"))
    assert c.get(f"/api/tracks/{tid}/peaks").json() == body, "the second ask reads the kept copy"


def test_peaks_of_a_missing_song_is_404(server, deleted, monkeypatch):
    monkeypatch.setattr(server, "KEY", "")
    assert TestClient(server.app).get("/api/tracks/nosuchsong0/peaks").status_code == 404


def test_concurrent_peaks_requests_never_read_unfinished_json(server, deleted, monkeypatch):
    monkeypatch.setattr(server, 'KEY', '')
    tid = server._import(b'audio', 'Concurrent.wav')['id']
    folder = server.DATA / tid
    cached = folder / 'peaks.json'
    monkeypatch.setattr(server.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=np.ones(4000, dtype=np.float32).tobytes()))
    opened, release = threading.Event(), threading.Event()
    write_lock = threading.Lock()
    real_open = Path.open

    def pause_first_writer(path, mode='r', *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if path.name == 'peaks.json' and mode == 'w':
            with write_lock:
                first = not opened.is_set()
                opened.set()
            if first:
                assert release.wait(5)
        return stream

    monkeypatch.setattr(Path, 'open', pause_first_writer)
    results = []
    def request():
        results.append(TestClient(server.app, raise_server_exceptions=False).get(f'/api/tracks/{tid}/peaks'))

    writer = threading.Thread(target=request)
    writer.start()
    try:
        assert opened.wait(5)
        second = TestClient(server.app, raise_server_exceptions=False).get(f'/api/tracks/{tid}/peaks')
    finally:
        release.set()
        writer.join(5)
    assert not writer.is_alive()
    assert results[0].status_code == second.status_code == 200
    assert results[0].json() == second.json() == json.loads(cached.read_text())
    assert {p.name for p in folder.iterdir()} == {'meta.json', 'original.wav', 'peaks.json'}


def test_failed_peaks_write_leaves_no_cache_or_temporary_files(server, deleted, monkeypatch):
    monkeypatch.setattr(server, 'KEY', '')
    tid = server._import(b'failed peaks audio', 'Failure.wav')['id']
    folder = server.DATA / tid
    monkeypatch.setattr(server.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=np.ones(4000, dtype=np.float32).tobytes()))
    write = Path.write_text
    def fail(path, *args, **kwargs):
        if path.name == 'peaks.json':
            write(path, 'partial')
            raise OSError('disk full')
        return write(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', fail)
    response = TestClient(server.app, raise_server_exceptions=False).get(f'/api/tracks/{tid}/peaks')
    assert response.status_code == 500
    assert {p.name for p in folder.iterdir()} == {'meta.json', 'original.wav'}


def test_deletion_waits_for_a_cached_peaks_read(server, deleted, monkeypatch):
    monkeypatch.setattr(server, 'KEY', '')
    tid = server._import(b'cached peaks read', 'Cached.wav')['id']
    cached = server.DATA / tid / 'peaks.json'
    body = {'duration': 1, 'peaks': [1] * 120}
    cached.write_text(json.dumps(body))
    reading, release, deleting, removed = (threading.Event() for _ in range(4))
    read = Path.read_text

    def pause_read(path, *args, **kwargs):
        if path == cached:
            reading.set()
            assert release.wait(5)
        return read(path, *args, **kwargs)

    def delete():
        deleting.set()
        with server._deleting(tid):
            cached.unlink()
            removed.set()

    monkeypatch.setattr(Path, 'read_text', pause_read)
    results = []
    reader = threading.Thread(target=lambda: results.append(TestClient(server.app, raise_server_exceptions=False).get(f'/api/tracks/{tid}/peaks')))
    remover = threading.Thread(target=delete)
    reader.start()
    try:
        assert reading.wait(5)
        remover.start()
        assert deleting.wait(5)
        assert not removed.wait(.1)
    finally:
        release.set()
        reader.join(5)
        if remover.ident is not None:
            remover.join(5)
    assert not reader.is_alive() and not remover.is_alive()
    assert results[0].status_code == 200 and results[0].json() == body
    assert removed.is_set()
