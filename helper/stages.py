"""The heavy work of preparing a song, apart from the helper's queues and meta.json,
so the Modal worker (cloud/worker.py) runs the same code as the helper."""
import subprocess
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import torch

import analysis
import storage

DATA = storage.DATA
SR = 44100
# Only split what a 4-minute set can use (plus room for the exit blend).
STEM_WINDOW = 270.0
DEVICE = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
_model = None


def _decode(path: Path, seconds: float | None = None) -> np.ndarray:
    """Decode any format to float32 stereo at 44.1 kHz via ffmpeg -> (2, n)."""
    cmd = ["ffmpeg", "-v", "error", "-i", str(path)]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-f", "f32le", "-ac", "2", "-ar", str(SR), "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).T.copy()


def _get_model():
    global _model
    if _model is None:
        from demucs import pretrained
        _model = pretrained.get_model("htdemucs")
        _model.eval()
    return _model


def separate(tid: str, src: Path) -> dict:
    """Split the song into DATA/<tid>/<stem>.flac; returns the meta fields for the stems."""
    from demucs.apply import apply_model
    wav = torch.from_numpy(_decode(src, STEM_WINDOW))
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    t0 = time.time()
    with torch.no_grad():
        out = apply_model(_get_model(), ((wav - mean) / std)[None], device=DEVICE,
                          split=True, overlap=0.1, progress=False)[0]
    took = time.time() - t0
    out = out * std + mean
    stems = {}
    for name, audio in zip(_get_model().sources, out):
        f = DATA / tid / f"{name}.flac"
        sf.write(f, audio.numpy().T, SR, subtype="PCM_16")
        stems[name] = f"/data/{tid}/{name}.flac"
    seconds = wav.shape[1] / SR
    return {"stems": stems, "stem_seconds": round(seconds, 1),
            "stem_time": round(took, 1),
            "stem_speed": f"{took / (seconds / 60):.1f}s per minute of audio"}


def finish(tid: str, file: str, result: dict, lookup: list | None) -> dict:
    """The analysis that needs the stems, added to the quick one (`result`). Drum hits are uploaded before it returns."""
    src = storage.ensure(DATA / tid / file)
    drums, _ = sf.read(storage.ensure(DATA / tid / "drums.flac"), dtype="float32")
    analysis.refine_grid(result, drums.mean(axis=1))
    result["hits"] = analysis.extract_hits(drums, DATA / tid, f"/data/{tid}")
    for kind in result["hits"]:
        storage.put(DATA / tid / "hits" / f"{kind}.wav")
    bass, _ = sf.read(storage.ensure(DATA / tid / "bass.flac"), dtype="float32")
    analysis.add_set_features(result, str(src), drums.mean(axis=1), bass.mean(axis=1), lookup)
    vocals, _ = sf.read(storage.ensure(DATA / tid / "vocals.flac"), dtype="float32")
    analysis.add_vocal_activity(result, vocals.mean(axis=1))
    result["exit"] = analysis.suggest_exit(result)
    return result
