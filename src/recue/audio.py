"""Decode audio with ffmpeg and turn it into features that survive re-encoding."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

RATE = 8000
HOP = 160  # samples per frame: 20 ms
FPS = RATE // HOP
_WINDOW = 400
_NFFT = 512


class AudioError(Exception):
    """The audio could not be read."""


def decode(path: str | Path) -> np.ndarray:
    """Return the first audio stream of a file as 8 kHz mono float samples."""
    if not Path(path).is_file():
        raise AudioError(f"no such file: {path}")
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
        "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-",
    ]  # fmt: skip
    try:
        done = subprocess.run(command, capture_output=True, check=False)
    except FileNotFoundError:
        raise AudioError("ffmpeg was not found; install it and make sure it is on PATH") from None
    if done.returncode or not done.stdout:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        if any("matches no streams" in line for line in detail):
            raise AudioError(f"{path} has no audio track")
        raise AudioError(f"ffmpeg could not read {path}: {detail[-1] if detail else 'no audio'}")
    return np.frombuffer(done.stdout, np.int16).astype(np.float32) / 32768


def features(samples: np.ndarray) -> np.ndarray:
    """Ten log-energy bands per 20 ms frame, with level and EQ differences removed.

    Shape is (11, frames): the bands, then the overall level in units of 10 dB
    relative to the loud parts of the file, which only helps to place edges.
    Quiet frames come out near zero in the bands, so silence is treated as "no
    evidence" and not as a match or a mismatch.
    """
    # Centre each analysis window on its frame so frame i means time i / FPS.
    pad = _WINDOW // 2
    x = np.pad(samples.astype(np.float32), (pad, pad + HOP))
    count = max(1, len(samples) // HOP)
    window = np.hanning(_WINDOW).astype(np.float32)
    edges = np.geomspace(5, 200, 11).astype(int)
    bands = np.empty((10, count), np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(x, _WINDOW)[::HOP][:count]
    for a in range(0, count, 4096):
        power = np.abs(np.fft.rfft(frames[a : a + 4096] * window, _NFFT, axis=1)) ** 2
        bands[:, a : a + 4096] = np.add.reduceat(power[:, :200], edges[:-1], axis=1).T
    total = bands.sum(0)
    level = np.log10(np.maximum(total / max(float(np.percentile(total, 95)), 1e-9), 1e-5))
    # A floor 50 dB under the loud parts keeps codec noise in pauses out of it.
    bands = np.log(bands + max(float(np.percentile(bands, 95)) * 1e-5, 1e-9))
    kernel = np.ones(25, np.float32) / 25
    norm = np.convolve(np.ones(count, np.float32), kernel, "same")[:count] if count > 25 else None
    for band in bands:
        band -= np.convolve(band, kernel, "same") / norm if norm is not None else band.mean()
        band /= max(float(band.std()), 1e-3)
    return np.vstack([bands, level[None]]).astype(np.float32)
