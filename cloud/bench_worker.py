"""Times cloud/worker.py on real songs and checks its results against the Mac's.

    helper/.venv/bin/modal run cloud/bench_worker.py

Each song is copied in R2 to a scratch id (bench-<id>), so the real song's keys are never
written, and every bench-* key is deleted at the end. The Mac's results are read from
helper/data/<id>/ (read only). Results also go to cloud/bench-results.json.
"""
import json
import sys
import time
from pathlib import Path

import modal
import numpy as np
import soundfile as sf

import worker

SONGS = ["806ea4d32b53", "e3c3ade3c23f", "99c843a2c503"]  # Not Like Us, Set Fire to the Rain, Fia
LOCAL = Path(__file__).parent.parent / "helper" / "data"
STEMS = ("drums", "bass", "other", "vocals")
app = worker.app
image = worker.image.add_local_python_source("worker")


def _stats(read) -> dict:
    out = {}
    for s in STEMS:
        audio, sr = read(s)
        out[s] = {"seconds": round(len(audio) / sr, 3), "rms_db": round(float(20 * np.log10(np.sqrt(np.mean(audio ** 2)) + 1e-12)), 3)}
    return out


@app.function(image=image)
def copy_in(tid: str, file: str) -> None:
    import storage
    storage._s3.copy_object(Bucket=storage.BUCKET, Key=f"tracks/bench-{tid}/{file}",
                            CopySource={"Bucket": storage.BUCKET, "Key": f"tracks/{tid}/{file}"})


@app.function(image=image)
def stem_stats(tid: str) -> dict:
    import storage
    for s in STEMS:  # a warm container still holds the previous GPU's stems
        (storage.DATA / tid / f"{s}.flac").unlink(missing_ok=True)
    return _stats(lambda s: sf.read(storage.ensure(storage.DATA / tid / f"{s}.flac"), dtype="float32"))


@app.function(image=image)
def clean_up(tids: list[str]) -> list[str]:
    """Delete the scratch songs; returns every bench-* key left in the bucket."""
    import storage
    if any(not tid.startswith("bench-") or "/" in tid for tid in tids):
        raise ValueError("Only scratch song ids can be cleaned up")
    for tid in tids:
        for prefix in (f"tracks/{tid}/", f"renders/{tid}/"):
            for page in storage._s3.get_paginator("list_objects_v2").paginate(Bucket=storage.BUCKET, Prefix=prefix):
                if page.get("Contents"):
                    result = storage._s3.delete_objects(Bucket=storage.BUCKET,
                        Delete={"Objects": [{"Key": o["Key"]} for o in page["Contents"]]})
                    if result.get("Errors"):
                        raise OSError(f"Scratch deletion failed: {result['Errors']}")
    return [o["Key"] for prefix in ("tracks/bench-", "renders/bench-")
            for page in storage._s3.get_paginator("list_objects_v2").paginate(Bucket=storage.BUCKET, Prefix=prefix)
            for o in page.get("Contents", [])]


def timed(fn, *args):
    t0 = time.time()
    r = fn.remote(*args)
    return r, round(time.time() - t0, 2)


def compare(cloud: dict, mac: dict) -> dict:
    return {k: (cloud[k], mac.get(k)) for k in ("bpm", "key", "camelot", "duration", "lufs")} | {
        "beats": (len(cloud["beats"]), len(mac["beats"])),
        "first_beat": (cloud["beats"][0], mac["beats"][0]),
        "phrases": (len(cloud["phrases"]), len(mac["phrases"])),
        "exit": (cloud.get("exit"), mac.get("exit")),
        "genre": (cloud.get("genre_guess"), mac.get("genre_guess")),
        "hits": (sorted(cloud.get("hits", {})), sorted(mac.get("hits", {}))),
    }


@app.local_entrypoint()
def main():
    metas = {t: json.loads((LOCAL / t / "meta.json").read_text()) for t in SONGS}
    bench = {t: f"bench-{t}" for t in SONGS}
    out = {"split": {}, "analyse": [], "finish": [], "render": [], "stems": {}, "compare": {}}
    try:
        for t in SONGS:
            copy_in.remote(t, metas[t]["file"])
        mac_stems = {t: _stats(lambda s: sf.read(LOCAL / t / f"{s}.flac", dtype="float32")) for t in SONGS}

        quick = {}
        for t in SONGS + SONGS[:1]:  # the first call starts a container; the repeat is warm
            r, wall = timed(worker.analyse, bench[t], metas[t]["file"], metas[t].get("genre_lookup"))
            quick[t] = r["analysis"]
            out["analyse"].append({"song": t, "wall": wall, "analysis_time": r["analysis_time"]})
            print("analyse", t, wall, r["analysis_time"], flush=True)

        for gpu, fn in (("T4", worker.split), ("L4", worker.split.with_options(gpu="L4"))):
            out["split"][gpu] = []
            for t in SONGS + SONGS[:1]:
                t0, call = time.time(), fn.spawn(bench[t], metas[t]["file"])
                try:
                    r = call.get(timeout=600)
                except (TimeoutError, modal.exception.TimeoutError):  # Modal had no free GPU of this type
                    call.cancel()
                    out["split"][gpu].append({"song": t, "error": "no GPU within 10 minutes"})
                    break
                wall = round(time.time() - t0, 2)
                out["split"][gpu].append({"song": t, "wall": wall, "stem_time": r["stem_time"], "stem_seconds": r["stem_seconds"]})
                print("split", gpu, t, wall, r["stem_time"], flush=True)
            if "error" in out["split"][gpu][-1]:
                continue
            out["stems"][gpu] = {t: {"cloud": stem_stats.remote(bench[t]), "mac": mac_stems[t]} for t in SONGS}

        for t in SONGS + SONGS[:1]:
            r, wall = timed(worker.finish, bench[t], metas[t]["file"], json.loads(json.dumps(quick[t])), metas[t].get("genre_lookup"))
            out["finish"].append({"song": t, "wall": wall})
            out["compare"][t] = compare(r["analysis"], metas[t]["analysis"])
            print("finish", t, wall, flush=True)

        t = SONGS[0]  # a whole-song render, as the page asks for one: slow in, steady, faster out
        for rate in (0.97, 0.96):  # a different curve each time, so the second isn't a cached render
            curve = [[0.01, rate], [30, rate], [60, 1.0], [130, 1.0], [161.595, 1.03]]
            r, wall = timed(worker.render, bench[t], 0.01, 161.595, curve)
            out["render"].append({"song": t, "wall": wall, "map_points": len(r["map"]), "out_seconds": r["map"][-1][0]})
            print("render", t, wall, flush=True)
    finally:
        failed = sys.exc_info()[0] is not None
        try:
            out["left_in_bucket"] = clean_up.remote(list(bench.values()))
        except Exception as e:
            out["cleanup_error"] = f"{type(e).__name__}: {e}"
            if not failed:
                raise
        finally:
            Path(__file__).with_name("bench-results.json").write_text(json.dumps(out, indent=1, default=float))
        if "left_in_bucket" in out:
            print("bench-* keys left in the bucket:", out["left_in_bucket"])
