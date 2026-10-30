"""Key-locked tempo changes: render a song's stems along a tempo curve with Rubber Band.

The curve is a list of [song_position_seconds, rate] keyframes (rate 1.05 = 5%
faster), linear between them. Pitch stays the same however the tempo moves.
"""
import hashlib
import json
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf

import storage

SR = 44100
STEMS = ("drums", "bass", "other", "vocals")
MAP_STEP = 0.25  # seconds of song between time-map key frames
CACHE_CAP = 2 * 1024 ** 3  # bytes of renders kept across all songs, least recently used dropped first


def _out_times(curve: list, start: float, end: float, step: float) -> tuple[np.ndarray, np.ndarray]:
    """Song positions every `step` seconds and the output time each one lands at."""
    pos = np.append(np.arange(start, end, step), end)
    k = np.asarray(curve, dtype=float)
    rate = np.interp(pos, k[:, 0], k[:, 1])
    # Output time is the integral of 1/rate over song position (trapezoid rule).
    dt = np.diff(pos) * (1 / rate[:-1] + 1 / rate[1:]) / 2
    return pos, np.concatenate([[0.0], np.cumsum(dt)])


def _render_stem(src: Path, dst: Path, start: float, end: float, pos: np.ndarray, out: np.ndarray) -> None:
    audio, _ = sf.read(src, dtype="float32", start=int(start * SR), stop=int(end * SR))
    with tempfile.TemporaryDirectory() as tmp:
        tin, tout, tmap = Path(tmp, "in.wav"), Path(tmp, "out.wav"), Path(tmp, "map.txt")
        sf.write(tin, audio, SR)
        frames = [(int(round((p - start) * SR)), int(round(o * SR))) for p, o in zip(pos, out)]
        tmap.write_text("\n".join(f"{a} {b}" for a, b in frames[1:-1]))
        total = out[-1] / ((end - start) or 1)
        subprocess.run(["rubberband", "-q", "-3", "-t", f"{total:.9f}", "-M", str(tmap), str(tin), str(tout)],
                       check=True, capture_output=True)
        sf.write(dst, sf.read(tout, dtype="float32")[0], SR, subtype="PCM_16")


def render(folder: Path, url_base: str, start: float, end: float, curve: list) -> dict:
    """Render all four stems of the song in `folder` from `start` to `end` along `curve`.

    Results are cached by their inputs. Returns stem URLs and a map of
    [output_seconds, song_position] pairs for keeping the mix in sync.
    """
    key = hashlib.sha1(json.dumps([round(start, 3), round(end, 3), curve]).encode()).hexdigest()[:10]
    out_dir = folder / "stretched" / key
    meta = out_dir / "map.json"
    if not storage.exists(meta):  # the bucket's copy, which its expiry rule may have removed
        out_dir.mkdir(parents=True, exist_ok=True)
        pos, out = _out_times(curve, start, end, MAP_STEP)
        with ThreadPoolExecutor(len(STEMS)) as pool:
            list(pool.map(lambda s: _render_stem(storage.ensure(folder / f"{s}.flac"), out_dir / f"{s}.flac", start, end, pos, out), STEMS))
            list(pool.map(lambda s: storage.put(out_dir / f"{s}.flac"), STEMS))
        meta.write_text(json.dumps({"map": [[round(o, 4), round(p, 4)] for o, p in zip(out, pos)]}))
        storage.put(meta)  # last, so a render in the bucket always has all its stems
    else:
        storage.ensure(meta).touch()  # marks it recently used, so older renders get pruned first
    prune(folder.parent)
    result = json.loads(meta.read_text())
    result["stems"] = {s: f"{url_base}/stretched/{key}/{s}.flac" for s in STEMS}
    return result


def prune(data: Path, cap: int = CACHE_CAP) -> None:
    """Delete the least recently used renders (of all songs under `data`) until the rest fit in `cap`.

    A render without its map.json is still being written, so it is left alone.
    """
    done = sorted((m.parent for m in data.glob("*/stretched/*/map.json")), key=lambda d: (d / "map.json").stat().st_mtime)
    sizes = {d: sum(f.stat().st_size for f in d.iterdir()) for d in done}
    total = sum(sizes.values())
    for d in done:
        if total <= cap:
            break
        shutil.rmtree(d, ignore_errors=True)
        total -= sizes[d]
