import numpy as np
import pytest
from conftest import edit, speechlike

from recue.align import NoMatch, align
from recue.audio import FPS, RATE, features
from recue.timemap import Point


def retake(samples, seed=9):
    """Quieter, brighter and noisier, as after a re-export."""
    noise = np.random.default_rng(seed).normal(size=len(samples)) * 0.0005
    return (0.4 * (samples - 0.5 * np.roll(samples, 1)) + noise).astype(np.float32)


def build(episode, edits):
    new, kept = edit(episode, edits)
    return align(features(episode), features(retake(new))), kept


def check(tm, kept, close=0.1):
    """Every surviving time maps correctly, right up to each edit."""
    for a, b, new in kept:
        for t in [a + close, a + 0.5, (a + b) / 2, b - 0.5, b - close]:
            if a <= t < b:
                point = tm.start(t, snap=0)
                assert point.note == "", (t, point)
                assert point.time == pytest.approx(new + t - a, abs=0.05), t


def test_same_audio_has_no_edits(episode):
    tm, _ = build(episode, [])
    assert tm.edits == []
    assert tm.match > 0.99
    assert tm.start(123.45).time == pytest.approx(123.45, abs=0.001)


def test_insert_cut_and_preroll(episode):
    tm, kept = build(
        episode,
        [(0, 0, speechlike(20, 2)), (60, 0, speechlike(31, 3)), (120, 14.1, None)],
    )
    assert [g.kind for g in tm.edits] == ["insert", "insert", "cut"]
    assert [g.added for g in tm.edits] == pytest.approx([20, 31, 0], abs=0.05)
    assert [g.old_start for g in tm.edits] == pytest.approx([0, 60, 120], abs=0.1)
    assert tm.edits[2].old_end == pytest.approx(134.1, abs=0.1)
    check(tm, kept)


@pytest.mark.parametrize("length", [0.3, 0.5, 0.9, 2.0, 5.0])
def test_short_cuts_are_placed_at_both_edges(episode, length):
    tm, kept = build(episode, [(100.0, length, None)])
    (cut,) = tm.edits
    assert cut.kind == "cut"
    assert cut.old_start == pytest.approx(100.0, abs=0.1)
    assert cut.removed == pytest.approx(length, abs=0.05)
    check(tm, kept, close=0.15)


def test_replaced_ad_of_another_length(episode):
    tm, kept = build(episode, [(80, 30, speechlike(45, 4))])
    (swap,) = tm.edits
    assert swap.kind == "replace"
    assert (swap.old_start, swap.old_end) == pytest.approx((80, 110), abs=0.15)
    assert (swap.new_start, swap.new_end) == pytest.approx((80, 125), abs=0.15)
    assert tm.start(95).note == "the audio here was replaced"
    check(tm, kept, close=0.2)


def test_short_stretch_between_two_ads_keeps_its_own_offset(episode):
    tm, kept = build(episode, [(90, 0, speechlike(15, 5)), (98, 0, speechlike(15, 6))])
    assert [g.added for g in tm.edits] == pytest.approx([15, 15], abs=0.05)
    check(tm, kept)


def test_inserted_teaser_copied_from_later_in_the_episode(episode):
    teaser = episode[150 * RATE : 175 * RATE]
    tm, kept = build(episode, [(0, 0, teaser)])
    assert [g.kind for g in tm.edits] == ["insert"]
    check(tm, kept)


def test_moved_section_is_not_mapped_backwards(episode):
    moved = episode[180 * RATE : 210 * RATE]
    tm, _ = build(episode, [(40, 0, moved), (180, 30, None)])
    news = [v for s in tm.spans for v in (s.new_start, s.new_end)]
    assert news == sorted(news)
    assert tm.start(195).note == "this moment was cut"


def test_early_section_moved_to_the_end(episode):
    new = np.concatenate(
        [episode[: 20 * RATE], episode[50 * RATE :], episode[20 * RATE : 50 * RATE]]
    )
    tm = align(features(episode), features(retake(new)))
    assert tm.start(10) == Point(10)
    assert tm.start(35).note == "this moment was cut"
    assert tm.start(150).time == pytest.approx(120, abs=0.05)


def test_unrelated_audio_is_refused(episode):
    with pytest.raises(NoMatch, match="sampled passages"):
        align(features(episode), features(speechlike(240, seed=77)))


def test_mostly_different_audio_is_refused(episode):
    mixed = np.concatenate([episode[: 60 * RATE], speechlike(180, seed=78)])
    with pytest.raises(NoMatch, match=r"only 2[45]% of the shorter file"):
        align(features(episode), features(mixed))
    assert align(features(episode), features(mixed), min_match=0.2).match < 0.3


def test_silence_and_short_files_are_refused(episode):
    with pytest.raises(NoMatch):
        align(features(np.zeros(60 * RATE, np.float32)), features(episode))
    with pytest.raises(NoMatch, match="at least 10 seconds"):
        align(features(episode[: 5 * RATE]), features(episode))


def test_features_line_up_with_time():
    x = np.zeros(10 * RATE, np.float32)
    x[4 * RATE :] = np.random.default_rng(0).normal(size=6 * RATE) * 0.1
    f = features(x)
    assert f.shape == (11, 10 * FPS)
    jump = np.abs(np.diff(f[10])).argmax()
    assert abs(jump - 4 * FPS) <= 2
