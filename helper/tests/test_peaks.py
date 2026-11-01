import io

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
