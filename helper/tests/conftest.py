# Loaded by pytest before any test file: tests must never reach the real R2 bucket or this Mac's
# library. storage reads these once, on first import (a test importing it early once overwrote the
# bucket's users.json), and load_dotenv never overrides a variable already set.
import os
import tempfile
import sys
import uuid

import pytest

os.environ["R2_BUCKET"] = ""
os.environ["MYDJ_DATA"] = tempfile.mkdtemp(prefix="mydj-tests-")
os.environ.pop("MYDJ_KEY", None)

os.environ.pop("MYDJ_EDGE_AUTH", None)


@pytest.fixture(autouse=True)
def isolated_download_queue(monkeypatch):
    server = sys.modules.get("server")
    if server is not None:
        path = server.DATA / ("downloads-" + uuid.uuid4().hex + ".json")
        monkeypatch.setattr(server, "DOWNLOADS", path)
        monkeypatch.setattr(server, "_pending_downloads", {})
        monkeypatch.setattr(server, "downloads", {})
        yield
        path.unlink(missing_ok=True)
    else:
        yield
