# Contributing to Cinnamon

Thanks for wanting to help! This project is mostly vibe coded, so any
feedback, bug reports, and pull requests are very welcome.

## Development setup

Requirements: **Python 3.10+** and either [mpv](https://mpv.io) or
[VLC](https://videolan.org) for playback tests.

```bash
git clone https://github.com/Katzover/cinnamon.git
cd cinnamon
pip install -e .
```

Run the setup wizard (optionally add a TMDB API key):

```bash
cinnamon setup
```

If you skip the key, the app uses the experimental keyless search. Either way,
resolving streams works — only the metadata search is less reliable.

## Where things live

| Path | What it is |
|---|---|
| `cinnamon/cli.py` | All click commands (`search`, `watch`, `play`, `anime`, `download`, `config`, …) |
| `cinnamon/scrapers/` | One file per scraper, registered in `scrapers/__init__.py` |
| `cinnamon/tmdb.py` | TMDB client (needs API key) |
| `cinnamon/embedapi.py` | Keyless TMDB-mirror search fallback (`EmbedClient`) |
| `cinnamon/config.py` | Config dir handling + settings |
| `cinnamon/history.py` / `downloads.py` | Watch history and download tracking |
| `tests/` | Test suites (see below) |

## Conventions

- **Follow the existing style.** Read a neighboring file first; match its
  imports, naming, and structure. Use absolute imports (`from cinnamon.x import y`).
- **No dead code.** If you remove a feature, delete its code, flags, and
  commands too — don't leave unused options behind.
- **No secrets in commits.** `config.json` (and any TMDB key) lives outside
  the repo — never commit a key, token, or local path.
- **Keep the README in sync** when you add/rename commands or scrapers.
  There is intentionally no `CHANGELOG.md` — release notes live in the
  GitHub releases.
- **Commits:** short imperative messages, one logical change per commit,
  matching the style of recent history (e.g. `Add concurrent 216-title
  end-to-end resolve test`).

## Adding a scraper

1. Create `cinnamon/scrapers/<name>.py` with a class subclassing
   `BaseScraper` (see `scrapers/base.py` and any existing scraper).
2. Give it `name` and `description` class attributes — they show up in
   `cinnamon scrapers`.
3. Resolve by TMDB id (keyless, like the other built-ins) and return a
   `ScraperResult` with `m3u8_url`, `referer`, and `title`.
4. Register it in `_BUILTIN_SCRAPERS` in `cinnamon/scrapers/__init__.py`.
5. Add a row to the scrapers table in `README.md`.
6. Test it: `cinnamon watch --id 27205 -t movie --info-only` and a couple of
   shows/anime, then make sure it appears in the resolve test run.

## Adding a command

Add a `@cli.command(...)` function in `cinnamon/cli.py`, wrapped with
`@_handle_errors`. Keep the body thin — extract logic into helpers. Add a row
to the README commands table. If it's an alias, prefer a thin wrapper calling
a shared helper (click refuses to stack two `@cli.command` decorators on one
function).

## Testing

The suites are plain scripts, run directly — no pytest needed:

```bash
python3 tests/test_ui_smoke.py
```

Offline UI smoke test (fake scrapers/TMDB/player; fuzzes every interactive
picker with bad input, EOF, and non-TTY stdin).

```bash
python3 tests/test_resolve_100.py            # default: 8 workers
python3 tests/test_resolve_100.py --workers 4
python3 tests/test_resolve_100.py --only "Inception"
```

Online end-to-end test: 216 real titles through `watch --info-only` in
isolated config dirs (concurrent by default). It needs network and takes a
couple of minutes. The corpus of `(tmdb_id, kind, label)` entries is built
from the keyless search so ids are real — if you add entries, source them the
same way (generate with the `EmbedClient` search, don't guess ids).

Run both before opening a PR, and mention the outcome in the PR description.

## Pull requests

- Branch from `master`, PR back to `master`.
- Describe what you changed and why, and what you ran to verify it.
- One feature/fix per PR.

## Releases

1. Bump the version in `cinnamon/__init__.py` and `pyproject.toml`.
2. Commit, then push a tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
   The tag push triggers the PyPI publish workflow (`.github/workflows/`).
3. Create the release with notes on GitHub (`gh release create vX.Y.Z
   --target master`), covering what changed since the last release. The
   release notes are the changelog.
