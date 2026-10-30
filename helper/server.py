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
import re
import secrets
import shutil
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import modal
import soundfile as sf
from fastapi import FastAPI, UploadFile, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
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
KEY = os.environ.get("MYDJ_KEY", "")  # when set, everyone signs in, and it signs their cookie
INVITE = os.environ.get("MYDJ_INVITE", "")  # needed to sign up; unset, sign-up is closed

app = FastAPI()

# ---------- people ----------
# users.json: {name: {"salt": hex, "hash": hex, "songs": [song id, ...]}}. A song is stored once
# and belongs to everyone whose list has its id.
USERS = DATA / "users.json"
_users_lock = threading.Lock()
storage.ensure(USERS)
_users: dict[str, dict] = json.loads(USERS.read_text()) if USERS.exists() else {}
OPEN = {"/login", "/api/login", "/api/signup", "/api/logout"}


def _save_users() -> None:
    tmp = USERS.with_suffix(".tmp")
    tmp.write_text(json.dumps(_users))
    tmp.replace(USERS)
    storage.put(USERS)  # now, not later: the container can stop before a queued upload goes


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def _sign(name: str) -> str:
    return hmac.new(KEY.encode(), name.encode(), hashlib.sha256).hexdigest()


def _cookie_user(request) -> str | None:
    name, _, sig = request.cookies.get("mydj_user", "").partition(".")
    return name if name in _users and hmac.compare_digest(sig.encode(), _sign(name).encode()) else None


@app.middleware("http")
async def _sign_in_check(request, call_next):
    """With MYDJ_KEY set, every request needs a signed-in cookie, except signing in itself."""
    request.state.user = None  # sign-in off (local mode): one shared library, as before
    if KEY:
        request.state.user = _cookie_user(request)
        if not request.state.user and request.url.path not in OPEN:
            if request.url.path == "/":
                return RedirectResponse("/login", 303)
            return PlainTextResponse("Not signed in", 401)
    response = await call_next(request)
    user = request.state.user
    if user and request.cookies.get("mydj_name") != user:
        # Readable by the page, which keeps each person's queued songs and ticks under their name.
        # It proves nothing: mydj_user decides who you are.
        response.set_cookie("mydj_name", user, max_age=365 * 86400, secure=True, samesite="lax")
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


# ---------- songs ----------
_import_lock = threading.Lock()  # two imports of the same song would both create its folder


def _add_to(user: str | None, tid: str) -> None:
    if user:
        with _users_lock:
            if tid not in _users[user]["songs"]:
                _users[user]["songs"].append(tid)
                _save_users()


def _mine(user: str | None) -> list[Path]:
    """The person's songs' meta.json files, oldest first; every song with sign-in off."""
    metas = sorted(DATA.glob("*/meta.json"), key=os.path.getmtime)
    if not user:
        return metas
    mine = set(_users[user]["songs"])  # a set, so each check is one lookup, not a scan of the list
    return [p for p in metas if p.parent.name in mine]


def _import(body: bytes, filename: str, user: str | None = None, **extra) -> dict:
    """Register a song by its content; reuse its stems if it was imported before."""
    tid = hashlib.sha1(body).hexdigest()[:12]
    with _import_lock:
        _add_to(user, tid)
        if _meta_path(tid).exists():
            _update(tid, **extra)
            if _read_meta(tid)["status"] == "error":
                _advance(tid, "queued")
            return _read_meta(tid)
        folder = DATA / tid
        folder.mkdir(exist_ok=True)
        name = "original" + Path(filename).suffix.lower()
        (folder / name).write_bytes(body)
        storage.put_later(folder / name)
        _write_meta(tid, {"id": tid, "title": filename, "file": name, "url": f"/data/{tid}/{name}",
                          "status": "queued", **extra})
        _advance(tid, "queued")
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
        if meta["status"] not in ("ready", "error"):  # the worker is still writing to its folder
            raise HTTPException(409, "Still being prepared. Try again once it's ready.")
        if user:
            with _users_lock:
                _users[user]["songs"].remove(tid)
                _save_users()
                if any(tid in u["songs"] for u in _users.values()):
                    return {"deleted": tid}
        original = DATA / tid / meta["file"]
        storage.delete(tid, original)  # with the bucket: the original moves to its trash/ folder
        if not storage.ON and original.exists():  # without it: the Mac's Trash
            trash = Path.home() / ".Trash" / Path(meta["title"]).name
            if trash.exists():
                trash = trash.with_stem(f"{trash.stem} {time.strftime('%H.%M.%S')}")
            shutil.move(original, trash)
        shutil.rmtree(DATA / tid)
    return {"deleted": tid}


@app.post("/api/tracks")
async def add_track(file: UploadFile, request: Request):
    """Songs dropped on the page."""
    return _import(await file.read(), Path(file.filename or "song.mp3").name, request.state.user)


@app.get("/api/tracks")
def list_tracks(request: Request):
    return [json.loads(p.read_text()) for p in _mine(request.state.user)]


# ---------- YouTube ----------
downloads: dict[tuple, dict] = {}  # (person, video id) -> progress shown on their page
_downloader = ThreadPoolExecutor(6)  # a pasted playlist would otherwise start dozens of yt-dlp + ffmpeg at once


def _download(user: str | None, vid: str) -> None:
    state = downloads[(user, vid)]
    state.update(status="finding")  # finding the video's streams takes most of the wait
    found = _lookups.submit(genre.find, None, state["title"])  # while the audio downloads
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = youtube.download(vid, Path(tmp), lambda f: state.update(status="downloading", progress=round(f, 3)))
            state.update(status="saving", progress=1.0)
            # Label uploads are titled without the artist; the saved file name has it.
            genre_lookup = found.result() or genre.find(str(path), path.name)
            meta = _import(path.read_bytes(), path.name, user, youtube_id=vid, genre_lookup=genre_lookup,
                           source_url=f"https://www.youtube.com/watch?v={vid}")
            state.update(status="done", track_id=meta["id"], file=path.name)
    except Exception as e:  # shown next to the search result
        state.update(status="error", error=f"{type(e).__name__}: {e}"[:300])


@app.get("/api/youtube/search")
def youtube_search(q: str, response: Response, request: Request):
    have = {json.loads(p.read_text()).get("youtube_id") for p in _mine(request.state.user)}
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
def youtube_download(req: DownloadRequest, request: Request):
    at = (request.state.user, req.id)
    if downloads.get(at, {}).get("status") in ("queued", "finding", "downloading", "saving"):
        return downloads[at]
    downloads[at] = {"id": req.id, "title": req.title, "status": "queued", "progress": 0.0}
    _downloader.submit(_download, *at)
    return downloads[at]


@app.get("/api/youtube/downloads")
def youtube_downloads(request: Request):
    return [s for (user, _), s in list(downloads.items()) if user == request.state.user]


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
def set_genre(tid: str, req: GenreRequest):
    """Your correction of the genre guess; kept across re-analysis."""
    if not _meta_path(tid).exists() or req.genre not in genre.GENRES:
        raise HTTPException(400)
    _update(tid, genre=req.genre)
    return _read_meta(tid)


@app.post("/api/reanalyse")
def reanalyse_all(request: Request):
    """Re-run analysis on every one of your songs, keeping the stems already made."""
    ids = [p.parent.name for p in _mine(request.state.user)]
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


class Account(BaseModel):
    name: str
    password: str
    invite: str = ""


def _signed_in(name: str) -> JSONResponse:
    response = JSONResponse({"name": name})
    response.set_cookie("mydj_user", f"{name}.{_sign(name)}", max_age=365 * 86400,
                        httponly=True, secure=True, samesite="lax")
    return response


@app.post("/api/signup")
def signup(req: Account):
    name = req.name.strip().lower()
    if not INVITE or not hmac.compare_digest(req.invite.encode(), INVITE.encode()):
        raise HTTPException(403, "That invite code isn't right.")
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", name):
        raise HTTPException(400, "Usernames are up to 32 letters, numbers, - or _.")
    if len(req.password) < 6:
        raise HTTPException(400, "Passwords need at least 6 characters.")
    salt = secrets.token_bytes(16)
    with _import_lock, _users_lock:  # the first account takes every song, so no import may slip in between
        if name in _users:
            raise HTTPException(409, "That username is taken.")
        first = not _users
        songs = [p.parent.name for p in sorted(DATA.glob("*/meta.json"), key=os.path.getmtime)] if first else []
        _users[name] = {"salt": salt.hex(), "hash": _hash(req.password, salt), "songs": songs}
        _save_users()
    return _signed_in(name)


@app.post("/api/login")
def login(req: Account):
    name = req.name.strip().lower()
    u = _users.get(name)
    if not u or not hmac.compare_digest(_hash(req.password, bytes.fromhex(u["salt"])), u["hash"]):
        raise HTTPException(401, "Wrong username or password.")
    return _signed_in(name)


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie("mydj_user", httponly=True, secure=True, samesite="lax")
    return response


@app.get("/api/me")
def me(request: Request):
    return {"name": request.state.user}


@app.get("/login")
def login_page():
    return FileResponse(WEB / "login.html")


app.mount("/web", StaticFiles(directory=WEB), name="web")


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")
