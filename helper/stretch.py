"""Key-locked tempo changes: render a song's stems along a tempo curve with Rubber Band.

The curve is a list of [song_position_seconds, rate] keyframes (rate 1.05 = 5%
faster), linear between them. Pitch stays the same however the tempo moves.
"""
import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from weakref import WeakValueDictionary

import numpy as np
import soundfile as sf

import storage

SR = 44100
STEMS = ("drums", "bass", "other", "vocals")
MAP_STEP = 0.25  # seconds of song between time-map key frames
# Rate-1 stretches at least FLAT_MIN long are copied from the stem instead of rendered. Each rendered
# piece takes PAD seconds of rate-1 audio either side and joins the copy with a FADE crossfade there.
FLAT_MIN, PAD, FADE = 4.0, 1.0, 0.03
CACHE_CAP = 2 * 1024 ** 3  # bytes of renders kept across all songs, least recently used dropped first
_render_locks = WeakValueDictionary()
_render_locks_guard = threading.Lock()


def _out_times(curve: list, start: float, end: float, step: float) -> tuple[np.ndarray, np.ndarray]:
    """Song positions every `step` seconds and the output time each one lands at."""
    pos = np.append(np.arange(start, end, step), end)
    k = np.asarray(curve, dtype=float)
    rate = np.interp(pos, k[:, 0], k[:, 1])
    # Output time is the integral of 1/rate over song position (trapezoid rule).
    dt = np.diff(pos) * (1 / rate[:-1] + 1 / rate[1:]) / 2
    return pos, np.concatenate([[0.0], np.cumsum(dt)])


def _stretch(audio: np.ndarray, start: float, end: float, curve: list) -> np.ndarray:
    """Rubber Band `audio` (the song from `start` to `end`) along `curve`."""
    pos, out = _out_times(curve, start, end, MAP_STEP)
    with tempfile.TemporaryDirectory() as tmp:
        tin, tout, tmap = Path(tmp, "in.wav"), Path(tmp, "out.wav"), Path(tmp, "map.txt")
        sf.write(tin, audio, SR)
        frames = [(int(round((p - start) * SR)), int(round(o * SR))) for p, o in zip(pos, out)]
        tmap.write_text("\n".join(f"{a} {b}" for a, b in frames[1:-1]))
        total = out[-1] / ((end - start) or 1)
        subprocess.run(["rubberband", "-q", "-3", "-t", f"{total:.9f}", "-M", str(tmap), str(tin), str(tout)],
                       check=True, capture_output=True)
        return sf.read(tout, dtype="float32", always_2d=True)[0]


def _pieces(curve: list, start: float, end: float) -> list[tuple[float, float]]:
    """The spans of start..end that change speed, each with PAD seconds of rate-1 audio either side.

    The rest plays at rate 1 for at least FLAT_MIN seconds at a time, so it can be
    copied from the stem rather than rendered.
    """
    k = np.asarray(curve, dtype=float)
    pts = np.unique(np.clip(np.r_[start, k[:, 0], end], start, end))
    one = np.interp(pts, k[:, 0], k[:, 1]) == 1
    flats = []
    for a, b, fa, fb in zip(pts[:-1], pts[1:], one[:-1], one[1:]):
        if fa and fb:  # rate is linear between keyframes, so 1 at both ends means 1 throughout
            if flats and flats[-1][1] == a:
                flats[-1][1] = b
            else:
                flats.append([a, b])
    pieces, at = [], start
    for a, b in (f for f in flats if f[1] - f[0] >= FLAT_MIN):
        if a > at:
            pieces.append((at, a))
        at = b
    if at < end:
        pieces.append((at, end))
    return [(max(start, a - PAD), min(end, b + PAD)) for a, b in pieces]


def _lag(x: np.ndarray, ref: np.ndarray, most: int = 64) -> int:
    """How many samples later than `ref` the same audio plays in `x` (both mono, same length)."""
    if np.dot(ref, ref) < 1e-6:  # near silence, where any lag sounds the same
        return 0
    c = np.correlate(x, ref[most:len(ref) - most], "valid")
    return int(np.argmax(c)) - most


def _stitch(audio: np.ndarray, start: float, end: float, curve: list, pieces: list) -> np.ndarray:
    """The whole render, made of a Rubber Band render of each piece and the original stem between them.

    Each piece blends with the original over FADE seconds in the middle of its
    rate-1 padding, where the two are the same audio.
    """
    pos, out = _out_times(curve, start, end, MAP_STEP)
    at = lambda p: int(round((p - start) * SR))  # sample of song position p in `audio`
    out_at = lambda p: int(round(np.interp(p, pos, out) * SR))  # where the render plays song position p
    y = np.zeros((int(round(len(audio) * out[-1] / (end - start))), audio.shape[1]), dtype=np.float32)
    shift = 0

    def copy(a, b):
        o = out_at(a) + shift
        seg = audio[at(a):at(b)][:len(y) - o]
        y[o:o + len(seg)] = seg

    pad, fade = int(PAD * SR), int(FADE * SR)
    ramp = np.sin(np.linspace(0, np.pi / 2, fade, dtype=np.float32)) ** 2  # sums to 1 with its reverse
    with ThreadPoolExecutor(len(pieces)) as pool:
        rendered = list(pool.map(lambda p: _stretch(audio[at(p[0]):at(p[1])], *p, curve), pieces))
    if pieces[0][0] > start:
        copy(start, pieces[0][0] + PAD)
    for i, ((a, b), r) in enumerate(zip(pieces, rendered)):
        o = out_at(a) + shift
        w = np.ones(len(r), dtype=np.float32)
        if a > start:
            w[:pad // 2] = 0
            w[pad // 2:pad // 2 + fade] = ramp
        if b < end:
            w[len(r) - pad // 2:] = 0
            w[len(r) - pad // 2 - fade:len(r) - pad // 2] = ramp[::-1]
            # Rubber Band can come out of a speed change a few samples off the exact
            # map, so the original after it follows the render rather than the map.
            shift += _lag(r[-pad:].mean(1), audio[at(b) - pad:at(b)].mean(1))
            copy(b - PAD, pieces[i + 1][0] + PAD if i + 1 < len(pieces) else end)
        r, w = r[:len(y) - o], w[:len(y) - o, None]
        y[o:o + len(r)] = y[o:o + len(r)] * (1 - w) + r * w
    return y


def _render_stem(src: Path, dst: Path, start: float, end: float, curve: list) -> None:
    audio, _ = sf.read(src, dtype="float32", start=int(start * SR), stop=int(end * SR), always_2d=True)
    pieces = _pieces(curve, start, end)
    y = _stretch(audio, start, end, curve) if pieces in ([], [(start, end)]) else _stitch(audio, start, end, curve, pieces)
    sf.write(dst, y, SR, subtype="PCM_16")


def render(folder: Path, url_base: str, start: float, end: float, curve: list) -> dict:
    """Render all four stems of the song in `folder` from `start` to `end` along `curve`.

    Results are cached by their inputs. Returns stem URLs and a map of
    [output_seconds, song_position] pairs for keeping the mix in sync.
    """
    key = hashlib.sha1(json.dumps([round(start, 3), round(end, 3), curve]).encode()).hexdigest()[:10]
    out_dir = folder / "stretched" / key
    meta = out_dir / "map.json"
    with _render_locks_guard:
        lock = _render_locks.setdefault(out_dir.resolve(), threading.Lock())
    with lock:
        if not storage.exists(meta):  # the bucket's copy, which its expiry rule may have removed
            out_dir.mkdir(parents=True, exist_ok=True)
            pos, out = _out_times(curve, start, end, MAP_STEP)
            with ThreadPoolExecutor(len(STEMS)) as pool:
                list(pool.map(lambda s: _render_stem(storage.ensure(folder / f"{s}.flac"), out_dir / f"{s}.flac", start, end, curve), STEMS))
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
    done = []
    for meta in data.glob("*/stretched/*/map.json"):
        try:
            modified, size = meta.stat().st_mtime, 0
            for f in meta.parent.iterdir():
                try:
                    size += f.stat().st_size
                except FileNotFoundError:
                    pass
            done.append((modified, meta.parent, size))
        except FileNotFoundError:
            pass
    total = sum(size for _, _, size in done)
    for modified, d, size in sorted(done, key=lambda entry: entry[0]):
        if total <= cap:
            break
        with _render_locks_guard:
            lock = _render_locks.setdefault(d.resolve(), threading.Lock())
        if not lock.acquire(blocking=False):
            continue
        try:
            try:
                if (d / "map.json").stat().st_mtime != modified:
                    continue  # a reader refreshed it after this scan
            except FileNotFoundError:
                continue
            shutil.rmtree(d, ignore_errors=True)
            total -= size
        finally:
            lock.release()
