"""The time map: which old times correspond to which new times."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

FORMAT = 1
TINY = 0.1  # seconds; differences smaller than this are not reported as edits


@dataclass(frozen=True)
class Span:
    """A stretch of audio present in both files."""

    old_start: float
    old_end: float
    new_start: float
    new_end: float

    @property
    def offset(self) -> float:
        return self.new_start - self.old_start


@dataclass(frozen=True)
class Gap:
    """What lies between two spans, or before the first or after the last."""

    old_start: float
    old_end: float
    new_start: float
    new_end: float

    @property
    def removed(self) -> float:
        return self.old_end - self.old_start

    @property
    def added(self) -> float:
        return self.new_end - self.new_start

    @property
    def kind(self) -> str:
        if self.removed < TINY and self.added < TINY:
            return "none"
        if self.removed < TINY:
            return "insert"
        return "cut" if self.added < TINY else "replace"

    @property
    def same_length(self) -> bool:
        return abs(self.added - self.removed) < TINY


@dataclass(frozen=True)
class Point:
    """A mapped time. `note` is empty when the time was found in both files."""

    time: float
    note: str = ""


@dataclass
class TimeMap:
    old_duration: float
    new_duration: float
    spans: list[Span]
    names: dict[str, str] = field(default_factory=dict)

    @property
    def match(self) -> float:
        """Share of the shorter file that was found in the other one."""
        shared = sum(s.old_end - s.old_start for s in self.spans)
        return shared / max(min(self.old_duration, self.new_duration), 1e-9)

    @property
    def gaps(self) -> list[Gap]:
        edges = [(0.0, 0.0)]
        for s in self.spans:
            edges += [(s.old_start, s.new_start), (s.old_end, s.new_end)]
        edges.append((self.old_duration, self.new_duration))
        return [Gap(a[0], b[0], a[1], b[1]) for a, b in zip(edges[::2], edges[1::2], strict=True)]

    @property
    def edits(self) -> list[Gap]:
        return [g for g in self.gaps if g.kind != "none"]

    def start(self, t: float, snap: float = 0.1) -> Point:
        """Map a time where something begins.

        At an insert this lands after the inserted audio. `snap` is how far
        before the insert a time may be and still count as "at" it.
        """
        if t > self.old_duration + 1:
            return Point(t + self.new_duration - self.old_duration, "past the end of the old audio")
        for gap in self.gaps:
            if gap.kind == "insert" and gap.old_start - snap <= t < gap.old_start:
                t = gap.old_start
            if t < gap.old_start:
                break
            if t < gap.old_end or (gap.removed < TINY and t <= gap.old_end):
                return self._in_gap(t, gap)
        return Point(t + self._span_at(t).offset)

    def end(self, t: float, snap: float = 0.1) -> Point:
        """Map a time where something ends: at an insert, before the inserted audio."""
        if t > self.old_duration + 1:
            return Point(t + self.new_duration - self.old_duration, "past the end of the old audio")
        for gap in self.gaps:
            if gap.old_start < t < gap.old_end and gap.removed >= TINY:
                return self._in_gap(t, gap)
            if gap.old_start - 1e-6 <= t <= gap.old_end + (snap if gap.kind == "insert" else 0):
                return Point(gap.new_start)
        return Point(t + self._span_at(t).offset)

    def removed(self, a: float, b: float) -> bool:
        """True when everything from a to b is missing from the new audio."""
        return any(
            g.kind in ("cut", "replace")
            and not g.same_length
            and g.old_start - 0.05 <= a
            and b <= g.old_end + 0.05
            for g in self.gaps
        )

    def insert_within(self, a: float, b: float) -> Gap | None:
        """The largest gap with added audio strictly inside a..b, if any."""
        inside = [g for g in self.gaps if g.added >= TINY and a < g.old_start and g.old_end < b]
        return max(inside, key=lambda g: g.added, default=None)

    def _in_gap(self, t: float, gap: Gap) -> Point:
        if gap.removed < TINY:
            return Point(gap.new_end)
        if gap.same_length:
            return Point(gap.new_start + t - gap.old_start, "the audio here was changed")
        if gap.kind == "cut":
            return Point(gap.new_start, "this moment was cut")
        return Point(gap.new_start, "the audio here was replaced")

    def _span_at(self, t: float) -> Span:
        return next((s for s in self.spans if t <= s.old_end), self.spans[-1])

    def to_json(self) -> str:
        spans = [
            [round(v, 3) for v in (s.old_start, s.old_end, s.new_start, s.new_end)]
            for s in self.spans
        ]
        head = {
            "recue_map": FORMAT,
            **self.names,
            "old_duration": round(self.old_duration, 3),
            "new_duration": round(self.new_duration, 3),
            "span_fields": ["old_start", "old_end", "new_start", "new_end"],
        }
        body = json.dumps(head, indent=2, ensure_ascii=False)[:-2]
        rows = ",\n    ".join(json.dumps(s) for s in spans)
        return f'{body},\n  "spans": [\n    {rows}\n  ]\n}}\n'

    @classmethod
    def from_json(cls, text: str) -> TimeMap:
        try:
            data = json.loads(text)
            if data["recue_map"] != FORMAT:
                raise ValueError(f"unsupported map version {data['recue_map']!r}")
            spans = [Span(*map(float, row)) for row in data["spans"]]
            result = cls(float(data["old_duration"]), float(data["new_duration"]), spans)
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
            raise ValueError(f"not a recue map ({error})") from None
        result.names = {k: str(data[k]) for k in ("old", "new") if k in data}
        old = new = -1e-6
        for s in spans:
            if s.old_start < old - 1e-3 or s.new_start < new - 1e-3 or s.old_end <= s.old_start:
                raise ValueError("not a valid recue map: spans are out of order")
            old, new = s.old_end, s.new_end
        if not spans:
            raise ValueError("not a valid recue map: it has no spans")
        return result
