"""Phase 2 of docs/cloud-plan.md: the heavy work of preparing a song, on Modal.

    helper/.venv/bin/modal deploy cloud/worker.py
    helper/.venv/bin/modal run cloud/bench_worker.py   # timings, cost and a check against the Mac

Each function pulls its inputs from R2, uploads every output to R2 before it returns
(containers are thrown away), and returns the fields the helper writes into meta.json.
The helper's own modules do the work (helper/stages.py, analysis.py, stretch.py), so
results match the Mac. R2 keys come from the Modal secret "r2".
"""
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import modal

sys.path.insert(0, str(Path(__file__).parent.parent / "helper"))  # so the helper's modules can be added to the image

# The Mac's versions, so the analysis and stems come out the same.
image = (modal.Image.debian_slim(python_version="3.11")
         .apt_install("ffmpeg", "rubberband-cli", "git")
         .pip_install("torch==2.14.1", "torchaudio==2.11.0", "demucs==4.1.0", "essentia==2.1b6.dev1389",
                      "librosa==0.11.0", "soundfile==0.14.0", "numpy==2.4.6", "boto3", "python-dotenv",
                      "beat-this @ git+https://github.com/CPJKU/beat_this.git@b95c8ab0c58c2d9fcfd40508ae8dffbc05ac4f5c")
         .run_commands("python -c 'from demucs import pretrained; pretrained.get_model(\"htdemucs\")'",
                       "python -c 'from beat_this.inference import Audio2Beats; Audio2Beats(\"final0\", device=\"cpu\")'")
         # librosa's onset code compiles on its first run (26 s on a T4 machine): compiled once here, into
         # the image's cache, so a new machine loads it instead (_load). For a generic processor, since
         # Numba only reuses code built for the same one, and the machine building this image isn't the one running it.
         .env({"MYDJ_DATA": "/tmp/mydj", "NUMBA_CACHE_DIR": "/root/numba-cache", "NUMBA_CPU_NAME": "generic"})
         .run_commands("python -c 'import numpy as np, librosa; y = (np.random.default_rng(0).standard_normal(44100) * 0.1).astype(np.float32); "
                       "librosa.onset.onset_strength(y=y, sr=44100, hop_length=64); "
                       "librosa.onset.onset_detect(y=y, sr=44100, units=\"samples\", hop_length=256, backtrack=True)'")
         .add_local_python_source("media", "analysis", "genre", "stages", "storage", "stretch"))
app = modal.App("mydj-worker", image=image, secrets=[modal.Secret.from_name("r2")])
CPU = dict(cpu=4, memory=4096, timeout=600)
# A call with an empty tid only starts a machine: the helper sends one when the app opens or Add is
# tapped (_wake), so the real job finds it already up. Machines stay up a while after their last job.
WARM = dict(scaledown_window=180)


def _load(what: str) -> None:
    """Load the code and models a machine needs while it starts up: Modal sends it no job until this
    is done, so a woken machine is fully ready. Measured on Modal on 2026-10-31: 32 s for the GPU
    machine, 28 s of it librosa compiling, which Jowo's split and finish had paid inside its 51 s;
    with that compiled into the image, 7.6 s. MYDJ_LOAD names what each function needs; analyse
    skips "onsets", it doesn't use them."""
    import numpy as np
    noise = (np.random.default_rng(0).standard_normal(44100) * 0.1).astype(np.float32)
    if "beats" in what:
        import analysis
        analysis._beat_tracker()
    if "stems" in what:
        import stages
        import torch
        stages._get_model()
        if torch.cuda.is_available():
            torch.zeros(1, device="cuda")  # starts CUDA
    if "onsets" in what:  # librosa compiles these on their first run
        import librosa
        librosa.onset.onset_strength(y=noise, sr=44100, hop_length=64)
        librosa.onset.onset_detect(y=noise, sr=44100, units="samples", hop_length=256, backtrack=True)
    if "stretch" in what:
        import stretch  # noqa: F401


if not modal.is_local():
    import os
    _t0 = time.time()
    _load(os.environ.get("MYDJ_LOAD", ""))
    print(f"loaded {os.environ.get('MYDJ_LOAD')} in {time.time() - _t0:.1f}s")


@app.function(gpu="T4", **CPU, env={"MYDJ_LOAD": "stems"})
def split(tid: str, file: str) -> dict:
    """Stems for one song. Another GPU: split.with_options(gpu="L4"). An L4 splits twice as fast
    for about the same cost per song, but often wasn't available (cloud/bench-results.json)."""
    import stages
    import storage
    result = stages.separate(tid, storage.ensure(storage.DATA / tid / file))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda s: storage.put(storage.DATA / tid / f"{s}.flac"), result["stems"]))
    return result


@app.function(**CPU, **WARM, env={"MYDJ_LOAD": "beats"})
def analyse(tid: str, file: str, genre_lookup: list | None = None) -> dict:
    """The quick analysis that plans the song into a set."""
    if not tid:
        return {}
    import analysis
    import storage
    path = str(storage.ensure(storage.DATA / tid / file))
    t0 = time.time()
    result = analysis.analyse(path)
    analysis.add_plan_features(result, path, genre_lookup)
    return {"analysis": result, "analysis_time": round(time.time() - t0, 1)}


@app.function(**CPU, env={"MYDJ_LOAD": "onsets"})
def finish(tid: str, file: str, analysis: dict, genre_lookup: list | None = None) -> dict:
    """The full analysis, from the quick one and the stems."""
    import stages
    return {"analysis": stages.finish(tid, file, analysis, genre_lookup)}


@app.function(gpu="T4", **CPU, **WARM, env={"MYDJ_LOAD": "stems onsets"})
def split_and_finish(tid: str, file: str, analysis: dict, genre_lookup: list | None = None) -> dict:
    """split, then finish, on one machine: it already holds the original and the fresh stems, so a
    second machine's start-up and a second download of the stems (~70 MB) are skipped. Measured
    on 2026-10-31, finishing on a machine of its own took 51 to 57 s of a song's ~2 minutes."""
    if not tid:
        return {}
    result = split.local(tid, file)
    try:
        result["analysis"] = finish.local(tid, file, analysis, genre_lookup)["analysis"]
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    return result


@app.function(**CPU, scaledown_window=300, env={"MYDJ_LOAD": "stretch"})  # a set asks for a render every song or two
def render(tid: str, start: float, end: float, curve: list) -> dict:
    """Key-locked stems along a tempo curve, as stretch.render returns them."""
    if not tid:
        return {}
    import storage
    import stretch
    return stretch.render(storage.DATA / tid, f"/data/{tid}", start, end, curve)
