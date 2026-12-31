import numpy as np
import pytest

from recue.audio import RATE


def speechlike(seconds: float, seed: int) -> np.ndarray:
    """Noise whose spectrum jumps around at syllable speed, with pauses."""
    rng = np.random.default_rng(seed)
    out = []
    left = int(seconds * RATE)
    while left > 0:
        n = min(left, int(rng.uniform(0.07, 0.3) * RATE))
        spectrum = np.fft.rfft(rng.normal(size=n))
        knots = np.linspace(0, len(spectrum), 9)
        shape = np.interp(np.arange(len(spectrum)), knots, rng.uniform(-4, 0, 9))
        level = 0.0005 if rng.random() < 0.12 else 0.1
        out.append(np.fft.irfft(spectrum * 10**shape, n) * level)
        left -= n
    return np.concatenate(out).astype(np.float32)


def edit(samples: np.ndarray, edits: list[tuple[float, float, np.ndarray | None]]):
    """Apply (old time, seconds removed, audio added) edits.

    Returns the new audio and the surviving pieces as (old start, old end, new start).
    """
    parts, kept, at, length = [], [], 0, 0
    for time, removed, added in [*edits, (len(samples) / RATE, 0, None)]:
        stop = round(time * RATE)
        if stop > at:
            kept.append((at / RATE, stop / RATE, length / RATE))
            parts.append(samples[at:stop])
            length += stop - at
        at = stop + round(removed * RATE)
        if added is not None:
            parts.append(added)
            length += len(added)
    return np.concatenate(parts), kept


@pytest.fixture(scope="session")
def episode():
    return speechlike(240, seed=1)
