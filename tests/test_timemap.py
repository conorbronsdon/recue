import pytest

from recue.timemap import Point, Span, TimeMap

# 30 s added at 60, 10 s cut at 100-110, 200-210 swapped for 25 s, 300-305 same-length swap.
TM = TimeMap(
    400,
    435,
    [
        Span(0, 60, 0, 60),
        Span(60, 100, 90, 130),
        Span(110, 200, 130, 220),
        Span(210, 300, 245, 335),
        Span(305, 400, 340, 435),
    ],
)


@pytest.mark.parametrize(
    ("t", "expected"),
    [
        (0, Point(0)),
        (59, Point(59)),
        (59.95, Point(90)),  # just before the insert still belongs after it
        (60, Point(90)),
        (99, Point(129)),
        (100, Point(130, "this moment was cut")),
        (105, Point(130, "this moment was cut")),
        (110, Point(130)),
        (205, Point(232.5, "the audio here was replaced")),
        (210, Point(245)),
        (302, Point(337, "the audio here was replaced")),
        (400, Point(435)),
        (500, Point(535, "past the end of the old audio")),
    ],
)
def test_start(t, expected):
    assert TM.start(t) == expected


@pytest.mark.parametrize(
    ("t", "expected"),
    [
        (60, Point(60)),
        (60.05, Point(60)),
        (61, Point(91)),
        (100, Point(130)),
        (105, Point(130, "this moment was cut")),
        (200, Point(220)),
        (210, Point(245)),
        (400, Point(435)),
    ],
)
def test_end(t, expected):
    assert TM.end(t) == expected


def test_chapter_snap_reaches_further():
    assert TM.start(59.2, snap=1.0) == Point(90)
    assert TM.start(58.9, snap=1.0) == Point(58.9)


def test_edits_and_match():
    assert [(g.kind, g.removed, g.added) for g in TM.edits] == [
        ("insert", 0, 30),
        ("cut", 10, 0),
        ("replace", 10, 25),
        ("replace", 5, 5),
    ]
    assert TM.match == pytest.approx(375 / 400)


def test_removed():
    assert TM.removed(101, 109)
    assert TM.removed(100, 110)
    assert not TM.removed(99, 105)
    assert not TM.removed(99.96, 100)  # ends where the cut begins
    assert not TM.removed(201, 209)  # replaced: keep, but flag


def test_json_round_trip():
    TM.names = {"old": "a.mp3", "new": "b.mp3"}
    assert TimeMap.from_json(TM.to_json()) == TM


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        "{}",
        '{"recue_map": 2}',
        '{"recue_map": 1, "old_duration": 9, "new_duration": 9, "spans": []}',
        '{"recue_map": 1, "old_duration": 9, "new_duration": 9, "spans": [[5,9,5,9],[0,4,0,4]]}',
        '{"recue_map": 1, "old_duration": 100, "new_duration": 110, "spans": [[0,100,10,50]]}',
        '{"recue_map": 1, "old_duration": 100, "new_duration": 90, "spans": [[0,100,0,100]]}',
        '{"recue_map": 1, "old_duration": 9, "new_duration": 9, "spans": [[0,NaN,0,NaN]]}',
        '{"recue_map": 1, "old_duration": NaN, "new_duration": 9, "spans": [[0,9,0,9]]}',
    ],
)
def test_bad_maps_are_rejected(text):
    with pytest.raises(ValueError, match=r"recue map|map version"):
        TimeMap.from_json(text)
