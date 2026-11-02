"""Phase 4 of docs/cloud-plan.md: the helper itself (page, API, song queue, downloads) on Modal.

    helper/.venv/bin/modal deploy cloud/web.py

It runs server.py with the R2 bucket as the library, and the heavy work goes to mydj-worker.
YouTube downloads go out through the home network over Tailscale, as cloud/phase0.py proved.

With MYDJ_KEY in the Modal secret "mydj-web", everyone signs in with a name and password (it signs
their cookie), and signing up needs the invite word MYDJ_INVITE from the same secret. MYDJ_ADMINS
(usernames, comma-separated) may open the test bench at /bench. All three live in
the gitignored cloud/web.env. To change the invite word (accounts and sign-ins are unaffected), edit
web.env, copy it into the secret, and redeploy so the app reads it. The brackets keep web.env's values
out of your terminal afterwards (with MYDJ_KEY set there, the tests would run with sign-in on):

    (set -a; . cloud/web.env; set +a; helper/.venv/bin/modal secret create mydj-web MYDJ_KEY="$MYDJ_KEY" MYDJ_INVITE="$MYDJ_INVITE" MYDJ_ADMINS="$MYDJ_ADMINS" --force)
    helper/.venv/bin/modal deploy cloud/web.py

Deploy only when nothing is importing: the old and new containers overlap briefly, and both
would pick up the unfinished songs.
"""
import sys
from pathlib import Path

import modal

HELPER = Path(__file__).parent.parent / "helper"
sys.path.insert(0, str(HELPER))  # so the helper's modules can be added to the image
HOME_EXIT_NODE = "100.85.216.18"  # the Mac's Tailscale address

# Small on purpose: the GPU worker (cloud/worker.py) does the analysis and stems, so this image has
# none of PyTorch, Demucs or Essentia, and a cold start doesn't wait for them. Same versions as the worker.
image = (modal.Image.debian_slim(python_version="3.11")
         .apt_install("ffmpeg", "curl")
         .run_commands("curl -fsSL https://tailscale.com/install.sh | sh")
         # deno: yt-dlp's JavaScript runtime for YouTube
         .pip_install("fastapi==0.162.0", "python-multipart==0.0.32", "yt-dlp[default]==2026.10.26", "deno==2.9.8", "ytmusicapi==1.12.3",
                      "segno==1.6.6", "soundfile==0.14.0", "numpy==2.4.6", "boto3", "python-dotenv")
         .env({"MYDJ_DATA": "/tmp/mydj", "YTDLP_PROXY": "socks5h://localhost:1080"})
         .add_local_file(Path(__file__).with_name("tailscale-entrypoint.sh"), "/root/entrypoint.sh", copy=True)
         .entrypoint(["/root/entrypoint.sh"])
         .add_local_python_source("media", "server", "applemusic", "genre", "spotify", "storage", "stretch", "youtube")
         .add_local_dir(HELPER.parent / "web", "/web"))  # server.py serves ROOT.parent / "web", and ROOT is /root
app = modal.App("mydj-web", image=image, secrets=[
    modal.Secret.from_name("r2"), modal.Secret.from_name("tailscale-auth"), modal.Secret.from_name("mydj-web"),
    modal.Secret.from_dict({"EXIT_NODE": HOME_EXIT_NODE})])


# The song queues and the download list live in memory, so there must be one container.
# shortcut: a container that scales down mid-import loses its queued downloads (songs already
# imported resume at startup); move the queues into the bucket if imports outgrow 20 idle minutes.
@app.function(cpu=1, memory=2048, max_containers=1, scaledown_window=20 * 60, timeout=600)
@modal.concurrent(max_inputs=100)
@modal.asgi_app()
def web():
    import server
    return server.app
