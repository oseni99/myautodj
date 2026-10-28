"""Local helper: takes songs, analyses them and splits them into stems.

Run:  .venv/bin/uvicorn server:app --port 8765
"""
import os
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import hashlib
import json
import queue
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, UploadFile, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from pydantic import BaseModel

import analysis
import stretch

ROOT = Path(__file__).parent
DATA = ROOT / "data"
WEB = ROOT.parent / "web"
DATA.mkdir(exist_ok=True)
SR = 44100
# Only split what a 4-minute set can use (plus room for the exit blend).
STEM_WINDOW = 270.0
DEVICE = "mps" if torch.backends.mps.is_available() else "cpu"

app = FastAPI()
jobs: "queue.Queue[str]" = queue.Queue()
_model = None


def _meta_path(tid: str) -> Path:
    return DATA / tid / "meta.json"


def _read_meta(tid: str) -> dict:
    return json.loads(_meta_path(tid).read_text())


def _write_meta(tid: str, meta: dict) -> None:
    _meta_path(tid).write_text(json.dumps(meta))


def _update(tid: str, **fields) -> None:
    meta = _read_meta(tid)
    meta.update(fields)
    _write_meta(tid, meta)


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


def _separate(tid: str, src: Path) -> dict:
    from demucs.apply import apply_model
    wav = torch.from_numpy(_decode(src, STEM_WINDOW))
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    t0 = time.time()
    with torch.no_grad():
        out = apply_model(_get_model(), ((wav - mean) / std)[None], device=DEVICE,
                          split=True, overlap=0.25, progress=False)[0]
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


def _process(tid: str) -> None:
    meta = _read_meta(tid)
    src = DATA / tid / meta["file"]
    try:
        _update(tid, status="analysing")
        t0 = time.time()
        result = analysis.analyse(str(src))
        _update(tid, status="splitting stems", analysis=result,
                analysis_time=round(time.time() - t0, 1))

        have = all((DATA / tid / f"{s}.flac").exists() for s in ("drums", "bass", "other", "vocals"))
        stems = {k: meta[k] for k in ("stems", "stem_seconds", "stem_time", "stem_speed")} \
            if have and "stems" in meta else _separate(tid, src)
        drums, _ = sf.read(DATA / tid / "drums.flac", dtype="float32")
        analysis.refine_grid(result, drums.mean(axis=1))
        bass, _ = sf.read(DATA / tid / "bass.flac", dtype="float32")
        analysis.add_set_features(result, str(src), drums.mean(axis=1), bass.mean(axis=1))
        vocals, _ = sf.read(DATA / tid / "vocals.flac", dtype="float32")
        analysis.add_vocal_activity(result, vocals.mean(axis=1))
        result["exit"] = analysis.suggest_exit(result)
        _update(tid, status="ready", analysis=result, **stems)
    except Exception as e:  # surface the failure on the page
        _update(tid, status="error", error=f"{type(e).__name__}: {e}")


def _worker() -> None:
    while True:
        _process(jobs.get())


threading.Thread(target=_worker, daemon=True).start()
# Pick up anything left unfinished when the helper last stopped.
for _p in sorted(DATA.glob("*/meta.json"), key=os.path.getmtime):
    if json.loads(_p.read_text())["status"] not in ("ready", "error"):
        jobs.put(_p.parent.name)


@app.post("/api/tracks")
async def add_track(file: UploadFile):
    body = await file.read()
    tid = hashlib.sha1(body).hexdigest()[:12]
    folder = DATA / tid
    if _meta_path(tid).exists() and _read_meta(tid)["status"] in ("ready", "queued", "analysing", "splitting stems"):
        return _read_meta(tid)  # already processed (or in progress): reuse it
    folder.mkdir(exist_ok=True)
    name = "original" + Path(file.filename or "song.mp3").suffix.lower()
    (folder / name).write_bytes(body)
    meta = {"id": tid, "title": file.filename, "file": name,
            "url": f"/data/{tid}/{name}", "status": "queued"}
    _write_meta(tid, meta)
    jobs.put(tid)
    return meta


@app.get("/api/tracks")
def list_tracks():
    return [json.loads(p.read_text()) for p in sorted(DATA.glob("*/meta.json"), key=os.path.getmtime)]


class GenreRequest(BaseModel):
    genre: str  # "afrobeats" or "amapiano"


@app.post("/api/tracks/{tid}/genre")
def set_genre(tid: str, req: GenreRequest):
    """Your correction of the genre guess; kept across re-analysis."""
    if not _meta_path(tid).exists() or req.genre not in ("afrobeats", "amapiano"):
        raise HTTPException(400)
    _update(tid, genre=req.genre)
    return _read_meta(tid)


@app.post("/api/reanalyse")
def reanalyse_all():
    """Re-run analysis on every song, keeping the stems already made."""
    ids = [p.parent.name for p in sorted(DATA.glob("*/meta.json"), key=os.path.getmtime)]
    for tid in ids:
        _update(tid, status="queued")
        jobs.put(tid)
    return {"queued": len(ids)}


class RenderRequest(BaseModel):
    start: float
    end: float
    curve: list[list[float]]  # [song_position_seconds, rate] keyframes


@app.post("/api/tracks/{tid}/render")
def render(tid: str, req: RenderRequest):
    """Key-locked stems for part of a song along a tempo curve (for tempo rides)."""
    if not _meta_path(tid).exists() or _read_meta(tid)["status"] != "ready":
        raise HTTPException(404)
    meta = _read_meta(tid)
    end = min(req.end, meta["stem_seconds"])
    t0 = time.time()
    result = stretch.render(DATA / tid, f"/data/{tid}", req.start, end, req.curve)
    result["render_time"] = round(time.time() - t0, 1)
    return result


@app.get("/api/tracks/{tid}")
def get_track(tid: str):
    if not _meta_path(tid).exists():
        raise HTTPException(404)
    return _read_meta(tid)


app.mount("/data", StaticFiles(directory=DATA), name="data")
app.mount("/web", StaticFiles(directory=WEB), name="web")


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")
