import io

import numpy as np
import pytest
from fastapi.testclient import TestClient

from test_users import server  # noqa: F401


@pytest.mark.parametrize('stem,start,end', [
    (','.join(['drums'] * 1000), 0, 30),
    ('drums,drums', 0, 1),
    ('drums,bass,other,vocals,drums', 0, 1),
    ('drums,unknown', 0, 1),
    ('', 0, 1),
    ('drums', -1, 1),
    ('drums', 1, 1),
    ('drums', 0, 31),
    ('drums', 'NaN', 1),
    ('drums', 0, 'Infinity'),
])
def test_invalid_slice_rejected_before_storage_or_audio_io(server, monkeypatch, stem, start, end):
    monkeypatch.setattr(server, 'KEY', '')
    monkeypatch.setattr(server.storage, 'ensure', lambda _: pytest.fail('invalid slice reached storage'))
    monkeypatch.setattr(server.sf, 'read', lambda *a, **kw: pytest.fail('invalid slice decoded audio'))
    response = TestClient(server.app).get('/api/tracks/song/slice', params={
        'stem': stem, 'start': start, 'end': end,
    })
    assert response.status_code == 404


def test_slice_mixes_unique_stems(server, monkeypatch, tmp_path):
    monkeypatch.setattr(server, 'KEY', '')
    monkeypatch.setattr(server, 'DATA', tmp_path)
    directory = tmp_path / 'song'
    directory.mkdir()
    frames = 441
    for stem, amplitude in [('drums', .125), ('bass', .25)]:
        server.sf.write(directory / f'{stem}.flac', np.full((frames, 2), amplitude), server.SR)
    monkeypatch.setattr(server.storage, 'ensure', lambda path: path)

    response = TestClient(server.app).get('/api/tracks/song/slice', params={
        'stem': 'drums,bass', 'start': 0, 'end': .01,
    })

    assert response.status_code == 200
    assert response.headers['content-type'] == 'audio/wav'
    audio, sr = server.sf.read(io.BytesIO(response.content))
    assert sr == server.SR
    assert audio.shape == (frames, 2)
    np.testing.assert_allclose(audio, .375, atol=1 / 32768)
