"""Local helper: takes songs, analyses them and splits them into stems.

Run:  .venv/bin/uvicorn server:app --port 8765
"""
import os
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

import hashlib
import io
import json
import math
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import modal
import segno
import soundfile as sf
from fastapi import Depends, FastAPI, UploadFile, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from pydantic import BaseModel, Field

import applemusic
import genre
import edge_identity
import media
import spotify
import storage
import stretch
import youtube

ROOT = Path(__file__).parent
DATA = storage.DATA
WEB = ROOT.parent / "web"
DATA.mkdir(parents=True, exist_ok=True)
SR = 44100
KEY = os.environ.get("MYDJ_KEY", "")
EDGE_AUTH = os.environ.get("MYDJ_EDGE_AUTH", "") == "1"
ADMINS = {n.strip().lower() for n in os.environ.get("MYDJ_ADMINS", "").split(",") if n.strip()}  # may open /bench

app = FastAPI()


@app.exception_handler(media.MediaError)
async def _media_error(request, error):
    return JSONResponse({"detail": str(error)}, status_code=400)


# ---------- people ----------
# users.json: {name: {"songs": [song id, ...]}}. A song is stored once
# and belongs to everyone whose list has its id.
USERS = DATA / "users.json"
_users_lock = threading.Lock()
storage.ensure(USERS)
_users: dict[str, dict] = json.loads(USERS.read_text()) if USERS.exists() else {}


def _save_state(path: Path, state: dict) -> None:
    previous = path.read_bytes() if path.exists() else None
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
        storage.put(path)
    except Exception:
        state.clear()
        state.update(json.loads(previous) if previous is not None else {})
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            tmp.write_bytes(previous)
            tmp.replace(path)
        raise


def _save_users() -> None:
    _save_state(USERS, _users)  # synchronous: the container may stop before a queued upload


# One phone plays the mix; friends who opened its link add songs. jams.json:
# {code: {"code", "host", "started", "last_added", "guests": [name, ...], "now": song id or None,
#         "songs": [{"id": song id, "by": name, "added": time, "from_library": bool}, ...]}}
# A jam only lists song ids; the songs are the shared ones. When it ends, a song nobody's list
# and no other jam has is deleted like any other.
JAMS = DATA / "jams.json"
_jams_lock = threading.Lock()
storage.ensure(JAMS)
_jams: dict[str, dict] = json.loads(JAMS.read_text()) if JAMS.exists() else {}
JAM_IDLE = 12 * 3600  # a jam with no new song for this long ends the next time it's looked at
CODE_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o or 1/i/l to misread
# shortcut: kept in memory, so a song still preparing when its jam ended stays if the app restarts
# first; sweep songs on nobody's list at startup if that ever leaves many behind.
_trash_when_done: set[str] = set()


def _save_jams() -> None:
    _save_state(JAMS, _jams)


def _ensure_library_user(name: str) -> None:
    with _users_lock:
        if name not in _users:
            _users[name] = {"songs": []}
            _save_users()


@app.middleware("http")
async def _sign_in_check(request, call_next):
    request.state.user = None
    if EDGE_AUTH and not KEY:
        return PlainTextResponse("Identity service is not configured", 503)
    if KEY:
        try:
            path = quote(request.scope["path"], safe="/!~*'()")
            if request.scope["query_string"]:
                path += "?" + request.scope["query_string"].decode("ascii")
            identity = edge_identity.verify(request.headers.get("X-Mydj-Identity", ""), KEY, request.method, path)
        except ValueError:
            return PlainTextResponse("Not signed in", 401)
        if identity["purpose"] == "wake":
            return JSONResponse({"ok": True})
        request.state.user = identity["sub"]
    expected_user = request.headers.get("X-Mydj-Account")
    if expected_user is not None and expected_user != (request.state.user or ""):
        return JSONResponse({"detail": "Account changed. Reload the app."}, status_code=409,
                            headers={"X-Mydj-User": request.state.user or ""})
    if request.state.user and request.url.path.startswith("/api/") and request.url.path != "/api/wake":
        try:
            await run_in_threadpool(_ensure_library_user, request.state.user)
        except Exception:
            return PlainTextResponse("Library storage is unavailable. Retry shortly.", 503)
    if request.url.path.startswith("/web/") and Path(request.url.path).name.lower() == "bench.html":
        return PlainTextResponse("Not found", 404)
    response = await call_next(request)
    if not KEY and request.cookies.get("mydj_name"):
        response.delete_cookie("mydj_name", secure=True, samesite="lax")
    return response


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
        # "queued" always counts: a new song's meta.json is written already queued.
        if "status" in fields and (fields["status"] != meta.get("status") or fields["status"] == "queued"):
            # When each step started, to see where the wait goes (a new run starts at "queued").
            meta["timeline"] = ([] if fields["status"] == "queued" else meta.get("timeline", [])) + [[fields["status"], round(time.time(), 1)]]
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
_processing: set[str] = set()  # reserved from first enqueue through the terminal stage
_processing_lock = threading.Lock()
WORKERS = 4 if REMOTE else 1  # one each on the Mac: two GPU jobs at once crash MPS


def _cloud(name: str):
    return modal.Function.from_name("mydj-worker", name)


_WAKE_ARGS = {"render": ("", 0, 0, []), "analyse": ("", ""), "split_and_finish": ("", "", {})}
_woken: dict[str, float] = {}
_woken_lock = threading.Lock()


def _wake(*names: str) -> None:
    """Start these cloud machines now, at most once a minute each, so the real job skips the start-up
    (a cold render took 25 to 49 s, a warm one 1 to 2 s). The empty call returns at once."""
    if not REMOTE:
        return
    now = time.time()
    with _woken_lock:
        due = [n for n in names if now - _woken.get(n, 0) > 60]
        for n in due:
            _woken[n] = now
    if due:
        threading.Thread(target=lambda: [_cloud(n).spawn(*_WAKE_ARGS[n]) for n in due], daemon=True).start()


def _advance(tid: str, status: str, **fields) -> bool:
    """Reserve one pipeline per song, including time waiting between stages."""
    with _processing_lock:
        if status == "queued" and tid in _processing:
            return False
        _update(tid, status=status, **fields)
        if status in ("ready", "error"):
            _processing.discard(tid)
        else:
            _processing.add(tid)
        if status == "queued":
            jobs.put(tid)
        elif status == "planned":
            with _stems_cv:
                if tid not in _planned:
                    _planned.append(tid)
                    _stems_cv.notify()
        elif status == "finishing":
            _finishing.put(tid)
    return True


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
        storage.sync(DATA / tid / meta["file"])  # restart recovery may not have queued its upload yet
        _advance(tid, "planned", **_cloud("analyse").remote(tid, meta["file"], _lookup_now(tid, meta)))
        return
    import analysis  # the Mac only: in the cloud the worker analyses, and the web app stays small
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
            # One machine splits and finishes: no second start-up, no second download of the stems.
            _update(tid, status="splitting stems")
            lookup = _found.pop(tid).result() if tid in _found else meta.get("genre_lookup")
            result = _cloud("split_and_finish").remote(tid, meta["file"], meta["analysis"], lookup)
            _update(tid, genre_lookup=lookup, **{k: v for k, v in result.items() if k != "analysis"})
            if "error" in result:
                _advance(tid, "error")
                return
            _advance(tid, "ready", analysis=result["analysis"])
            return
        _advance(tid, "finishing")  # stems from before (e.g. a restart): only the finishing is left
        return
    have = all(storage.ensure(f).exists() for f in stems) and "stems" in meta
    if not have:
        _update(tid, status="splitting stems")
        import stages  # the Mac only, like analysis
        _update(tid, **stages.separate(tid, DATA / tid / meta["file"]))
    for f in stems:
        storage.put_later(f, check=have)
    _advance(tid, "finishing")


def _finish(tid: str) -> None:
    meta = _read_meta(tid)
    if tid in _found:
        _update(tid, genre_lookup=_found.pop(tid).result())
    lookup = _read_meta(tid).get("genre_lookup")
    if REMOTE:
        result = _cloud("finish").remote(tid, meta["file"], meta["analysis"], lookup)["analysis"]
    else:
        import stages  # the Mac only, like analysis
        result = stages.finish(tid, meta["file"], meta["analysis"], lookup)
    _advance(tid, "ready", analysis=result)


def _worker(take, stage) -> None:
    while True:
        tid = take()
        try:
            stage(tid)
        except Exception as e:  # surface the failure on the page
            _advance(tid, "error", error=f"{type(e).__name__}: {e}")
        if tid in _trash_when_done:
            _try_trash(tid)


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


# ---------- songs ----------
_import_lock = threading.RLock()  # download cancellation and import share one critical section


def _add_to(user: str | None, tid: str) -> None:
    if user:
        with _users_lock:
            if tid not in _users[user]["songs"]:
                _users[user]["songs"].append(tid)
                _save_users()


def _mine(user: str | None) -> list[Path]:
    """The person's songs' meta.json files, oldest first; every song with sign-in off."""
    dated = []
    for p in DATA.glob("*/meta.json"):
        try:
            dated.append((os.path.getmtime(p), p))
        except FileNotFoundError:  # deleted since the listing
            pass
    metas = [p for _, p in sorted(dated)]
    if not user:
        return metas
    mine = set(_users[user]["songs"])  # a set, so each check is one lookup, not a scan of the list
    return [p for p in metas if p.parent.name in mine]


def _check_pending_delete(tid: str) -> None:
    if (tid in _trash_when_done and _meta_path(tid).exists()
            and _read_meta(tid)["status"] in ("ready", "error") and _unused(tid)):
        raise HTTPException(409, "Deletion is still finishing. Try again shortly.")


def _import(body: bytes, filename: str, user: str | None = None, jam: str | None = None, **extra) -> dict:
    """Register a song by its content; reuse its stems if it was imported before. With a jam's
    code, the song goes on that jam's list instead of the person's own."""
    media.check_size(len(body))
    tid = hashlib.sha1(body).hexdigest()[:12]
    with _import_lock:
        _check_pending_delete(tid)
        if jam:
            _jam_add(jam, tid, user, from_library=False)
        else:
            _add_to(user, tid)
        if _meta_path(tid).exists():
            meta = _read_meta(tid)
            if extra.get("youtube_id"):
                extra["youtube_ids"] = list(dict.fromkeys([video for video in
                    [*meta.get("youtube_ids", [meta.get("youtube_id")]), extra["youtube_id"]] if video]))
            _update(tid, **extra)
            if _read_meta(tid)["status"] == "error":
                _advance(tid, "queued")
            storage.put(_meta_path(tid))
            return _read_meta(tid)
        folder = DATA / tid
        folder.mkdir(exist_ok=True)
        name = "original" + Path(filename).suffix.lower()
        (folder / name).write_bytes(body)
        storage.put(folder / name)
        _write_meta(tid, {"id": tid, "title": filename, "file": name, "url": f"/data/{tid}/{name}",
                          "status": "queued", **extra})
        _advance(tid, "queued")
        storage.put(_meta_path(tid))
        return _read_meta(tid)


stretch.prune(DATA)


@app.delete("/api/tracks/{tid}")
def delete_track(tid: str, request: Request):
    """Take a song off your list. Once nobody has it, its original goes to a trash (so it can be
    put back), and its analysis, stems and renders are deleted (rebuilt if it's ever added again)."""
    user = request.state.user
    with _import_lock:  # checked inside the lock, so a second quick press finds it gone
        if not _meta_path(tid).exists() or (user and tid not in _users[user]["songs"]):
            raise HTTPException(404)
        meta = _read_meta(tid)
        _cancel_downloads(user=user, videos=meta.get("youtube_ids", [meta.get("youtube_id")]), jam="")
        preparing = meta["status"] not in ("ready", "error")  # the worker is still writing to its folder
        if preparing and not user:  # sign-in off, the song would stay listed until it's ready
            raise HTTPException(409, "Still being prepared. Try again once it's ready.")
        if user:
            with _users_lock:
                _users[user]["songs"].remove(tid)
                _save_users()
            if not _unused(tid):
                return {"deleted": tid}
            _trash_when_done.add(tid)
        else:
            _trash(tid, meta)
    if user:
        _try_trash(tid)
    return {"deleted": tid}


def _unused(tid: str) -> bool:
    """No person's list and no jam has the song. Call with _import_lock held."""
    with _users_lock, _jams_lock:
        return not any(tid in u["songs"] for u in _users.values()) and \
            not any(s["id"] == tid for j in _jams.values() for s in j["songs"] + j.get("removed", []))


# Renders of one song run side by side (a set change can ask for a second curve while the first is still
# rendering); deleting a song waits until none are running and holds new ones off, so a render can't upload
# into a song that's being deleted. Per process, which holds with the one web container (cloud/web.py).
_renders: dict[str, int] = {}
_doomed: set[str] = set()
_renders_cv = threading.Condition()


@contextmanager
def _rendering(tid: str):
    with _renders_cv:
        _renders_cv.wait_for(lambda: tid not in _doomed)
        _renders[tid] = _renders.get(tid, 0) + 1
    try:
        yield
    finally:
        with _renders_cv:
            _renders[tid] -= 1
            if not _renders[tid]:
                del _renders[tid]
            _renders_cv.notify_all()


@contextmanager
def _deleting(tid: str):
    with _renders_cv:
        _doomed.add(tid)
        _renders_cv.wait_for(lambda: tid not in _renders)
    try:
        yield
    finally:
        with _renders_cv:
            _doomed.discard(tid)
            _renders_cv.notify_all()


def _trash(tid: str, meta: dict) -> None:
    """Delete a finished song for good. Call with _import_lock held."""
    with _deleting(tid):
        original = DATA / tid / meta["file"]
        storage.delete(tid, original)  # with the bucket: the original moves to its trash/ folder
        if not storage.ON and original.exists():  # without it: the Mac's Trash
            trash = Path.home() / ".Trash" / Path(meta["title"]).name
            if trash.exists():
                trash = trash.with_stem(f"{trash.stem} {time.strftime('%H.%M.%S')}")
            shutil.move(original, trash)
        if not storage.ON:
            shutil.rmtree(DATA / tid)


@app.post("/api/tracks")
async def add_track(file: UploadFile, request: Request):
    """Songs dropped on the page."""
    body = await file.read(media.MAX_BYTES + 1)
    media.check_size(len(body))
    return await run_in_threadpool(_import_upload, body, Path(file.filename or "song.mp3").name, request.state.user)


def _import_upload(body: bytes, filename: str, user: str | None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "audio"
        path.write_bytes(body)
        media.validate_file(path)
    return _import(body, filename, user)


@app.get("/api/tracks")
def list_tracks(request: Request):
    tracks = []
    for p in _mine(request.state.user):
        try:
            tracks.append(json.loads(p.read_text()))
        except FileNotFoundError:  # deleted while the list was read
            pass
    return JSONResponse(tracks, headers={"X-Mydj-User": request.state.user or ""})


# ---------- YouTube ----------
downloads: dict[tuple[str | None, str, str], dict] = {}  # (person, video id, jam or "") -> progress
_downloads_lock = threading.Lock()
_downloader = ThreadPoolExecutor(6)  # a pasted playlist would otherwise start dozens of yt-dlp + ffmpeg at once
DOWNLOAD_HISTORY = 15 * 60
DOWNLOADS = DATA / "downloads.json"
storage.ensure(DOWNLOADS)
_pending_downloads = json.loads(DOWNLOADS.read_text()) if DOWNLOADS.exists() else {}


def _queue_download(user: str | None, req: "DownloadRequest") -> dict:
    at = (user, req.id, req.jam)
    with _downloads_lock:
        if downloads.get(at, {}).get("status") in ("queued", "finding", "downloading", "saving"):
            return downloads[at]
        _pending_downloads[json.dumps(at)] = {"user": user, "id": req.id, "title": req.title, "jam": req.jam}
        _save_state(DOWNLOADS, _pending_downloads)
        state = downloads[at] = {"id": req.id, "title": req.title, "status": "queued", "progress": 0.0,
                                 "jam": req.jam, "timeline": [["asked", round(time.time(), 1)]]}
    _wake("analyse", "split_and_finish")
    _downloader.submit(_download, *at, state)
    return state


def _retire_download(at: tuple, state: dict) -> None:
    with _downloads_lock:
        if downloads.get(at) is not state:
            return
        key = json.dumps(at)
        if key in _pending_downloads:
            del _pending_downloads[key]
            _save_state(DOWNLOADS, _pending_downloads)
        now = time.time()
        if now - state.setdefault("finished_at", now) >= DOWNLOAD_HISTORY:
            del downloads[at]


def _cancel_downloads(*, user: str | None = None, videos: list, jam: str) -> None:
    if not any(videos):
        return
    with _downloads_lock:
        keys = [key for key, job in _pending_downloads.items()
                if job["id"] in videos and job["jam"] == jam and (jam or job["user"] == user)]
        for key in keys:
            del _pending_downloads[key]
        if keys:
            _save_state(DOWNLOADS, _pending_downloads)
            for key in keys:
                state = downloads.get(tuple(json.loads(key)))
                if state:
                    state.update(status="error", error="Download cancelled.", cancelled=True)


def _resume_downloads() -> None:
    for key, job in list(_pending_downloads.items()):
        user, jam = job["user"], job["jam"]
        valid_user = user is None and not KEY or user in _users
        destination = _jams.get(jam)
        valid_jam = not jam or (destination and time.time() - destination["last_added"] <= JAM_IDLE
                               and user in [destination["host"], *destination["guests"]])
        if not valid_user or not valid_jam:
            with _downloads_lock:
                _pending_downloads.pop(key, None)
                _save_state(DOWNLOADS, _pending_downloads)
            continue
        _queue_download(user, DownloadRequest(**job))


def _from_video(vid: str) -> dict | None:
    """A song already downloaded from this YouTube video (by anyone), unless it failed."""
    for p in DATA.glob("*/meta.json"):
        meta = json.loads(p.read_text())
        if vid in meta.get("youtube_ids", [meta.get("youtube_id")]) and meta["status"] != "error":
            _check_pending_delete(meta["id"])
            return meta
    return None


def _download(user: str | None, vid: str, jam: str = "", state: dict | None = None) -> None:
    state = state if state is not None else downloads[(user, vid, jam)]
    if downloads.get((user, vid, jam)) is not state:
        return
    try:
        _download_song(user, vid, jam, state)
    finally:
        if state.get("cancelled"):
            state.update(status="error", error="Download cancelled.")
        if state["status"] in ("done", "error"):
            try:
                _retire_download((user, vid, jam), state)
            except Exception as error:
                print(f"Download completion could not be saved; cleanup will retry: {error}", flush=True)


def _download_song(user: str | None, vid: str, jam: str, state: dict) -> None:
    def mark(step):
        state["timeline"].append([step, round(time.time(), 1)])
    mark("started")  # after "asked": the wait for a free download slot
    try:
        with _import_lock:  # the lock a delete takes too, so the song can't vanish between the check and the add
            if state.get("cancelled"):
                return
            if jam:
                live = _live_jam(jam)
                if not live or user not in [live["host"], *live["guests"]]:
                    raise ValueError("This jam has ended.")
            known = _from_video(vid)
            if known:  # someone already has it: no second download, and its stems and analysis are reused
                if jam:
                    _jam_add(jam, known["id"], user, from_library=False)
                else:
                    _add_to(user, known["id"])
                state.update(status="done", progress=1.0, track_id=known["id"], file=known["title"])
                return
    except Exception as e:  # e.g. the jam ended meanwhile
        state.update(status="error", error=f"{type(e).__name__}: {e}"[:300])
        return
    state.update(status="finding")  # finding the video's streams takes most of the wait
    mark("finding")
    found = _lookups.submit(genre.find, None, state["title"])  # while the audio downloads
    try:
        with tempfile.TemporaryDirectory() as tmp:
            def progress(fraction):
                if state["status"] != "downloading":
                    mark("downloading")
                state.update(status="downloading", progress=round(fraction, 3))
            path = youtube.download(vid, Path(tmp), progress)
            state.update(status="saving", progress=1.0)
            mark("saving")
            # Label uploads are titled without the artist; the saved file name has it.
            genre_lookup = found.result() or genre.find(str(path), path.name)
            with _import_lock:
                if state.get("cancelled"):
                    return
                meta = _import(path.read_bytes(), path.name, user, jam, youtube_id=vid, genre_lookup=genre_lookup,
                               source_url=f"https://www.youtube.com/watch?v={vid}", download_timeline=state["timeline"])
            state.update(status="done", track_id=meta["id"], file=path.name)
    except Exception as e:  # shown next to the search result
        state.update(status="error", error=f"{type(e).__name__}: {e}"[:300])


@app.get("/api/youtube/search")
def youtube_search(q: str, response: Response, request: Request, jam: str = ""):
    """`in_library` means already on your list, or with a jam's code, already in that jam."""
    songs = ([_meta_path(s["id"]) for s in _member(jam, request)["songs"]] if jam
             else _mine(request.state.user))
    have = set()
    for path in songs:
        try:
            meta = json.loads(path.read_text())
            have.update(meta.get("youtube_ids", [meta.get("youtube_id")]))
        except FileNotFoundError:
            pass
    service = next((m for m in (spotify, applemusic) if m.playlist_id(q)), None)
    if service:
        try:
            results, note = service.import_playlist(q)
        except ValueError as e:
            print(f"playlist import failed: {e.__cause__!r}", flush=True)  # the page only says "may be private"
            raise HTTPException(400, str(e))
        response.headers["X-Import-Note"] = json.dumps(note)  # ASCII-escaped, so header-safe
    else:
        try:
            results = youtube.search(q)
        except ValueError as e:
            raise HTTPException(400, str(e))
    for r in results:
        r["in_library"] = r["id"] in have
    return results


class DownloadRequest(BaseModel):
    id: str = Field(pattern=r"^[\w-]{11}$")  # a YouTube video id, never a URL or "id&list=..." (a whole playlist)
    title: str = ""
    jam: str = ""  # a jam's code: the song goes to that jam, not to your list


@app.post("/api/youtube/download")
def youtube_download(req: DownloadRequest, request: Request):
    if req.jam:
        _member(req.jam, request)
    try:
        return _queue_download(request.state.user, req)
    except Exception as error:
        raise HTTPException(503, "Couldn't save the download request. Please retry.") from error


@app.get("/api/youtube/downloads")
def youtube_downloads(request: Request, jam: str = ""):
    members = ({s["id"] for s in _jams.get(jam, {}).get("songs", [])} if jam
               else {p.parent.name for p in _mine(request.state.user)})
    return [s for (user, _, destination), s in list(downloads.items())
            if user == request.state.user and destination == jam
            and (s["status"] != "done" or s.get("track_id") in members)]


# ---------- jams ----------
def _jam_add(code: str, tid: str, by: str | None, from_library: bool) -> bool:
    """Add a song to a jam. False when it's already in, added by anyone: it keeps its first adder."""
    with _jams_lock:
        jam = _jams.get(code)
        if not jam:
            raise ValueError("This jam has ended.")
        if any(s["id"] == tid for s in jam["songs"]):
            return False
        jam["removed"] = [s for s in jam.get("removed", []) if s["id"] != tid]  # added again after being taken out
        jam["songs"].append({"id": tid, "by": by, "added": time.time(), "from_library": from_library})
        jam["last_added"] = time.time()
        _save_jams()
        return True


def _trash_if_unused(tid: str) -> None:
    with _import_lock:
        if not _meta_path(tid).exists():
            _trash_when_done.discard(tid)
            return
        meta = _read_meta(tid)
        if meta["status"] not in ("ready", "error"):  # a worker still writes to its folder; tried after each stage
            return
        if _unused(tid):
            _trash(tid, meta)
        _trash_when_done.discard(tid)


def _try_trash(tid: str) -> None:
    try:
        _trash_if_unused(tid)
    except Exception as e:
        print(f"Cleanup of {tid} failed; will retry: {type(e).__name__}: {e}", flush=True)


def _cleanup_pending() -> None:
    with _import_lock:
        pending = list(_trash_when_done)
    for tid in pending:
        _try_trash(tid)


def _cleanup_worker() -> None:
    while True:
        time.sleep(5)
        _cleanup_pending()
        for at, state in list(downloads.items()):
            if state["status"] in ("done", "error"):
                try:
                    _retire_download(at, state)
                except Exception as error:
                    print(f"Download cleanup will retry: {error}", flush=True)


def _end_jam(code: str, *, if_idle: bool = False) -> None:
    with _jams_lock:
        jam = _jams.get(code)
        if if_idle and jam and time.time() - jam["last_added"] <= JAM_IDLE:
            return
        jam = _jams.pop(code, None)
        if jam:
            try:
                _save_jams()
            except Exception:
                _jams[code] = jam
                _save_jams()
                raise
    tids = {s["id"] for s in jam["songs"] + jam.get("removed", [])} if jam else set()
    with _import_lock:
        _trash_when_done.update(tids)
    for tid in tids:
        _try_trash(tid)


def _live_jam(code: str) -> dict | None:
    jam = _jams.get(code)
    if jam and time.time() - jam["last_added"] > JAM_IDLE:
        _end_jam(code, if_idle=True)
        return _jams.get(code)
    return jam


def _signed_in_user(request: Request) -> str:
    if not request.state.user:  # sign-in off: there's nobody to be a host or a guest
        raise HTTPException(403, "Jams need sign-in.")
    return request.state.user


def _member(code: str, request: Request) -> dict:
    user = _signed_in_user(request)
    jam = _live_jam(code)
    if not jam:
        raise HTTPException(404, "This jam has ended.")
    if user != jam["host"] and user not in jam["guests"]:
        raise HTTPException(403, "Open the jam's link to join it.")
    return jam


def _hosted(code: str, request: Request) -> dict:
    jam = _member(code, request)
    if request.state.user != jam["host"]:
        raise HTTPException(403, "Only the host can do that.")
    return jam


def _title(meta: dict) -> str:
    return re.sub(r"\s*\[[\w-]{8,}\]", "", Path(meta["title"]).stem)  # without the YouTube id


@app.post("/api/jams")
def start_jam(request: Request):
    """Start a jam, or return the one you already host."""
    user = _signed_in_user(request)
    for code in [c for c, j in list(_jams.items()) if j["host"] == user]:
        _live_jam(code)  # one left idle too long ends first
    with _jams_lock:
        jam = next((j for j in _jams.values() if j["host"] == user), None)
        if not jam:
            code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
            while code in _jams:
                code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
            jam = _jams[code] = {"code": code, "host": user, "started": time.time(), "last_added": time.time(),
                                 "guests": [], "songs": [], "now": None}
            _save_jams()
    return jam


@app.get("/api/jams/mine")
def my_jam(request: Request, response: Response):
    """The jam you host, with its songs as full tracks so your page can plan and play them; null if none."""
    user = _signed_in_user(request)
    response.headers["X-Mydj-User"] = user
    code = next((c for c, j in list(_jams.items()) if j["host"] == user), None)
    jam = code and _live_jam(code)
    if not jam:
        return None
    ids = dict.fromkeys(s["id"] for s in jam["songs"])
    return {**jam, "tracks": [_read_meta(t) for t in ids if _meta_path(t).exists()]}


@app.delete("/api/jams/{code}")
def end_jam(code: str, request: Request):
    _hosted(code, request)
    _end_jam(code)
    return {"ended": code}


@app.get("/api/jams/{code}/exists")
def jam_exists(code: str, request: Request):
    """For joining by typing the code: whose jam it is, or 404 when no such jam is running."""
    _signed_in_user(request)
    jam = _live_jam(code.lower())
    if not jam:
        raise HTTPException(404, "No jam with that code is running.")
    return {"host": jam["host"]}


@app.get("/api/jams/{code}")
def jam_state(code: str, request: Request, response: Response):
    """What a guest sees: whose jam, what's playing, every song in it with who added it (the same jam
    the host sees), and their own downloads still on the way."""
    jam, user = _member(code, request), request.state.user
    response.headers["X-Mydj-User"] = user
    metas = {s["id"]: _read_meta(s["id"]) for s in jam["songs"] if _meta_path(s["id"]).exists()}
    return {"code": code, "host": jam["host"], "in_jam": [s["id"] for s in jam["songs"]],
            "youtube_ids": [video for meta in metas.values()
                            for video in meta.get("youtube_ids", [meta.get("youtube_id")]) if video],
            "now": _title(metas[jam["now"]]) if jam["now"] in metas else None,
            "songs": [{"id": s["id"], "title": _title(metas[s["id"]]), "status": metas[s["id"]]["status"],
                       "by": s["by"], "mine": s["by"] == user, "from_library": s["from_library"]}
                      for s in jam["songs"] if s["id"] in metas],
            "downloading": [d for (u, _, _), d in list(downloads.items())
                            if u == user and d.get("jam") == code and d["status"] != "done"]}


class JamSong(BaseModel):
    id: str  # a song on your own list


@app.post("/api/jams/{code}/songs")
def add_to_jam(code: str, req: JamSong, request: Request):
    """Add a song from your own list; it stays on your list after the jam. YouTube songs come
    in through /api/youtube/download with the jam's code."""
    _member(code, request)
    with _import_lock:  # checked inside, so neither a delete nor an ending jam's cleanup can slip in before the add
        if req.id not in _users[request.state.user]["songs"] or not _meta_path(req.id).exists():
            raise HTTPException(404)
        try:
            new = _jam_add(code, req.id, request.state.user, from_library=True)
        except ValueError as e:
            raise HTTPException(404, str(e))
    return {"added": req.id, "already": not new}


@app.delete("/api/jams/{code}/songs/{tid}")
def take_out_of_jam(code: str, tid: str, request: Request):
    """The host takes a song out of the jam, for everyone. It's kept aside until the jam ends, so Undo
    can put it back (and its files stay, even if nobody else has the song)."""
    _hosted(code, request)
    with _import_lock, _jams_lock:
        jam = _jams.get(code)
        if not jam:  # ended since the check above
            raise HTTPException(404, "This jam has ended.")
        out = [s for s in jam["songs"] if s["id"] == tid]
        if not out:
            raise HTTPException(404)
        meta = _read_meta(tid)
        _cancel_downloads(videos=meta.get("youtube_ids", [meta.get("youtube_id")]), jam=code)
        jam["songs"] = [s for s in jam["songs"] if s["id"] != tid]
        jam["removed"] = jam.get("removed", []) + out
        _save_jams()
    return {"removed": tid}


@app.post("/api/jams/{code}/songs/{tid}/back")
def put_back_in_jam(code: str, tid: str, request: Request):
    """Undo for taking a song out: it's back, still credited to whoever added it."""
    _hosted(code, request)
    with _jams_lock:
        jam = _jams.get(code)
        if not jam:  # ended since the check above
            raise HTTPException(404, "This jam has ended.")
        back = [s for s in jam.get("removed", []) if s["id"] == tid]
        if not back:
            raise HTTPException(404)
        jam["removed"] = [s for s in jam["removed"] if s["id"] != tid]
        jam["songs"] = sorted(jam["songs"] + back, key=lambda s: s["added"])  # back where it was, by when it was added
        _save_jams()
    return {"back": tid}


class NowPlaying(BaseModel):
    id: str | None


@app.post("/api/jams/{code}/now")
def jam_now(code: str, req: NowPlaying, request: Request):
    """The host's page reports the song playing, for the guests' pages."""
    _hosted(code, request)
    with _jams_lock:
        if code in _jams:
            _jams[code]["now"] = req.id
            _save_jams()
    return {"now": req.id}


@app.get("/api/jams/{code}/qr.svg")
def jam_qr(code: str, base: str, request: Request):
    """The jam's link as a QR code, drawn here so no outside site sees it. `base` is the page's own
    address: behind the Cloudflare Worker, this app only sees Modal's."""
    _hosted(code, request)
    if not re.fullmatch(r"https?://[A-Za-z0-9.:\[\]-]+", base):
        raise HTTPException(400)
    buf = io.BytesIO()
    segno.make(f"{base}/jam/{code}", error="m").save(buf, kind="svg", scale=8, border=2)
    return Response(buf.getvalue(), media_type="image/svg+xml")


@app.post("/api/jams/{code}/join")
def join_jam(code: str, request: Request):
    user = _signed_in_user(request)
    with _jams_lock:
        jam = _jams.get(code)
        if not jam:
            raise HTTPException(404, "This jam has ended.")
        if user != jam["host"] and user not in jam["guests"]:
            jam["guests"].append(user)
            _save_jams()
    return {"joined": code}


@app.get("/jam/{code}")
def jam_page(code: str, request: Request):
    """Opening a jam's link joins it."""
    user, jam = request.state.user, _live_jam(code)
    if user and jam and user != jam["host"] and user not in jam["guests"]:
        with _jams_lock:
            if code in _jams:
                _jams[code]["guests"].append(user)
                _save_jams()
    return _page("jam.html")


class StemOrder(BaseModel):
    ids: list[str]


@app.post("/api/stem-order")
def stem_order(req: StemOrder):
    """The page's planned order of songs still waiting for stems; the GPU takes them in this order."""
    global _stem_order
    with _stems_cv:
        _stem_order = req.ids
    return {"ok": True}


class GenreRequest(BaseModel):
    genre: str  # one of genre.GENRES


@app.post("/api/tracks/{tid}/genre")
def set_genre(tid: str, req: GenreRequest, request: Request):
    """Your correction of the genre guess; kept across re-analysis. Songs are shared, so only for one on your list."""
    if not _meta_path(tid).exists() or req.genre not in genre.GENRES:
        raise HTTPException(400)
    if request.state.user and tid not in _users[request.state.user]["songs"]:
        raise HTTPException(404)
    _update(tid, genre=req.genre)
    return _read_meta(tid)


@app.post("/api/reanalyse")
def reanalyse_all(request: Request):
    """Re-run analysis on every one of your songs, keeping the stems already made."""
    with _import_lock:
        ids = [p.parent.name for p in _mine(request.state.user)]
        queued = sum(_advance(tid, "queued") for tid in ids)
    return {"queued": queued}


class RenderRequest(BaseModel):
    start: float
    end: float
    curve: list[tuple[float, float]] = Field(min_length=1, max_length=16)


def _track_access(request: Request) -> None:
    if not KEY:
        return
    user = request.state.user
    tid = request.path_params.get("tid") or request.path_params["path"].split("/", 1)[0]
    with _users_lock:
        if tid in _users.get(user, {}).get("songs", []):
            return
    with _jams_lock:
        if any(time.time() - jam["last_added"] <= JAM_IDLE
               and (user == jam["host"] or user in jam["guests"])
               and any(song["id"] == tid for song in jam["songs"] + jam.get("removed", []))
               for jam in _jams.values()):
            return
    raise HTTPException(404)


@app.post("/api/tracks/{tid}/render", dependencies=[Depends(_track_access)])
def render(tid: str, req: RenderRequest):
    """Key-locked stems for part of a song along a tempo curve (for tempo rides)."""
    if not _meta_path(tid).exists():
        raise HTTPException(404)
    with _rendering(tid):
        if not _meta_path(tid).exists() or _read_meta(tid)["status"] != "ready":
            raise HTTPException(404)
        meta = _read_meta(tid)
        if not all(math.isfinite(v) for v in (req.start, req.end, *(v for pair in req.curve for v in pair))):
            raise HTTPException(400, "Render times and rates must be finite.")
        end = min(req.end, meta["stem_seconds"], 270.0)
        if not 0 <= req.start < end or any(t < 0 or not 0.5 <= rate <= 2 for t, rate in req.curve) or any(
                b[0] <= a[0] for a, b in zip(req.curve, req.curve[1:])):
            raise HTTPException(400, "Invalid render interval or tempo curve.")
        t0 = time.time()
        result = (_cloud("render").remote(tid, req.start, end, req.curve) if REMOTE
                  else stretch.render(DATA / tid, f"/data/{tid}", req.start, end, req.curve))
        result["render_time"] = round(time.time() - t0, 1)
        return result


@app.get("/api/tracks/{tid}/slice", dependencies=[Depends(_track_access)])
def stem_slice(tid: str, stem: str, start: float, end: float):
    """A few seconds of original stems, mixed, as WAV (the beat bridge's drums, plus
    the bass for hip-hop's 808), so the page doesn't decode whole 4.5-minute stems.
    `stem` is one name or several joined by commas."""
    stems = stem.split(",")
    if (len(stems) > len(stretch.STEMS) or len(stems) != len(set(stems))
            or any(s not in stretch.STEMS for s in stems) or not 0 <= start < end <= start + 30):
        raise HTTPException(404)
    if any(not storage.ensure(DATA / tid / f"{s}.flac").exists() for s in stems):
        raise HTTPException(404)
    reads = [sf.read(DATA / tid / f"{s}.flac", dtype="float32", start=int(start * SR), stop=int(end * SR)) for s in stems]
    audio, sr = sum(r[0] for r in reads), reads[0][1]
    buf = io.BytesIO()
    sf.write(buf, audio, sr, format="WAV", subtype="PCM_16")
    return Response(buf.getvalue(), media_type="audio/wav")


@app.get("/api/tracks/{tid}/listen", dependencies=[Depends(_track_access)])
def listen(tid: str):
    """A song's original as FLAC, for a browser that can't decode its own format (an iPhone and .opus),
    so it can play while it's still being prepared. Decoded losslessly: it sounds the same."""
    if not _meta_path(tid).exists():
        raise HTTPException(404)
    src = storage.ensure(DATA / tid / _read_meta(tid)["file"])
    if not src.is_file():
        raise HTTPException(404)
    media.validate_file(src)
    with tempfile.TemporaryDirectory() as tmp:
        flac = Path(tmp) / "listen.flac"
        # A seekable file lets ffmpeg finish the duration header, unlike piped FLAC.
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-t", str(media.MAX_SECONDS + 1),
                        "-ac", "2", "-ar", str(SR), str(flac)], capture_output=True, check=True)
        media.check_duration(sf.info(flac).duration)
        return Response(flac.read_bytes(), media_type="audio/flac")


@app.get("/api/tracks/{tid}/peaks", dependencies=[Depends(_track_access)])
def peaks(tid: str):
    """How loud a song is along its length: 120 values from 0 to 1, for the Mix screen's waveform.
    Read from the original once (about a second), then kept beside it as peaks.json."""
    if not _meta_path(tid).exists():
        raise HTTPException(404)
    with _rendering(tid):  # a delete waits for this, so it can't write into a song being deleted
        if not _meta_path(tid).exists():
            raise HTTPException(404)
        cached = storage.ensure(DATA / tid / "peaks.json")
        if cached.is_file():
            return json.loads(cached.read_text())
        src = storage.ensure(DATA / tid / _read_meta(tid)["file"])
        if not src.is_file():
            raise HTTPException(404)
        media.validate_file(src)
        import numpy as np
        rate, n = 4000, 120
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-t", str(media.MAX_SECONDS + 1), "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
        media.check_duration(len(raw) / (4 * rate))
        audio = np.frombuffer(raw, dtype=np.float32)
        windows = np.array_split(audio, n) if len(audio) >= n else [audio] * n
        rms = np.array([np.sqrt(np.mean(w ** 2)) if len(w) else 0.0 for w in windows])
        out = {"duration": round(len(audio) / rate, 2), "peaks": [round(float(v), 3) for v in rms / max(rms.max(), 1e-9)]}
        with tempfile.TemporaryDirectory(dir=cached.parent) as tmp:
            pending = Path(tmp) / "peaks.json"
            pending.write_text(json.dumps(out))
            pending.replace(cached)
        storage.put_later(cached)
    return out


@app.get("/data/{path:path}", dependencies=[Depends(_track_access)])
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


def _admin(request: Request) -> bool:
    return not KEY or request.state.user in ADMINS  # sign-in off (local): it's your own machine


@app.get("/api/me")
def me(request: Request):
    return {"name": request.state.user, "admin": _admin(request)}


@app.post("/api/wake")
def wake_web():
    return {"ok": True}


@app.post("/api/library/start")
def start_library(request: Request):
    _wake("render")
    return {"ok": True}


@app.get("/login")
def login_page():
    return FileResponse(WEB / "login.html")


# Script addresses carry a fingerprint of the scripts, so a browser can never pair a new page with an
# old saved script (a host once got the new page with the old mix.js, which ignored the jam).
_SCRIPTS = hashlib.sha1(b"".join(p.read_bytes() for p in sorted(WEB.glob("*.js")))).hexdigest()[:10]


def _page(name: str) -> Response:
    html = (WEB / name).read_text().replace('.js"></script>', f'.js?v={_SCRIPTS}"></script>')
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


app.mount("/web", StaticFiles(directory=WEB), name="web")


@app.get("/")
def index():
    return _page("index.html")


@app.get("/bench")
def bench(request: Request):
    """The test bench: every technical detail, for working on the mixer."""
    if not _admin(request):
        raise HTTPException(404)
    return _page("bench.html")


_resume_downloads()
threading.Thread(target=_cleanup_worker, daemon=True).start()
