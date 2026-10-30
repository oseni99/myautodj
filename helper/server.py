"""Local helper: takes songs, analyses them and splits them into stems.

Run:  .venv/bin/uvicorn server:app --port 8765
"""
import os
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import hashlib
import io
import json
import queue
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, UploadFile, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from pydantic import BaseModel

import analysis
import genre
import stretch
import youtube

ROOT = Path(__file__).parent
DATA = ROOT / "data"
WEB = ROOT.parent / "web"
DATA.mkdir(exist_ok=True)
SR = 44100
# Only split what a 4-minute set can use (plus room for the exit blend).
STEM_WINDOW = 270.0
DEVICE = "mps" if torch.backends.mps.is_available() else "cpu"

app = FastAPI()


@app.middleware("http")
async def _fresh_page(request, call_next):
    """Make the browser re-check the page's own files, so an update shows on reload."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/web/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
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


# Genre lookups run online in the background, alongside downloads and stem splitting.
_lookups = ThreadPoolExecutor(4)


def _process(tid: str) -> None:
    meta = _read_meta(tid)
    src = DATA / tid / meta["file"]
    # Looked up once; a song not found yet is tried again (e.g. after renaming the file).
    found = None if meta.get("genre_lookup") else _lookups.submit(genre.find, str(src), meta["title"])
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
        result["hits"] = analysis.extract_hits(drums, DATA / tid, f"/data/{tid}")
        bass, _ = sf.read(DATA / tid / "bass.flac", dtype="float32")
        if found:
            _update(tid, genre_lookup=found.result())
        analysis.add_set_features(result, str(src), drums.mean(axis=1), bass.mean(axis=1), _read_meta(tid).get("genre_lookup"))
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


# ---------- music library ----------
# Your songs live as normal files in this folder. Anything added to it is
# picked up and processed; anything removed disappears from the page.
LIBRARY = Path(os.environ.get("MYDJ_LIBRARY", Path.home() / "Music" / "mydj")).expanduser()
LIBRARY.mkdir(parents=True, exist_ok=True)
AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".aif", ".aiff"}
_seen: dict[str, tuple] = {}  # library path -> (size, mtime) already imported
_lib_lock = threading.Lock()  # the watcher and downloads both import files


def _import(body: bytes, filename: str, library_path: Path, **extra) -> dict:
    """Register a song by its content; reuse its stems if it was imported before."""
    tid = hashlib.sha1(body).hexdigest()[:12]
    if _meta_path(tid).exists():
        _update(tid, library_path=str(library_path), missing=False, **extra)
        meta = _read_meta(tid)
        if meta["status"] == "error":
            _update(tid, status="queued")
            jobs.put(tid)
        return _read_meta(tid)
    folder = DATA / tid
    folder.mkdir(exist_ok=True)
    name = "original" + Path(filename).suffix.lower()
    (folder / name).write_bytes(body)
    meta = {"id": tid, "title": filename, "file": name, "url": f"/data/{tid}/{name}",
            "status": "queued", "library_path": str(library_path), **extra}
    _write_meta(tid, meta)
    jobs.put(tid)
    return meta


def _scan_library() -> None:
    present = set()
    for f in LIBRARY.rglob("*"):
        if f.suffix.lower() not in AUDIO_EXT or f.name.startswith("."):
            continue
        st = f.stat()
        present.add(str(f))
        if time.time() - st.st_mtime < 3:  # still being downloaded or copied
            continue
        sig = (st.st_size, st.st_mtime)
        with _lib_lock:
            if _seen.get(str(f)) != sig:
                _import(f.read_bytes(), f.name, f)
                _seen[str(f)] = sig
    for p in DATA.glob("*/meta.json"):
        meta = json.loads(p.read_text())
        lp = meta.get("library_path")
        if lp and lp not in present and not meta.get("missing"):
            _update(meta["id"], missing=True)


def _adopt_existing() -> None:
    """Songs added before the library existed get a copy in the library folder."""
    for p in DATA.glob("*/meta.json"):
        meta = json.loads(p.read_text())
        if meta.get("library_path") or meta["title"].startswith("synthetic"):
            continue
        dest = LIBRARY / meta["title"]
        if not dest.exists():
            dest.write_bytes((p.parent / meta["file"]).read_bytes())
        _update(meta["id"], library_path=str(dest))


def _library_watcher() -> None:
    while True:
        try:
            _scan_library()
        except Exception as e:  # keep watching even if one file is unreadable
            print("library scan failed:", e)
        time.sleep(5)


_adopt_existing()
stretch.prune(DATA)
threading.Thread(target=_library_watcher, daemon=True).start()


@app.delete("/api/tracks/{tid}")
def delete_track(tid: str):
    """Remove a song: its file goes to the Trash (so it can be put back), and its
    analysis, stems and renders are deleted (rebuilt if it's ever added again)."""
    if not _meta_path(tid).exists():
        raise HTTPException(404)
    meta = _read_meta(tid)
    if meta["status"] not in ("ready", "error"):  # the worker is still writing to its folder
        raise HTTPException(409, "Still being analysed. Try again once it's ready.")
    with _lib_lock:
        lp = meta.get("library_path")
        if lp and Path(lp).exists():
            trash = Path.home() / ".Trash" / Path(lp).name
            if trash.exists():
                trash = trash.with_stem(f"{trash.stem} {time.strftime('%H.%M.%S')}")
            shutil.move(lp, trash)
            _seen.pop(lp, None)
        shutil.rmtree(DATA / tid)
    return {"deleted": tid}


@app.post("/api/tracks")
async def add_track(file: UploadFile):
    """Songs dropped on the page are saved into the library folder."""
    body = await file.read()
    name = Path(file.filename or "song.mp3").name
    dest = LIBRARY / name
    if dest.exists() and dest.read_bytes() != body:
        dest = LIBRARY / f"{dest.stem} ({hashlib.sha1(body).hexdigest()[:6]}){dest.suffix}"
    if not dest.exists():
        dest.write_bytes(body)
    st = dest.stat()
    _seen[str(dest)] = (st.st_size, st.st_mtime)
    return _import(body, name, dest)


@app.get("/api/tracks")
def list_tracks():
    metas = [json.loads(p.read_text()) for p in sorted(DATA.glob("*/meta.json"), key=os.path.getmtime)]
    return [m for m in metas if not m.get("missing")]


# ---------- YouTube ----------
downloads: dict[str, dict] = {}  # video id -> progress shown on the page
_downloader = ThreadPoolExecutor(4)  # a pasted playlist would otherwise start dozens of yt-dlp + ffmpeg at once


def _download(vid: str) -> None:
    state = downloads[vid]
    state.update(status="finding")  # finding the video's streams takes most of the wait
    found = _lookups.submit(genre.find, None, state["title"])  # while the audio downloads
    try:
        path = youtube.download(vid, LIBRARY, lambda f: state.update(status="downloading", progress=round(f, 3)))
        state.update(status="saving", progress=1.0)
        # Label uploads are titled without the artist; the saved file name has it.
        genre_lookup = found.result() or genre.find(str(path), path.name)
        with _lib_lock:
            st = path.stat()
            _seen[str(path)] = (st.st_size, st.st_mtime)
            meta = _import(path.read_bytes(), path.name, path, youtube_id=vid, genre_lookup=genre_lookup,
                           source_url=f"https://www.youtube.com/watch?v={vid}")
        state.update(status="done", track_id=meta["id"], file=path.name)
    except Exception as e:  # shown next to the search result
        state.update(status="error", error=f"{type(e).__name__}: {e}"[:300])


@app.get("/api/youtube/search")
def youtube_search(q: str):
    have = {json.loads(p.read_text()).get("youtube_id") for p in DATA.glob("*/meta.json")}
    results = youtube.search(q)
    for r in results:
        r["in_library"] = r["id"] in have
    return results


class DownloadRequest(BaseModel):
    id: str
    title: str = ""


@app.post("/api/youtube/download")
def youtube_download(req: DownloadRequest):
    if downloads.get(req.id, {}).get("status") in ("queued", "finding", "downloading", "saving"):
        return downloads[req.id]
    downloads[req.id] = {"id": req.id, "title": req.title, "status": "queued", "progress": 0.0}
    _downloader.submit(_download, req.id)
    return downloads[req.id]


@app.get("/api/youtube/downloads")
def youtube_downloads():
    return list(downloads.values())


@app.get("/api/library")
def library_info():
    return {"path": str(LIBRARY)}


@app.post("/api/library/open")
def open_library():
    """Show the library folder in Finder."""
    subprocess.run(["open", str(LIBRARY)], check=False)
    return {"ok": True}


class GenreRequest(BaseModel):
    genre: str  # one of genre.GENRES


@app.post("/api/tracks/{tid}/genre")
def set_genre(tid: str, req: GenreRequest):
    """Your correction of the genre guess; kept across re-analysis."""
    if not _meta_path(tid).exists() or req.genre not in genre.GENRES:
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


@app.get("/api/tracks/{tid}/slice")
def stem_slice(tid: str, stem: str, start: float, end: float):
    """A few seconds of original stems, mixed, as WAV (the beat bridge's drums, plus
    the bass for hip-hop's 808), so the page doesn't decode whole 4.5-minute stems.
    `stem` is one name or several joined by commas."""
    stems = stem.split(",")
    if any(s not in stretch.STEMS or not (DATA / tid / f"{s}.flac").exists() for s in stems) or not 0 <= start < end <= start + 30:
        raise HTTPException(404)
    reads = [sf.read(DATA / tid / f"{s}.flac", dtype="float32", start=int(start * SR), stop=int(end * SR)) for s in stems]
    audio, sr = sum(r[0] for r in reads), reads[0][1]
    buf = io.BytesIO()
    sf.write(buf, audio, sr, format="WAV", subtype="PCM_16")
    return Response(buf.getvalue(), media_type="audio/wav")


app.mount("/data", StaticFiles(directory=DATA), name="data")
app.mount("/web", StaticFiles(directory=WEB), name="web")


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")
