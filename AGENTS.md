# recue: agent instructions

Python command-line tool that re-times chapters, transcripts and show notes from two versions of an episode's audio. Usage and behavior are in [README.md](README.md).

## Layout

- `src/recue/audio.py`: decodes with ffmpeg and builds the features
- `src/recue/align.py`: finds the edits between two files
- `src/recue/timemap.py`: maps an old time to a new one
- `src/recue/formats.py`: reads and rewrites each file format
- `src/recue/cli.py`: commands, output files and exit codes
- `src/recue/check.py`: `recue check`, which judges published chapter times
- `src/recue/published.py`: reads feeds, chapters files and YouTube through yt-dlp

## Rules

- A wrong timestamp written without a flag is the worst failure. When a time has to be guessed, flag it. The only exceptions are the small caption overlaps listed in the README under "What happens at an edit". Checked by `tests/test_timemap.py` and `tests/test_formats.py`.
- Never modify an input file. Checked by `tests/test_cli.py`.
- `recue check` never changes anything that is published, and treats feed and video text as untrusted. Checked by `tests/test_check.py`.
- Tests make their own audio, feeds and videos. Never use a real show's data. Never commit audio files; `.gitignore` blocks the common types.

## Before a pull request

CI runs these on Python 3.11 and 3.13:

```bash
uv sync --locked
uv run ruff check . && uv run ruff format --check .
uv run pytest -q
```
