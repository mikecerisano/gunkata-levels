# Gunkata levels

**This library has moved to [GunkataMod/gunkata-levels](https://github.com/GunkataMod/gunkata-levels)** (the page: <https://gunkatamod.github.io/gunkata-levels/>). This copy stays up so that Gunkata 0.3.1 and earlier keep working; new levels and rating threads are at the new address. Update the app to 0.4.0 or later and it uses the new address by itself.

The level index for [Gunkata](https://github.com/GunkataMod/gunkata). Each folder under `levels/` is one level for Pistol Whip: the chart, scenery and set pieces, a manifest, a cover and preview frames.

**Levels come without their song.** Each one links to the exact recording it was charted to. The Gunkata desktop app gets the song from that link, or takes a file you choose, checks that it is the same recording, lines up the start and builds the level for your headset. `tools/share_level.py install` in the main repository does the same from a terminal.

A level carries its audio only when its submitter declared the right to share it (their own work, permission, or a Creative Commons licence). Those levels say so, and install with no extra step.

**No game files are hosted here.** A level names the game's enemy movements; the installer reads them from your own copy of the game.

Every level here is a Gunkata level: it uses enemies, colours or obstacles that the unmodified game does not have, so it plays on a game with Gunkata set up on it (the app's first-run step, "Patch my game"; your original is backed up and can be restored). Plain stock-game remixes are not listed: players can already make and share those with the game's own tools.

## Sending a level

Levels are curated. Send yours with the app's **Submit a level** page, which opens an issue here; the maintainer plays each one on a headset before it is added. An automatic check comments on the issue within minutes with what it found. [CONTRIBUTING.md](CONTRIBUTING.md) has the steps and what a level needs. Please do not open pull requests that add levels.

## Rating a level

Each level has a rating thread (an issue labelled `level-rating`). Comment `Rating: 4`, from 1 to 5. [CONTRIBUTING.md](CONTRIBUTING.md#rating-a-level) says more.

## What is in this repository

| Path | What it is |
|---|---|
| `levels/<slug>/` | One level as `share_level.py pack` writes it |
| `levels/index.json`, `levels/index.html` | The list the app and the web page read, built by `share_level.py index levels` |
| `levels/ratings.json` | Averages and counts, built by `tools/ratings.py` from the rating threads |
| `levels/app-config.json` | The Gunkata app's remote config at its second address (the app falls back to it when the copy in the Gunkata repository cannot be read). The same bytes as `app/remote-config.json` there: change both together |
| `tools/intake.py`, `tools/review.py`, `tools/ratings.py` | The automatic intake of submissions; the maintainer's review commands; collecting ratings |
| `tests/` | Offline tests of the intake (`python3 -m unittest discover -s tests`) |
| `submitters.json` | Which GitHub account (login and numeric id) submitted each level, written by the Accept workflow; only that account updates a level without the maintainer's `replace`. Not published. |
| `.github/` | The submission form; the Submission and Accept workflows (the intake); the Levels workflow (disabled) |

This is an unofficial fan project, not affiliated with the makers of Pistol Whip or with any artist or label.

Submissions are reviewed by hand: each one is played before it is accepted. This can take up to five days. You will get a reply on your submission either way.
