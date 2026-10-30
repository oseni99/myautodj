"""Public Apple Music playlist links: read the song list and find each song on YouTube.

No Apple developer account: the playlist's web page carries the whole song list.
"""
import json
import re
import urllib.request

import youtube

_LINK = re.compile(r"^https?://music\.apple\.com/[a-z]{2}/playlist/(?:[^/?#]+/)?(pl\.[A-Za-z0-9.-]+)")
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
UNREADABLE = ("Couldn't read this Apple Music playlist. It may be private: share it publicly in Apple Music, "
              "or paste a YouTube Music version instead.")


def playlist_id(q: str) -> str | None:
    m = _LINK.match(q.strip())
    return m and m.group(1)


def playlist(pid: str) -> tuple[str, list[dict], int]:
    """(playlist name, [{title, artists, duration (s)}], whether the page left songs out) from the playlist page."""
    req = urllib.request.Request(f"https://music.apple.com/us/playlist/{pid}", headers={"User-Agent": _UA})
    try:
        page = urllib.request.urlopen(req, timeout=20).read().decode()
        m = re.search(r'<script type="application/json" id="serialized-server-data">(.*?)</script>', page, re.S)
        sections = json.loads(m.group(1))["data"][0]["data"]["sections"]
        header = sections[0]["items"][0]
        tracks = next(s for s in sections if s.get("itemKind") == "trackLockup")["items"]
    except Exception as e:
        raise ValueError(UNREADABLE) from e
    if not tracks:
        raise ValueError(UNREADABLE)
    songs = [{"title": t["title"], "artists": t.get("artistName") or "", "duration": (t.get("duration") or 0) / 1000}
             for t in tracks]
    return header.get("title") or "", songs, (header.get("trackCount") or 0) > len(songs)


def import_playlist(q: str) -> tuple[list[dict], dict]:
    name, songs, capped = playlist(playlist_id(q))
    return youtube.match_playlist("Apple Music", name, songs, capped)
