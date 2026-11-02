import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import youtube  # noqa: E402
import pytest


@pytest.fixture(autouse=True)
def fake_media_probe(monkeypatch):
    monkeypatch.setattr(youtube.media, "validate_file", lambda path: None)


class FakeYoutubeDL:
    """Writes a small audio file where yt-dlp would, without the network."""
    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def extract_info(self, url, download):
        Path(self.opts["outtmpl"].replace("%(id)s.%(ext)s", "abc123.opus")).write_bytes(b"audio")
        return {"id": "abc123", "title": "Burna Boy - Last Last (Official Audio)"}


def test_download_saves_the_song_in_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(youtube, "YoutubeDL", FakeYoutubeDL)
    first = youtube.download("abc123", tmp_path, lambda f: None)
    again = youtube.download("abc123", tmp_path, lambda f: None)
    assert first == tmp_path / "Burna Boy - Last Last (Official Audio).opus" and first.read_bytes() == b"audio", \
        f"the song should be saved under its title, got {first}"
    assert again == tmp_path / "Burna Boy - Last Last (Official Audio) [abc123].opus", "a second copy shouldn't overwrite the first"


def test_a_bot_check_is_tried_once_more(tmp_path, monkeypatch):
    calls = []

    class BotCheckOnce(FakeYoutubeDL):
        def extract_info(self, url, download):
            calls.append(url)
            if len(calls) == 1:
                raise youtube.DownloadError("ERROR: [youtube] abc123: Sign in to confirm you're not a bot")
            return super().extract_info(url, download)

    monkeypatch.setattr(youtube, "YoutubeDL", BotCheckOnce)
    monkeypatch.setattr(youtube.time, "sleep", lambda s: None)
    assert youtube.download("abc123", tmp_path, lambda f: None).exists(), "the second try should save the song"
    assert len(calls) == 2, f"a bot check should get exactly one more try, got {len(calls)}"


def test_other_download_errors_are_not_retried(tmp_path, monkeypatch):
    calls = []

    class Unavailable(FakeYoutubeDL):
        def extract_info(self, url, download):
            calls.append(url)
            raise youtube.DownloadError("ERROR: [youtube] abc123: Video unavailable")

    monkeypatch.setattr(youtube, "YoutubeDL", Unavailable)
    monkeypatch.setattr(youtube.time, "sleep", lambda s: None)
    try:
        youtube.download("abc123", tmp_path, lambda f: None)
        raise AssertionError("an unavailable video should fail")
    except youtube.DownloadError:
        pass
    assert len(calls) == 1, "a video that's gone shouldn't be tried again"


@pytest.mark.parametrize('info', [{'duration': 601}, {'filesize': 128 * 1024 * 1024 + 1}, {'is_live': True}])
def test_unsupported_video_is_rejected_before_media_download(tmp_path, monkeypatch, info):
    class Checked(FakeYoutubeDL):
        def extract_info(self, url, download):
            self.opts['match_filter'](info, incomplete=False)
            pytest.fail('unsupported media reached the download')
    monkeypatch.setattr(youtube, 'YoutubeDL', Checked)
    with pytest.raises(youtube.media.MediaError):
        youtube.download('abc123', tmp_path, lambda f: None)
    assert not list(tmp_path.iterdir())


def test_download_with_unknown_size_stops_at_byte_limit(tmp_path, monkeypatch):
    class Growing(FakeYoutubeDL):
        def extract_info(self, url, download):
            self.opts['progress_hooks'][0]({'status': 'downloading', 'downloaded_bytes': youtube.media.MAX_BYTES + 1})
            pytest.fail('oversized download continued')
    monkeypatch.setattr(youtube, 'YoutubeDL', Growing)
    with pytest.raises(youtube.media.MediaError):
        youtube.download('abc123', tmp_path, lambda f: None)
