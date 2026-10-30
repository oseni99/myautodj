"""Public Spotify playlist links: read the song list and find each song on YouTube.

No sign-in or developer app: the playlist's embed page carries the song list.
"""
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import youtube

CAP = 100  # the embed page lists at most this many songs
_LINK = re.compile(r"^https?://open\.spotify\.com/(?:intl-\w+/)?(?:embed/)?playlist/([A-Za-z0-9]+)")
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
UNREADABLE = ("Couldn't read this Spotify playlist. It may be private: make it public in Spotify, "
              "or paste a YouTube Music version instead.")


def playlist_id(q: str) -> str | None:
    m = _LINK.match(q.strip())
    return m and m.group(1)


def playlist(pid: str) -> tuple[str, list[dict]]:
    """(playlist name, [{title, artists, duration (s)}]) from the embed page."""
    req = urllib.request.Request(f"https://open.spotify.com/embed/playlist/{pid}", headers={"User-Agent": _UA})
    try:
        page = urllib.request.urlopen(req, timeout=20).read().decode()
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S)
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
        tracks = entity["trackList"]
    except Exception as e:
        raise ValueError(UNREADABLE) from e
    if not tracks:
        raise ValueError(UNREADABLE)
    return entity.get("name") or entity.get("title") or "", [
        {"title": t["title"], "artists": t.get("subtitle") or "", "duration": (t.get("duration") or 0) / 1000}
        for t in tracks]


def _match(song: dict) -> dict | None:
    artist = song["artists"].split(",")[0].strip()
    try:
        # "audio" brings the label's own upload ("Provided to YouTube by") above lyric videos and reuploads
        results = youtube.search(f"{artist} {song['title']} audio", limit=5)
    except Exception:  # one failed search skips that song, not the whole playlist
        return None
    if not results:
        return None
    for r in results:
        if r["duration"] and abs(r["duration"] - song["duration"]) <= 15:
            return r
    return {**results[0], "labels": results[0]["labels"] + ["length differs from Spotify"]}


def import_playlist(q: str) -> tuple[list[dict], dict]:
    """YouTube matches in playlist order (unmatched songs left out), plus a summary for the page."""
    name, songs = playlist(playlist_id(q))
    with ThreadPoolExecutor(8) as pool:
        matches = list(pool.map(_match, songs))
    found = list({m["id"]: m for m in matches if m}.values())  # a video once, at its first place
    return found, {"playlist": name, "found": len(songs), "matched": len(found),
                   "skipped": len(songs) - len(found), "capped": len(songs) >= CAP}

