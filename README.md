# Cinnamon | Beta

Watch TV shows, movies, and anime from your terminal. Search, pick a title, and it plays in mpv or VLC.

[![version](https://img.shields.io/pypi/v/cinnamon-cli)](https://pypi.org/project/cinnamon-cli/)
[![Python](https://img.shields.io/badge/python-%3E%3D3.10-blue)](#)
[![License](https://img.shields.io/badge/license-CC%20BY--NC%204.0-green)](#)
[![Platform](https://img.shields.io/badge/platform-windows%20%7C%20linux%20%7C%20termux-lightgrey)](#)

## Quick start

You'll need **Python 3.10+** and either [mpv](https://mpv.io) or [VLC](https://videolan.org).

### Install

```bash
pip install cinnamon-cli
cinnamon setup
```

> The setup wizard asks for a TMDB API key ([Create a free account here](https://www.themoviedb.org/signup)), the api key is used for show and movie information. If you skip it, Cinnamon uses an **experimental** 2embed search (no key needed) and falls back to Cinemeta if 2embed is down. It works, but is less reliable.



### Get a player
> Please note that MacOS version has not been tested since we dont have access to a mac

| Platform | mpv | VLC |
|---|---|---|
| **Windows** | `scoop install mpv` or download from [mpv.io](https://mpv.io) | [videolan.org](https://videolan.org) |
| **macOS** | `brew install mpv` | `brew install --cask vlc` |
| **Linux** | `apt install mpv` (Debian/Ubuntu) | `apt install vlc` |
| **Termux** | `pkg install mpv` | `pkg install vlc` |

### Watch a show or movie

```bash
cinnamon search "Breaking Bad"
cinnamon search "Inception"
```

For Anime you can run:

```bash
cinnamon anime "Chainsaw Man"
```

By default you'll be asked whether to watch sub or dub. Skip the prompt with
`--sub` / `--dub`:

```bash
cinnamon anime "Chainsaw Man" --sub
cinnamon anime "Frieren" --dub
```


you can also run it like this:

```bash
cinnamon Inception
cinnamon Breaking bad
cinnamon Chainsaw man # Not reccomended to search anime like this


# Or like this
cin Inception
cin Breaking bad
cin anime Chainsaw man

```

### Check season and episode counts

Use `--count` to print a show's season and episode totals without resolving a
stream. Combine it with `-s` for a single season:

```bash
cinnamon watch --id 1396 -t tv --count
cinnamon watch --id 1396 -t tv --count -s 2
cinnamon anime "Frieren" --count
```

For anime, counts reflect the episodes available from the anime source. Movies
print a short message instead of season data.

### Download episodes

Range downloads resolve the next episode in the background while the current
episode downloads. If that lookup fails, is too slow, or produces a stream URL
that has expired, Cinnamon falls back to normal sequential resolution.

Downloading needs [yt-dlp](https://github.com/yt-dlp/yt-dlp).


```bash
pip install yt-dlp
```

Now you can run:

```bash
cinnamon search "Breaking Bad" -d -e 1-5
```

---

## Commands

| If you run this… | …this happens |
|---|---|
| `cinnamon anime <query>` | Search anime via AniList (no API key needed) |
| `cinnamon search <query>` | Find a show, pick an episode, watch it |
| `cinnamon watch --id 123 -s 2 -e 5` | Go straight to S2E5 without menus |
| `cinnamon play <url>` (or `play-url`) | Play any m3u8/mp4 link |
| `cinnamon download list` | Show tracked downloads and clean up completed/failed ones |
| `cinnamon schedule` | Show this week's trending TV shows and movies (requires a TMDB key) |
| `cinnamon resume` | Continue an interrupted download |
| `cinnamon history` | Show watch history |
| `cinnamon history <query>` | Show episodes played for a show and continue from next |
| `cinnamon history clear` | Clear all watch history |
| `cinnamon history toggle [on/off]` | Enable or disable history tracking |
| `cinnamon config history show` | Show whether history tracking is enabled |
| `cinnamon config history toggle [on/off]` | Enable or disable via config |
| `cinnamon scrapers` | See available streaming sources |
| `cinnamon update` | Check for and install the latest version |
| `cinnamon config show` | View your settings |

### Common flags

| Flag | What it does |
|---|---|
| `-s <N>` | Season number |
| `-e <N>` or `-e <start-end>` | Episode or range (e.g. `-e 1-10`) |
| `-d` | Download instead of streaming |
| `--scraper <name>` | Force a specific scraper |
| `--player mpv` or `--player vlc` | Choose player |
| `-q 720p` | Pick quality (480p, 720p, 1080p, best, worst) |
| `--sub` | Prefer subtitled audio (skips the translation prompt) |
| `--dub` | Prefer dubbed audio (skips the translation prompt) |
| `--info-only` | Just print the stream URL |
| `--count` | Print season and episode counts, then exit |

---

## Scrapers (streaming sources)

**Built-in (work out of the box):**

| Name | For |
|---|---|
| `nova` | TV shows & movies from novahd.cc (direct CDN HLS + subtitles) |
| `vidfast` | TV shows & movies from vidfast.vc (TMDB ids, unencrypted fMP4 HLS, large library) |
| `pressplayz` | TV shows & movies from vidspark.to (pressplayz's main server; limited catalog) |
| `rive` | TV shows & movies from RiveStream (aggregated providers, HLS) |
| `hianime` | Anime from hianime.at (primary anime source, sub & dub) |
| `anikoto` | Anime from anikototv.to (sub & dub, auto-fallback for anime) |

---

## Configuration

Settings are stored in `~/.config/cinnamon/config.json` (Linux/macOS/Termux) or `%APPDATA%/cinnamon/config.json` (Windows). Change them anytime:

```bash
cinnamon config default-player mpv
cinnamon config default-scraper nova
cinnamon config set-api-key YOUR_KEY
cinnamon config show-api-key
cinnamon config scraper <name> set <key> <value>
cinnamon config scraper <name> show
```

---

## Notes

Anime movies now work (both sub and dub). Use `--sub` or `--dub` to pick your translation, or just run the command and it will ask.

This project is mostly vibe coded, so
feel free to give us feedback so we can improve this project and make it as good as possible.

inspired by [ani-cli](https://github.com/pystardust/ani-cli)

---

[Contributing](CONTRIBUTING.md) · [Disclaimer](DISCLAIMER.md)
