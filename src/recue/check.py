"""recue check: find published episodes whose times no longer fit.

Nothing here changes an episode. The quick checks use only the text that is
already published, so they can say that two lists disagree but not always
which one is wrong. --listen compares the audio to settle it.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from .align import NoMatch, align
from .audio import AudioError, decode, features
from .cli import _write
from .formats import CHAPTER_SNAP, clock
from .published import (
    MIN_CHAPTERS,
    Chapter,
    Episode,
    PublishedError,
    Video,
    read_chapter_files,
    read_feed,
    read_served_lengths,
    read_videos,
    save_audio,
)
from .timemap import Span, TimeMap

STATE = 1
SAME_LENGTH = 1.0  # feeds round durations to whole seconds
PROBLEM, NOTE, FINE = "problem", "note", "fine"

Pair = tuple[float, float, str]  # time in one list, time in the other, title


@dataclass
class Finding:
    level: str
    text: str
    rows: list[str]


def _key(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.casefold())


def pair_up(a: list[Chapter], b: list[Chapter]) -> list[Pair]:
    """Chapters with the same title in both lists, in order."""
    left, right = [_key(t) for _, t in a], [_key(t) for _, t in b]
    blocks = SequenceMatcher(None, left, right, autojunk=False).get_matching_blocks()
    return [
        (a[i + n][0], b[j + n][0], a[i + n][1])
        for i, j, size in blocks
        for n in range(size)
        if left[i + n]
    ]


def common_titles(episodes: list[Episode]) -> set[str]:
    """Chapter titles that more than one episode uses, such as "Intro"."""
    counts = Counter(key for e in episodes for key in {_key(title) for _, title in e.chapters})
    return {key for key, count in counts.items() if count > 1}


def find_video(episode: Episode, videos: list[Video], common: set[str]) -> Video | None:
    """The video that shares the most chapter titles, if it is clearly this episode."""
    chapters = episode.chapters

    def fits(video: Video) -> bool:
        pairs = pair_up(chapters, video.chapters)
        if len(pairs) < max(MIN_CHAPTERS, min(len(chapters), len(video.chapters)) / 2):
            return False
        # Recurring segment names fit every episode, so something has to be its own.
        own = any(_key(title) not in common for _, _, title in pairs)
        return own or _key(video.title) == _key(episode.title)

    def score(video: Video) -> tuple[int, float]:
        shared = len(pair_up(chapters, video.chapters))
        return shared, -abs(video.duration - episode.duration)

    return max(filter(fits, videos), key=score, default=None)


def too_late(chapters: list[Chapter], duration: float, slack: float) -> list[Chapter]:
    return [c for c in chapters if duration and c[0] > duration + slack]


def order_problems(chapters: list[Chapter], episode: Episode, slack: float) -> list[str]:
    rows = []
    ends = "the episode ends at" if episode.served else "the feed says the episode ends at"
    duration = episode.served or episode.duration
    for (before, _), (time, title) in itertools.pairwise(chapters):
        if time < before:
            rows.append(f"{clock(time)} {title}: comes after {clock(before)}")
    for time, title in too_late(chapters, duration, slack):
        rows.append(f"{clock(time)} {title}: {ends} {clock(duration)}")
    return rows


def _blips(offsets: list[float], slack: float) -> set[int]:
    """Entries whose offset leaves the trend and then comes back to it.

    An edit moves every later chapter too, so a shift that undoes itself is
    more likely to be a wrong time.
    """
    runs: list[list[int]] = []
    for i, offset in enumerate(offsets):
        if runs and abs(offset - offsets[runs[-1][-1]]) <= slack:
            runs[-1].append(i)
        else:
            runs.append([i])
    found: set[int] = set()
    for before, run, after in zip(runs, runs[1:], runs[2:], strict=False):
        if abs(offsets[before[-1]] - offsets[after[0]]) <= slack:
            found.update(run)
    return found


def _rows(pairs: list[Pair], names: tuple[str, str]) -> list[str]:
    return [f"{names[0]} {clock(a)}, {names[1]} {clock(b)}  {title}" for a, b, title in pairs]


def compare(pairs: list[Pair], gap: float | None, slack: float, names: tuple[str, str]) -> Finding:
    """Judge two lists for the same episode. gap is how much longer the second version is."""
    # Players want a chapter at 0:00 whatever plays there, so that pair says nothing.
    pairs = [p for p in pairs if p[0] or p[1]]
    offsets = [b - a for a, b, _ in pairs]
    moved = [p for p, offset in zip(pairs, offsets, strict=True) if abs(offset) > slack]
    if gap is not None and abs(gap) <= slack:
        if not moved:
            return Finding(FINE, "", [])
        text = f"same length on both, but {len(moved)} of {len(pairs)} chapter times differ"
        return Finding(PROBLEM, text, _rows(moved, names))
    blips = _blips(offsets, slack)
    if blips:
        text = f"{len(blips)} of {len(pairs)} chapter times are out of step with the rest"
        return Finding(PROBLEM, text, _rows([pairs[i] for i in sorted(blips)], names))
    if gap is None:
        if not moved:
            return Finding(FINE, "", [])
        text = f"{len(moved)} of {len(pairs)} chapter times differ, and the lengths are not known"
        return Finding(NOTE, text, _rows(moved, names))
    longer = f"the {names[1]} version is {abs(gap):.0f}s {'longer' if gap > 0 else 'shorter'}"
    if not moved:
        text = f"{longer}, but the chapter times are the same; fine if only the ending differs"
        return Finding(NOTE, text, [])
    if abs(offsets[-1] - gap) <= slack:
        # Steps in one direction that add up to the difference look like edits.
        steps = [b - a for a, b in itertools.pairwise([0, *offsets])]
        if all(step * (1 if gap > 0 else -1) >= -slack for step in steps):
            return Finding(FINE, "", [])
        text = f"{longer}, but the chapter times move both ways; fine if it was cut and added to"
        return Finding(NOTE, text, _rows(moved, names))
    text = f"{longer}, but its last chapter is {offsets[-1]:+.0f}s; fine if the ending differs too"
    return Finding(NOTE, text, [])


def judge(pairs: list[Pair], tm: TimeMap, slack: float) -> Finding:
    """Judge podcast and YouTube times against where the audio really is."""
    wrong, unsure = [], []
    for a, b, title in pairs:
        if not a and not b:
            continue
        place = tm.start(a, CHAPTER_SNAP)
        row = f"podcast {clock(a)} is at {clock(place.time)} on YouTube, which lists {clock(b)}"
        if place.note:
            unsure.append(f"podcast {clock(a)}, YouTube {clock(b)}  {title}  [! {UNSURE}]")
        elif abs(place.time - b) > slack:
            wrong.append(f"{row}  {title}")
    if wrong:
        text = f"listened: {len(wrong)} of {len(pairs)} chapters point at different audio"
        return Finding(PROBLEM, text, wrong + unsure)
    if unsure:
        text = f"listened: {len(unsure)} of {len(pairs)} chapters could not be placed"
        return Finding(NOTE, text, unsure)
    return Finding(FINE, "listened: every shared chapter points at the same audio", [])


UNSURE = "that audio is not in the video"


def reverse(tm: TimeMap) -> TimeMap:
    spans = [Span(s.new_start, s.new_end, s.old_start, s.old_end) for s in tm.spans]
    result = TimeMap(tm.new_duration, tm.old_duration, spans)
    result.names = {"old": tm.names["new"], "new": tm.names["old"]}
    return result


def listen(episode: Episode, video: Video) -> TimeMap:
    with tempfile.TemporaryDirectory(prefix="recue-") as folder:
        podcast, youtube = save_audio(episode, video, Path(folder))
        tm = align(features(decode(podcast)), features(decode(youtube)))
    tm.names = {"old": f"podcast: {episode.title}", "new": f"YouTube: {video.id}"}
    return tm


def _save_maps(folder: Path, episode: Episode, tm: TimeMap) -> list[str]:
    name = re.sub(r"\W+", "-", episode.title.lower()).strip("-")[:50] or "episode"
    lines = []
    for suffix, each in (("podcast-to-youtube", tm), ("youtube-to-podcast", reverse(tm))):
        target = folder / f"{name}.{suffix}.map.json"
        if target.exists():
            lines.append(f"{target} already exists, left alone")
        else:
            _write(target, each.to_json())
            lines.append(f"saved {target}")
    return lines


# --- memory between runs ------------------------------------------------------


def _record(episode: Episode) -> dict:
    return {
        "title": episode.title,
        "size": episode.size,
        "duration": episode.duration,
        "chapters": [[t, title] for t, title in episode.chapters],
    }


def load_state(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
        episodes = data["episodes"]
        if data["recue_check"] != STATE:
            raise ValueError("unknown version")
        for old in episodes.values():
            old["size"], old["duration"] = int(old["size"]), float(old["duration"])
            old["chapters"] = [[float(t), str(title)] for t, title in old["chapters"]]
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise PublishedError(f"{path} is not a file written by recue check ({error})") from None
    return episodes


def _unmoved(old: dict, episode: Episode) -> bool:
    """True if no chapter moved. Adding, dropping or swapping chapters fixes nothing."""
    before = [(t, title) for t, title in old["chapters"]]
    if not (before and episode.chapters):
        return False
    pairs = pair_up(before, episode.chapters)
    if pairs:
        return all(a == b for a, b, _ in pairs)
    was, now = {t for t, _ in before}, {t for t, _ in episode.chapters}
    return now <= was or was <= now


def _forgetful(old: dict, episode: Episode) -> bool:
    """True if the feed now says less than before, which must not wipe the record."""
    if old["chapters"] and not episode.chapters:
        return True
    return _unmoved(old, episode) and bool(old["duration"]) and not episode.duration


def since_last(old: dict, episode: Episode) -> Finding:
    """Compare an episode with what it was when its times were last believed."""
    if not _unmoved(old, episode):
        return Finding(FINE, "", [])
    if old["duration"] and episode.duration:
        change = episode.duration - old["duration"]
        if abs(change) > SAME_LENGTH:
            text = (
                f"the audio went from {clock(old['duration'])} to {clock(episode.duration)}, "
                "but the chapter times did not change"
            )
            return Finding(PROBLEM, text, [])
    if old["size"] and episode.size and old["size"] != episode.size:
        return Finding(NOTE, "the audio file was replaced by one of the same length", [])
    return Finding(FINE, "", [])


# --- the command ----------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recue check",
        description="Find published episodes whose chapter times no longer fit. Changes nothing.",
        epilog="exit codes: 0 no problems, 1 error, 2 bad usage, 4 problems found",
    )
    parser.add_argument("feed", help="RSS feed address or file")
    parser.add_argument(
        "--youtube", metavar="URL", help="channel or playlist to compare with (needs yt-dlp)"
    )
    parser.add_argument(
        "--listen", action="store_true",
        help="download the audio of episodes that differ and compare it (needs --youtube)",
    )  # fmt: skip
    parser.add_argument(
        "--maps", type=Path, metavar="DIR", help="with --listen, save maps for recue apply here"
    )
    parser.add_argument(
        "--state", type=Path, metavar="FILE", help="remember episodes here to spot replaced audio"
    )
    parser.add_argument(
        "--accept", action="store_true", help="with --state, the times are right as they are now"
    )
    parser.add_argument("--last", type=int, metavar="N", help="only the first N in the feed")
    parser.add_argument(
        "--tolerance", type=float, default=2, metavar="SEC",
        help="ignore differences up to this (default: 2)",
    )  # fmt: skip
    return parser


def _progress(text: str) -> None:
    print(f"recue: {text}", file=sys.stderr, flush=True)


def _report(title: str, findings: list[Finding]) -> None:
    print(f"\n{title}")
    for finding in findings:
        print(f"  {'!' if finding.level == PROBLEM else '-'} {finding.text}")
        for row in finding.rows:
            print(f"      {row}")


def _check_video(args: argparse.Namespace, episode: Episode, video: Video) -> Finding:
    pairs = pair_up(episode.chapters, video.chapters)
    length = episode.served or episode.duration
    gap = video.duration - length if length and video.duration else None
    finding = compare(pairs, gap, args.tolerance, ("podcast", "YouTube"))
    # Lengths that add up make a list plausible, not right, so --listen checks those too.
    same = gap is not None and abs(gap) <= args.tolerance and finding.level == FINE
    if same or not args.listen:
        return finding
    _progress(f"listening to {episode.title}")
    try:
        tm = listen(episode, video)
    except (NoMatch, AudioError, PublishedError, OSError) as error:
        failure = f"could not compare the audio: {error}"
        if finding.level == FINE:
            return Finding(NOTE, failure, [])
        finding.rows.append(failure)
        return finding
    finding = judge(pairs, tm, args.tolerance)
    if args.maps and finding.level == PROBLEM:
        finding.rows += _save_maps(args.maps, episode, tm)
    return finding


def run(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.listen and not args.youtube:
        parser.error("--listen needs --youtube")
    if args.maps and not args.listen:
        parser.error("--maps needs --listen")
    if args.accept and not args.state:
        parser.error("--accept needs --state")
    if args.last is not None and args.last < 1:
        parser.error("--last must be at least 1")
    if not 0 <= args.tolerance < 60:
        parser.error("--tolerance must be between 0 and 60")
    try:
        return _run(args)
    except PublishedError as error:
        print(f"recue: {error}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    # Read the state first: a wrong file name should fail before the slow part.
    state = load_state(args.state) if args.state else {}
    episodes = read_feed(args.feed)
    guids = Counter(e.guid for e in episodes)
    feed, episodes = episodes, episodes[: args.last]
    # Telling recurring chapter titles from an episode's own takes the whole feed.
    failures = read_chapter_files(feed if args.youtube else episodes)
    unread = {id(e): reason for e, reason in failures}
    common = common_titles(feed)
    with_chapters = [e for e in episodes if e.chapters]
    videos: list[Video] = []
    failed = 0
    if args.youtube and with_chapters:
        shortest = min((e.duration for e in with_chapters if e.duration), default=0)
        limit = 3 * args.last + 10 if args.last else None
        videos, failed = read_videos(args.youtube, shortest, limit, _progress)

    late = [
        e for e in episodes if too_late(e.file + e.notes, e.duration, args.tolerance) and e.audio
    ]
    if late:
        _progress(f"looking up the real length of {len(late)} episodes")
        read_served_lengths(late)
    longer = sum(
        not too_late(e.file + e.notes, e.served or e.duration, args.tolerance) for e in late
    )

    levels: Counter[str] = Counter()
    matched = replaced = 0
    for episode in episodes:
        findings = []
        if id(episode) in unread:
            text = f"its chapters file could not be read: {unread[id(episode)]}"
            findings.append(Finding(PROBLEM, text, []))
        lists = {"chapters file": episode.file, "show notes": episode.notes}
        for name, chapters in lists.items():
            rows = order_problems(chapters, episode, args.tolerance)
            if rows:
                findings.append(Finding(PROBLEM, f"impossible times in the {name}", rows))
        pairs = pair_up(episode.file, episode.notes)
        findings.append(compare(pairs, 0, args.tolerance, ("chapters file", "show notes")))
        unique = guids[episode.guid] == 1
        old = state.get(episode.guid) if unique else None
        since = since_last(old, episode) if old and not args.accept else Finding(FINE, "", [])
        if since.level == NOTE:
            replaced += 1  # one line for all: a host that re-encodes touches every episode
        else:
            findings.append(since)
        video = find_video(episode, videos, common)
        if video:
            matched += 1
            findings.append(_check_video(args, episode, video))
        # A stale episode keeps its old record, so the warning stays until it is fixed.
        keep = since.level == PROBLEM or id(episode) in unread or (old and _forgetful(old, episode))
        if unique and (args.accept or not keep):
            state[episode.guid] = _record(episode)
        worth = [f for f in findings if f.text]
        if worth:
            _report(episode.title, worth)
        levels[min((f.level for f in findings), key=[PROBLEM, NOTE, FINE].index)] += 1

    print(f"\n{len(episodes)} episodes, {len(with_chapters)} with chapters")
    if args.youtube:
        print(
            f"{matched} compared with YouTube, {len(with_chapters) - matched} had no matching video"
        )
    if failed:
        print(f"{failed} YouTube videos could not be read")
    if longer:
        print(
            f"{longer} have times past the length in the feed, but the audio is long enough "
            "(probably ads added at download)"
        )
    if replaced:
        print(f"{replaced} had their audio replaced by a file of the same length")
    print(f"{levels[PROBLEM]} with problems, {levels[NOTE]} worth a look")
    shared = sum(guids[e.guid] > 1 for e in episodes)
    if args.state and shared:
        print(f"{shared} share a guid with another episode, so they are not remembered")
    if args.state:
        text = json.dumps({"recue_check": STATE, "episodes": state}, ensure_ascii=False, indent=1)
        _write(args.state, text + "\n")
    return 4 if levels[PROBLEM] else 0
