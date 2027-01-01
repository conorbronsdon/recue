"""Command line interface."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__
from .align import NoMatch, align
from .audio import AudioError, decode, features
from .formats import FormatError, Result, clock, retime
from .timemap import TimeMap

EXAMPLES = """\
examples:
  recue old.mp3 new.mp3                             show what changed
  recue old.mp3 new.mp3 chapters.json episode.vtt   write re-timed copies
  recue old.mp3 video.mp4 notes.txt --dry-run       preview only
  recue old.mp3 new.mp3 --save-map episode.map.json
  recue apply episode.map.json chapters.json        reuse a saved map
  recue check FEED --youtube CHANNEL                find published times that disagree

exit codes: 0 done, 1 error, 2 bad usage, 3 the audio does not match,
4 --strict and something needs review or was left alone, or check found a problem
"""


def _parsers() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("-o", "--out", type=Path, metavar="DIR", help="folder for the new files")
    shared.add_argument("-n", "--dry-run", action="store_true", help="show changes, write nothing")
    shared.add_argument("-f", "--force", action="store_true", help="replace earlier output files")
    shared.add_argument(
        "--strict",
        action="store_true",
        help="write nothing if any time needs review or was left alone",
    )
    shared.add_argument(
        "--all-times", action="store_true", help="in notes, also move times inside sentences"
    )
    shared.add_argument("-q", "--quiet", action="store_true", help="only show items to review")

    main_parser = argparse.ArgumentParser(
        prog="recue",
        description="Re-time chapters, transcripts and show notes when an episode's audio changes.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[shared],
    )
    main_parser.add_argument("old", help="audio or video the timestamps were made for")
    main_parser.add_argument("new", help="audio or video they should fit")
    main_parser.add_argument("files", nargs="*", type=Path, help=".json .vtt .srt .txt .md .html")
    main_parser.add_argument("--save-map", type=Path, metavar="FILE", help="save the time map")
    main_parser.add_argument(
        "--min-match", type=float, default=50, metavar="PCT",
        help="refuse if less of the shorter file matches (default: 50)",
    )  # fmt: skip
    main_parser.add_argument("--version", action="version", version=f"recue {__version__}")

    apply_parser = argparse.ArgumentParser(
        prog="recue apply", description="Re-time files with a saved map.", parents=[shared]
    )
    apply_parser.add_argument("map", type=Path, help="map written by --save-map")
    apply_parser.add_argument("files", nargs="+", type=Path, help=".json .vtt .srt .txt .md .html")
    return main_parser, apply_parser


def describe(tm: TimeMap) -> list[str]:
    """Plain-language list of what changed between the two files."""
    lines = [
        f"old {clock(tm.old_duration)}, new {clock(tm.new_duration)}, {tm.match:.0%} matched",
    ]
    for g in tm.edits:
        where = f"  {clock(g.old_start, 1):>10}  "
        if g.kind == "insert":
            text = f"{g.added:.1f}s added (new audio {clock(g.new_start)}-{clock(g.new_end)})"
        elif g.kind == "cut":
            text = f"{g.removed:.1f}s cut"
        else:
            text = f"{g.removed:.1f}s replaced by {g.added:.1f}s"
        lines.append(where + text)
    if not tm.edits:
        lines.append("  no edits found")
    return lines


def _show(source: Path, target: Path | None, result: Result, quiet: bool) -> None:
    review = result.review
    count = f"{len(result.changes)} timestamps"
    print(f"\n{source.name}{f' -> {target}' if target else ''}: {count}, {len(review)} to review")
    # Long transcripts would bury the lines that matter.
    rows = review if quiet or len(result.changes) > 60 else result.changes
    for c in rows:
        note = f"  [! {c.note}]" if c.note else ""
        print(f"  {c.old:>12} -> {c.new or 'dropped':<12} {c.label}{note}")
    if rows is review and not quiet:
        print(f"  ({len(result.changes) - len(review)} others moved cleanly)")
    for notice in result.notices:
        print(f"  note: {notice}")


def _target(source: Path, out: Path | None) -> Path:
    name = source.name if out else f"{source.stem}.recued{source.suffix}"
    return (out or source.parent) / name


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def _write(target: Path, text: str) -> None:
    """Replace the target in one step, so a link there never leads to another file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".recue-", delete=False) as file:
        draft = Path(file.name)
        file.write(text.encode("utf-8"))
    try:
        draft.chmod(0o666 & ~_umask())
        draft.replace(target)
    except OSError:
        draft.unlink(missing_ok=True)
        raise


def _process(
    args: argparse.Namespace, tm: TimeMap, extra: list[tuple[Path, str]], audio: list[str]
) -> int:
    jobs: list[tuple[Path, Path, Result]] = []
    failed = False
    for source in args.files:
        target = _target(source, args.out)
        try:
            text = source.read_bytes().decode("utf-8")
            jobs.append((source, target, retime(source.name, text, tm, args.all_times)))
        except (OSError, UnicodeDecodeError, FormatError) as error:
            print(f"recue: {source}: {error}", file=sys.stderr)
            failed = True
    writes = [(target, result.text) for _, target, result in jobs] + extra
    targets = [target.resolve() for target, _ in writes]
    if len(set(targets)) < len(targets):
        print("recue: two outputs would have the same name; run them separately", file=sys.stderr)
        failed = True
    # Compare with every input, not just each file's own: --force must never eat one.
    originals = [Path(p) for p in [*args.files, *audio] if Path(p).exists()]
    for target, _ in writes:
        if target.exists() and any(target.samefile(p) for p in originals):
            print(f"recue: refusing to overwrite {target}, which is an input", file=sys.stderr)
            failed = True
    held = args.strict and any(r.review or r.notices for _, _, r in jobs)
    if not args.dry_run and not args.force:
        for target, _ in writes:
            if target.exists():
                print(f"recue: {target} already exists; use --force", file=sys.stderr)
                failed = True
    writing = not (args.dry_run or held or failed)
    for source, target, result in jobs:
        _show(source, target if writing else None, result, args.quiet)
    if writing:
        for target, text in writes:
            _write(target, text)
    elif writes:
        print("\nnothing written" + (" (dry run)" if args.dry_run else ""))
    if failed:
        return 1
    return 4 if held else 0


def _build(args: argparse.Namespace) -> TimeMap:
    if not 0 < args.min_match <= 100:
        raise AudioError("--min-match must be between 0 and 100")
    with ThreadPoolExecutor(2) as pool:
        old, new = pool.map(lambda p: features(decode(p)), (args.old, args.new))
    tm = align(old, new, args.min_match / 100)
    tm.names = {"old": Path(args.old).name, "new": Path(args.new).name}
    return tm


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    main_parser, apply_parser = _parsers()
    try:
        if argv[:1] == ["apply"]:
            args = apply_parser.parse_args(argv[1:])
            tm = TimeMap.from_json(args.map.read_bytes().decode("utf-8"))
            return _process(args, tm, [], [str(args.map)])
        if argv[:1] == ["check"]:
            from .check import run

            return run(argv[1:])
        args = main_parser.parse_args(argv)
        tm = _build(args)
        print("\n".join(describe(tm)))
        extra = [(args.save_map, tm.to_json())] if args.save_map else []
        return _process(args, tm, extra, [args.old, args.new])
    except NoMatch as error:
        print(f"recue: {error}", file=sys.stderr)
        return 3
    except (AudioError, OSError, ValueError) as error:
        print(f"recue: {error}", file=sys.stderr)
        return 1
