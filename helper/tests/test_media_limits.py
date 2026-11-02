import asyncio
import json
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_users import server  # noqa: F401
import media


def test_file_limits_reject_before_decode(tmp_path, monkeypatch):
    path = tmp_path / 'song.wav'
    path.write_bytes(b'audio')
    monkeypatch.setattr(media, 'MAX_BYTES', 4)
    monkeypatch.setattr(media.subprocess, 'run', lambda *a, **k: pytest.fail('must not probe oversized input'))
    with pytest.raises(media.MediaError, match='128 MiB'):
        media.validate_file(path)


@pytest.mark.parametrize('duration', [601, float('inf'), 0, None])
def test_unsupported_duration_is_rejected(tmp_path, monkeypatch, duration):
    path = tmp_path / 'song.opus'; path.write_bytes(b'audio')
    monkeypatch.setattr(media.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=json.dumps({'format': {'duration': duration}})))
    with pytest.raises(media.MediaError):
        media.validate_file(path)


def test_valid_audio_passes_real_probe(tmp_path):
    path = tmp_path / 'song.wav'
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        out.writeframes(b'\0\0' * 8000)
    media.validate_file(path)


def test_decode_rejects_audio_that_exceeds_reported_duration(monkeypatch):
    import analysis
    calls = []
    monkeypatch.setattr(media, 'MAX_SECONDS', 1)
    monkeypatch.setattr(media, 'validate_file', lambda path: None)
    def decode(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(stdout=b'\0' * (analysis.SR * 4 * 2))
    monkeypatch.setattr(analysis.subprocess, 'run', decode)
    with pytest.raises(media.MediaError):
        analysis.load_mono('underreported.opus')
    assert calls[0][calls[0].index('-t') + 1] == '2'


def test_oversized_upload_reads_only_to_limit_and_never_imports(server, monkeypatch):
    monkeypatch.setattr(media, 'MAX_BYTES', 4)
    reads = []
    class Upload:
        filename = 'song.opus'
        async def read(self, size):
            reads.append(size)
            return b'x' * size
    monkeypatch.setattr(server, '_import_upload', lambda *a: pytest.fail('must not import'))
    with pytest.raises(media.MediaError):
        asyncio.run(server.add_track(Upload(), SimpleNamespace(state=SimpleNamespace(user=None))))
    assert reads == [5]


def test_invalid_upload_does_not_register_song(server, monkeypatch):
    monkeypatch.setattr(server, '_import', lambda *a: pytest.fail('must not register invalid audio'))
    with pytest.raises(media.MediaError):
        server._import_upload(b'not audio', 'bad.mp3', None)


def test_upload_import_does_not_block_other_async_work(server, monkeypatch):
    started, release = threading.Event(), threading.Event()
    def import_upload(*args):
        started.set()
        assert release.wait(5), 'event loop could not run the other request'
        return {'id': 'song'}
    monkeypatch.setattr(server, '_import_upload', import_upload)
    class Upload:
        filename = 'song.opus'
        async def read(self, size): return b'audio'
    async def check():
        task = asyncio.create_task(server.add_track(Upload(), SimpleNamespace(state=SimpleNamespace(user=None))))
        try:
            for _ in range(100):
                if started.is_set(): break
                await asyncio.sleep(.01)
            assert started.is_set()
        finally:
            release.set()
        assert await task == {'id': 'song'}
    asyncio.run(check())


def test_upload_validation_returns_a_clear_api_error(server, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(server, 'KEY', '')
    response = TestClient(server.app).post('/api/tracks', files={'file': ('bad.mp3', b'not audio')})
    assert response.status_code == 400
    assert 'duration' in response.json()['detail']


@pytest.mark.parametrize('endpoint', ['listen', 'peaks'])
def test_original_audio_routes_reject_underreported_duration(server, monkeypatch, tmp_path, endpoint):
    import io
    import numpy as np
    import soundfile as sf
    monkeypatch.setattr(server, 'DATA', tmp_path)
    monkeypatch.setattr(media, 'MAX_SECONDS', 1)
    monkeypatch.setattr(media, 'validate_file', lambda path: None)
    folder = tmp_path / 'song'; folder.mkdir()
    (folder / 'original.opus').write_bytes(b'audio')
    server._write_meta('song', {'file': 'original.opus'})
    out = io.BytesIO()
    sf.write(out, np.zeros(16000), 8000, format='FLAC')
    decoded = out.getvalue() if endpoint == 'listen' else b'\0' * (4000 * 4 * 2)
    def decode(cmd, **kwargs):
        if endpoint == 'listen':
            Path(cmd[-1]).write_bytes(decoded)
        return SimpleNamespace(stdout=decoded)
    monkeypatch.setattr(server.subprocess, 'run', decode)
    with pytest.raises(media.MediaError):
        getattr(server, endpoint)('song')
    assert not (folder / 'peaks.json').exists()
