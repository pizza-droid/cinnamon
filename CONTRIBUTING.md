# Contributing

This project is mostly vibe coded. If you hit a bug, open an issue. If you
fixed something, send a PR. Both are appreciated.

## Setup

You need Python 3.10+ and mpv or VLC if you want to test playback.

```bash
git clone https://github.com/pizza-droid/cinnamon.git
cd cinnamon
pip install -e .
```

Then run `cinnamon setup`. It asks for a TMDB API key but you can skip it:
the app falls back to the experimental keyless search. Streams resolve either
way, the search is just less reliable without a key.

## Where things live

| Path | What it is |
|---|---|
| `cinnamon/cli.py` | Click commands (`search`, `watch`, `play`, `anime`, `download`, `config`, …) |
| `cinnamon/ui.py` | Console/panels and the shared questionary pickers (`_select`, `_prompt`, ESC-back) |
| `cinnamon/search.py` | TMDB client factory (`_get_tmdb`) + unified search + selection routing |
| `cinnamon/playback.py` | Scraper fallback chain, resolve/play, quality menu, episode & anime pickers |
| `cinnamon/updates.py` | Update check against GitHub tags |
| `cinnamon/setup_wizard.py` | First-run setup flow |
| `cinnamon/scrapers/` | One file per scraper, registered in `scrapers/__init__.py` |
| `cinnamon/tmdb.py` | TMDB client (needs API key) |
| `cinnamon/embedapi.py` | Keyless 2embed metadata client (`EmbedClient`) |
| `cinnamon/keyless.py` | Keyless metadata fallback to Cinemeta when 2embed is down (`KeylessClient`) |
| `cinnamon/config.py` | Config dir handling + settings |
| `cinnamon/history.py` / `downloads.py` | Watch history and download tracking |
| `tests/` | Test suites (see below) |

## Conventions

- Match the style of the file you're editing. Absolute imports
  (`from cinnamon.x import y`), no dead code. If you remove a feature, remove
  its flags and commands too, don't leave them behind.
- Never commit secrets. `config.json` and any TMDB key live outside the repo,
  keep them there.
- Update the README when you add or rename commands/scrapers. There is no
  `CHANGELOG.md` on purpose, release notes live in the GitHub releases.
- Commits: short imperative messages, one logical change per commit. Look at
  the recent history for the style.

## Adding a scraper

1. Create `cinnamon/scrapers/<name>.py`, subclass `BaseScraper` (look at
   `scrapers/base.py` and any existing scraper first).
2. Set `name` and `description` class attributes, they show up in
   `cinnamon scrapers`.
3. Resolve by TMDB id like the other built-ins and return a `ScraperResult`
   with `m3u8_url`, `referer`, and `title`.
4. Register it in `_BUILTIN_SCRAPERS` in `cinnamon/scrapers/__init__.py`.
5. Add a row to the scrapers table in `README.md`.
6. Test with `cinnamon watch --id 27205 -t movie --info-only` plus a show or
   two, then run the resolve test and make sure it still passes.

## Adding a command

Add a `@cli.command(...)` function in `cinnamon/cli.py` wrapped in
`@_handle_errors`. Keep the body thin and pull the logic into the matching
helper module: UI bits go in `ui.py`, search in `search.py`, play/resolve
flows in `playback.py`. Add a row to the README commands table. For aliases,
use a thin wrapper that calls a shared helper: click won't let you stack two
`@cli.command` decorators on the same function.

Note for tests: `tests/test_ui_smoke.py` monkeypatches module attributes, so
if you move or rename a helper, update the patch targets there — patch the
module that *calls* the helper, not just where it's defined.

## Testing

The suites are plain scripts, no pytest needed:

```bash
python3 tests/test_ui_smoke.py
```

Offline smoke test. It fakes the scrapers, TMDB, and the player and throws
bad input, EOF, and non-TTY stdin at every interactive picker to make sure
the UI doesn't crash.

```bash
python3 tests/test_resolve_100.py            # default: 8 workers
python3 tests/test_resolve_100.py --workers 4
python3 tests/test_resolve_100.py --only "Inception"
```

Online end-to-end test: 216 real titles through `watch --info-only`, each in
its own isolated config dir, 8 at a time. Needs network, takes a few minutes.
The corpus of `(tmdb_id, kind, label)` entries comes from the keyless search
so the ids are real. If you add entries, generate them the same way with the
`KeylessClient` search, don't guess ids.

Run both before opening a PR and say what you ran in the description.

## Pull requests

- Branch from `master`, PR back to `master`.
- One feature or fix per PR.
- Say what changed and how you tested it.

## Releases

1. Bump the version in `cinnamon/__init__.py` and `pyproject.toml`.
2. Commit and push a tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
   Pushing the tag runs the PyPI publish workflow (`.github/workflows/`).
3. Create the release on GitHub with notes (`gh release create vX.Y.Z
   --target master`). The release notes are the changelog.
