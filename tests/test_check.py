"""recue check. The feeds and videos here are made up."""

import io
import json
import shutil
import subprocess
import threading
import wave
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import edit, speechlike

from recue import check, published
from recue.audio import RATE
from recue.cli import main
from recue.published import Episode, PublishedError, Video, read_feed
from recue.timemap import Span, TimeMap

NAMES = ("podcast", "YouTube")
LIST = [(0, "Intro"), (60, "First"), (300, "Second"), (600, "Third"), (900, "Last")]


def shifted(offsets, chapters=LIST):
    return [(t + d, title) for (t, title), d in zip(chapters, offsets, strict=True)]


def verdict(offsets, gap, slack=2):
    finding = check.compare(check.pair_up(LIST, shifted(offsets)), gap, slack, NAMES)
    return finding.level, len(finding.rows)


def lines(chapters):
    return "<br>".join(f"({int(t) // 60}:{int(t) % 60:02}) {title}" for t, title in chapters)


def item(guid="a", title="One", chapters=LIST, duration="1000", size=5000, extra="", notes=None):
    body = f"<p>About it.</p><p>{lines(chapters)}</p>" if notes is None else notes
    return (
        f"<item><guid>{guid}</guid><title>{title}</title>"
        f'<enclosure url="https://example.com/{guid}.mp3" length="{size}" type="audio/mpeg"/>'
        f"<itunes:duration>{duration}</itunes:duration>{extra}"
        f"<description><![CDATA[{body}]]></description></item>"
    )


@pytest.fixture
def feed(tmp_path):
    def write(*items):
        path = tmp_path / "feed.xml"
        path.write_text(
            '<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
            'xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel>'
            + "".join(items)
            + "</channel></rss>",
            encoding="utf-8",
        )
        return str(path)

    return write


@pytest.fixture
def youtube(monkeypatch):
    def use(*videos, failed=0):
        monkeypatch.setattr(check, "read_videos", lambda *a: (list(videos), failed))

    return use


@pytest.fixture(autouse=True)
def served(monkeypatch):
    """Lengths by episode address, so no test asks a real host. Unknown ones are 0."""
    lengths, real = {}, published._served_length
    monkeypatch.setattr(published, "_served_length", lambda url: lengths.get(url, 0))
    return SimpleNamespace(lengths=lengths, real=real)


# --- judging two lists ---


@pytest.mark.parametrize(
    ("offsets", "gap", "expected"),
    [
        ([0, 0, 0, 0, 0], 0, ("fine", 0)),
        ([0, 1, 2, -2, 1], 1, ("fine", 0)),
        ([0, 0, 20, 86, 86], 0, ("problem", 3)),  # stale list, same audio
        ([0, 0, 0, 51, -2], -1, ("problem", 1)),
        ([0, 7, 0, 0, 0], 0, ("problem", 1)),
        ([0, 24, 25, 24, 25], 24, ("fine", 0)),  # an intro was added
        ([0, 0, 20, 20, 65], 65, ("fine", 0)),  # two edits
        ([0, 30, 30, 90, 30], 30, ("problem", 1)),  # a shift that undoes itself
        ([0, 0, 0, 0, 0], 20, ("note", 0)),  # an end screen, or a stale list
        ([0, 20, 20, 20, 20], 45, ("note", 0)),
        ([0, 20, 20, 30, 10], 10, ("note", 4)),  # cut and added to, or wrong
        ([0, 0, -10, -10, -30], -30, ("fine", 0)),
        ([0, 20, 20, 20, 20], None, ("note", 4)),
        ([0, 0, 0, 0, 0], None, ("fine", 0)),
        ([0, 0, 40, 0, 0], None, ("problem", 1)),
    ],
)
def test_compare(offsets, gap, expected):
    assert verdict(offsets, gap) == expected


def test_tolerance_is_a_limit_that_is_allowed():
    assert verdict([0, 0, 2, 0, 0], 0)[0] == "fine"
    assert verdict([0, 0, 3, 0, 0], 0)[0] == "problem"
    assert verdict([0, 0, 3, 0, 0], 0, slack=3)[0] == "fine"


def test_repeated_titles_pair_in_order():
    a = [(0, "Intro"), (50, "Ad"), (100, "Talk"), (200, "Ad"), (300, "End")]
    b = [(0, "intro!"), (55, "Ad"), (105, "TALK"), (205, "Ad"), (305, "End")]
    assert check.pair_up(a, b) == [
        (0, 0, "Intro"), (50, 55, "Ad"), (100, 105, "Talk"), (200, 205, "Ad"), (300, 305, "End"),
    ]  # fmt: skip


ONE = Episode("a", "One", duration=1000, notes=LIST)


def test_video_needs_enough_shared_titles():
    near = Video("near", "", 1000, LIST)
    generic = Video("generic", "", 1000, [(0, "Intro"), (5, "x"), (6, "y"), (7, "z"), (9, "Last")])
    assert check.find_video(ONE, [generic, near], set()) is near
    assert check.find_video(ONE, [generic], set()) is None
    assert check.find_video(ONE, [], set()) is None


def test_equal_matches_go_to_the_closest_length():
    videos = [Video("long", "", 5000, LIST), Video("right", "", 1010, LIST)]
    assert check.find_video(ONE, videos, set()).id == "right"


def test_recurring_segment_names_do_not_identify_an_episode(feed, youtube, capsys):
    segments = [(0, "Intro"), (100, "Sponsor"), (900, "Outro")]
    other = Video("v", "Some other episode", 1000, shifted([0, 50, 20], segments))
    path = feed(item(chapters=segments), item("b", "Two", segments))
    youtube(other)
    assert main(["check", path, "--youtube", "x"]) == 0
    assert "2 had no matching video" in capsys.readouterr().out
    # The same title, or one chapter of its own, is enough.
    youtube(Video("v", "ONE!", 1000, other.chapters))
    assert main(["check", path, "--youtube", "x"]) == 4
    assert "1 compared with YouTube" in capsys.readouterr().out
    topic = [*segments[:2], (500, "Whales"), segments[2]]
    youtube(Video("v", "Else", 1000, shifted([0, 0, 0, 30], topic)))
    path = feed(item(chapters=topic), item("b", "Two", segments))
    assert main(["check", path, "--youtube", "x"]) == 4
    assert "1 compared with YouTube" in capsys.readouterr().out


def test_recurring_names_in_chapters_files_count_with_last(feed, youtube, monkeypatch, capsys):
    segments = [(0, "Intro"), (100, "Sponsor"), (900, "Outro")]
    monkeypatch.setattr(published, "_chapters_file", lambda url: segments)
    extra = '<podcast:chapters url="https://example.com/c.json"/>'
    path = feed(*(item(guid, guid, notes="", extra=extra) for guid in "ab"))
    youtube(Video("v", "Some other episode", 1000, shifted([0, 50, 20], segments)))
    assert main(["check", path, "--youtube", "x", "--last", "1"]) == 0
    assert "1 had no matching video" in capsys.readouterr().out


def test_listening_names_the_chapters_that_disagree():
    tm = TimeMap(1000, 1020, [Span(0, 250, 0, 250), Span(250, 1000, 270, 1020)])
    right = check.judge(check.pair_up(LIST, shifted([0, 0, 20, 20, 20])), tm, 2)
    assert right.level == "fine"
    stale = check.judge(check.pair_up(LIST, LIST), tm, 2)
    assert (stale.level, len(stale.rows)) == ("problem", 3)
    assert stale.rows[0] == "podcast 5:00 is at 5:20 on YouTube, which lists 5:00  Second"


def test_listening_does_not_blame_a_chapter_it_cannot_place():
    tm = TimeMap(1000, 900, [Span(0, 250, 0, 250), Span(350, 1000, 250, 900)])
    finding = check.judge([(300, 290, "Second"), (600, 500, "Third")], tm, 2)
    assert (finding.level, len(finding.rows)) == ("note", 1)
    # Even when the list happens to agree with the best guess.
    finding = check.judge([(300, 250, "Second"), (600, 500, "Third")], tm, 2)
    assert (finding.level, len(finding.rows)) == ("note", 1)


def test_reversed_map_undoes_the_map():
    tm = TimeMap(1000, 1020, [Span(0, 250, 0, 250), Span(250, 1000, 270, 1020)])
    tm.names = {"old": "p", "new": "y"}
    back = check.reverse(tm)
    assert (back.old_duration, back.new_duration, back.names) == (
        1020,
        1000,
        {"old": "y", "new": "p"},
    )
    assert back.start(tm.start(600).time).time == 600
    assert TimeMap.from_json(back.to_json()).spans == back.spans


# --- reading the feed ---


def test_feed_fields(feed):
    (episode,) = read_feed(
        feed(item(title="Q&amp;A \x1b[31m".replace("\x1b", ""), duration="16:40"))
    )
    assert (episode.guid, episode.title, episode.duration, episode.size) == (
        "a",
        "Q&A [31m",
        1000,
        5000,
    )
    assert episode.notes == LIST


@pytest.mark.parametrize("space", ["\xa0", "&nbsp;", " "])
def test_chapters_after_a_hard_space(feed, space):
    notes = f"<p>(0:00) One<br>{space}(1:00) Two<br>{space}{space}2:00 Three</p>"
    (episode,) = read_feed(feed(item(notes=notes)))
    assert episode.notes == [(0, "One"), (60, "Two"), (120, "Three")]


def test_uppercase_tags(feed):
    (episode,) = read_feed(feed(item(notes="<P>0:00 One<BR>1:00 Two<BR>2:00 Three</P>")))
    assert episode.notes == [(0, "One"), (60, "Two"), (120, "Three")]


def test_two_timestamps_are_not_a_chapter_list(feed):
    assert read_feed(feed(item(chapters=LIST[:2])))[0].notes == []


def test_control_characters_are_not_printed():
    assert published.plain("a\x1b[31mb\x07 &lt;c&gt;\n d\u202e") == "a[31mb <c> d"


@pytest.mark.parametrize("address", ["file:///etc/passwd", "ftp://example.com/a.mp3", "a.mp3"])
def test_feed_cannot_point_at_local_files(address):
    with pytest.raises(PublishedError, match="not a web address"):
        published.open_url(address)


@pytest.mark.parametrize("text", ["<html>", "<rss><channel></channel></rss>", ""])
def test_bad_feed(tmp_path, text, capsys):
    (tmp_path / "f.xml").write_text(text)
    assert main(["check", str(tmp_path / "f.xml")]) == 1
    assert "recue: " in capsys.readouterr().err


# --- the command ---


def test_clean_feed(feed, capsys):
    assert main(["check", feed(item())]) == 0
    assert "0 with problems, 0 worth a look" in capsys.readouterr().out


def test_impossible_times(feed, capsys):
    late = [*LIST, (1100, "Too late")]
    swapped = [(0, "a"), (500, "b"), (400, "c")]
    assert main(["check", feed(item(chapters=late), item("b", "Two", swapped))]) == 4
    out = capsys.readouterr().out
    assert "18:20 Too late: the feed says the episode ends at 16:40" in out
    assert "6:40 c: comes after 8:20" in out
    assert "2 with problems" in out


LATE = [*LIST, (1100, "Too late")]


@pytest.mark.parametrize(
    ("length", "code", "expected"),
    [
        (1200, 0, "1 have times past the length in the feed, but the audio is long enough"),
        (1050, 4, "18:20 Too late: the episode ends at 17:30"),
        (890, 4, "15:00 Last: the episode ends at 14:50"),
        (0, 4, "18:20 Too late: the feed says the episode ends at 16:40"),
    ],
)
def test_late_times_are_checked_against_the_real_audio(
    feed, served, capsys, length, code, expected
):
    served.lengths["https://example.com/a.mp3"] = length
    assert main(["check", feed(item(chapters=LATE))]) == code
    assert expected in capsys.readouterr().out


def test_longer_audio_does_not_excuse_other_mistakes(feed, served, capsys):
    served.lengths["https://example.com/a.mp3"] = 1200
    assert main(["check", feed(item(chapters=[*LATE, (1000, "Back")]))]) == 4
    assert "16:40 Back: comes after 18:20" in capsys.readouterr().out


def test_youtube_is_compared_with_the_real_length(feed, served, youtube, capsys):
    # The host adds 200 s after the first chapter, and the chapter times already allow for it.
    served.lengths["https://example.com/a.mp3"] = 1200
    youtube(Video("v" * 11, "One", 1000, LIST))
    moved = shifted([0, 0, 200, 200, 200])
    assert main(["check", feed(item(chapters=moved)), "--youtube", "x"]) == 0
    assert "differ" not in capsys.readouterr().out


def test_only_late_episodes_are_looked_up(feed, monkeypatch):
    asked = []
    monkeypatch.setattr(published, "_served_length", lambda url: asked.append(url) or 0)
    main(["check", feed(item(), item("b", "Two", LATE))])
    assert asked == ["https://example.com/b.mp3"]


def test_served_length(tmp_path, served):
    with wave.open(str(tmp_path / "a.wav"), "wb") as file:
        file.setparams((1, 2, RATE, 0, "NONE", ""))
        file.writeframes(bytes(2 * RATE * 7))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(tmp_path / "a.wav"), str(tmp_path / "a.mp3")],
        check=True,
    )
    (tmp_path / "list.m3u8").write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:7\n#EXTINF:7,\nhidden.mp3\n#EXT-X-ENDLIST\n"
    )
    handler = partial(QuietHandler, directory=str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        address = f"http://127.0.0.1:{server.server_port}"
        assert served.real(f"{address}/a.wav") == 7
        assert served.real(f"{address}/a.mp3") == pytest.approx(7, abs=0.2)
        assert served.real(f"{address}/missing.wav") == 0
        assert served.real(f"{address}/list.m3u8") == 0
        assert not any("hidden" in path for path in QuietHandler.asked)
        server.shutdown()
    assert served.real(str(tmp_path / "a.wav")) == 0
    assert served.real((tmp_path / "a.wav").as_uri()) == 0


class QuietHandler(SimpleHTTPRequestHandler):
    asked: ClassVar[list[str]] = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.asked.append(self.path)
        super().do_GET()


def test_youtube_disagreement(feed, youtube, capsys):
    youtube(Video("v", "", 1000, shifted([0, 0, 19, 19, 19])), failed=2)
    assert main(["check", feed(item()), "--youtube", "x"]) == 4
    out = capsys.readouterr().out
    assert "3 of 4 chapter times differ" in out
    assert "podcast 5:00, YouTube 5:19  Second" in out
    assert "2 YouTube videos could not be read" in out


def test_chapters_file_is_checked_against_the_notes(feed, monkeypatch, capsys):
    files = {"https://example.com/a.json": [*LIST[:-1], (950, "Last")]}
    monkeypatch.setattr(published, "_chapters_file", files.__getitem__)
    extra = '<podcast:chapters url="https://example.com/a.json" type="application/json+chapters"/>'
    assert main(["check", feed(item(extra=extra))]) == 4
    assert "chapters file 15:50, show notes 15:00  Last" in capsys.readouterr().out


def test_unreadable_chapters_file_is_a_problem(feed, capsys):
    extra = '<podcast:chapters url="file:///etc/passwd"/>'
    assert main(["check", feed(item(extra=extra))]) == 4
    assert "its chapters file could not be read" in capsys.readouterr().out


def test_hidden_chapters_are_skipped(monkeypatch):
    rows = [{"startTime": 0, "title": "A"}, {"startTime": 5, "toc": False}, {"startTime": 9.5}]
    monkeypatch.setattr(published, "_download", lambda url: json.dumps({"chapters": rows}))
    assert published._chapters_file("x") == [(0, "A"), (9.5, "")]


def test_last_limits_the_episodes(feed, capsys):
    bad = item("b", "Two", [*LIST, (1100, "Late")])
    assert main(["check", feed(item(), bad), "--last", "1"]) == 0


@pytest.mark.parametrize(
    "extra", [["--listen"], ["--maps", "d"], ["--accept"], ["--last", "0"], ["--tolerance", "nan"]]
)
def test_bad_usage(feed, extra):
    with pytest.raises(SystemExit) as stop:
        main(["check", feed(item()), *extra])
    assert stop.value.code == 2


# --- memory ---


def test_replaced_audio_is_flagged_until_the_times_change(feed, tmp_path, capsys):
    state = str(tmp_path / "state.json")
    assert main(["check", feed(item()), "--state", state]) == 0
    new = {"duration": "1045", "size": 6000}
    for _ in range(2):  # the warning must not clear itself
        assert main(["check", feed(item(**new)), "--state", state]) == 4
        assert "the audio went from 16:40 to 17:25" in capsys.readouterr().out
    fixed = shifted([0, 0, 45, 45, 45])
    assert main(["check", feed(item(chapters=fixed, **new)), "--state", state]) == 0
    assert main(["check", feed(item(chapters=fixed, **new)), "--state", state]) == 0


@pytest.mark.parametrize(
    "chapters",
    [
        sorted([*LIST, (120, "Sponsor")]),
        LIST[:-1],
        sorted([*LIST[:2], *LIST[3:], (400, "Sponsor")]),  # one dropped, one added
        [(t, f"New name {t}") for t, _ in LIST],
        sorted([(t, f"New name {t}") for t, _ in LIST] + [(120, "Sponsor")]),
    ],
)
def test_other_chapter_changes_do_not_clear_the_warning(feed, tmp_path, chapters):
    state = str(tmp_path / "state.json")
    main(["check", feed(item()), "--state", state])
    for _ in range(2):
        new = feed(item(chapters=chapters, duration="1045"))
        assert main(["check", new, "--state", state]) == 4


def test_moving_only_the_later_chapters_clears_the_warning(feed, tmp_path):
    state = str(tmp_path / "state.json")
    main(["check", feed(item()), "--state", state])
    new = feed(item(chapters=shifted([0, 0, 0, 0, 45]), duration="1045"))
    assert main(["check", new, "--state", state]) == 0


def test_accept_clears_the_warning(feed, tmp_path):
    state = str(tmp_path / "state.json")
    main(["check", feed(item()), "--state", state])
    changed = feed(item(duration="1045"))
    assert main(["check", changed, "--state", state]) == 4
    assert main(["check", changed, "--state", state, "--accept"]) == 0
    assert main(["check", changed, "--state", state]) == 0


def test_same_length_replacement_is_only_counted(feed, tmp_path, capsys):
    state = str(tmp_path / "state.json")
    main(["check", feed(item()), "--state", state])
    assert main(["check", feed(item(size=7000, duration="1001")), "--state", state]) == 0
    assert "1 had their audio replaced by a file of the same length" in capsys.readouterr().out


def test_episodes_that_left_the_feed_are_remembered(feed, tmp_path):
    state = tmp_path / "state.json"
    main(["check", feed(item(), item("b", "Two")), "--state", str(state)])
    main(["check", feed(item()), "--state", str(state)])
    assert set(json.loads(state.read_text("utf-8"))["episodes"]) == {"a", "b"}


def test_state_never_replaces_another_file(feed, tmp_path, capsys):
    other = tmp_path / "notes.json"
    other.write_text('{"mine": 1}')
    assert main(["check", feed(item()), "--state", str(other)]) == 1
    assert other.read_text() == '{"mine": 1}'


# --- YouTube ---


def test_reading_videos(monkeypatch):
    calls = []
    details = {
        "aaaaaaaaaaa": {"title": "A", "duration": 900, "description": "0:00 x\n1:00 y\n2:00 z"},
        "ccccccccccc": {"title": "C", "duration": None, "description": None},
    }

    def fake(*args):
        calls.append(args)
        if "--flat-playlist" in args:
            ids = ("aaaaaaaaaaa 900", "bbbbbbbbbbb 40", "ccccccccccc NA", "--exec=evil 900")
            return "\n".join((*ids, "ddddddddddd 900.0"))
        video_id = args[-1][-11:]
        if video_id not in details:
            raise PublishedError("private video")
        return json.dumps(details[video_id])

    monkeypatch.setattr(published, "_yt_dlp", fake)
    videos, failed = published.read_videos("https://www.youtube.com/@show/", 1000, None, print)
    assert calls[0][-2:] == ("--", "https://www.youtube.com/@show/videos")
    assert [(v.id, v.duration, len(v.chapters)) for v in videos] == [
        ("aaaaaaaaaaa", 900, 3), ("ccccccccccc", 0, 0),
    ]  # fmt: skip
    assert failed == 1


def test_video_audio_is_the_original_language(tmp_path, monkeypatch):
    calls = []

    def fake(*args):
        calls.append(args)
        (tmp_path / "video.m4a").write_bytes(b"new")

    monkeypatch.setattr(published, "open_url", lambda url: io.BytesIO(b"old"))
    monkeypatch.setattr(published, "_yt_dlp", fake)
    podcast, video = published.save_audio(ONE, Video("v", "", 1, []), tmp_path)
    assert (podcast.read_bytes(), video.read_bytes()) == (b"old", b"new")
    # Asking for the smallest audio outright can return an automatic dub.
    assert calls[0][:4] == ("-f", "bestaudio/best", "-S", "lang,+size,+br")


def test_missing_yt_dlp(feed, monkeypatch, capsys):
    monkeypatch.setattr(published.shutil, "which", lambda name: None)
    assert main(["check", feed(item()), "--youtube", "x"]) == 1
    assert "install it" in capsys.readouterr().err


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_listen_end_to_end(feed, youtube, monkeypatch, tmp_path, capsys):
    """Real audio: 20 s added at 1:30, and a YouTube list that was never moved."""
    old = speechlike(200, seed=3)
    new, _ = edit(old, [(90, 0, speechlike(20, seed=4))])

    def save(episode, video, folder):
        for name, samples in (("p.wav", old), ("v.wav", new)):
            with wave.open(str(folder / name), "wb") as file:
                file.setnchannels(1), file.setsampwidth(2), file.setframerate(RATE)
                file.writeframes((samples.clip(-1, 1) * 32767).astype("<i2").tobytes())
        return folder / "p.wav", folder / "v.wav"

    monkeypatch.setattr(check, "save_audio", save)
    chapters = [(0, "Intro"), (30, "First"), (100, "Second"), (150, "Last")]
    path = feed(item(chapters=chapters, duration="200"))
    args = ["check", path, "--youtube", "x", "--listen", "--maps", str(tmp_path / "maps")]

    youtube(Video("v", "", 220, shifted([0, 0, 20, 21], chapters)))
    assert main(args) == 0
    assert not (tmp_path / "maps").exists()

    youtube(Video("v", "", 220, chapters))
    assert main(args) == 4
    out = capsys.readouterr().out
    assert "listened: 2 of 4 chapters point at different audio" in out
    assert "podcast 1:40 is at 2:00 on YouTube, which lists 1:40  Second" in out

    # Shifts that add up to the extra length are plausible, but wrong here.
    youtube(Video("v", "", 220, shifted([0, 20, 20, 20], chapters)))
    assert main(args[:4]) == 0
    assert main(args) == 4
    assert "podcast 0:30 is at 0:30 on YouTube, which lists 0:50" in capsys.readouterr().out

    # The saved map fixes the YouTube list.
    (tmp_path / "yt.txt").write_text("0:00 Intro\n0:30 First\n1:40 Second\n2:30 Last\n")
    (saved,) = (tmp_path / "maps").glob("*podcast-to-youtube.map.json")
    assert main(["apply", str(saved), str(tmp_path / "yt.txt")]) == 0
    assert (
        tmp_path / "yt.recued.txt"
    ).read_text() == "0:00 Intro\n0:30 First\n2:00 Second\n2:50 Last\n"


def test_listen_failure_keeps_the_doubt(feed, youtube, monkeypatch, capsys):
    def fail(*args):
        raise PublishedError("video unavailable")

    monkeypatch.setattr(check, "save_audio", fail)
    youtube(Video("v", "", 1000, shifted([0, 0, 19, 19, 19])))
    assert main(["check", feed(item()), "--youtube", "x", "--listen"]) == 4
    assert "could not compare the audio: video unavailable" in capsys.readouterr().out
    youtube(Video("v", "", 1020, shifted([0, 20, 20, 20, 20])))
    assert main(["check", feed(item()), "--youtube", "x", "--listen"]) == 0
    out = capsys.readouterr().out
    assert "could not compare the audio: video unavailable" in out
    assert "1 worth a look" in out


@pytest.mark.parametrize("gap", [{"duration": ""}, {"chapters": []}, {"chapters": LIST[:-1]}])
def test_a_gap_in_the_feed_does_not_lose_the_warning(feed, tmp_path, gap):
    state = str(tmp_path / "state.json")
    longer = {"duration": "1045"}
    main(["check", feed(item()), "--state", state])
    assert main(["check", feed(item(**longer)), "--state", state]) == 4
    main(["check", feed(item(**{**longer, **gap})), "--state", state])
    assert main(["check", feed(item(**longer)), "--state", state]) == 4


def test_shared_guids_are_not_mixed_up(feed, tmp_path, capsys):
    state = str(tmp_path / "state.json")
    path = feed(item(), item(duration="1200"))
    assert main(["check", path, "--state", state]) == 0
    assert main(["check", path, "--state", state]) == 0
    assert "2 share a guid" in capsys.readouterr().out
    assert main(["check", path, "--state", state, "--last", "1"]) == 0
    assert "1 share a guid" in capsys.readouterr().out


@pytest.mark.parametrize("time", ["-20", "NaN", "Infinity", "1e9"])
def test_impossible_start_times_are_refused(monkeypatch, time):
    text = f'{{"chapters": [{{"startTime": {time}, "title": "A"}}]}}'
    monkeypatch.setattr(published, "_download", lambda url: text)
    with pytest.raises(PublishedError, match="not possible"):
        published._chapters_file("x")
