"""Bounds shared by imports and every full-original decode."""
import json
import math
import subprocess
from pathlib import Path

MAX_SECONDS = 600
MAX_BYTES = 128 * 1024 * 1024


class MediaError(ValueError):
    pass


def check_size(size: int) -> None:
    if size > MAX_BYTES:
        raise MediaError("Songs must be 128 MiB or smaller.")


def check_duration(seconds: float) -> None:
    if not math.isfinite(seconds) or not 0 < seconds <= MAX_SECONDS:
        raise MediaError("Songs must be 10 minutes or shorter and have a readable duration.")


def validate_file(path: Path) -> None:
    check_size(path.stat().st_size)
    try:
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "json", str(path)], capture_output=True, check=True, timeout=20)
        duration = float(json.loads(probe.stdout)["format"]["duration"])
    except (subprocess.SubprocessError, KeyError, ValueError, TypeError) as e:
        raise MediaError("Couldn't read this audio file's duration.") from e
    check_duration(duration)
