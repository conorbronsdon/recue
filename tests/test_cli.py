import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import edit, speechlike

from recue.audio import RATE
from recue.cli import describe, main
from recue.timemap import Span, TimeMap

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@pytest.fixture
def work(tmp_path):
    tm = TimeMap(400, 430, [Span(0, 60, 0, 60), Span(60, 400, 90, 430)])
    (tmp_path / "m.json").write_text(tm.to_json(), encoding="utf-8")
    (tmp_path / "notes.txt").write_bytes("0:00 Intro\r\n1:10 Caf\u00e9\r\n".encode())
    return tmp_path


def test_apply_writes_a_copy(work, capsys):
    assert main(["apply", str(work / "m.json"), str(work / "notes.txt")]) == 0
    assert (work / "notes.recued.txt").read_bytes() == "0:00 Intro\r\n1:40 Caf\u00e9\r\n".encode()
    assert (work / "notes.txt").read_bytes() == "0:00 Intro\r\n1:10 Caf\u00e9\r\n".encode()
    assert "1:10 -> 1:40" in capsys.readouterr().out


def test_dry_run_writes_nothing(work):
    before = sorted(p.name for p in work.iterdir())
    assert main(["apply", str(work / "m.json"), str(work / "notes.txt"), "-n"]) == 0
    assert sorted(p.name for p in work.iterdir()) == before


def test_existing_output_needs_force(work, capsys):
    out = work / "notes.recued.txt"
    out.write_text("mine")
    args = ["apply", str(work / "m.json"), str(work / "notes.txt")]
    assert main(args) == 1
    assert out.read_text() == "mine"
    assert "use --force" in capsys.readouterr().err
    assert main([*args, "--force"]) == 0
    assert out.read_text(encoding="utf-8").startswith("0:00 Intro")


def test_originals_are_never_overwritten(work):
    source = work / "notes.txt"
    before = source.read_bytes()
    args = ["apply", str(work / "m.json"), str(source), "-o", str(work), "--force"]
    assert main(args) == 1
    assert source.read_bytes() == before


def test_outputs_never_replace_any_input(work, capsys):
    other = work / "notes.recued.txt"
    other.write_text("1:10 Mine")
    args = ["apply", str(work / "m.json"), str(work / "notes.txt"), str(other), "--force"]
    assert main(args) == 1
    assert other.read_text() == "1:10 Mine"
    assert not (work / "notes.recued.recued.txt").exists()
    assert "which is an input" in capsys.readouterr().err


def test_force_replaces_a_link_and_not_what_it_points_to(work):
    other = work / "unrelated.doc"
    other.write_text("precious")
    os.link(other, work / "notes.recued.txt")
    assert main(["apply", str(work / "m.json"), str(work / "notes.txt"), "--force"]) == 0
    assert other.read_text() == "precious"
    assert (work / "notes.recued.txt").read_text(encoding="utf-8").startswith("0:00 Intro")
    assert not list(work.glob(".recue-*"))


@needs_ffmpeg
def test_saved_map_never_replaces_the_audio(tmp_path, episode):
    old = tmp_path / "old.mp3"
    _encode(episode, old)
    before = old.read_bytes()
    assert main([str(old), str(old), "--save-map", str(old), "--force"]) == 1
    assert old.read_bytes() == before


def test_one_bad_file_stops_every_write(work):
    (work / "bad.vtt").write_text("nope")
    assert (
        main(["apply", str(work / "m.json"), str(work / "notes.txt"), str(work / "bad.vtt")]) == 1
    )
    assert not (work / "notes.recued.txt").exists()


def test_strict_holds_output_for_review(work):
    (work / "late.txt").write_text("9:00 Past the end")
    args = ["apply", str(work / "m.json"), str(work / "late.txt")]
    assert main([*args, "--strict"]) == 4
    assert not (work / "late.recued.txt").exists()
    assert main(args) == 0


@pytest.mark.parametrize(
    "line", ["1:10 [Topic](https://youtu.be/x?t=70)", "1:10 Topic\nDemo at 2:00"]
)
def test_strict_holds_output_for_times_left_alone(work, line):
    (work / "links.md").write_text(line)
    args = ["apply", str(work / "m.json"), str(work / "links.md")]
    assert main([*args, "--strict"]) == 4
    assert not (work / "links.recued.md").exists()
    assert main(args) == 0


def _encode(samples, path):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "1", "-i", "-",
         "-b:a", "32k", str(path)],
        input=samples.tobytes(), check=True,
    )  # fmt: skip


@needs_ffmpeg
def test_end_to_end_with_real_mp3s(tmp_path, episode, capsys):
    new, _ = edit(episode, [(60, 0, speechlike(30, 3)), (120, 10, None)])
    old_mp3, new_mp3 = tmp_path / "old.mp3", tmp_path / "new.mp3"
    _encode(episode, old_mp3)
    _encode(new, new_mp3)
    chapters = tmp_path / "chapters.txt"
    chapters.write_text("0:00 Intro\n1:00 After the ad\n2:30 End\n")
    saved = tmp_path / "map.json"
    assert main([str(old_mp3), str(new_mp3), str(chapters), "--save-map", str(saved)]) == 0
    assert (tmp_path / "chapters.recued.txt").read_text() == (
        "0:00 Intro\n1:30 After the ad\n2:50 End\n"
    )
    assert "30.0s added" in capsys.readouterr().out
    assert TimeMap.from_json(saved.read_text()).names == {"old": "old.mp3", "new": "new.mp3"}


@needs_ffmpeg
def test_unrelated_audio_exits_3_and_writes_nothing(tmp_path, episode):
    _encode(episode, tmp_path / "a.mp3")
    _encode(speechlike(240, 55), tmp_path / "b.mp3")
    notes = tmp_path / "notes.txt"
    notes.write_text("1:00 Topic")
    assert main([str(tmp_path / "a.mp3"), str(tmp_path / "b.mp3"), str(notes)]) == 3
    assert not (tmp_path / "notes.recued.txt").exists()


@needs_ffmpeg
def test_video_without_sound_is_a_clean_error(tmp_path, capsys):
    silent = tmp_path / "silent.mp4"
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=1", str(silent)]
    subprocess.run(command, check=True)
    assert main([str(silent), str(silent)]) == 1
    assert "has no audio track" in capsys.readouterr().err


def test_missing_file_is_a_clean_error(tmp_path, capsys):
    assert main([str(tmp_path / "x.mp3"), str(tmp_path / "y.mp3")]) == 1
    assert "no such file" in capsys.readouterr().err


def test_readme_example(tmp_path, capsys):
    """The sample output in the README is what the tool prints."""
    tm = TimeMap(
        2700,
        2750,
        [Span(0, 90, 0, 90), Span(90, 900, 110, 920), Span(900, 1800, 965, 1865),
         Span(1815, 2700, 1865, 2750)],
    )  # fmt: skip
    (tmp_path / "m.json").write_text(tm.to_json())
    (tmp_path / "chapters.txt").write_text(
        "0:00 Intro\n1:30 How it started\n15:00 The rebuild\n40:00 What's next\n"
    )
    assert main(["apply", str(tmp_path / "m.json"), str(tmp_path / "chapters.txt")]) == 0
    printed = "\n".join(describe(tm)) + "\n" + capsys.readouterr().out
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    sample = readme.split("chapters.txt\n", 1)[1].split("```", 1)[0]
    assert printed.replace(f"{tmp_path}{os.sep}", "") == sample
