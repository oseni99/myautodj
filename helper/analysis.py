"""Song analysis: tempo, beat grid, downbeats, key, energy and 8-bar phrases."""
import json
import re
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf
import essentia.standard as es

import genre
import media

SR = 44100
# Afrobeats ~95-110, amapiano ~110-115. Fold detected tempo into this window
# to fix the common half/double-time mistakes.
TEMPO_MIN, TEMPO_MAX = 60.0, 180.0  # only clear half/double-time misreads; hip-hop and drill keep their real tempo
PHRASE_BARS = 8

# Camelot wheel: (key, scale) -> code
_MAJOR = ["B", "F#", "Db", "Ab", "Eb", "Bb", "F", "C", "G", "D", "A", "E"]
_MINOR = ["G#", "D#", "Bb", "F", "C", "G", "D", "A", "E", "B", "F#", "C#"]
_ALIASES = {"Gb": "F#", "C#": "Db", "G#": "Ab", "D#": "Eb", "A#": "Bb",
            "Ab": "G#", "Eb": "D#", "Db": "C#"}


def camelot(key: str, scale: str) -> str:
    table, suffix = (_MAJOR, "B") if scale == "major" else (_MINOR, "A")
    for k in (key, _ALIASES.get(key, key)):
        if k in table:
            return f"{table.index(k) + 1}{suffix}"
    return "?"


def _fold_tempo(bpm: float, beats: np.ndarray, first_bar: float):
    """Halve/double tempo into range, adjusting the beat list to match. Halving keeps the half of
    the beats that holds the first bar, so the bars stay on beats."""
    note = None
    while bpm > TEMPO_MAX:
        bpm /= 2
        beats = beats[int(np.argmin(abs(beats - first_bar))) % 2::2]
        note = "halved (read as double time)"
    while bpm < TEMPO_MIN:
        bpm *= 2
        mids = (beats[:-1] + beats[1:]) / 2
        beats = np.sort(np.concatenate([beats, mids]))
        note = "doubled (read as half time)"
    return bpm, beats, note


def _downbeat_phase(audio: np.ndarray, beats: np.ndarray) -> int:
    """Guess which of every 4 beats is the '1' by where the low end hits hardest."""
    lp = es.LowPass(cutoffFrequency=150)(audio)
    win = int(0.05 * SR)
    strength = np.array([
        np.sqrt(np.mean(lp[int(b * SR):int(b * SR) + win] ** 2)) if int(b * SR) + win < len(lp) else 0
        for b in beats
    ])
    scores = [strength[p::4].mean() if len(strength[p::4]) else 0 for p in range(4)]
    return int(np.argmax(scores))


_tracker = None


def _beat_tracker():
    global _tracker
    if _tracker is None:
        from beat_this.inference import Audio2Beats
        # A manually downloaded model in helper/models/ wins over the auto-download.
        local = Path(__file__).parent / "models" / "final0.ckpt"
        ckpt = str(local) if local.exists() else "final0"
        # CPU (1 to 1.5 s slower per song): stem splitting holds the GPU meanwhile, and two models on MPS at once crash it.
        _tracker = Audio2Beats(checkpoint_path=ckpt, device="cpu", dbn=False)
    return _tracker


def _fit_grid(beats: np.ndarray, downbeats: np.ndarray, duration: float):
    """Fit a steady 4/4 grid to the tracker's beats and bar starts.

    Afrobeats and amapiano are produced to a click, so a fixed grid is more
    useful for mixing than the tracker's slightly jittery raw beats.
    Returns (bpm, grid beats, grid downbeats, fit error in ms).
    """
    # Find the beat length (within 3% of the median gap) and offset whose grid
    # the beats line up with most tightly, measured as phase concentration.
    med = float(np.median(np.diff(beats)))
    best = (-1.0, med, 0.0)
    for beat_len in np.linspace(med * 0.97, med * 1.03, 1201):
        z = np.exp(2j * np.pi * beats / beat_len).mean()
        if abs(z) > best[0]:
            best = (abs(z), beat_len, np.angle(z) / (2 * np.pi) * beat_len)
    _, beat_len, b0 = best
    resid = (beats - b0 + beat_len / 2) % beat_len - beat_len / 2
    err_ms = float(np.median(np.abs(resid)) * 1000)
    # Which of every 4 grid beats is the "1": the one most bar starts land on
    db_idx = np.round((downbeats - b0) / beat_len).astype(int) % 4
    phase = int(np.bincount(db_idx, minlength=4).argmax()) if len(downbeats) else 0
    first = b0 - np.floor(b0 / beat_len) * beat_len
    grid = np.arange(first, duration, beat_len)
    gidx = np.round((grid - b0) / beat_len).astype(int)
    return 60.0 / beat_len, grid, grid[gidx % 4 == phase], err_ms


def loudness(path: str, seconds: float = 270) -> tuple[float, float]:
    """Integrated loudness (EBU R128, LUFS) and true peak (dBFS) of the part of the song that gets played."""
    log = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-t", str(seconds), "-i", path,
                          "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"], capture_output=True, text=True).stderr
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", log)[-1]), float(re.findall(r"Peak:\s+(-?[\d.]+) dBFS", log)[-1])


def audio_quality(audio: np.ndarray, path: str) -> dict:
    """Real quality from where the sound stops, not what the file claims.

    Lossy encoders cut the highs: ~16 kHz for 128 kbps MP3, ~20 kHz for
    YouTube Opus and 320 kbps MP3, nothing for lossless. A "320 kbps" file
    that stops at 16 kHz was made from a 128 kbps copy.
    """
    n = 4096
    hop = max(len(audio) // 80, 1)
    frames = [audio[i:i + n] * np.hanning(n) for i in range(0, len(audio) - n, hop)]
    rms = np.array([np.sqrt(np.mean(f ** 2)) for f in frames])
    spec = np.mean([np.abs(np.fft.rfft(f)) ** 2 for f, r in zip(frames, rms) if r >= np.median(rms)], axis=0)
    freqs = np.fft.rfftfreq(n, 1 / SR)
    db = 10 * np.log10(spec + 1e-20)
    smooth = np.convolve(db, np.ones(47) / 47, mode="same")  # ~500 Hz
    rel = smooth - np.median(db[(freqs > 2000) & (freqs < 8000)])
    audible = np.where((rel > -25) & (freqs < SR / 2 - 300))[0]
    cutoff = float(freqs[audible[-1]] / 1000) if len(audible) else 0.0

    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                            "stream=codec_name,bit_rate:format=bit_rate", "-of", "json", path],
                           capture_output=True, text=True).stdout
    info = json.loads(probe or "{}")
    stream = (info.get("streams") or [{}])[0]
    kbps = int(stream.get("bit_rate") or info.get("format", {}).get("bit_rate") or 0) // 1000

    if cutoff >= 20.5:
        label = "high (lossless / 320k)"
    elif cutoff >= 19:
        label = "good (≈ YouTube Opus / 256k)"
    elif cutoff >= 17:
        label = "OK (≈ 160–192k)"
    elif cutoff >= 15:
        label = "low (≈ 128k)"
    else:
        label = "very low"
    upscaled = kbps >= 256 and cutoff < 17.5 and stream.get("codec_name") == "mp3"
    return {"cutoff_khz": round(cutoff, 1), "label": label, "codec": stream.get("codec_name"),
            "kbps": kbps, "upscaled": upscaled}


def load_mono(path: str) -> np.ndarray:
    """Decode any format (incl. Opus/WebM from YouTube) to mono float32 at SR via ffmpeg."""
    media.validate_file(Path(path))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-t", str(media.MAX_SECONDS + 1), "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True, check=True).stdout
    media.check_duration(len(raw) / (4 * SR))
    return np.frombuffer(raw, dtype=np.float32).copy()


def analyse(path: str) -> dict:
    audio = load_mono(path)
    duration = len(audio) / SR

    try:
        raw_beats, raw_down = _beat_tracker()(audio, SR)
        tracker = "Beat This"
    except ValueError:  # no Beat This model, so fall back to Essentia
        _, raw_beats, _, _, _ = es.RhythmExtractor2013(method="multifeature")(audio)
        raw_beats = np.asarray(raw_beats, dtype=float)
        raw_down = raw_beats[_downbeat_phase(audio, raw_beats)::4]
        tracker = "Essentia (fallback)"
    bpm, beats, downbeats, grid_err = _fit_grid(np.asarray(raw_beats), np.asarray(raw_down), duration)
    raw_bpm = bpm
    bpm, beats, tempo_note = _fold_tempo(bpm, beats, downbeats[0] if len(downbeats) else 0)
    if tempo_note and len(downbeats):
        downbeats = np.arange(downbeats[0], duration, 240 / bpm)
    # Grid fit error stands in for confidence. Under ~15 ms means a steady, well-tracked beat.
    confidence = grid_err

    key, scale, key_strength = es.KeyExtractor(profileType="edma")(audio)

    # Energy per bar (RMS), normalised 0..1
    bar_energy = []
    for i in range(len(downbeats) - 1):
        seg = audio[int(downbeats[i] * SR):int(downbeats[i + 1] * SR)]
        bar_energy.append(float(np.sqrt(np.mean(seg ** 2))) if len(seg) else 0.0)
    e = np.array(bar_energy) if bar_energy else np.zeros(1)
    e = (e - e.min()) / (e.max() - e.min() + 1e-9)

    phrases = []
    for i in range(0, len(downbeats) - 1, PHRASE_BARS):
        end_i = min(i + PHRASE_BARS, len(downbeats) - 1)
        phrases.append({
            "start": round(float(downbeats[i]), 3),
            "end": round(float(downbeats[end_i]), 3),
            "energy": round(float(e[i:end_i].mean()), 3),
        })

    lufs, true_peak = loudness(path)
    return {
        "duration": round(duration, 2),
        "bpm": round(bpm, 2),
        "raw_bpm": round(raw_bpm, 2),
        "tempo_note": tempo_note,
        "beat_error_ms": round(float(confidence), 1),
        "beat_tracker": tracker,
        "quality": audio_quality(audio, path),
        "lufs": lufs,
        "true_peak": true_peak,
        "beats": [round(float(b), 3) for b in beats],
        "downbeats": [round(float(b), 3) for b in downbeats],
        "key": f"{key} {scale}",
        "camelot": camelot(key, scale),
        "key_strength": round(float(key_strength), 2),
        "bar_energy": [round(float(x), 3) for x in e],
        "phrases": phrases,
    }


def refine_grid(result: dict, drums: np.ndarray) -> None:
    """Nudge the beat grid onto the drum hits, using the drum stem (mono, SR).

    Afrobeats drums are syncopated, so instead of the beat we line up the
    16th-note grid: wherever the hits fall in the bar, they sit on 16ths.
    """
    import librosa
    hop = 64
    onset = np.clip(librosa.onset.onset_strength(y=drums, sr=SR, hop_length=hop), 0, None)
    t = np.arange(len(onset)) * hop / SR
    beat = 60.0 / result["bpm"]
    sixteenth = beat / 4
    z = np.sum(onset * np.exp(2j * np.pi * (t - result["beats"][0]) / sixteenth))
    shift = float(np.angle(z) / (2 * np.pi) * sixteenth)
    result["grid_shift_ms"] = round(shift * 1000, 1)
    move = lambda xs: [round(x + shift, 3) for x in xs]
    result["beats"], result["downbeats"] = move(result["beats"]), move(result["downbeats"])
    for p in result["phrases"]:
        p["start"], p["end"] = round(p["start"] + shift, 3), round(p["end"] + shift, 3)


def _db(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9))


def _guess_genre(result: dict, path: str, found: list | None, log_drum: bool) -> None:
    # The genre comes from the file's tag, else the online lookup (`found`), else a
    # guess from the audio. Stores list amapiano as "Dance", so its log-drum bass
    # (only measurable once the stems are split) decides between amapiano and house.
    tag, bpm = genre.file_tag(path), result["bpm"]
    if genre.from_text(tag):
        g, why = genre.from_text(tag), f"file tag '{tag}'"
    elif found:
        g, why = found[0], f"'{found[1]}' on {found[2] if len(found) > 2 else 'Apple Music'}"
        if g == "house" and log_drum:
            g, why = "amapiano", why + ", with amapiano's log-drum bass"
    elif log_drum:
        g, why = "amapiano", "heavy log-drum bass at amapiano tempo"
    elif not 90 <= bpm <= 130:
        g, why = "hiphop", "tempo outside the Afrobeats range"
    else:
        g, why = "afrobeats", "lighter bass / Afrobeats tempo"
    result["genre_guess"], result["genre_reason"] = g, why


def add_plan_features(result: dict, path: str, found: list | None = None) -> None:
    """Genre guess and groove before the stems exist, so the song can be placed in a set.
    add_set_features replaces them once the stems are split."""
    _guess_genre(result, path, found, log_drum=False)
    loose = result["beat_error_ms"] > 25
    result["groove"], result["groove_note"] = not loose, "loose tempo" if loose else None


def add_set_features(result: dict, path: str, drums: np.ndarray, bass: np.ndarray, found: list | None = None) -> None:
    """Energy signals and a genre guess, used to order songs in a set (stems mono, SR)."""
    import librosa
    hits = librosa.onset.onset_detect(y=drums, sr=SR, units="time", hop_length=256)
    beats = len(drums) / SR * result["bpm"] / 60
    result["drum_density"] = round(len(hits) / max(beats, 1), 2)  # drum hits per beat
    result["drums_db"], result["bass_db"] = round(_db(drums), 1), round(_db(bass), 1)

    log_drum = 108 <= result["bpm"] <= 118 and result["bass_db"] - result["drums_db"] > -3.5
    _guess_genre(result, path, found, log_drum)

    # Beat-matching can't work on a wobbly beat grid (live, rubato) or on barely any
    # drums, so those songs get a plain crossfade instead of a stem blend. Drums and
    # bass count together, because stem splitting puts hip-hop's 808 kick in the bass.
    beat_db = 10 * np.log10(10 ** (result["drums_db"] / 10) + 10 ** (result["bass_db"] / 10))
    loose, drumless = result["beat_error_ms"] > 25, beat_db - result.get("lufs", beat_db) < -15
    result["groove"] = not (loose or drumless)
    result["groove_note"] = "loose tempo" if loose else "barely any drums" if drumless else None


HIT_LENGTH = {"mid": 0.25, "high": 0.12}  # seconds kept of each kind of hit


def extract_hits(drums: np.ndarray, folder: Path, url_base: str) -> dict:
    """One clean snare/clap ("mid") and hat/shaker ("high") from a song's drum
    stem (stereo, SR), saved as short WAVs for the beat layer.

    Every hit is sorted by where its energy sits; of each kind, the one kept is
    loud, preceded by quiet, and not overlapped by the next hit. Returns
    {kind: url} for the kinds found.
    """
    import librosa
    mono = drums.mean(axis=1)
    onsets = librosa.onset.onset_detect(y=mono, sr=SR, units="samples", hop_length=256, backtrack=True)
    freqs = np.fft.rfftfreq(4096, 1 / SR)
    best = {}
    for i, o in enumerate(onsets):
        nxt = onsets[i + 1] if i + 1 < len(onsets) else len(mono)
        seg = mono[o:o + 4096]
        if len(seg) < 4096:
            break
        spec = np.abs(np.fft.rfft(seg * np.hanning(4096))) ** 2
        total = spec.sum() + 1e-12
        low, high = spec[freqs < 150].sum() / total, spec[freqs > 5000].sum() / total
        kind = "high" if high > 0.45 else "mid" if low < 0.3 else None  # kicks (mostly low) aren't used
        if not kind or nxt - o < HIT_LENGTH[kind] * SR:
            continue
        peak = np.abs(seg[:int(0.03 * SR)]).max()
        before = np.sqrt(np.mean(mono[max(0, o - int(0.05 * SR)):o] ** 2)) + 1e-6
        score = peak * min(peak / before, 20)
        if score > best.get(kind, (0, 0))[0]:
            best[kind] = (score, o)
    out_dir = folder / "hits"
    out_dir.mkdir(exist_ok=True)
    urls = {}
    for kind, (_, o) in best.items():
        start = max(0, o - int(0.002 * SR))
        hit = drums[start:start + int(HIT_LENGTH[kind] * SR)].copy()
        fade = int(len(hit) * 0.3)
        hit[-fade:] *= np.linspace(1, 0, fade)[:, None]
        hit *= 0.9 / (np.abs(hit).max() + 1e-9)
        sf.write(out_dir / f"{kind}.wav", hit, SR, subtype="PCM_16")
        urls[kind] = f"{url_base}/hits/{kind}.wav"
    return urls


def add_vocal_activity(result: dict, vocals: np.ndarray) -> None:
    """Mark how much singing is in each phrase and each beat, from the vocal stem (mono, SR)."""
    rms_all = float(np.sqrt(np.mean(vocals ** 2))) + 1e-9
    for p in result["phrases"]:
        seg = vocals[int(p["start"] * SR):int(p["end"] * SR)]
        level = float(np.sqrt(np.mean(seg ** 2))) / rms_all if len(seg) else 0.0
        p["vocals"] = round(min(level, 2.0) / 2.0, 3)
    # Per beat: the share of it with singing, i.e. above a level 18 dB under the
    # song's loud vocal (95th percentile). Lets the mixer avoid cutting a word off.
    hop = 512
    n = len(vocals) // hop
    db = 20 * np.log10(np.sqrt(np.mean(vocals[:n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-9)
    on = db > max(np.percentile(db, 95) - 18, -50)  # with a floor, so an almost silent stem counts as no singing
    f = lambda t: max(0, int(t * SR / hop))
    result["vocal_beats"] = [round(float(on[f(a):f(b)].mean()), 2) if f(b) <= n else 0.0
                             for a, b in zip(result["beats"], result["beats"][1:])]


def suggest_exit(result: dict, cap: float = 240.0, blend_bars: int = 16) -> dict | None:
    """Pick where to start mixing out so the blend finishes by the cap.

    Prefers a phrase boundary right after a high-energy, vocal-heavy phrase
    (the hook has played) and before a quieter-vocal phrase (no lyric cut-off).
    """
    bar = 4 * 60.0 / result["bpm"]
    latest_start = cap - blend_bars * bar
    if result["duration"] <= cap:
        return {"time": None, "reason": "song is under the cap; mix at its outro"}
    phrases = result["phrases"]
    best, best_score = None, -1e9
    for prev, nxt in zip(phrases, phrases[1:]):
        t = nxt["start"]
        if t < 120 or t > latest_start:
            continue
        score = prev["energy"] + prev.get("vocals", 0) - 1.5 * nxt.get("vocals", 0) + t / cap * 0.3
        if score > best_score:
            best, best_score = t, score
    if best is None:
        return {"time": round(latest_start, 2), "reason": "no good phrase found; latest safe point"}
    return {"time": round(best, 2), "reason": "after a hook, before the next vocal line"}
