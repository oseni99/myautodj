"""YouTube search and audio download (yt-dlp) for the music library.

Downloads the best audio stream only (usually Opus ~135-160 kbps or M4A),
kept in its original format: no video, no MP3 re-encode.
"""
import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError
from ytmusicapi import YTMusic

import media

# yt-dlp needs a JavaScript runtime for YouTube; Node is already installed.
_BASE = {"quiet": True, "no_warnings": True, "noprogress": True}
if shutil.which("node"):
    _BASE["js_runtimes"] = {"node": {"path": shutil.which("node")}}

_BAD = [  # (pattern in title, score, label)
    (r"sped ?up|speed ?up|slowed|nightcore|reverb|8d audio", -60, "sped up / slowed"),
    (r"karaoke|instrumental", -40, "instrumental"),
    (r"\bcover\b", -35, "cover"),
    (r"lyric", -25, "lyric video"),
    (r"\blive\b|performance|concert", -20, "live"),
    (r"visuali[sz]er", -5, "visualizer"),
]


def _rank(entry: dict, query: str) -> tuple[int, list[str]]:
    title = (entry.get("title") or "").lower()
    desc = (entry.get("description") or "").lower()
    score, labels = 0, []
    if desc.startswith("provided to youtube by"):
        score, labels = score + 50, labels + ["official audio (label upload)"]
    elif "official audio" in title:
        score, labels = score + 35, labels + ["official audio"]
    elif re.search(r"official (music )?video", title):
        score, labels = score + 10, labels + ["music video: may have an intro or skit"]
    for pattern, points, label in _BAD:
        if re.search(pattern, title) and not re.search(pattern, query.lower()):
            score, labels = score + points, labels + [label]
    if "remix" in title and "remix" not in query.lower():
        score, labels = score - 10, labels + ["remix"]
    duration = entry.get("duration") or 0
    if duration and not 90 <= duration <= 600:
        score, labels = score - 30, labels + ["unusual length"]
    return score, labels


def search(query: str, limit: int = 10) -> list[dict]:
    """Ranked search results, or every song of a pasted playlist/video link in its own order."""
    query = query.strip()
    link = query.lower().startswith("http")
    target = f"ytsearch{limit}:{query}"
    if link:
        message = "Paste a YouTube video or playlist link, or search by artist and song."
        url = urlsplit(query)
        if url.scheme not in ("http", "https") or url.netloc.lower() not in (
                "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
            raise ValueError(message)
        params = parse_qs(url.query)
        video = ""
        if url.netloc.lower() == "youtu.be":
            video = url.path.removeprefix("/")
        elif url.path == "/watch":
            video = params.get("v", [""])[0]
        elif re.fullmatch(r"/(?:shorts|embed|live)/[^/]+", url.path):
            video = url.path.split("/")[-1]
        playlist = params.get("list", [""])[0]
        if playlist and (url.path in ("/watch", "/playlist") or url.netloc.lower() == "youtu.be") and re.fullmatch(r"[A-Za-z0-9_-]+", playlist):
            target = f"https://www.youtube.com/playlist?list={playlist}"
        elif re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
            target = f"https://www.youtube.com/watch?v={video}"
        else:
            raise ValueError(message)
    opts = {**_BASE, "skip_download": True, "extract_flat": "in_playlist", "playlistend": 200}
    songs = None if link else _pool.submit(_songs, query, min(limit, 6))  # alongside the video search
    results = []
    video_error = None
    try:
        with YoutubeDL(opts) as y:
            info = y.extract_info(target, download=False)
        for i, e in enumerate(info.get("entries") or ([info] if link else [])):
            if not e.get("id"):
                continue
            score, labels = _rank(e, query)
            results.append({
                "id": e["id"], "title": e.get("title"), "channel": e.get("channel"),
                "duration": e.get("duration"), "views": e.get("view_count"),
                "url": f"https://www.youtube.com/watch?v={e['id']}",
                "labels": labels, "score": score - i,  # YouTube's own order breaks ties
            })
    except Exception as e:
        if link:
            raise
        video_error = e
        results = []
        print(f"YouTube video search failed: {e!r}", flush=True)
    if link:
        return results
    try:
        found = songs.result()
    except Exception as e:
        if video_error is not None:
            raise e from video_error
        print(f"YouTube Music search failed, videos only: {e!r}", flush=True)
        found = []
    have = {r["id"] for r in found}
    return sorted(found + [r for r in results if r["id"] not in have], key=lambda r: -r["score"])[:limit]


_pool = ThreadPoolExecutor(4)


def _songs(query: str, limit: int) -> list[dict]:
    """YouTube Music's song results: the label's own recordings, without the lyric videos,
    reuploads and video cuts a YouTube search brings. Its top songs rank above videos. Its later
    ones, and any whose title has none of the searched words besides the artist's name (often
    just other songs by the artist), give way to videos, for what YouTube Music lacks (freestyles,
    new uploads)."""
    found = YTMusic().search(query, filter="songs", limit=limit)[:limit]
    words = lambda text: set(re.findall(r"\w+", (text or "").lower()))
    results = []
    for i, s in enumerate(f for f in found if f.get("videoId")):
        entry = {"id": s["videoId"], "title": s.get("title"), "duration": s.get("duration_seconds"),
                 "channel": ", ".join(a["name"] for a in s.get("artists") or [])}
        score, labels = _rank(entry, query)
        wanted = words(query) - words(entry["channel"])
        if wanted and not wanted & words(entry["title"]):
            score -= 60
        results.append({**entry, "views": None, "url": f"https://www.youtube.com/watch?v={entry['id']}",
                        "labels": ["official audio (YouTube Music)"] + labels, "score": score + 60 - 15 * i})
    return results


def _clean(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "", s).strip()


def _filename(info: dict) -> str:
    """'Artist - Title', from the label's metadata when YouTube has it."""
    title = info.get("track") or info.get("title") or info["id"]
    if " - " in title and not info.get("track"):
        return _clean(title)  # already "Artist - Title (Official ...)"
    artist = info.get("artist") or re.sub(r"\s*(- Topic|VEVO)$", "", info.get("channel") or "")
    return _clean(f"{artist} - {title}" if artist else title)


def download(video_id: str, folder: Path, progress) -> Path:
    """Download the best audio of a video into `folder`. `progress(fraction)` is called as it goes."""
    ready_file = os.environ.get("YTDLP_PROXY_READY_FILE")
    if os.environ.get("YTDLP_PROXY") and ready_file:
        deadline = time.monotonic() + 65  # The entrypoint gives Tailscale 60 seconds to connect.
        while not Path(ready_file).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("The home download connection is unavailable. Please try again in a minute.")
            time.sleep(1)

    def hook(d):
        media.check_size(d.get("downloaded_bytes") or 0)
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                progress(min(d.get("downloaded_bytes", 0) / total, 1.0))
            elif d.get("fragment_count"):  # YouTube often streams in chunks with no total size
                progress(min((d.get("fragment_index") or 0) / d["fragment_count"], 1.0))

    def supported(info, *, incomplete=False):
        if info.get("is_live"):
            raise media.MediaError("Live streams cannot be imported. Choose a song under 10 minutes.")
        if info.get("duration") is not None:
            media.check_duration(info["duration"])
        media.check_size(info.get("filesize") or info.get("filesize_approx") or 0)

    with tempfile.TemporaryDirectory() as tmp:
        opts = {**_BASE, "match_filter": supported, "max_filesize": media.MAX_BYTES,
                "format": "bestaudio/best",
                # In the cloud, downloads go out through the home network; YouTube blocks cloud addresses.
                **({"proxy": os.environ["YTDLP_PROXY"]} if os.environ.get("YTDLP_PROXY") else {}),
                "outtmpl": str(Path(tmp) / "%(id)s.%(ext)s"),
                "progress_hooks": [hook],
                "postprocessors": [
                    # 'best' copies the audio out of the WebM/MP4 without re-encoding
                    {"key": "FFmpegExtractAudio", "preferredcodec": "best"},
                    {"key": "FFmpegMetadata", "add_metadata": True},
                ]}
        def fetch(clients=None):
            extra = {"extractor_args": {"youtube": {"player_client": clients}}} if clients else {}
            with YoutubeDL({**opts, **extra}) as y:
                return y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        try:
            # As YouTube's Vision Pro app: the same audio, without the ad yt-dlp's default TV app has
            # to wait out first (0 to 15 s; measured 2026-10-31, 8 of 8 songs had no wait this way).
            info = fetch(["visionos"])
        except DownloadError as e:
            if re.search(r"Video unavailable|Private video", str(e)):  # gone for every app
                raise
            print(f"visionos download failed, trying the default apps: {e}", flush=True)
            for f in Path(tmp).iterdir():  # a partial file must not pass for the song
                f.unlink()
            for attempt in (1, 2):
                try:
                    info = fetch()
                    break
                except DownloadError as e:  # a bot check is often a one-off, so try once more
                    if attempt == 2 or "not a bot" not in str(e):
                        raise
                    time.sleep(10)
        files = [f for f in Path(tmp).iterdir() if f.is_file()]
        if not files:
            raise RuntimeError("download produced no audio file")
        src = files[0]
        media.validate_file(src)
        dest = folder / f"{_filename(info)}{src.suffix}"
        if dest.exists():
            dest = folder / f"{dest.stem} [{video_id}]{src.suffix}"
        shutil.move(str(src), dest)
        return dest


def _match(song: dict, source: str) -> dict | None:
    artist = re.split(r",|&|\bfeat\.?\s", song["artists"])[0].strip()
    try:
        # "audio" brings the label's own upload ("Provided to YouTube by") above lyric videos and reuploads
        results = search(f"{artist} {song['title']} audio", limit=5)
    except Exception:  # one failed search skips that song, not the whole playlist
        return None
    if not results:
        return None
    for r in results:
        if r["duration"] and abs(r["duration"] - song["duration"]) <= 15:
            return r
    return {**results[0], "labels": results[0]["labels"] + [f"length differs from {source}"]}


def match_playlist(source: str, name: str, songs: list[dict], capped: bool) -> tuple[list[dict], dict]:
    """YouTube matches for another service's playlist ({title, artists, duration (s)} each), in
    playlist order with unmatched songs left out, plus a summary for the page."""
    with ThreadPoolExecutor(8) as pool:
        matches = list(pool.map(lambda song: _match(song, source), songs))
    found = list({m["id"]: m for m in matches if m}.values())  # a video once, at its first place
    return found, {"source": source, "playlist": name, "found": len(songs), "matched": len(found),
                   "skipped": sum(m is None for m in matches), "capped": capped}
