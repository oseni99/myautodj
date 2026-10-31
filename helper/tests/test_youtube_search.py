import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parents[1]))
import youtube
from test_users import server


@pytest.mark.parametrize("query", [
    "http://127.0.0.1:8765/api/me",
    "http://169.254.169.254/latest/meta-data/",
    "https://youtube.com.example.org/watch?v=dQw4w9WgXcQ",
    "https://youtube.com@127.0.0.1/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/redirect?q=http://127.0.0.1",
    "https://www.youtube.com:8765/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=short",
    "https://music.youtube.com/playlist?list=bad%26url%3Dhttp://localhost",
])
def test_unsupported_links_never_reach_the_extractor(monkeypatch, query):
    monkeypatch.setattr(youtube, "YoutubeDL", lambda opts: pytest.fail("unsafe link reached the extractor"))
    with pytest.raises(ValueError, match="YouTube"):
        youtube.search(query)


@pytest.mark.parametrize("query, expected", [
    ("Burna Boy audio", "ytsearch10:Burna Boy audio"),
    (" https://youtu.be/dQw4w9WgXcQ?si=share ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123_test", "https://www.youtube.com/playlist?list=PL123_test"),
    ("https://www.youtube.com/playlist?list=PL123_test", "https://www.youtube.com/playlist?list=PL123_test"),
    ("http://m.youtube.com/shorts/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
])
def test_search_passes_only_canonical_music_links(monkeypatch, query, expected):
    calls = []

    class Search:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download):
            calls.append(url)
            return {"entries": [{"id": "dQw4w9WgXcQ", "title": "Song"}]}

    monkeypatch.setattr(youtube, "YoutubeDL", Search)
    assert youtube.search(query)[0]["id"] == "dQw4w9WgXcQ"
    assert calls == [expected]


def test_bad_search_link_returns_a_useful_client_error(server, monkeypatch):
    monkeypatch.setattr(server, "KEY", "")
    monkeypatch.setattr(youtube, "YoutubeDL", lambda opts: pytest.fail("unsafe link reached the extractor"))
    response = TestClient(server.app).get("/api/youtube/search", params={"q": "http://127.0.0.1/private"})
    assert response.status_code == 400
    assert "YouTube" in response.json()["detail"]


@pytest.mark.parametrize("service, link", [
    ("spotify", "https://open.spotify.com/playlist/1234567890123456789012"),
    ("applemusic", "https://music.apple.com/us/playlist/songs/pl.123456"),
])
def test_other_music_services_keep_their_playlist_route(server, monkeypatch, service, link):
    monkeypatch.setattr(server, "KEY", "")
    calls = []
    monkeypatch.setattr(getattr(server, service), "import_playlist",
                        lambda query: (calls.append(query) or [], {"source": service}))
    monkeypatch.setattr(youtube, "search", lambda query: pytest.fail("service link reached YouTube search"))
    response = TestClient(server.app).get("/api/youtube/search", params={"q": link})
    assert response.status_code == 200 and calls == [link]
