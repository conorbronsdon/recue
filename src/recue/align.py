"""Work out which stretches of the old audio survive in the new audio.

1. Short probes from the old audio are located in the new audio by
   cross-correlation. Each hit is a vote for an offset (new time - old time).
2. A Viterbi pass then assigns every 20 ms frame of the old audio to one of
   those offsets, or to "not in the new audio". Changing state costs
   something, so noise cannot flip it, but the edges land where the sound
   itself stops matching.
"""

from __future__ import annotations

import os

import numpy as np
from scipy.fft import irfft, next_fast_len, rfft

from .audio import FPS
from .timemap import Span, TimeMap

BANDS = 10
WORKERS = min(4, os.cpu_count() or 1)
PROBE = 5 * FPS
STEP = 5 * FPS // 2
MIN_SCORE = 0.5  # correlation needed to trust a probe
MIN_MARGIN = 0.1  # and its lead over the next best place
TRACK_SCORE = 0.65  # good enough to keep the previous offset without a search
LEVEL = 0.35  # frame similarity that counts as neither match nor mismatch
SWITCH = 12.0  # cost of changing state, about 0.4 s of perfect match
REACH = 30 * FPS  # how far from its votes an offset may be used
MIN_SPAN = FPS  # ignore matches shorter than this
EDGE = FPS  # how far an edge may move when it is settled
OVERLAP = 3 * FPS  # largest overlap treated as a short cut, not a reordering


class NoMatch(Exception):
    """The two files do not look like versions of the same recording."""


class _Finder:
    def __init__(self, new: np.ndarray):
        self.new = new
        self.size = next_fast_len(new.shape[1] + PROBE, real=True)
        self.spectrum = rfft(new, self.size, axis=1, workers=WORKERS)
        total = np.concatenate([[0.0], np.cumsum((new**2).sum(0), dtype=np.float64)])
        self.norm = np.sqrt(np.maximum(total[PROBE:] - total[:-PROBE], 1.0))

    def at(self, probe: np.ndarray, start: int) -> float:
        if start < 0 or start + PROBE > self.new.shape[1]:
            return 0.0
        dot = float((probe * self.new[:, start : start + PROBE]).sum())
        return dot / (self.norm[start] * float(np.linalg.norm(probe)) + 1e-6)

    def search(self, probe: np.ndarray) -> int | None:
        spectrum = rfft(probe, self.size, axis=1, workers=WORKERS)
        scores = irfft((self.spectrum * spectrum.conj()).sum(0), self.size, workers=WORKERS)
        scores = scores[: len(self.norm)] / (self.norm * np.linalg.norm(probe) + 1e-6)
        best = int(scores.argmax())
        top = float(scores[best])
        scores[max(0, best - FPS // 2) : best + FPS // 2] = -1
        return best if top > MIN_SCORE and top - float(scores.max()) > MIN_MARGIN else None


def _votes(old: np.ndarray, new: np.ndarray) -> dict[int, list[int]]:
    """Offsets seen, each with the old-audio frames that voted for it."""
    finder = _Finder(new)
    quiet = 0.1 * np.sqrt(old.shape[0] * PROBE)
    starts = [
        s
        for s in range(0, old.shape[1] - PROBE + 1, STEP)
        if np.linalg.norm(old[:, s : s + PROBE]) > quiet
    ]
    # Unrelated files would need a full search per probe, so check a sample first.
    sample = starts[:: max(1, len(starts) // 60)]
    hits = sum(finder.search(old[:, s : s + PROBE]) is not None for s in sample)
    if hits < max(1, 0.1 * len(sample)):
        raise NoMatch(f"only {hits} of {len(sample)} sampled passages were found in the new audio")

    votes: dict[int, list[int]] = {}
    current: int | None = None
    for s in starts:
        probe = old[:, s : s + PROBE]
        if current is not None:
            near = max((current, current - 1, current + 1), key=lambda o: finder.at(probe, s + o))
            if finder.at(probe, s + near) > TRACK_SCORE:
                current = near
                votes.setdefault(current, []).append(s)
                continue
        found = finder.search(probe)
        if found is not None:
            current = found - s
            votes.setdefault(current, []).append(s)
    return votes


def _similarity(old: np.ndarray, new: np.ndarray, offset: int, a: int, b: int) -> np.ndarray:
    """Per-frame evidence that old[a:b] equals new[a+offset:b+offset]."""
    out = np.full(b - a, -5.0, np.float32)
    lo, hi = max(a, -offset), min(b, new.shape[1] - offset)
    if lo < hi:
        x, y = old[:BANDS, lo:hi], new[:BANDS, lo + offset : hi + offset]
        energy = (x * x).sum(0) + (y * y).sum(0)
        out[lo - a : hi - a] = (2 * (x * y).sum(0) - LEVEL * energy) / (energy + 5.0) + 0.002
    return out


def _path(old: np.ndarray, new: np.ndarray, votes: dict[int, list[int]]) -> list[list[int]]:
    """Best run of offsets as [start, end, offset] in frames."""
    offsets = np.array(sorted(votes))
    first = np.array([min(votes[o]) for o in offsets]) - REACH
    last = np.array([max(votes[o]) for o in offsets]) + PROBE + REACH
    frames, states = old.shape[1], len(offsets) + 1  # the last state is "missing"
    score = np.zeros(states, np.float32)
    source = np.empty(frames, np.int32)
    stayed = np.empty((frames, (states + 7) // 8), np.uint8)
    block = 10 * FPS
    for a in range(0, frames, block):
        b = min(a + block, frames)
        evidence = np.full((b - a, states), -5.0, np.float32)
        evidence[:, -1] = 0
        for k in np.flatnonzero((first < b) & (last > a)):
            evidence[:, k] = _similarity(old, new, int(offsets[k]), a, b)
        for i in range(a, b):
            best = int(score.argmax())
            jump = score[best] - SWITCH
            stay = score >= jump
            source[i] = best
            stayed[i] = np.packbits(stay)
            score = np.where(stay, score, jump) + evidence[i - a]
        score -= score.max()
    runs: list[list[int]] = []
    state = int(score.argmax())
    end = frames
    for i in range(frames - 1, -1, -1):
        if not stayed[i][state >> 3] >> (7 - (state & 7)) & 1:
            runs.append([i, end, state])
            state, end = int(source[i]), i
    runs.append([0, end, state])
    return [
        [a, b, int(offsets[k])]
        for a, b, k in reversed(runs)
        if k < len(offsets) and b - a >= MIN_SPAN
    ]


def _in_order(runs: list[list[int]]) -> list[list[int]]:
    """Heaviest set of runs whose new-audio positions also increase."""
    best = [b - a for a, b, _ in runs]
    back = [-1] * len(runs)
    for i, (a, b, o) in enumerate(runs):
        for j in range(i):
            if a + o >= runs[j][1] + runs[j][2] - OVERLAP and best[j] + b - a > best[i]:
                best[i], back[i] = best[j] + b - a, j
    kept = []
    i = int(np.argmax(best)) if runs else -1
    while i >= 0:
        kept.append(runs[i])
        i = back[i]
    return kept[::-1]


def _edge_evidence(old: np.ndarray, new: np.ndarray, offset: int, a: int, b: int) -> np.ndarray:
    """Running total of the evidence, counting speech against silence as a mismatch.

    Spectral shape says little inside a pause, so an edge could drift anywhere
    in one. Level is only used here: processing often changes the noise floor,
    which must not break up an otherwise good match.
    """
    out = _similarity(old, new, offset, a, b)
    lo, hi = max(a, -offset), min(b, new.shape[1] - offset)
    if lo < hi:
        apart = np.abs(old[BANDS, lo:hi] - new[BANDS, lo + offset : hi + offset])
        out[lo - a : hi - a] -= 0.6 * np.clip(apart - 1, 0, 1)
    return np.concatenate([[0.0], np.cumsum(out, dtype=np.float64)])


def _settle(old: np.ndarray, new: np.ndarray, runs: list[list[int]]) -> list[list[int]]:
    """Place the edges between neighbouring runs exactly.

    When two runs claim the same new audio, the old audio between them was cut:
    slide a gap of that length to wherever both sides then match best. When they
    simply touch, slide the point where one takes over from the other.
    """
    out: list[list[int]] = []
    for run in runs:
        if out:
            prev = out[-1]
            cut = max(0, prev[1] + prev[2] - (run[0] + run[2]))
            gap = run[0] - prev[1] + cut
            if cut or not gap:
                reach = EDGE + cut
                lo, hi = max(prev[0], prev[1] - reach), min(run[1], run[0] + reach)
                if hi - lo <= gap:
                    continue
                left = _edge_evidence(old, new, prev[2], lo, hi)
                right = _edge_evidence(old, new, run[2], lo, hi)
                split = lo + int((left[: hi - lo - gap + 1] - right[gap:]).argmax())
                prev[1], run = split, [split + gap, run[1], run[2]]
        out.append(run)
    return [r for r in out if r[1] > r[0]]


def align(old: np.ndarray, new: np.ndarray, min_match: float = 0.5) -> TimeMap:
    """Build the time map between two feature arrays, or raise NoMatch."""
    if min(old.shape[1], new.shape[1]) < 2 * PROBE:
        raise NoMatch("both files need at least 10 seconds of audio")
    votes = _votes(old[:BANDS], new[:BANDS])
    runs = _settle(old, new, _in_order(_path(old, new, votes))) if votes else []
    spans: list[Span] = []
    for a, b, o in runs:
        spans.append(Span(a / FPS, b / FPS, (a + o) / FPS, (b + o) / FPS))
    result = TimeMap(old.shape[1] / FPS, new.shape[1] / FPS, spans)
    if result.match < min_match:
        raise NoMatch(
            f"only {result.match:.0%} of the shorter file matches (need {min_match:.0%}); "
            "are these two versions of the same episode?"
        )
    return result
