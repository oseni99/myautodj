import importlib
import os
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
pytestmark = pytest.mark.skipif(not shutil.which("rubberband"), reason="needs the rubberband CLI")
SR = 44100


@pytest.fixture(scope="module")
def stretch(tmp_path_factory):
    # Imported here, not at collection, so storage (which stretch imports) is first
    # imported by the other tests' fixtures, with R2 off and a scratch data folder.
    os.environ["R2_BUCKET"] = ""
    os.environ.setdefault("MYDJ_DATA", str(tmp_path_factory.mktemp("mydj") / "data"))
    return importlib.import_module("stretch")


def beat(seconds: float) -> np.ndarray:
    """A 120 BPM groove: a decaying 60 Hz kick on each beat over a soft 220 Hz pad, in stereo."""
    t = np.arange(int(seconds * SR)) / SR
    since = t % 0.5
    kick = np.sin(2 * np.pi * 60 * since) * np.exp(-since * 12)
    pad = 0.2 * np.sin(2 * np.pi * 220 * t)
    return np.stack([0.6 * kick + pad, 0.5 * kick + pad], axis=1).astype(np.float32)


def rms_db(x, ref):
    return 20 * np.log10(np.sqrt(np.mean(x ** 2) / np.mean(ref ** 2)))


def test_stitched_render_matches_a_whole_render(stretch):
    start, end = 0.0, 20.0
    curve = [[0, 0.97], [3, 0.97], [5, 1], [13, 1], [16, 1.03], [20, 1.03]]
    audio = beat(end)
    pieces = stretch._pieces(curve, start, end)
    assert pieces == [(0.0, 6.0), (12.0, 20.0)], "only the stretches that change speed are rendered"

    whole = stretch._stretch(audio, start, end, curve)
    stitched = stretch._stitch(audio, start, end, curve, pieces)
    assert len(stitched) == len(whole), "same length as the whole render"

    pos, out = stretch._out_times(curve, start, end, stretch.MAP_STEP)
    for join in (5.5, 12.5):  # the middle of each piece's padding, where it crossfades with the original
        j = int(np.interp(join, pos, out) * SR)
        w = slice(j - SR // 10, j + SR // 10)
        assert rms_db(stitched[w] - whole[w], whole[w]) < -30, f"agrees with the whole render around {join}s"
        jump = np.abs(np.diff(stitched[w], axis=0)).max()
        assert jump < 1.05 * np.abs(np.diff(whole[w], axis=0)).max(), f"no click at the join near {join}s"

    mid, original = int(np.interp(9, pos, out) * SR), audio[9 * SR:10 * SR]
    # Within a few samples of the map, as the render it follows comes out.
    assert any(np.array_equal(stitched[mid + lag:mid + lag + SR], original) for lag in range(-64, 65)), \
        "the rate-1 middle is the original stem, sample for sample"


def test_curve_without_a_long_flat_stretch_renders_whole(stretch):
    assert stretch._pieces([[0, 0.97], [3, 1], [6, 1], [9, 1.03]], 0, 9) == [(0, 9)]
    assert stretch._pieces([[0, 1], [10, 1]], 0, 10) == []
