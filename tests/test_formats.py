import json

import pytest

from recue.formats import FormatError, retime
from recue.timemap import Span, TimeMap

# 30 s added at 60, then 10 s cut at 100-110.
TM = TimeMap(4000, 4020, [Span(0, 60, 0, 60), Span(60, 100, 90, 130), Span(110, 4000, 130, 4020)])


def test_vtt_keeps_everything_but_the_times():
    source = (
        "WEBVTT - Title\r\n\r\nNOTE made 00:01:10.000 --> 00:01:12.000 by hand\r\n\r\n"
        "intro\r\n00:00:01.000 --> 00:00:04.500 align:start\r\n<v Host>Hello at 1:10\r\n\r\n"
        "01:10.000 --> 01:12.250\r\n<01:10.500>Second <c>line</c>\r\n"
    )
    result = retime("a.vtt", source, TM)
    assert result.text == source.replace(
        "01:10.000 --> 01:12.250", "01:40.000 --> 01:42.250"
    ).replace("<01:10.500>", "<01:40.500>")
    assert result.review == []


def test_captions_at_an_insert_and_a_cut():
    source = """1
00:00:58,000 --> 00:01:00,000
ends at the ad

2
00:01:00,000 --> 00:01:02,000
starts after the ad

3
00:01:38,000 --> 00:01:42,000
half cut

4
00:01:43,000 --> 00:01:47,000
all cut

5
00:01:50,000 --> 00:01:52,000
kept
"""
    result = retime("a.srt", source, TM)
    assert (
        result.text
        == """1
00:00:58,000 --> 00:01:00,000
ends at the ad

2
00:01:30,000 --> 00:01:32,000
starts after the ad

3
00:02:08,000 --> 00:02:10,000
half cut

4
00:02:10,000 --> 00:02:12,000
kept
"""
    )
    assert [(c.old, c.new, c.note) for c in result.review] == [
        ("00:01:38,000", "00:02:08,000", "part of this line was cut"),
        ("00:01:43,000", "", "removed: its audio was cut"),
    ]


@pytest.mark.parametrize(
    ("times", "expected"),
    [
        ("00:56.000 --> 01:01.000", "00:56.000 --> 01:00.000"),
        ("00:59.000 --> 01:04.000", "01:30.000 --> 01:34.000"),
    ],
)
def test_caption_across_an_insert_stays_on_its_larger_side(times, expected):
    result = retime("a.vtt", f"WEBVTT\n\n{times}\nwords\n", TM)
    assert expected in result.text
    assert result.review[0].note == "new audio starts in the middle of this line"


def test_caption_with_a_cut_inside_it_is_flagged():
    result = retime("a.vtt", "WEBVTT\n\n01:35.000 --> 01:55.000\nwords\n", TM)
    assert "02:05.000 --> 02:15.000" in result.text
    assert result.review[0].note == "part of this line was cut"


def test_tiny_trims_inside_a_caption_are_not_worth_a_look():
    tm = TimeMap(100, 99.7, [Span(0, 50, 0, 50), Span(50.3, 100, 50, 99.7)])
    result = retime("a.vtt", "WEBVTT\n\n00:48.000 --> 00:52.000\nwords\n", tm)
    assert "00:48.000 --> 00:51.700" in result.text
    assert result.review == []


def test_replaced_audio_keeps_its_captions_and_chapters_but_flags_them():
    tm = TimeMap(400, 415, [Span(0, 200, 0, 200), Span(210, 400, 225, 415)])
    vtt = retime("a.vtt", "WEBVTT\n\n03:22.000 --> 03:24.000\nwords\n", tm)
    assert "03:25.000 --> 03:30.000" in vtt.text
    chapters = retime("c.json", '{"chapters": [{"startTime": 202}, {"startTime": 206}]}', tm)
    assert json.loads(chapters.text)["chapters"] == [{"startTime": 205}, {"startTime": 215}]
    for result in (vtt, chapters):
        assert {c.note for c in result.review} == {"the audio here was replaced"}
    ends = [
        retime("c.json", '{"chapters": [{"startTime": 190, "endTime": 206}]}', tm),
        retime("n.txt", "3:10 - 3:26 Topic", tm),
    ]
    assert json.loads(ends[0].text)["chapters"] == [{"startTime": 190, "endTime": 215}]
    assert ends[1].text == "3:10 - 3:35 Topic"
    for result in ends:
        assert result.review[0].note == "end time: the audio here was replaced"
    brief = retime("a.vtt", "WEBVTT\n\n03:18.000 --> 03:20.300\nwords\n", tm)
    assert brief.review[0].note == "the audio here was replaced"


def test_vtt_grows_an_hour_field():
    tm = TimeMap(3600, 3660, [Span(0, 3600, 60, 3660)])
    result = retime("a.vtt", "WEBVTT\n\n59:30.000 --> 59:31.000\nx\n", tm)
    assert "01:00:30.000 --> 01:00:31.000" in result.text


def test_chapters_json():
    source = {
        "version": "1.2.0",
        "chapters": [
            {"startTime": 0, "title": "Intro", "img": "https://example.com/a.png"},
            {"startTime": 59.4, "title": "At the ad"},
            {"startTime": 101, "title": "Gone"},
            {"startTime": 108.5, "title": "Half gone"},
            {"startTime": 200.5, "endTime": 300, "title": "Later", "toc": False},
        ],
    }
    result = retime("c.json", json.dumps(source, indent=1) + "\n", TM)
    assert json.loads(result.text) == {
        "version": "1.2.0",
        "chapters": [
            {"startTime": 0, "title": "Intro", "img": "https://example.com/a.png"},
            {"startTime": 90, "title": "At the ad"},
            {"startTime": 130, "title": "Half gone"},
            {"startTime": 220.5, "endTime": 320, "title": "Later", "toc": False},
        ],
    }
    assert [c.label for c in result.review] == ["Gone", "Half gone"]
    assert result.text.startswith('{\n "version"') and result.text.endswith("}\n")


def test_first_chapter_stays_at_zero_after_a_preroll():
    tm = TimeMap(100, 130, [Span(0, 100, 30, 130)])
    source = '{"chapters": [{"startTime": 0}, {"startTime": 5}]}'
    assert json.loads(retime("c.json", source, tm).text)["chapters"] == [
        {"startTime": 0},
        {"startTime": 35},
    ]
    assert (
        "00:30.000 --> 00:32.000"
        in retime("a.vtt", "WEBVTT\n\n00:00.000 --> 00:02.000\nHi\n", tm).text
    )


def test_transcript_json():
    source = {
        "version": "1.0.0",
        "segments": [
            {"speaker": "A", "startTime": 70, "endTime": 71.5, "body": "One"},
            {"speaker": "B", "startTime": 102, "endTime": 104, "body": "Two"},
        ],
    }
    result = retime("t.json", json.dumps(source), TM)
    assert json.loads(result.text)["segments"] == [
        {"speaker": "A", "startTime": 100, "endTime": 101.5, "body": "One"}
    ]


def test_segment_without_an_end_runs_until_the_next_one():
    source = '{"segments": [{"startTime": 101}, {"startTime": 102}, {"startTime": 115}]}'
    result = retime("t.json", source, TM)
    assert json.loads(result.text)["segments"] == [{"startTime": 130}, {"startTime": 135}]
    assert [(c.old, c.new) for c in result.review] == [("1:41", ""), ("1:42", "2:10")]
    source = '{"segments": [{"startTime": 95}, {"startTime": 115}]}'
    result = retime("t.json", source, TM)
    assert [(c.new, c.note) for c in result.review] == [("2:05", "part of this line was cut")]


def test_word_times_stay_in_order_across_a_cut():
    source = (
        "WEBVTT\n\n01:38.000 --> 01:52.000\na <01:39.000>b <01:41.000>c <01:45.000>d <01:51.000>e\n"
    )
    result = retime("a.vtt", source, TM)
    assert "a <02:09.000>b <02:10.000>c d <02:11.000>e" in result.text
    source = "WEBVTT\n\n01:41.000 --> 01:52.000\n<01:42.000>cut <01:51.000>kept <01:52.000>end\n"
    result = retime("a.vtt", source, TM)
    assert "02:10.000 --> 02:12.000\ncut <02:11.000>kept end\n" in result.text


def test_word_times_inside_a_segment_move_too():
    words = '"words": [{"startTime": 70.5, "endTime": 71}]'
    source = f'{{"segments": [{{"startTime": 70, "endTime": 72, {words}}}]}}'
    assert json.loads(retime("t.json", source, TM).text)["segments"] == [
        {"startTime": 100, "endTime": 102, "words": [{"startTime": 100.5, "endTime": 101}]}
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("1:10 Topic", "1:40 Topic"),
        ("(1:10) Topic", "(1:40) Topic"),
        ("[01:10] Topic", "[01:40] Topic"),
        ("- 0:01:10 - Topic", "- 0:01:40 - Topic"),
        ("* **1:10** Topic", "* **1:40** Topic"),
        ("2. 1:10 Topic", "2. 1:40 Topic"),
        ("1:10 - 2:00 Topic", "1:40 - 2:20 Topic"),
        ("<p>(1:10) Topic<br>(2:00) More</p>", "<p>(1:40) Topic<br>(2:20) More</p>"),
        ('<li><a href="#">1:10</a> Topic</li>', '<li><a href="#">1:40</a> Topic</li>'),
        ("\ufeff1:10 Topic", "\ufeff1:40 Topic"),
        ("## 1:10: Topic", "## 1:40: Topic"),
        ("| 1:10 | Topic |", "| 1:40 | Topic |"),
        ("59:50 Late", "1:00:10 Late"),
        ("1:00 At the ad", "1:30 At the ad"),
        ("0:59 At the ad, rounded down", "1:30 At the ad, rounded down"),
    ],
)
def test_note_markers(old, new):
    result = retime("n.md", old, TM)
    assert result.text == new
    assert result.review == []


def test_cues_that_barely_touch_a_longer_replacement_are_not_guessed():
    tm = TimeMap(20, 79, [Span(0, 5, 0, 5), Span(6, 20, 65, 79)])
    source = "WEBVTT\n\n00:03.000 --> 00:05.050\nBefore\n\n00:05.950 --> 00:08.000\nAfter\n"
    result = retime("a.vtt", source, tm)
    assert "00:03.000 --> 00:05.000\nBefore" in result.text
    assert "01:05.000 --> 01:07.000\nAfter" in result.text
    assert result.review == []


@pytest.mark.parametrize("cue", ["00:05.010 --> 00:05.060", "00:05.910 --> 00:05.980"])
def test_tiny_cues_inside_a_replacement_are_kept_and_flagged(cue):
    tm = TimeMap(20, 79, [Span(0, 5, 0, 5), Span(6, 20, 65, 79)])
    result = retime("a.vtt", f"WEBVTT\n\n{cue}\nWord\n", tm)
    assert "Word" in result.text
    assert [c.note for c in result.review] == ["the audio here was replaced"]


def test_tiny_cue_across_an_insert_stays_with_most_of_its_audio():
    tm = TimeMap(20, 50, [Span(0, 10, 0, 10), Span(10, 20, 40, 50)])
    source = "WEBVTT\n\n00:09.920 --> 00:10.030\nWord\n"
    assert "00:09.920 --> 00:10.000\nWord" in retime("a.vtt", source, tm).text


def test_chapters_that_touch_a_replacement_are_flagged():
    tm = TimeMap(20, 79, [Span(0, 5, 0, 5), Span(6, 20, 65, 79)])
    chapters = [{"startTime": 0, "endTime": 5.05}, {"startTime": 5.95}]
    result = retime("c.json", json.dumps({"version": "1.2.0", "chapters": chapters}), tm)
    assert [c.note for c in result.review] == [
        "end time: the audio here was replaced",
        "the audio here was replaced",
    ]


def test_a_small_cut_does_not_hide_a_replacement():
    spans = [Span(0, 10, 0, 10), Span(10.3, 14, 10, 13.7), Span(15, 30, 73.7, 88.7)]
    source = "WEBVTT\n\n00:09.000 --> 00:14.200\nBoth\n"
    result = retime("a.vtt", source, TimeMap(30, 88.7, spans))
    assert [c.note for c in result.review] == ["the audio here was replaced"]


def test_times_in_sentences_are_left_alone_unless_asked():
    source = "1:10 Topic\nRecorded at 9:30 am in 16:9. The demo at 2:00 is great.\n"
    plain = retime("n.txt", source, TM)
    assert plain.text == source.replace("1:10", "1:40")
    assert plain.notices == [
        "left 1 timestamp(s) in running text alone; use --all-times to move them too"
    ]
    every = retime("n.txt", source, TM, every=True)
    assert every.text == source.replace("1:10", "1:40").replace("2:00", "2:20")


def test_cut_chapter_line_is_flagged_not_deleted():
    result = retime("n.txt", "1:41 Gone\n1:48 Also gone\n1:50 Kept\n", TM)
    assert result.text == "2:10 Gone\n2:10 Also gone\n2:10 Kept\n"
    assert [c.label for c in result.review] == ["Gone", "Also gone"]


def test_links_with_times_are_reported():
    result = retime("n.md", "1:10 [Topic](https://youtu.be/x?t=70)", TM)
    assert result.text == "1:40 [Topic](https://youtu.be/x?t=70)"
    assert "left 1 link(s)" in result.notices[0]


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        ("a.vtt", "hello", "WEBVTT"),
        ("a.srt", "hello", "no captions"),
        (
            "a.srt",
            "1\n00:00:01,000 --> 00:00:02,000\nA\n2\n00:00:03,000 --> 00:00:04,000\nB",
            "blank line before each caption.*00:00:03,000",
        ),
        ("a.vtt", "WEBVTT\n\n1.5 --> 2.5\nA", "valid times"),
        ("a.json", "{", "not valid JSON"),
        ("a.json", '{"x": 1}', "expected Podcasting 2.0"),
        ("a.json", '{"chapters": [{"title": "x"}]}', "startTime"),
        ("a.json", '{"chapters": [{"startTime": NaN}]}', "startTime"),
        ("a.txt", "no times here", "no timestamps"),
        ("a.docx", "", "unsupported"),
    ],
)
def test_bad_files(name, text, message):
    with pytest.raises(FormatError, match=message):
        retime(name, text, TM)


EDITS = {
    "insert": TimeMap(400, 430, [Span(0, 100, 0, 100), Span(100, 400, 130, 430)]),
    "cut": TimeMap(400, 390, [Span(0, 100, 0, 100), Span(110, 400, 100, 390)]),
    "replace": TimeMap(400, 420, [Span(0, 100, 0, 100), Span(110, 400, 130, 420)]),
}
SPANS = {"before": (90, 100), "after": (110, 120), "across": (95, 118), "inside": (102, 108)}
CUT, SWAP, MID = "part of this line was cut", "the audio here was replaced", "new audio starts"
GONE = "removed"


def _entry(kind: str, a: int, b: int, tm: TimeMap):
    def at(t: int) -> str:
        return f"{t // 60}:{t % 60:02}"

    if kind == "cue":
        text = f"WEBVTT\n\n0{at(a)}.000 --> 0{at(b)}.000\nx\n"
        return retime("a.vtt", text, tm)
    if kind == "range":
        return retime("a.txt", f"{at(a)} - {at(b)} x", tm)
    key, end = ("segments", "") if kind == "open" else ("chapters", f', "endTime": {b}')
    text = f'{{"{key}": [{{"startTime": {a}{end}}}, {{"startTime": {b}}}]}}'
    return retime("a.json", text, tm)


@pytest.mark.parametrize("kind", ["cue", "open", "chapter", "range"])
@pytest.mark.parametrize(
    ("edit", "where", "expected"),
    [
        ("insert", "before", {}),
        ("insert", "after", {}),
        ("insert", "across", {"cue": MID, "open": MID}),
        ("cut", "before", {}),
        ("cut", "after", {}),
        ("cut", "across", {"cue": CUT, "open": CUT}),
        ("cut", "inside", {"cue": GONE, "open": GONE, "chapter": GONE, "range": "all of its"}),
        ("replace", "before", {}),
        ("replace", "after", {}),
        ("replace", "across", {"cue": SWAP, "open": SWAP}),
        ("replace", "inside", {"cue": SWAP, "open": SWAP, "chapter": SWAP, "range": SWAP}),
    ],
)
def test_what_gets_flagged(kind, edit, where, expected):
    """A chapter may span an edit; a spoken line may not without a look."""
    note = _entry(kind, *SPANS[where], EDITS[edit]).changes[0].note
    assert note.startswith(expected[kind]) if kind in expected else note == ""


@pytest.mark.parametrize("space", ["\xa0", "&nbsp;"])
def test_notes_lines_after_a_hard_space(space):
    """Some podcast hosts put a non-breaking space after every line break."""
    tm = TimeMap(400, 430, [Span(0, 60, 0, 60), Span(60, 400, 90, 430)])
    text = f"<p>(0:00) One<br>{space}(1:10) Two<br>{space}1:20 Three</p>"
    result = retime("n.html", text, tm)
    assert result.text == f"<p>(0:00) One<br>{space}(1:40) Two<br>{space}1:50 Three</p>"
    assert not result.notices
