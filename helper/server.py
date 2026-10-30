"""Local helper: takes songs, analyses them and splits them into stems.

Run:  .venv/bin/uvicorn server:app --port 8765
"""
import os
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import hashlib
import hmac
import io
import json
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import modal
import soundfile as sf
from fastapi import FastAPI, UploadFile, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from pydantic import BaseModel

import analysis
import applemusic
import genre
import spotify
import stages
import storage
import stretch
import youtube

ROOT = Path(__file__).parent
DATA = storage.DATA
WEB = ROOT.parent / "web"
DATA.mkdir(parents=True, exist_ok=True)
SR = 44100
# Set only in the Modal image (cloud/web.py): the bucket is the library, and there's no music folder.
CLOUD = os.environ.get("MYDJ_CLOUD") == "1"
KEY = os.environ.get("MYDJ_KEY", "")  # when set, every request must carry it

app = FastAPI()


@app.middleware("http")
async def _key_check(request, call_next):
    """Refuse requests without the key: the X-Mydj-Key header (added by Cloudflare later) or the
    cookie set when the page is first opened as /?key=..."""
    if not KEY:
        return await call_next(request)
    given = request.query_params.get("key")
    if given and hmac.compare_digest(given.encode(), KEY.encode()):
        response = RedirectResponse("/", 303)  # takes the key out of the address bar
        response.set_cookie("mydj_key", KEY, max_age=365 * 86400, httponly=True, secure=True, samesite="lax")
        return response
    given = request.headers.get("x-mydj-key") or request.cookies.get("mydj_key") or ""
    if not hmac.compare_digest(given.encode(), KEY.encode()):
        return PlainTextResponse("Not allowed", 401)
    return await call_next(request)


@app.middleware("http")
async def _fresh_page(request, call_next):
    """Make the browser re-check the page's own files, so an update shows on reload."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/web/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def _meta_path(tid: str) -> Path:
    return DATA / tid / "meta.json"


def _read_meta(tid: str) -> dict:
    return json.loads(_meta_path(tid).read_text())


def _write_meta(tid: str, meta: dict) -> None:
    tmp = _meta_path(tid).with_suffix(".tmp")  # replaced whole, so the page never reads half a file
    tmp.write_text(json.dumps(meta))
    tmp.replace(_meta_path(tid))
    storage.put_later(_meta_path(tid))


_meta_lock = threading.Lock()  # each stage's worker and the page's requests all update meta.json


def _update(tid: str, **fields) -> None:
    with _meta_lock:
        meta = _read_meta(tid)
        meta.update(fields)
        _write_meta(tid, meta)


# Genre lookups run online in the background, alongside downloads and stem splitting.
_lookups = ThreadPoolExecutor(4)
_found: dict[str, Future] = {}  # song id -> its genre lookup, until the song is ready

# A song moves through stages, each run by its own worker so the next song's analysis
# and the last song's finishing run while the GPU splits stems:
#   queued -> analysing -> planned -> splitting stems -> finishing -> ready (or error)
# "planned": the quick analysis is in, so the page can place the song in the set.
# "ready": stems and the full analysis are in, so the mix can play it.
jobs: "queue.Queue[str]" = queue.Queue()        # queued, for the analysis worker
_finishing: "queue.Queue[str]" = queue.Queue()  # stems split, for the finish worker
_planned: list[str] = []                        # waiting for the GPU, oldest first
_stem_order: list[str] = []                     # the page's order: the next song to play is split first
_stems_cv = threading.Condition()
# With the bucket on, the heavy stages run on Modal (cloud/worker.py), several songs at once.
REMOTE = storage.ON
WORKERS = 4 if REMOTE else 1  # one each on the Mac: two GPU jobs at once crash MPS


def _cloud(name: str):
    return modal.Function.from_name("mydj-worker", name)


def _advance(tid: str, status: str, **fields) -> None:
    """Move a song to `status` and hand it to the worker for that stage."""
    _update(tid, status=status, **fields)
    if status == "queued":
        jobs.put(tid)
    elif status == "planned":
        with _stems_cv:
            if tid not in _planned:
                _planned.append(tid)
                _stems_cv.notify()
    elif status == "finishing":
        _finishing.put(tid)


def _look_up(tid: str, meta: dict) -> None:
    # Looked up once; a song not found yet is tried again (e.g. after renaming the file).
    if not meta.get("genre_lookup"):
        _found[tid] = _lookups.submit(genre.find, str(DATA / tid / meta["file"]), meta["title"])


def _analyse(tid: str) -> None:
    meta = _read_meta(tid)
    storage.ensure(DATA / tid / meta["file"])
    _look_up(tid, meta)
    _update(tid, status="analysing")
    t0 = time.time()
    if REMOTE:
        if storage.uploading(DATA / tid / meta["file"]):
            storage.put(DATA / tid / meta["file"])  # the worker reads it from the bucket
        _advance(tid, "planned", **_cloud("analyse").remote(tid, meta["file"], _lookup_now(tid, meta)))
        return
    result = analysis.analyse(str(DATA / tid / meta["file"]))
    analysis.add_plan_features(result, str(DATA / tid / meta["file"]), _lookup_now(tid, meta))
    _advance(tid, "planned", analysis=result, analysis_time=round(time.time() - t0, 1))


def _lookup_now(tid: str, meta: dict) -> list | None:
    if tid in _found:
        try:  # planning shouldn't wait on the network; the finish stage uses the answer
            return _found[tid].result(timeout=1)
        except TimeoutError:
            pass
    return meta.get("genre_lookup")


def _next_planned() -> str:
    with _stems_cv:
        _stems_cv.wait_for(lambda: _planned)
        rank = {t: i for i, t in enumerate(_stem_order)}
        tid = min(_planned, key=lambda t: rank.get(t, len(rank)))  # min keeps the oldest among unranked songs
        _planned.remove(tid)
        return tid


def _split(tid: str) -> None:
    meta = _read_meta(tid)
    stems = [DATA / tid / f"{s}.flac" for s in ("drums", "bass", "other", "vocals")]
    if REMOTE:  # the worker uploads the stems itself; the Mac never needs them
        if "stems" not in meta or not all(storage.exists(f) for f in stems):
            _update(tid, status="splitting stems")
            _update(tid, **_cloud("split").remote(tid, meta["file"]))
        _advance(tid, "finishing")
        return
    have = all(storage.ensure(f).exists() for f in stems) and "stems" in meta
    if not have:
        _update(tid, status="splitting stems")
        _update(tid, **stages.separate(tid, DATA / tid / meta["file"]))
    for f in stems:
        storage.put_later(f, check=have)
    _advance(tid, "finishing")


def _finish(tid: str) -> None:
    meta = _read_meta(tid)
    if tid in _found:
        _update(tid, genre_lookup=_found.pop(tid).result())
    lookup = _read_meta(tid).get("genre_lookup")
    result = (_cloud("finish").remote(tid, meta["file"], meta["analysis"], lookup)["analysis"] if REMOTE
              else stages.finish(tid, meta["file"], meta["analysis"], lookup))
    _advance(tid, "ready", analysis=result)


def _worker(take, stage) -> None:
    while True:
        tid = take()
        try:
            stage(tid)
        except Exception as e:  # surface the failure on the page
            _update(tid, status="error", error=f"{type(e).__name__}: {e}")


for _take, _stage in [s for s in ((jobs.get, _analyse), (_next_planned, _split), (_finishing.get, _finish))
                      for _ in range(WORKERS)]:
    threading.Thread(target=_worker, args=(_take, _stage), daemon=True).start()
storage.pull_metas()
# A queued upload is lost if the helper stops first, so check every song's files against the bucket.
storage.sync_missing([_f for _p in DATA.glob("*/meta.json")
                      for _f in [_p.parent / json.loads(_p.read_text())["file"],
                                 *(_p.parent / f"{s}.flac" for s in ("drums", "bass", "other", "vocals")),
                                 *_p.parent.glob("hits/*.wav")]])
# Pick up anything left unfinished when the helper last stopped, at the stage it reached.
for _p in sorted(DATA.glob("*/meta.json"), key=os.path.getmtime):
    _m = json.loads(_p.read_text())
    if _m["status"] in ("planned", "splitting stems", "finishing") and _m.get("analysis"):
        _look_up(_m["id"], _m)
        _advance(_m["id"], "planned")
    elif _m["status"] not in ("ready", "error"):
        _advance(_m["id"], "queued")


# ---------- music library ----------
# Your songs live as normal files in this folder. Anything added to it is
# picked up and processed; anything removed disappears from the page.
LIBRARY = Path(os.environ.get("MYDJ_LIBRARY", Path.home() / "Music" / "mydj")).expanduser()
AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".aif", ".aiff"}
_seen: dict[str, tuple] = {}  # library path -> (size, mtime) already imported
_lib_lock = threading.Lock()  # the watcher and downloads both import files


def _import(body: bytes, filename: str, library_path: Path | None, **extra) -> dict:
    """Register a song by its content; reuse its stems if it was imported before."""
    tid = hashlib.sha1(body).hexdigest()[:12]
    if _meta_path(tid).exists():
        _update(tid, **({"library_path": str(library_path)} if library_path else {}), missing=False, **extra)
        meta = _read_meta(tid)
        if meta["status"] == "error":
            _advance(tid, "queued")
        return _read_meta(tid)
    folder = DATA / tid
    folder.mkdir(exist_ok=True)
    name = "original" + Path(filename).suffix.lower()
    (folder / name).write_bytes(body)
    storage.put_later(folder / name)
    meta = {"id": tid, "title": filename, "file": name, "url": f"/data/{tid}/{name}",
            "status": "queued", **({"library_path": str(library_path)} if library_path else {}), **extra}
    _write_meta(tid, meta)
    _advance(tid, "queued")
    return _read_meta(tid)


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
            dest.write_bytes(storage.ensure(p.parent / meta["file"]).read_bytes())
        _update(meta["id"], library_path=str(dest))


def _library_watcher() -> None:
    while True:
        try:
            _scan_library()
        except Exception as e:  # keep watching even if one file is unreadable
            print("library scan failed:", e)
        time.sleep(5)


stretch.prune(DATA)
if not CLOUD:
    LIBRARY.mkdir(parents=True, exist_ok=True)
    _adopt_existing()
    threading.Thread(target=_library_watcher, daemon=True).start()


@app.delete("/api/tracks/{tid}")
def delete_track(tid: str):
    """Remove a song: its file goes to the Trash (so it can be put back), and its
    analysis, stems and renders are deleted (rebuilt if it's ever added again)."""
    if not _meta_path(tid).exists():
        raise HTTPException(404)
    meta = _read_meta(tid)
    if meta["status"] not in ("ready", "error"):  # the worker is still writing to its folder
        raise HTTPException(409, "Still being prepared. Try again once it's ready.")
    with _lib_lock:
        lp = meta.get("library_path")
        if lp and Path(lp).exists():
            trash = Path.home() / ".Trash" / Path(lp).name
            if trash.exists():
                trash = trash.with_stem(f"{trash.stem} {time.strftime('%H.%M.%S')}")
            shutil.move(lp, trash)
            _seen.pop(lp, None)
        storage.delete(tid, DATA / tid / meta["file"])  # first: it may need the cached original
        shutil.rmtree(DATA / tid)
    return {"deleted": tid}


@app.post("/api/tracks")
async def add_track(file: UploadFile):
    """Songs dropped on the page are saved into the library folder (in the cloud, the bucket)."""
    body = await file.read()
    name = Path(file.filename or "song.mp3").name
    if CLOUD:
        return _import(body, name, None)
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
_downloader = ThreadPoolExecutor(6)  # a pasted playlist would otherwise start dozens of yt-dlp + ffmpeg at once


def _download(vid: str) -> None:
    state = downloads[vid]
    state.update(status="finding")  # finding the video's streams takes most of the wait
    found = _lookups.submit(genre.find, None, state["title"])  # while the audio downloads
    try:
        with tempfile.TemporaryDirectory() as tmp:  # used in the cloud, where the song goes straight to the bucket
            path = youtube.download(vid, Path(tmp) if CLOUD else LIBRARY,
                                    lambda f: state.update(status="downloading", progress=round(f, 3)))
            state.update(status="saving", progress=1.0)
            # Label uploads are titled without the artist; the saved file name has it.
            genre_lookup = found.result() or genre.find(str(path), path.name)
            with _lib_lock:
                if not CLOUD:
                    st = path.stat()
                    _seen[str(path)] = (st.st_size, st.st_mtime)
                meta = _import(path.read_bytes(), path.name, None if CLOUD else path, youtube_id=vid,
                               genre_lookup=genre_lookup, source_url=f"https://www.youtube.com/watch?v={vid}")
            state.update(status="done", track_id=meta["id"], file=path.name)
    except Exception as e:  # shown next to the search result
        state.update(status="error", error=f"{type(e).__name__}: {e}"[:300])


@app.get("/api/youtube/search")
def youtube_search(q: str, response: Response):
    have = {json.loads(p.read_text()).get("youtube_id") for p in DATA.glob("*/meta.json")}
    service = next((m for m in (spotify, applemusic) if m.playlist_id(q)), None)
    if service:
        try:
            results, note = service.import_playlist(q)
        except ValueError as e:
            print(f"playlist import failed: {e.__cause__!r}", flush=True)  # the page only says "may be private"
            raise HTTPException(400, str(e))
        response.headers["X-Import-Note"] = json.dumps(note)  # ASCII-escaped, so header-safe
    else:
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


class StemOrder(BaseModel):
    ids: list[str]


@app.post("/api/stem-order")
def stem_order(req: StemOrder):
    """The page's planned order of songs still waiting for stems; the GPU takes them in this order."""
    global _stem_order
    with _stems_cv:
        _stem_order = req.ids
    return {"ok": True}


@app.get("/api/library")
def library_info():
    return {"path": f"R2 bucket {storage.BUCKET}", "cloud": True} if CLOUD else {"path": str(LIBRARY)}


if not CLOUD:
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
        _advance(tid, "queued")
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
    result = (_cloud("render").remote(tid, req.start, end, req.curve) if REMOTE
              else stretch.render(DATA / tid, f"/data/{tid}", req.start, end, req.curve))
    result["render_time"] = round(time.time() - t0, 1)
    return result


@app.get("/api/tracks/{tid}/slice")
def stem_slice(tid: str, stem: str, start: float, end: float):
    """A few seconds of original stems, mixed, as WAV (the beat bridge's drums, plus
    the bass for hip-hop's 808), so the page doesn't decode whole 4.5-minute stems.
    `stem` is one name or several joined by commas."""
    stems = stem.split(",")
    if any(s not in stretch.STEMS or not storage.ensure(DATA / tid / f"{s}.flac").exists() for s in stems) or not 0 <= start < end <= start + 30:
        raise HTTPException(404)
    reads = [sf.read(DATA / tid / f"{s}.flac", dtype="float32", start=int(start * SR), stop=int(end * SR)) for s in stems]
    audio, sr = sum(r[0] for r in reads), reads[0][1]
    buf = io.BytesIO()
    sf.write(buf, audio, sr, format="WAV", subtype="PCM_16")
    return Response(buf.getvalue(), media_type="audio/wav")


@app.get("/data/{path:path}")
def data_file(path: str):
    """A song's files: from the R2 bucket through a signed link, or from this Mac when R2 is off."""
    parts = path.split("/")  # not Path(): it drops "." and empty parts before they can be refused
    if len(parts) < 2 or any(p in ("", ".", "..") for p in parts):
        raise HTTPException(404)
    f = DATA / path
    if storage.ON and not storage.uploading(f):
        return RedirectResponse(storage.url(storage.key(f)), 302)
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f)


app.mount("/web", StaticFiles(directory=WEB), name="web")


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")
