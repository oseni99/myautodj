import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import youtube  # noqa: E402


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
