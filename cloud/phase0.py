"""Phase 0 of docs/cloud-plan.md: can a Modal container download songs from YouTube?

    helper/.venv/bin/modal run cloud/phase0.py                 # 20 songs, one every 3 minutes
    helper/.venv/bin/modal run cloud/phase0.py --gap 0 --count 3   # quick check

Downloads go out through the home network: the container joins the tailnet (Modal secret
"tailscale-auth", variable TAILSCALE_AUTHKEY) and uses the home Mac as its exit node.

Each song is downloaded in its own function call, so they land on different
containers and addresses, as real use would. Results go to cloud/phase0-results.jsonl.
"""
import json
import time
from pathlib import Path

import modal

# A public Afrobeats playlist; the test only needs real music videos.
SONGS = ["CxHpu9GyKzs", "lg0kblocwIQ", "TG5nGZOmE-w", "YD45BEEHG6E", "x7adwGVa_oo", "SGUYRt6A3ck",
         "NaevY5LCZyc", "NGZB_L5MdH4", "32zYDETdBms", "loezuzu1EXg", "nkm2gi0YuYY", "iM2wKHW1eVs",
         "WxaSM4yicB0", "3wd-MJondDM", "y0W1HoLh10A", "4--moAuOvYE", "yb3uDDdpJUg", "-cFOW9UCmhU",
         "1dR2UOXSsH0", "XnJBiCC8CP0"]

HOME_EXIT_NODE = "100.85.216.18"  # the Mac's Tailscale address

# yt-dlp needs a JavaScript runtime for YouTube; the deno package ships the binary.
image = (modal.Image.debian_slim(python_version="3.11")
         .apt_install("ffmpeg", "curl")
         .run_commands("curl -fsSL https://tailscale.com/install.sh | sh")
         .pip_install("yt-dlp[default]", "deno")
         .add_local_file(Path(__file__).with_name("tailscale-entrypoint.sh"), "/root/entrypoint.sh", copy=True)
         .entrypoint(["/root/entrypoint.sh"]))
app = modal.App("mydj-phase0", image=image)


@app.function(timeout=300, secrets=[modal.Secret.from_name("tailscale-auth"),
                                    modal.Secret.from_dict({"EXIT_NODE": HOME_EXIT_NODE})])
def download(video_id: str) -> dict:
    import subprocess
    import tempfile

    from yt_dlp import YoutubeDL

    t0 = time.time()
    proxy = "socks5h://localhost:1080"
    ip = subprocess.run(["curl", "-s", "--max-time", "15", "-x", proxy, "https://api.ipify.org"],
                        capture_output=True, text=True).stdout.strip() or "no proxy"
    try:
        with tempfile.TemporaryDirectory() as tmp, YoutubeDL({
            "quiet": True, "no_warnings": True, "noprogress": True, "proxy": proxy,
            "format": "bestaudio/best", "outtmpl": f"{tmp}/%(id)s.%(ext)s",
        }) as y:
            info = y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
            size = sum(f.stat().st_size for f in Path(tmp).iterdir())
        return {"id": video_id, "ok": True, "title": info.get("title"), "kb": size // 1024,
                "seconds": round(time.time() - t0, 1), "ip": ip}
    except Exception as e:
        return {"id": video_id, "ok": False, "error": f"{type(e).__name__}: {e}"[:300],
                "seconds": round(time.time() - t0, 1), "ip": ip}


@app.local_entrypoint()
def main(count: int = 20, gap: int = 180):
    out = Path(__file__).with_name("phase0-results.jsonl")
    ok = 0
    for i, vid in enumerate(SONGS[:count]):
        if i:
            time.sleep(gap)
        r = download.remote(vid)
        r["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        ok += r["ok"]
        with out.open("a") as f:
            f.write(json.dumps(r) + "\n")
        print(f"{i + 1}/{count} {'OK  ' if r['ok'] else 'FAIL'} {vid} {r.get('title') or r.get('error')} ({r['seconds']}s, {r['ip']})", flush=True)
    print(f"{ok} of {count} downloads worked")
