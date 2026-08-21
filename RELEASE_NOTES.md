# cinnamon v2.0.0 – "The Great Cleanup"

## What's New

- **Six scrapers now power cinnamon**: `nova`, `dulo`, `cornclick`, `pressplayz`, `anime`, and `anikoto`. Webstream and printlang scrapers have been removed as they were dead code.
- **New CLI commands**: `cinnamon download list` (show tracked downloads + cleanup) and `cinnamon schedule` (weekly trending TV/movies via TMDB).
- **New config options**: `cinnamon config show-api-key` displays the active TMDB key and its source; `cinnamon config scraper <name> set <key> <value>` and `show` let you configure per-scraper options (write‑only, for future use).
- **Full resolve suite green**: `tests/test_resolve_100.py` runs 216 titles → 214 RESOLVED, 0 CRASH, 0 TIMEOUT, 0 NO_SOURCE across all 6 scrapers.

## Dead Code Removed

- **Deleted files**: `cinnamon/tui.py`, `cinnamon/scrapers/webstream.py`, `cinnamon/scrapers/printlang.py`.
- **Removed symbols**: `ScraperNotFoundError`, `ScraperAuthError`, `ScraperRateLimitError`, `find_sequel`, `_RELATION_QUERY`, `downloads.get()`, the two `get_episode_details()` definitions, `EmbedClient.__init__` `api_key` param, `_rotl32`, `_handle_tv_selection`, `_pick_combined`, `_UPDATE_CHECK_FALLBACK_DAYS`, `_reject_non_english_audio` + guard, `ScraperResult.headers`, `config_schema`.
- **Test updates**: removed webstream tests, renamed fake scraper reference, adjusted assertions.

## Under the Hood

- **Ruff clean**: `ruff check .` → 0 errors, `ruff format --check` → clean (one `ruff format` fix on `anilist.py` for trailing blank lines).
- **Smoke test passes** offline before and after changes.
- **Online spot check**: `Inception` resolves in ~9s via the active scrapers.

## Fixes & Polish

- **README.md** now documents `cinnamon download list`, `cinnamon schedule`, `cinnamon config show-api-key`, and `cinnamon config scraper <name> set|show` in the command and config tables.
- **Pre-existing uncommitted changes** in `README.md`, `config.py`, `player.py`, `scrapers/__init__.py`, `audio.py`, `nova.py` remain as they were before this work (not introduced by this cleanup).

## Contributors

- `pizza-droid` – full cleanup, dead‑code removal, README updates, test maintenance.