"""Rewrite the timestamps in chapters, transcripts and show notes.

Everything that is not a timestamp is passed through untouched.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

from .timemap import REPLACED, Point, Span, TimeMap

CUE_SNAP = 0.1
LONG_INSERT = 2.0  # seconds of new audio a caption should not stay on screen for
PAUSE = 1.0  # seconds of silence to expect before the next line
MID_LINE = "new audio starts in the middle of this line"
LOST = 0.5  # seconds of missing speech worth a look
CHAPTER_SNAP = 1.0  # chapters are often written in whole seconds


class FormatError(Exception):
    """The file could not be understood."""


@dataclass
class Change:
    old: str
    new: str  # empty when the entry was dropped
    label: str = ""
    note: str = ""


@dataclass
class Result:
    text: str
    changes: list[Change] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)

    @property
    def review(self) -> list[Change]:
        return [c for c in self.changes if c.note]


def clock(seconds: float, digits: int = 0) -> str:
    """Format for people: m:ss, or h:mm:ss from an hour up."""
    units = round(max(seconds, 0) * 10**digits)
    whole, part = divmod(units, 10**digits)
    minutes, sec = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    text = f"{hours}:{minutes:02}:{sec:02}" if hours else f"{minutes}:{sec:02}"
    return text + (f".{part:0{digits}}" if digits else "")


def _label(text: str) -> str:
    text = " ".join(re.sub(r"<[^>]*>", " ", text).split())
    return text if len(text) <= 60 else text[:57] + "..."


# --- captions -------------------------------------------------------------

_STAMP = r"(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}"
_CUE = re.compile(rf"^([ \t]*)({_STAMP})([ \t]*-->[ \t]*)({_STAMP})", re.M)
_INNER = re.compile(rf"<({_STAMP})>")


def _read_stamp(text: str) -> float:
    main, part = re.split("[.,]", text)
    total = 0
    for piece in main.split(":"):
        total = total * 60 + int(piece)
    return total + int(part) / 10 ** len(part)


def _write_stamp(seconds: float, like: str) -> str:
    ms = round(max(seconds, 0) * 1000)
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    sec, ms = divmod(ms, 1000)
    separator = "," if "," in like else "."
    tail = f"{minutes:02}:{sec:02}{separator}{ms:03}"
    if like.count(":") == 2:
        return f"{hours:0{max(2, len(like.split(':')[0]))}}:{tail}"
    return f"{hours:02}:{tail}" if hours else tail


def _lost_note(tm: TimeMap, a: float, b: float) -> str:
    """Why the words spoken from a to b may no longer match the audio, if so."""
    lost, how = tm.lost(a, b)
    if how == "replace" and lost >= CUE_SNAP:
        return REPLACED
    if how and lost >= min(LOST, (b - a) / 2):
        return "part of this line was cut"
    return ""


def _cue_times(tm: TimeMap, a: float, b: float) -> tuple[float, float, str] | None:
    """New start and end for a cue, or None if its audio is gone."""
    if tm.removed(a, b):
        return None
    note = _lost_note(tm, a, b)
    gap = tm.insert_within(a + CUE_SNAP, b - CUE_SNAP, LONG_INSERT)
    if gap:
        # Do not leave a caption up for a whole ad: keep the larger side.
        note = note or MID_LINE
        if gap.old_start - a >= b - gap.old_end:
            b = gap.old_start
        else:
            a = gap.old_end
    start, end = tm.start(a, CUE_SNAP), tm.end(b, CUE_SNAP)
    if end.time <= start.time:
        if b > a:
            return _tiny_cue(tm, a, b, note)
        return start.time, start.time, note or start.note
    past = next((p.note for p in (start, end) if "past the end" in p.note), "")
    return start.time, end.time, note or past


def _tiny_cue(tm: TimeMap, a: float, b: float, note: str) -> tuple[float, float, str]:
    """Place a cue so short that both its ends snapped to an edit, past each other."""

    def shared(s: Span) -> float:
        return min(b, s.old_end) - max(a, s.old_start)

    span = max(tm.spans, key=shared)
    if shared(span) > 0:
        first, last = max(a, span.old_start), min(b, span.old_end)
        return first + span.offset, last + span.offset, note
    # None of it was kept, but something took its place.
    guess = tm.start(a, 0).time
    return guess, guess + b - a, REPLACED


def _word_times(body: str, tm: TimeMap, start: float, end: float) -> str:
    """Move the times inside a cue. WebVTT needs them to rise strictly between its ends."""
    last = round(start, 3)

    def one(m: re.Match[str]) -> str:
        nonlocal last
        new = round(tm.start(_read_stamp(m[1]), CUE_SNAP).time, 3)
        if not last < new < round(end, 3):
            return ""
        last = new
        return f"<{_write_stamp(new, m[1])}>"

    return _INNER.sub(one, body)


def captions(text: str, tm: TimeMap, srt: bool) -> Result:
    """Re-time a WebVTT or SRT file."""
    if not srt and not text.lstrip("\ufeff").startswith("WEBVTT"):
        raise FormatError("does not start with WEBVTT")
    result = Result("")
    pieces = re.split(r"((?:\r?\n[ \t]*){2,})", text)
    out: list[str] = []
    number = 0
    seen = 0
    for i in range(0, len(pieces), 2):
        block, gap = pieces[i], pieces[i + 1] if i + 1 < len(pieces) else ""
        cue = _CUE.search(block)
        comment = re.match(r"NOTE\b|STYLE\b|REGION\b", block)
        if not comment and block.count("-->") != (1 if cue else 0):
            line = next(x for x in block[cue.end() if cue else 0 :].splitlines() if "-->" in x)
            raise FormatError(f"needs a blank line before each caption and valid times: {line!r}")
        if not cue or comment:
            out += [block, gap]
            continue
        seen += 1
        old = cue[2], cue[4]
        words = _label(block[cue.end() :].partition("\n")[2])
        times = _cue_times(tm, _read_stamp(old[0]), _read_stamp(old[1]))
        if times is None:
            result.changes.append(Change(old[0], "", words, "removed: its audio was cut"))
            continue
        start, end, note = times
        stamps = _write_stamp(start, old[0]), _write_stamp(end, old[1])
        head = block[: cue.start()]
        if srt:
            number += 1
            head = re.sub(r"\d+(?=\s*\Z)", str(number), head)

        body = _word_times(block[cue.end() :], tm, start, end)
        out += [f"{head}{cue[1]}{stamps[0]}{cue[3]}{stamps[1]}{body}", gap]
        result.changes.append(Change(old[0], stamps[0], words, note))
    if not seen:
        raise FormatError("no captions found")
    result.text = "".join(out)
    return result


# --- JSON -----------------------------------------------------------------


def _number(item: dict, key: str) -> float:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise FormatError(f'every entry needs a numeric "{key}"')
    return float(value)


def _tidy(seconds: float) -> float | int:
    value = round(max(seconds, 0), 3)
    return int(value) if value == int(value) else value


def _chapter_start(tm: TimeMap, t: float) -> tuple[float, str]:
    # Players and YouTube expect the first chapter at 0:00, even before a pre-roll.
    if t == 0:
        return 0.0, ""
    point = tm.start(t, CHAPTER_SNAP)
    return point.time, point.note


def _end_note(end: Point) -> str:
    return f"end time: {end.note}" if end.note else ""


def _chapters_json(data: dict, tm: TimeMap, result: Result) -> None:
    items = data["chapters"]
    starts = [_number(c, "startTime") for c in items]
    kept = []
    for i, item in enumerate(items):
        t = starts[i]
        later = [s for s in starts if s > t]
        until = _number(item, "endTime") if "endTime" in item else min(later, default=None)
        title = _label(str(item.get("title", "")))
        if tm.removed(t, tm.old_duration if until is None else until):
            result.changes.append(Change(clock(t), "", title, "removed: its audio was cut"))
            continue
        new, note = _chapter_start(tm, t)
        item["startTime"] = _tidy(new)
        if "endTime" in item:
            end = tm.end(until, CHAPTER_SNAP)
            item["endTime"] = _tidy(max(end.time, new))
            note = note or _end_note(end)
        kept.append(item)
        result.changes.append(Change(clock(t), clock(new), title, note))
    data["chapters"] = kept


def _nested(value: object, tm: TimeMap, lo: float, hi: float) -> None:
    """Move word-level times some tools put inside a segment, kept within it."""
    if isinstance(value, dict):
        for key, move in (("startTime", tm.start), ("endTime", tm.end)):
            if key in value:
                value[key] = _tidy(min(max(move(_number(value, key), CUE_SNAP).time, lo), hi))
    if isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            _nested(child, tm, lo, hi)


def _segments_json(data: dict, tm: TimeMap, result: Result) -> None:
    kept = []
    starts = [_number(item, "startTime") for item in data["segments"]]
    for item, a in zip(data["segments"], starts, strict=True):
        words = _label(str(item.get("body", "")))
        times: tuple[float, float, str] | None
        if "endTime" in item:
            times = _cue_times(tm, a, _number(item, "endTime"))
        else:  # it runs until the next one starts
            until = min((s for s in starts if s > a), default=max(a, tm.old_duration))
            point = tm.start(a, CUE_SNAP)
            note = _lost_note(tm, a, until) or point.note
            # An ad in the pause before the next segment is normal; one well before it is not.
            if not note and tm.insert_within(a + CUE_SNAP, until - PAUSE, LONG_INSERT):
                note = MID_LINE
            times = None if tm.removed(a, until) else (point.time, point.time, note)
        if times is None:
            result.changes.append(Change(clock(a), "", words, "removed: its audio was cut"))
            continue
        for child in item.values():
            _nested(child, tm, times[0], times[1] if "endTime" in item else float("inf"))
        item["startTime"] = _tidy(times[0])
        if "endTime" in item:
            item["endTime"] = _tidy(times[1])
        kept.append(item)
        result.changes.append(Change(clock(a), clock(times[0]), words, times[2]))
    data["segments"] = kept


def json_file(text: str, tm: TimeMap) -> Result:
    """Re-time Podcasting 2.0 chapters or a Podcasting 2.0 JSON transcript."""
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except json.JSONDecodeError as error:
        raise FormatError(f"not valid JSON: {error}") from None
    result = Result("")
    handlers: dict[str, Callable] = {"chapters": _chapters_json, "segments": _segments_json}
    for key, handler in handlers.items():
        items = data.get(key) if isinstance(data, dict) else None
        if isinstance(items, list) and items and all(isinstance(c, dict) for c in items):
            handler(data, tm, result)
            indent = re.search(r"\n([ \t]+)\S", text)
            result.text = json.dumps(
                data, ensure_ascii=False, indent=indent[1] if indent else None
            ) + ("\n" if text.endswith("\n") else "")
            return result
    raise FormatError('expected Podcasting 2.0 "chapters" or transcript "segments"')


# --- show notes and chapter lists -------------------------------------------

_TIME = r"(?<![\d:.])(?:\d{1,2}:)?\d{1,3}:[0-5]\d(?!:?\d|\.\d|\s*[ap]\.?m\b)"
_ANY = re.compile(_TIME, re.I)
# A time that opens a line, or follows a block-level tag, with optional bullets
# and brackets before it. "START - END" ranges count as one marker.
_MARKER = re.compile(
    r"((?:^|<br\s*/?>|<(?:p|div|li|td|h[1-6])\b[^>]*>)"
    r"(?:[ \t\xa0>#|*_\-\ufeff\u2013\u2014\u2022(\[]|&nbsp;|\d+[.)][ \t]"
    r"|<(?:a|b|strong|em|span)\b[^>]*>)*)"
    rf"({_TIME})(?:([ \t]*(?:-|\u2013|\u2014|to)[ \t]*)({_TIME}))?",
    re.I | re.M,
)


def _read_clock(text: str) -> int:
    total = 0
    for piece in text.split(":"):
        total = total * 60 + int(piece)
    return total


def _write_clock(seconds: float, like: str) -> str:
    text = clock(seconds)
    if like.count(":") == 2 and text.count(":") == 1:
        text = "0:" + text.zfill(5)
    width = len(like.split(":")[0])
    first, rest = text.split(":", 1)
    return f"{first.zfill(width) if like[0] == '0' and width > 1 else first}:{rest}"


def _title_at(text: str, position: int) -> str:
    """The rest of the line or list item after a timestamp."""
    line = re.split(r"\n|<br|</(?:p|div|li|td|h\d)>", text[position:], maxsplit=1, flags=re.I)[0]
    return _label(line).lstrip(")]*_-\u2013\u2014 ")


def chapter_list(text: str) -> list[tuple[float, str]]:
    """The times that open a line in show notes, with the text beside them."""
    return [(_read_clock(m[2]), _title_at(text, m.end())) for m in _MARKER.finditer(text)]


def notes(text: str, tm: TimeMap, every: bool = False) -> Result:
    """Re-time a plain-text, Markdown or HTML chapter list or show notes."""
    result = Result("")
    markers = list(_MARKER.finditer(text))
    starts = sorted({_read_clock(m[2]) for m in markers})
    pieces: list[str] = []
    position = 0
    skipped = 0

    def loose(chunk: str) -> str:
        """Times in running text: rewritten only when asked."""
        nonlocal skipped

        def one(m: re.Match[str]) -> str:
            nonlocal skipped
            if not every:
                skipped += 1
                return m[0]
            t = _read_clock(m[0])
            new, note = _chapter_start(tm, t)
            shown = _write_clock(new, m[0])
            around = _label(chunk[max(0, m.start() - 25) : m.end() + 25])
            result.changes.append(Change(m[0], shown, f"...{around}...", note))
            return shown

        return _ANY.sub(one, chunk)

    for m in markers:
        t = _read_clock(m[2])
        until = _read_clock(m[4]) if m[4] else next((s for s in starts if s > t), None)
        new, note = _chapter_start(tm, t)
        if tm.removed(t, tm.old_duration if until is None else until):
            # Deleting a line of someone's notes is their call, so flag it.
            note = "all of its audio was cut; delete this line?"
        shown = _write_clock(new, m[2])
        # The end of a match is the start of the text up to the next marker.
        pieces += [loose(text[position : m.start()]), m[1], shown]
        if m[4]:
            end = tm.end(until, CHAPTER_SNAP)
            pieces += [m[3], _write_clock(max(end.time, new), m[4])]
            note = note or _end_note(end)
        position = m.end()
        result.changes.append(Change(m[2], shown, _title_at(text, position), note))
    pieces.append(loose(text[position:]))
    if not result.changes and not skipped:
        raise FormatError("no timestamps found")
    if skipped:
        result.notices.append(
            f"left {skipped} timestamp(s) in running text alone; use --all-times to move them too"
        )
    links = len(re.findall(r"[?&#](?:t|start)=\d", text))
    if links:
        result.notices.append(f"left {links} link(s) with a t= or start= time alone; check them")
    result.text = "".join(pieces)
    return result


SUPPORTED = (".vtt", ".srt", ".json", ".txt", ".md", ".markdown", ".html", ".htm")


def retime(name: str, text: str, tm: TimeMap, every: bool = False) -> Result:
    """Re-time a file, choosing the format from its extension."""
    kind = Path(name).suffix.lower()
    if kind in (".vtt", ".srt"):
        return captions(text, tm, srt=kind == ".srt")
    if kind == ".json":
        return json_file(text, tm)
    if kind in SUPPORTED:
        return notes(text, tm, every)
    raise FormatError(f"unsupported file type; expected one of {' '.join(SUPPORTED)}")
