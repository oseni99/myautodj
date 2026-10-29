"""Genre of a song: from its file tag, an online lookup, or (last) the audio.

The lookup asks Apple's public iTunes search for the song's artist and title.
It runs in the background while the song downloads or its stems are split.
"""
import json
import re
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

GENRES = ["afrobeats", "amapiano", "hiphop", "rnb", "dancehall", "house", "pop", "other"]

# Words in a tag or store genre, and the genre they mean. The first match wins, so order matters.
_WORDS = [
    (r"piano", "amapiano"),
    (r"afro|african|naija|highlife|alt[eé]|street", "afrobeats"),
    (r"hip.?hop|rap|trap|drill|grime", "hiphop"),
    (r"r&b|rnb|soul", "rnb"),
    (r"dancehall|reggae|soca", "dancehall"),
    (r"house|dance|electronic|edm|gqom|techno", "house"),
    (r"pop", "pop"),
]


def from_text(text: str) -> str | None:
    t = (text or "").lower()
    return next((g for pattern, g in _WORDS if re.search(pattern, t)), None)


def _tags(path: str) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=genre,artist,title",
                          "-of", "json", path], capture_output=True, text=True).stdout
    return {k.lower(): v for k, v in json.loads(out or "{}").get("format", {}).get("tags", {}).items()}


def file_tag(path: str) -> str:
    return _tags(path).get("genre", "")


def _clean(s: str) -> str:
    """Bare name for searching: no '(feat. …)', '(Official Video)', '[id]' or '| site.com'."""
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]|\|.*$", "", s)
    s = re.sub(r"\s(ft|feat)\.?\s.*$", "", s, flags=re.I)  # featured artists
    return re.sub(r"[_\s]+", " ", s).strip(" -")


def artist_title(path: str | None, filename: str) -> tuple[str, str] | None:
    """From the file's tags, else a 'Artist - Title' file name (or video title)."""
    tags = _tags(path) if path else {}
    if tags.get("artist") and tags.get("title"):
        return _clean(tags["artist"]), _clean(tags["title"].split(" - ")[-1])
    stem = Path(filename).stem
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
        return _clean(artist), _clean(title)
    if stem.count("-") >= 2:  # 'Artist-Song-Name-ft-Other' style downloads
        artist, title = stem.split("-", 1)
        return _clean(artist), _clean(title.replace("-", " "))
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _get(url: str):
    with urllib.request.urlopen(url, timeout=10, context=_ssl()) as r:
        return json.load(r)


def _matches(artist: str, title: str, found_artist: str, found_title: str) -> bool:
    a, t, ft = _norm(artist.split(",")[0].split("&")[0]), _norm(title), _norm(found_title)
    return bool(a) and a in _norm(found_artist) and (t in ft or ft in t)


def lookup(artist: str, title: str) -> tuple[str, str, str] | None:
    """(our genre, the store's genre name, the store) for a song whose artist matches,
    from Apple's iTunes search, else Deezer's (which knows more African releases)."""
    q = urllib.parse.quote(f"{artist} {title}")
    try:
        for x in _get(f"https://itunes.apple.com/search?term={q}&entity=song&limit=10&country=US")["results"]:
            if _matches(artist, title, x.get("artistName", ""), x.get("trackName", "")):
                name = x.get("primaryGenreName", "")
                return (from_text(name) or "other"), name, "Apple Music"
    except Exception:
        pass
    try:
        for x in _get(f"https://api.deezer.com/search?limit=5&q={q}").get("data", []):
            if _matches(artist, title, x["artist"]["name"], x["title"]):
                names = [g["name"] for g in _get(f"https://api.deezer.com/album/{x['album']['id']}").get("genres", {}).get("data", [])]
                if names:
                    return (from_text(names[0]) or "other"), names[0], "Deezer"
    except Exception:
        pass
    return None


def _ssl():
    import ssl
    import certifi
    return ssl.create_default_context(cafile=certifi.where())


def find(path: str | None, name: str) -> list | None:
    """Online lookup for a song file or video title: [our genre, store genre, store] or None."""
    at = artist_title(path, name)
    found = at and lookup(*at)
    return list(found) if found else None
