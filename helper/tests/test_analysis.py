import importlib
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))


@pytest.mark.parametrize("detected_bpm, bar_on", [(25, 0), (50, 0), (100, 0), (200, 1), (200, 3), (400, 0), (400, 1)])
def test_tempo_correction_keeps_beats_bars_and_phrases_in_sync(monkeypatch, detected_bpm, bar_on):
    analysis = importlib.import_module("analysis")
    duration = 60
    beats = np.arange(0.3, duration, 60 / detected_bpm)
    downbeats = beats[bar_on::4]  # bar_on: which beat of four the bars start on
    first = downbeats[0]
    monkeypatch.setattr(analysis, "load_mono", lambda _: np.ones(duration * analysis.SR, dtype=np.float32))
    monkeypatch.setattr(analysis, "_beat_tracker", lambda: lambda audio, sr: (beats, downbeats))
    monkeypatch.setattr(analysis.es, "KeyExtractor", lambda **_: lambda audio: ("C", "major", 1))
    monkeypatch.setattr(analysis, "loudness", lambda _: (-12, -1))
    monkeypatch.setattr(analysis, "audio_quality", lambda *args: {})

    result = analysis.analyse("synthetic.wav")

    assert result["bpm"] == pytest.approx(100)
    assert np.diff(result["beats"]) == pytest.approx(0.6, abs=0.002)
    assert result["downbeats"][0] == pytest.approx(first, abs=0.002)
    assert np.diff(result["downbeats"]) == pytest.approx(2.4, abs=0.002)
    assert result["phrases"][0]["end"] - result["phrases"][0]["start"] == pytest.approx(19.2, abs=0.002)
    assert all(np.min(np.abs(np.array(result["beats"]) - b)) < 0.002 for b in result["downbeats"][:-1]), \
        "every bar starts on a beat"
