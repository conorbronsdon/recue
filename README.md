<div align="center">

# recue

Re-time podcast chapters, transcripts and show notes when the audio changes.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-blue?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Podcast](https://img.shields.io/badge/Podcast-Chain_of_Thought-purple?style=flat-square)](https://chainofthought.show/?utm_source=github&utm_medium=referral&utm_campaign=repo-readme&utm_content=recue)
[![X](https://img.shields.io/badge/X-@ConorBronsdon-black?style=flat-square&logo=x)](https://x.com/ConorBronsdon)

</div>

---

You publish an episode, then add a sponsor read, trim a tangent, or cut a different version for YouTube. Every chapter, caption and show-note timestamp after that point is now wrong.

`recue` compares the old audio with the new audio, works out what was added and removed, and writes copies of your files with the right times. It needs no edit list and no speech-to-text, and it runs on your machine.

```console
$ recue episode-v1.mp3 episode-v2.mp3 chapters.txt
old 45:00, new 45:50, 99% matched
      1:30.0  20.0s added (new audio 1:30-1:50)
     15:00.0  45.0s added (new audio 15:20-16:05)
     30:00.0  15.0s cut

chapters.txt -> chapters.recued.txt: 4 timestamps, 0 to review
          0:00 -> 0:00         Intro
          1:30 -> 1:50         How it started
         15:00 -> 16:05        The rebuild
         40:00 -> 40:50        What's next
```

## Install

You need Python 3.11 or newer and [ffmpeg](https://ffmpeg.org/download.html) on your PATH.

```bash
git clone https://github.com/conorbronsdon/recue
uv tool install ./recue     # or: pip install ./recue
```

## Use

```bash
# What changed between two versions?
recue old.mp3 new.mp3

# Re-time files. Originals are never modified: this writes *.recued.* copies.
recue old.mp3 new.mp3 chapters.json episode.vtt shownotes.md

# Fit podcast timestamps to the YouTube cut
recue podcast.mp3 youtube.mp4 chapters.txt

# Preview only
recue old.mp3 new.mp3 chapters.txt --dry-run

# Save the comparison and reuse it without the audio
recue old.mp3 new.mp3 --save-map episode.map.json
recue apply episode.map.json episode.srt
```

The old audio must be the version your timestamps were made for. Anything ffmpeg can read works, video included.

| Files | What moves |
|---|---|
| `.json` | [Podcasting 2.0 chapters](https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/examples/chapters/jsonChapters.md) and [JSON transcripts](https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/examples/transcripts/transcripts.md) |
| `.vtt`, `.srt` | Cue times, plus word-level times inside WebVTT cues |
| `.txt`, `.md`, `.html` | Times that open a line or list item, such as `(12:30) Topic`. Add `--all-times` to move times inside sentences too |

Useful options: `-o DIR` writes to a folder, `--strict` writes nothing if any timestamp needs a human look, including times it leaves alone inside links or sentences, `--force` replaces earlier output. `recue --help` lists the rest.

## What happens at an edit

- **Something was added:** a chapter or caption that starts there moves to after the new audio. One that ends there stays before it.
- **Something was cut:** captions and JSON chapters that were entirely inside the cut are dropped and listed. A chapter that began inside it moves to the cut point. In show notes the line is kept and flagged, so you decide. A caption is flagged if it loses half a second or more, or at least half its length. Smaller trims are not.
- **Something was replaced:** affected timestamps get a best guess and are flagged for review. A caption that overlaps the replaced part by less than 0.1 seconds is moved to its edge and not flagged.
- **The first chapter stays at 0:00**, even if a pre-roll was added, because players expect it.
- **The files don't match:** `recue` stops with exit code 3 and writes nothing. By default at least half of the shorter file has to match.

## How it works

Both files are decoded to 8 kHz mono and reduced to ten loudness-independent frequency bands, 50 times a second. Five-second probes from the old audio are located in the new audio by cross-correlation, which gives a set of candidate offsets. A Viterbi pass then assigns every 20 ms of the old audio to one of those offsets or to "missing", so each edit gets its own start and end.

The idea of moving timestamps by comparing audio is not new. [Sushi](https://github.com/tp7/Sushi) did it for video subtitles, and is worth a look if you work with ASS files.

## Limits

- Speed changes don't work. If the new version was sped up, it won't match.
- If a section moved to a different place in the episode, only one position is kept, and times in the other are flagged.
- An edit made during silence can be placed anywhere in that silence. You won't hear the difference.
- Dynamically inserted ads differ for each listener, so `recue` can't fix timestamps for everyone at once.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests generate their own audio.

## About

Built by [Conor Bronsdon](https://conorbronsdon.com/?utm_source=github&utm_medium=referral&utm_campaign=repo-readme&utm_content=recue), host of the [Chain of Thought](https://chainofthought.show/?utm_source=github&utm_medium=referral&utm_campaign=repo-readme&utm_content=recue) podcast. Find me on [GitHub](https://github.com/conorbronsdon), [X](https://x.com/ConorBronsdon) and [LinkedIn](https://www.linkedin.com/in/conorbronsdon/).

More tools for podcasters:

- [podcast-benchmark](https://github.com/conorbronsdon/podcast-benchmark): compare a show with its peers using only public data
- [ai-tools-for-creators](https://github.com/conorbronsdon/ai-tools-for-creators): a community list of tools for people who make things

---

## Disclaimer

*This is an independent personal project, not affiliated with, sponsored by, or endorsed by any company. All views expressed are my own.*

## License

[MIT](LICENSE)
