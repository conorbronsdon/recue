"""Read what is already published: the podcast feed and the YouTube videos."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .formats import chapter_list

Chapter = tuple[float, str]

FEED_LIMIT = 100_000_000  # bytes
LONGEST = 1e6  # seconds; anything past this is a mistake in the feed
MIN_CHAPTERS = 3  # fewer timestamps than this are not a chapter list
_ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
_CHANNEL = re.compile(
    r"(https?://(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|(?:channel|c|user)/[^/?#]+))/?"
)


class PublishedError(Exception):
    """A feed or a video could not be read."""


@dataclass
class Episode:
    guid: str
    title: str
    audio: str = ""
    size: int = 0  # bytes, as the feed states it; 0 when unknown
    duration: float = 0  # seconds, as the feed states it; 0 when unknown
    served: float = 0  # seconds the host's own file runs for; 0 when not looked up
    notes: list[Chapter] = field(default_factory=list)  # from the show notes
    file: list[Chapter] = field(default_factory=list)  # from the chapters file
    file_url: str = ""

    @property
    def chapters(self) -> list[Chapter]:
        return self.file or self.notes


@dataclass
class Video:
    id: str
    title: str
    duration: float
    chapters: list[Chapter]

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"


def plain(text: str) -> str:
    """One line of text that is safe to print: no entities, control or escape codes."""
    text = " ".join(html.unescape(text).split())
    return "".join(c for c in text if c.isprintable())


def open_url(url: str):
    # urllib would also open file: and ftp: addresses, which a feed must not choose.
    if not re.match(r"https?://", url, re.I):
        raise PublishedError(f"not a web address: {plain(url)[:80]}")
    request = urllib.request.Request(url, headers={"User-Agent": "recue"})
    return urllib.request.urlopen(request, timeout=60)


def _download(url: str) -> bytes:
    with open_url(url) as response:
        data = response.read(FEED_LIMIT + 1)
    if len(data) > FEED_LIMIT:
        raise PublishedError(f"{url} is too large")
    return data


def _seconds(text: str | None) -> float:
    """itunes:duration is either seconds or a clock time."""
    total = 0.0
    try:
        for piece in (text or "0").strip().split(":"):
            total = total * 60 + float(piece)
    except ValueError:
        return 0
    return total if 0 <= total < LONGEST else 0


def _chapters(text: str | None) -> list[Chapter]:
    found = [(t, plain(title)) for t, title in chapter_list(text or "")]
    return found if len(found) >= MIN_CHAPTERS else []


def _chapters_file(url: str) -> list[Chapter]:
    """A Podcasting 2.0 chapters file."""
    try:
        rows = [
            (float(row["startTime"]), plain(str(row.get("title") or "")))
            for row in json.loads(_download(url))["chapters"]
            if row.get("toc") is not False
        ]
        # Written so that NaN fails too.
        if not all(0 <= time < LONGEST for time, _ in rows):
            raise ValueError("a start time is not possible")
        return rows
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise PublishedError(f"not a chapters file ({error})") from None


def read_feed(source: str) -> list[Episode]:
    """Every episode in a feed, newest first as the feed lists them."""
    data = _download(source) if "://" in source else Path(source).read_bytes()
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise PublishedError(f"{source} is not an RSS feed ({error})") from None
    episodes = []
    for item in root.iter("item"):
        enclosure = item.find("enclosure")
        if enclosure is None:
            continue
        audio = enclosure.get("url") or ""
        size = enclosure.get("length") or ""
        bodies = (
            item.findtext(t) for t in ("description", f"{_CONTENT}encoded", f"{_ITUNES}summary")
        )
        episode = Episode(
            guid=(item.findtext("guid") or audio).strip(),
            title=plain(item.findtext("title") or "untitled"),
            audio=audio,
            size=int(size) if size.isdecimal() else 0,
            duration=_seconds(item.findtext(f"{_ITUNES}duration")),
            notes=max(map(_chapters, bodies), key=len),
        )
        for child in item:
            # The podcast namespace is published under more than one address.
            if child.tag.endswith("}chapters") and "podcast" in child.tag.lower():
                episode.file_url = child.get("url") or ""
        episodes.append(episode)
    if not episodes:
        raise PublishedError(f"{source} has no episodes with audio")
    return episodes


def read_chapter_files(episodes: list[Episode]) -> list[tuple[Episode, str]]:
    """Fetch the chapters files the feed links to. Returns the ones that failed."""

    def one(episode: Episode) -> tuple[Episode, str] | None:
        try:
            episode.file = _chapters_file(episode.file_url)
        except (PublishedError, OSError) as error:
            return episode, str(error)
        return None

    with ThreadPoolExecutor(4) as pool:
        return [bad for bad in pool.map(one, [e for e in episodes if e.file_url]) if bad]


# Plain audio only: a playlist could send ffprobe on to other addresses.
_PLAIN_AUDIO = "mp3,aac,mov,ogg,flac,wav,matroska"


def _served_length(url: str) -> float:
    """How long the audio at an address is, from its first few kilobytes. 0 if unknown."""
    if not re.match(r"https?://", url, re.I):
        return 0
    command = [
        "ffprobe", "-v", "error", "-protocol_whitelist", "http,https,tcp,tls",
        "-format_whitelist", _PLAIN_AUDIO, "-user_agent", "recue",
        "-show_entries", "format=duration", "-of", "csv=p=0", "-i", url,
    ]  # fmt: skip
    try:
        done = subprocess.run(
            command, capture_output=True, check=False, stdin=subprocess.DEVNULL, timeout=60
        )
        length = float(done.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0
    return length if 0 < length < LONGEST else 0


def read_served_lengths(episodes: list[Episode]) -> None:
    """Ask the host how long these episodes are. Ads added at download are not in the feed."""

    def one(episode: Episode) -> None:
        episode.served = _served_length(episode.audio)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(one, episodes))


def _yt_dlp(*args: str) -> str:
    program = shutil.which("yt-dlp")
    if not program:
        raise PublishedError("yt-dlp was not found; install it to check against YouTube")
    command = [program, "--ignore-config", "--no-warnings", *args]
    done = subprocess.run(command, capture_output=True, check=False, stdin=subprocess.DEVNULL)
    if done.returncode:
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise PublishedError(plain(lines[-1]) if lines else "yt-dlp failed")
    return done.stdout.decode("utf-8", "replace")


def _video(video_id: str) -> Video | None:
    fields = "%(.{id,title,duration,description})j"
    try:
        out = _yt_dlp(
            "--skip-download",
            "--print",
            fields,
            "--",
            f"https://www.youtube.com/watch?v={video_id}",
        )
        data = json.loads(out)
    except (PublishedError, ValueError):
        return None
    return Video(
        video_id,
        plain(data.get("title") or ""),
        float(data.get("duration") or 0),
        _chapters(data.get("description")),
    )


def read_videos(
    source: str, shortest: float, limit: int | None, progress: Callable[[str], None]
) -> tuple[list[Video], int]:
    """The videos behind a channel, playlist or video address, and how many failed.

    Videos under half the length of the shortest episode are skipped unread.
    """
    channel = _CHANNEL.fullmatch(source)
    listing = _yt_dlp(
        "--flat-playlist", "--print", "%(id)s %(duration)s", "--",
        channel[1] + "/videos" if channel else source,
    )  # fmt: skip
    ids = []
    for row in listing.splitlines():
        video_id, _, length = row.partition(" ")
        known = re.fullmatch(r"[\d.]+", length)
        if re.fullmatch(r"[\w-]{11}", video_id) and not (known and float(length) < shortest / 2):
            ids.append(video_id)
    ids = list(dict.fromkeys(ids))[:limit]
    progress(f"reading {len(ids)} YouTube videos (about {max(1, round(len(ids) / 30))} min)")
    with ThreadPoolExecutor(4) as pool:
        videos = list(pool.map(_video, ids))
    return [v for v in videos if v], videos.count(None)


def save_audio(episode: Episode, video: Video, folder: Path) -> tuple[Path, Path]:
    """Download both versions of an episode, using the video's smallest original audio."""
    podcast = folder / "podcast"
    with open_url(episode.audio) as response, podcast.open("wb") as file:
        shutil.copyfileobj(response, file)
    # The original language first: "worstaudio" can be an automatic dub.
    order = ("-f", "bestaudio/best", "-S", "lang,+size,+br")
    _yt_dlp(*order, "-o", str(folder / "video.%(ext)s"), "--", video.url)
    saved = list(folder.glob("video.*"))
    if len(saved) != 1:
        raise PublishedError("yt-dlp did not save the audio")
    return podcast, saved[0]
