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
    monkeypatch.setattr(youtube, "_songs", lambda q, n: [])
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


class Videos:
    """yt-dlp's video search, answering with the official video and a lyric video."""
    def __init__(self, opts): pass
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def extract_info(self, url, download):
        return {"entries": [{"id": "video000001", "title": "Davido - Risky (Official Video) ft. Popcaan", "duration": 250},
                            {"id": "song0000001", "title": "Risky", "duration": 270},
                            {"id": "lyrics00001", "title": "Davido - Risky (Lyrics)", "duration": 199}]}


def test_youtube_music_songs_are_returned_without_searching_videos(monkeypatch):
    class Music:
        def search(self, query, filter, limit):
            assert filter == "songs"
            assert limit == 10
            return [{"videoId": "song0000001", "title": "Risky", "duration_seconds": 270,
                     "artists": [{"name": "Davido"}, {"name": "Popcaan"}]}]
    monkeypatch.setattr(youtube, "YoutubeDL", lambda opts: pytest.fail("song search unnecessarily reached video search"))
    monkeypatch.setattr(youtube, "YTMusic", Music)
    results = youtube.search("Davido Risky")
    assert [r["id"] for r in results] == ["song0000001"]
    assert results[0]["channel"] == "Davido, Popcaan" and results[0]["labels"][0].startswith("official audio")


def test_a_youtube_music_failure_leaves_the_video_search(monkeypatch):
    class Broken:
        def search(self, *a, **k): raise ConnectionError("YouTube Music is down")
    monkeypatch.setattr(youtube, "YoutubeDL", Videos)
    monkeypatch.setattr(youtube, "YTMusic", Broken)
    assert [r["id"] for r in youtube.search("Davido Risky")][0] == "video000001"


class BrokenVideos(Videos):
    def extract_info(self, url, download):
        raise youtube.DownloadError("video search unavailable")


def test_a_video_failure_leaves_the_music_search(monkeypatch):
    class Music:
        def search(self, query, filter, limit):
            return [{"videoId": "song0000001", "title": "Risky", "artists": [{"name": "Davido"}]}]
    monkeypatch.setattr(youtube, "YoutubeDL", BrokenVideos)
    monkeypatch.setattr(youtube, "YTMusic", Music)
    assert [r["id"] for r in youtube.search("Davido Risky")] == ["song0000001"]


def test_a_music_result_parsing_failure_leaves_the_video_search(monkeypatch):
    class Music:
        def search(self, query, filter, limit):
            return [{"videoId": "song0000001", "artists": [{}]}]
    monkeypatch.setattr(youtube, "YoutubeDL", Videos)
    monkeypatch.setattr(youtube, "YTMusic", Music)
    assert youtube.search("Davido Risky")[0]["id"] == "video000001"


def test_a_failed_music_helper_leaves_the_video_search(monkeypatch):
    def broken_songs(*args):
        raise RuntimeError("music worker failed")
    monkeypatch.setattr(youtube, "YoutubeDL", Videos)
    monkeypatch.setattr(youtube, "_songs", broken_songs)
    assert youtube.search("Davido Risky")[0]["id"] == "video000001"


def test_empty_music_results_use_video_fallback(monkeypatch):
    monkeypatch.setattr(youtube, "_songs", lambda *args: [])
    monkeypatch.setattr(youtube, "YoutubeDL", Videos)
    assert youtube.search("Unlisted freestyle")[0]["id"] == "video000001"


def test_music_results_respect_the_requested_limit_without_video_filler(monkeypatch):
    monkeypatch.setattr(youtube, "_songs", lambda *args: [
        {"id": "song0000001", "score": 3}, {"id": "song0000002", "score": 2}])
    monkeypatch.setattr(youtube, "YoutubeDL", lambda opts: pytest.fail("music search fell through to videos"))
    assert youtube.search("Song", limit=1) == [{"id": "song0000001", "score": 3}]


def test_both_search_sources_failing_raises(monkeypatch):
    class Music:
        def search(self, *args, **kwargs):
            raise ConnectionError("music search unavailable")
    monkeypatch.setattr(youtube, "YoutubeDL", BrokenVideos)
    monkeypatch.setattr(youtube, "YTMusic", Music)
    with pytest.raises(ConnectionError, match="music search unavailable"):
        youtube.search("Davido Risky")


def test_pasted_link_failure_does_not_fall_back_to_music(monkeypatch):
    monkeypatch.setattr(youtube, "YoutubeDL", BrokenVideos)
    monkeypatch.setattr(youtube, "_songs", lambda *args: pytest.fail("link tried music search"))
    with pytest.raises(youtube.DownloadError, match="video search unavailable"):
        youtube.search("https://youtu.be/dQw4w9WgXcQ")


def test_a_video_parsing_failure_leaves_only_music_results(monkeypatch):
    class MalformedVideos(Videos):
        def extract_info(self, url, download):
            return {"entries": [{"id": "partial0001", "title": "Risky"}, None]}
    class Music:
        def search(self, query, filter, limit):
            return [{"videoId": "song0000001", "title": "Risky"}]
    monkeypatch.setattr(youtube, "YoutubeDL", MalformedVideos)
    monkeypatch.setattr(youtube, "YTMusic", Music)
    assert [r["id"] for r in youtube.search("Risky")] == ["song0000001"]


def test_successful_empty_music_search_is_not_an_outage(monkeypatch):
    class Music:
        def search(self, *args, **kwargs):
            return []
    monkeypatch.setattr(youtube, "YoutubeDL", BrokenVideos)
    monkeypatch.setattr(youtube, "YTMusic", Music)
    assert youtube.search("No matches") == []


def test_search_limit_and_pasted_playlist_order_are_preserved(monkeypatch):
    monkeypatch.setattr(youtube, "YoutubeDL", Videos)
    monkeypatch.setattr(youtube, "_songs", lambda *args: [])
    assert [r["id"] for r in youtube.search("Risky", limit=1)] == ["video000001"]
    assert [r["id"] for r in youtube.search("https://www.youtube.com/playlist?list=PL123", limit=1)] == [
        "video000001", "song0000001", "lyrics00001"]


@pytest.mark.parametrize("vision_pro_works", [True, False])
def test_download_asks_as_the_vision_pro_app_then_falls_back(monkeypatch, tmp_path, vision_pro_works):
    asked = []

    class Fetch:
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_info(self, url, download):
            clients = self.opts.get("extractor_args", {}).get("youtube", {}).get("player_client")
            asked.append(clients)
            folder = Path(self.opts["outtmpl"]).parent
            if clients == ["visionos"] and not vision_pro_works:
                (folder / "song.webm.part").write_bytes(b"half")  # a failed try can leave a partial file
                raise youtube.DownloadError("ERROR: Requested format is not available")
            (folder / "song.opus").write_bytes(b"audio")
            return {"id": "song0000001", "track": "Risky", "artist": "Davido, Popcaan"}

    monkeypatch.setattr(youtube.media, "validate_file", lambda path: None)
    monkeypatch.setattr(youtube, "YoutubeDL", Fetch)
    path = youtube.download("song0000001", tmp_path, lambda f: None)
    assert asked == ([["visionos"]] if vision_pro_works else [["visionos"], None])
    assert path.name == "Davido, Popcaan - Risky.opus" and path.read_bytes() == b"audio", "never the partial file"


def test_music_results_are_not_replaced_by_videos_when_the_title_rank_is_low(monkeypatch):
    class Music:
        def search(self, query, filter, limit):
            return [{"videoId": "otherSong01", "title": "FIA", "duration_seconds": 215, "artists": [{"name": "Davido"}]}]
    monkeypatch.setattr(youtube, "YoutubeDL", Videos)
    monkeypatch.setattr(youtube, "YTMusic", Music)
    ids = [r["id"] for r in youtube.search("Davido Risky")]
    assert ids == ["otherSong01"]
