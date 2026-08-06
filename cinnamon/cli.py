import concurrent.futures
import subprocess
import sys
import time
import webbrowser
from functools import wraps

import click
import questionary
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from . import __version__
from .config import (
    THEMES,
    get_ensured_dirs,
    get_scraper_config,
    get_theme,
    get_tmdb_api_key,
    load_config,
    save_config,
    set_scraper_config,
)
from .embedapi import EmbedClient
from .errors import (
    CinnamonError,
    MissingAPIKey,
    PlayerError,
    PlayerLaunchError,
    PlayerNotFoundError,
    ScraperError,
    TMDBAuthError,
    TMDBConnectionError,
    TMDBError,
    TMDBNotFoundError,
    TMDBRateLimitError,
)
from .player import download_video, play, ytdlp_install_hint
from .scrapers import get_scraper, list_scrapers
from .scrapers.audio import english_audio_ok
from .tmdb import TMDBClient

console = Console()

RESOLVE_TIMEOUT = 90

_ANIME_GENRE_ID = 16


def _is_anime(show):
    origin = show.get("origin_country") or []
    if "JP" not in origin:
        return False
    if show.get("original_language") == "ja":
        return True
    ids = show.get("genre_ids") or [g["id"] for g in show.get("genres", []) if "id" in g]
    if _ANIME_GENRE_ID in ids:
        return True
    return False


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _print_error(title, detail=None):
    t = get_theme()
    if detail:
        console.print(
            Panel(
                f"[{t['error']}]{title}[/{t['error']}]\n[{t['dim']}]{detail}[/{t['dim']}]",
                border_style=t["error"],
            )
        )
    else:
        console.print(Panel(f"[{t['error']}]{title}[/{t['error']}]", border_style=t["error"]))


def _print_success(title, detail=None):
    t = get_theme()
    if detail:
        console.print(
            Panel(
                f"[{t['success']}]{title}[/{t['success']}]\n[{t['dim']}]{detail}[/{t['dim']}]",
                border_style=t["success"],
            )
        )
    else:
        console.print(Panel(f"[{t['success']}]{title}[/{t['success']}]", border_style=t["success"]))


def _print_info(title, detail=None):
    t = get_theme()
    if detail:
        console.print(
            Panel(
                f"[{t['info']}]{title}[/{t['info']}]\n[{t['dim']}]{detail}[/{t['dim']}]",
                border_style=t["info"],
            )
        )
    else:
        console.print(Panel(f"[{t['info']}]{title}[/{t['info']}]", border_style=t["info"]))


# ---------------------------------------------------------------------------
# interactive selection UI
#
# One focus point: the highlighted row (class:highlighted) is bright, every
# other row (class:text) is dimmed grey, and the question line (class:question)
# is the anchor. All pickers route through _select so the look is consistent.
# ---------------------------------------------------------------------------

_POINTER = "❯"

# prompt_toolkit needs hex colors, not rich color names. Map the theme accents
# to hex so the picker's focus color matches the active theme.
_Q_HEX = {
    "orange1": "#ffaf00",
    "deep_sky_blue1": "#00afff",
    "blue": "#0000ff",
    "white": "#ffffff",
    "bright_white": "#ffffff",
    "grey50": "#7f7f7f",
    "grey35": "#595959",
}


def _q_hex(name):
    return _Q_HEX.get(name, "#ffaf00")


def _q_style():
    """questionary Style that makes the focused choice the clear focus point."""
    t = get_theme()
    accent = _q_hex(t.get("accent", "orange1"))
    dim = _q_hex(t.get("dim", "grey50"))
    return questionary.Style(
        [
            ("qmark", f"fg:{accent}"),
            ("question", f"bold fg:{accent}"),
            ("pointer", f"bold fg:{accent}"),
            ("highlighted", f"bold fg:{accent}"),
            ("text", f"fg:{dim}"),
            ("separator", f"fg:{dim}"),
            ("instruction", f"fg:{dim}"),
            ("answer", f"bold fg:{accent}"),
            ("disabled", f"fg:{dim} italic"),
        ]
    )


_BACK = "__back__"  # sentinel: user pressed ESC — go back one menu level


def _bind_esc_back(prompt):
    """Make ESC exit a questionary prompt with the _BACK sentinel, so nested
    menus can treat it as a back button (questionary ignores ESC by default)."""
    try:
        from prompt_toolkit.keys import Keys

        bindings = prompt.application.key_bindings

        @bindings.add(Keys.Escape, eager=True)
        def _esc(event):
            event.app.exit(result=_BACK)
    except Exception:
        pass


def _select(message, choices, default=None, **kwargs):
    """questionary.select with cinnamon's focus style applied.

    ESC acts as a back button: it aborts the prompt and returns the _BACK
    sentinel so the caller can step back to the previous menu."""
    kwargs.setdefault("pointer", _POINTER)
    try:
        prompt = questionary.select(message, choices=choices, default=default, style=_q_style(), **kwargs)
        _bind_esc_back(prompt)
        return prompt.unsafe_ask()
    except Exception:
        return None


def _prompt(message, default=None, password=False):
    """rich Prompt.ask that degrades gracefully when stdin is closed (EOF) or
    not a TTY — returns the default instead of aborting the whole command.

    This is what keeps the CLI from crashing under automation, Termux, or a
    closed pipe (where Prompt.ask raises EOFError and click turns it into a
    hard SystemExit)."""
    try:
        return Prompt.ask(message, default=default, password=password)
    except (EOFError, KeyboardInterrupt):
        return default
    except Exception:
        return default


_UPDATE_CHECK_CACHE = 86400  # 24 hours
_UPDATE_CHECKED = False  # in-process dedup

_UPDATE_REPO = "pizza-droid/cinnamon"


_UPDATE_CHECK_FALLBACK_DAYS = 7


_search_cache = {}
_search_history = []  # Track search queries in this session


def _latest_version():
    import requests

    # Primary: GitHub Tags API (includes lightweight tags, not just releases).
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{_UPDATE_REPO}/tags",
            timeout=8,
            headers={"Accept": "application/vnd.github+json"},
        )
        if resp.status_code == 200:
            tags = resp.json()
            if tags:
                tag = tags[0].get("name", "")
                if tag:
                    return tag[1:] if tag.startswith("v") else tag
    except Exception:
        pass

    # Fallback: parse version from pyproject.toml on the default branch.
    try:
        resp = requests.get(
            f"https://raw.githubusercontent.com/{_UPDATE_REPO}/master/pyproject.toml",
            timeout=8,
        )
        if resp.status_code == 200:
            for line in resp.text.splitlines():
                line = line.strip()
                if line.startswith("version = "):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return None


def _check_for_updates():
    global _UPDATE_CHECKED
    if _UPDATE_CHECKED:
        return
    _UPDATE_CHECKED = True
    try:
        cfg = load_config()
        last_check = cfg.get("_update_check", 0)
        if time.time() - last_check < _UPDATE_CHECK_CACHE:
            return

        latest = _latest_version()
        if not latest:
            # Network failed — don't cache, retry next run.
            return

        current = __version__
        try:
            cur = tuple(map(int, current.split(".")))
            lat = tuple(map(int, latest.split(".")))
        except ValueError:
            cfg["_update_check"] = time.time()
            save_config(cfg)
            return

        if lat <= cur:
            # Up to date: record check so we don't nag for a while.
            cfg["_update_check"] = time.time()
            save_config(cfg)
            return

        # Update available: remind every run (don't cache the timestamp).
        t = get_theme()
        console.print(
            f"  [{t['info']}]Update available:[/] {current} → [bold]{latest}[/]  "
            f"[dim](run[/dim] [cyan]cinnamon update[/cyan][dim])[/dim]"
        )
    except Exception:
        pass


_tmdb_client_instance = None


def _get_tmdb():
    global _tmdb_client_instance
    if _tmdb_client_instance is not None:
        return _tmdb_client_instance
    try:
        client = TMDBClient()
        # Validate the key with a minimal request so a revoked/invalid key
        # falls back to EmbedClient immediately instead of mid-search.
        client.search_tv("a")
        _tmdb_client_instance = client
        return client
    except (MissingAPIKey, TMDBAuthError):
        _tmdb_client_instance = EmbedClient()
        return _tmdb_client_instance


# ---------------------------------------------------------------------------
# unified search pipeline
# ---------------------------------------------------------------------------


def _search_tmdb(query: str, media_type: str | None = None) -> list[dict]:
    """Search TMDB (or 2embed fallback) for TV and/or movies."""
    tmdb = _get_tmdb()
    results = []

    if media_type in (None, "tv"):
        tv = tmdb.search_tv(query).get("results", [])
        for r in tv:
            r["_media_type"] = "tv"
            r["_source"] = "tmdb"
            results.append(r)

    if media_type in (None, "movie"):
        movie = tmdb.search_movie(query).get("results", [])
        for r in movie:
            r["_media_type"] = "movie"
            r["_source"] = "tmdb"
            results.append(r)

    return results


def _search_anilist(query: str) -> list[dict]:
    """Search AniList for anime."""
    try:
        from .anilist import search_anime

        results = search_anime(query)
        for r in results:
            r["_media_type"] = "anime"
            r["_source"] = "anilist"
        return results
    except Exception:
        return []


def _merge_and_rank_results(
    tmdb_results: list[dict],
    anilist_results: list[dict],
    query: str,
) -> list[dict]:
    """Merge TMDB and AniList results, deduplicate, and sort by relevance."""
    # Build a map of normalized titles to detect duplicates across sources.
    # Key is just the normalized title — if TMDB and AniList return the same
    # show, only the TMDB entry is kept (it has real IDs for scrapers).
    seen = set()
    merged = []

    def norm_title(t: str) -> str:
        import re

        return re.sub(r"[^\w]", "", t.lower())

    q_norm = norm_title(query)

    # Add TMDB results first (they have real IDs for scrapers)
    for r in tmdb_results:
        title = r.get("name") or r.get("title") or "?"
        key = norm_title(title)
        if key not in seen:
            seen.add(key)
            merged.append(r)

    # Add AniList results, skipping cross-source duplicates
    for r in anilist_results:
        title = (
            r.get("title", {}).get("english")
            or r.get("title", {}).get("romaji")
            or r.get("title", {}).get("native")
            or "?"
        )
        key = norm_title(title)
        if key not in seen:
            seen.add(key)
            merged.append(r)

    # Score and sort by relevance
    def score(item: dict) -> tuple:
        if item.get("_media_type") == "anime":
            title = (
                item.get("title", {}).get("english")
                or item.get("title", {}).get("romaji")
                or item.get("title", {}).get("native")
                or ""
            )
            # anime has genre, season info etc. - prioritize exact matches
        else:
            title = item.get("name") or item.get("title") or ""

        t_norm = norm_title(title)
        # Exact match first
        if t_norm == q_norm:
            return (0, -item.get("popularity", 0))
        # Starts with query
        if t_norm.startswith(q_norm):
            return (1, -item.get("popularity", 0))
        # Contains query
        if q_norm in t_norm:
            return (2, -item.get("popularity", 0))
        # Fuzzy: word overlap
        q_words = set(q_norm.split())
        t_words = set(t_norm.split())
        overlap = len(q_words & t_words)
        if overlap > 0:
            return (3, -overlap, -item.get("popularity", 0))
        return (4, -item.get("popularity", 0))

    merged.sort(key=score)
    return merged


def _format_search_result(item: dict) -> tuple[str, str, str]:
    """Return (title, year, tag) for a search result item."""
    mtype = item.get("_media_type", "tv")

    if mtype == "anime":
        title = (
            item.get("title", {}).get("english")
            or item.get("title", {}).get("romaji")
            or item.get("title", {}).get("native")
            or "?"
        )
        year = str((item.get("startDate") or {}).get("year", ""))
        tag = "Anime"
        return title, year, tag

    if mtype == "movie":
        title = item.get("title", "?")
        year = (item.get("release_date", "") or "")[:4]
        tag = "Movie"
        return title, year, tag

    # TV
    title = item.get("name", "?")
    year = (item.get("first_air_date", "") or "")[:4]
    tag = "Anime" if _is_anime(item) else "TV"
    return title, year, tag


def _pick_search_result(results: list[dict], message: str) -> dict | None:
    """Unified picker for search results with type tags."""
    if not results:
        return None

    try:
        choices = []
        for item in results:
            title, year, tag = _format_search_result(item)
            parts = []
            if year:
                parts.append(f"({year})")
            parts.append(f"[{tag}]")
            label = f"{title}  {' '.join(parts)}"
            choices.append(questionary.Choice(title=label, value=item))
        return _select(message, choices)
    except Exception:
        # Fallback to numbered table
        table = Table(border_style="dim")
        table.add_column("#", style="cyan")
        table.add_column("Title", style="white")
        table.add_column("Info", style="green")
        for i, item in enumerate(results, 1):
            title, year, tag = _format_search_result(item)
            info = f"({year}) [{tag}]" if year else f"[{tag}]"
            table.add_row(str(i), title, info)
        console.print(table)
        attempts = 0
        while True:
            try:
                choice = int(_prompt(f"{message} (enter number)", default="1"))
                if 1 <= choice <= len(results):
                    return results[choice - 1]
                console.print(f"[red]Pick a number between 1 and {len(results)}.[/red]")
            except ValueError:
                console.print("[red]Invalid input. Enter a number.[/red]")
            attempts += 1
            if attempts >= 10:
                console.print("[red]Too many invalid attempts.[/red]")
                return None


def _narrow_and_search(query: str, tmdb_only: bool = False) -> list[dict]:
    """Progressively narrow query by removing trailing words until results found."""
    cache_key = (query, tmdb_only)
    if cache_key in _search_cache:
        return _search_cache[cache_key]

    narrowed = query.split()
    while narrowed:
        q = " ".join(narrowed)
        tmdb_results = _search_tmdb(q)
        anilist_results = [] if tmdb_only else _search_anilist(q)
        results = _merge_and_rank_results(tmdb_results, anilist_results, query)
        if results:
            _search_cache[cache_key] = results
            return results
        narrowed = narrowed[:-1]

    _search_cache[cache_key] = []
    return []


def _run_unified_search(query: str, tmdb_only: bool = False) -> dict | None:
    """Run unified search and return selected item, or None if cancelled."""
    if not query or not query.strip():
        return None

    query = query.strip().replace("'", "")

    # Save to search history
    global _search_history
    if query not in _search_history and load_config().get("history_enabled", True):
        _search_history.append(query)
        # Keep only last 50
        if len(_search_history) > 50:
            _search_history = _search_history[-50:]

    # Try cached or fresh search
    results = _narrow_and_search(query, tmdb_only=tmdb_only)

    if not results:
        _print_info(f'No results found for "{query}".')
        return None

    show = _pick_search_result(results, "Select a title:")
    return show


def _show_search_history():
    """Show in-memory search history and let user pick one to re-search."""
    if not load_config().get("history_enabled", True):
        _print_info("Search history is disabled (use 'cinnamon history toggle' to enable).")
        return
    global _search_history

    if not _search_history:
        _print_info("No search history in this session.")
        return

    # Show most recent first
    history = list(reversed(_search_history))

    table = Table(border_style="dim")
    table.add_column("#", style="cyan")
    table.add_column("Recent Searches", style="white")

    for i, q in enumerate(history, 1):
        table.add_row(str(i), q)

    console.print(table)

    try:
        choice = int(_prompt("Search again (enter number)", default="1"))
        if 1 <= choice <= len(history):
            selected = history[choice - 1]
            ctx = click.get_current_context()
            if ctx:
                ctx.invoke(search, query=(selected,))
    except (ValueError, EOFError, KeyboardInterrupt):
        pass


def _find_show_anidb(session, show_dict):
    """Try to find an anime on anidb using all available title variants
    from an AniList result dict (english, romaji, native)."""
    from .scrapers.anime import _find_show

    titles = show_dict.get("title", {})
    tried = set()
    for key in ("english", "romaji", "native"):
        name = titles.get(key)
        if name:
            lowered = name.lower().strip()
            if lowered not in tried:
                tried.add(lowered)
                aid = _find_show(session, name)
                if aid:
                    return aid
    return None


def _handle_anime_selection(
    show: dict,
    season: int | None,
    ep_str: str | None,
    player: str | None,
    quality: str | None,
    info_only: bool,
    download: bool,
    scraper: str | None,
):
    """Route an anime result through the anime flow (anidb with anikoto
    fallback)."""
    import requests as _req

    from .history import get_history as _get_history
    from .scrapers.anikoto import _anikoto_episodes, _find_show_anikoto, _find_show_anikoto_multi
    from .scrapers.anime import _anidb_episodes, _find_show

    show_name = _format_search_result(show)[0]

    session = _req.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    anidb_id = _find_show(session, show_name)
    if not anidb_id:
        anidb_id = _find_show_anidb(session, show)

    anikoto_id = None
    episodes_detail = None
    if anidb_id:
        episodes_detail = _anidb_episodes(session, anidb_id)
    if not episodes_detail:
        anikoto_id = _find_show_anikoto_multi(session, show) or _find_show_anikoto(session, show_name)
        if anikoto_id:
            episodes_detail = _anikoto_episodes(session, anikoto_id)

    if not anidb_id and not anikoto_id:
        _print_error(f'No match for "{show_name}" on anidb or anikoto.')
        return
    if not episodes_detail:
        _print_error("No episode data from the anime source.")
        return

    # Check history for resume
    if not ep_str:
        entries = _get_history(show_name)
        if entries:
            last = entries[0]
            if last.get("episode"):
                resume_ep = last["episode"] + 1
                try:
                    answer = (
                        Prompt.ask(
                            f"  Resume from [bold]S{last.get('season', 1)}E{resume_ep}[/bold]? [dim](y/n)[/dim]",
                            default="y",
                            show_default=False,
                        )
                        .strip()
                        .lower()
                    )
                    if answer in ("", "y", "yes"):
                        ep_str = str(resume_ep)
                except (EOFError, KeyboardInterrupt):
                    ep_str = str(resume_ep)

    anilist_id = show.get("id") if show.get("_source") == "anilist" else None
    return _run_anime_flow(
        show_name,
        episodes_detail,
        season,
        ep_str,
        player,
        quality,
        info_only,
        download,
        anidb_id=anidb_id,
        anilist_id=anilist_id,
        anikoto_id=anikoto_id,
    )


def _handle_tv_selection(
    show: dict,
    tmdb,
    season: int | None,
    ep_start: int | None,
    ep_end: int | None,
    scraper: str | None,
    player: str | None,
    quality: str | None,
    info_only: bool,
    download: bool,
):
    """Route a TV result through the episode picker."""
    mtype = show.get("_media_type", "tv")
    title_key = "name" if mtype == "tv" else "title"
    show_name = show.get(title_key, "?")

    # Auto-detect anime from TMDB data
    if scraper is None and mtype == "tv" and _is_anime(show):
        scraper = "anime"
        _print_info("Detected anime — using [bold]anime[/bold] scraper")

    if mtype == "movie":
        _play_movie(show, scraper, player, quality, info_only, download)
        return None

    if season is not None and ep_start is not None:
        _play_with_menu(
            show,
            season,
            ep_start,
            ep_end,
            f"S{season:02d}E{ep_start:02d}",
            scraper,
            player,
            quality,
            info_only,
            download,
        )
        return None

    theme = get_theme()
    console.clear()
    console.print(Panel(f"[bold {theme['accent']}]{show_name}[/bold {theme['accent']}]", border_style=theme["border"]))

    return _interactive_episode_picker(tmdb, show, scraper, player, quality, info_only, download, ep_start, ep_end)


def _handle_search_selection(
    show: dict,
    season: int | None,
    ep_str: str | None,
    player: str | None,
    quality: str | None,
    info_only: bool,
    download: bool,
    scraper: str | None,
):
    """Route a search result to the appropriate handler. Returns _BACK when
    the user pressed ESC all the way out of the detail pickers."""
    mtype = show.get("_media_type", "tv")

    tmdb = _get_tmdb()

    if mtype == "anime":
        return _handle_anime_selection(show, season, ep_str, player, quality, info_only, download, scraper)

    # TV or Movie from TMDB
    if mtype == "movie":
        _play_movie(show, scraper, player, quality, info_only, download)
        return None

    # TV show
    ep_start, ep_end = _parse_episode(ep_str) if ep_str else (None, None)

    # Auto-detect anime
    if scraper is None and _is_anime(show):
        scraper = "anime"
        _print_info("Detected anime — using [bold]anime[/bold] scraper")

    if season is not None and ep_start is not None:
        _play_with_menu(
            show,
            season,
            ep_start,
            ep_end,
            f"S{season:02d}E{ep_start:02d}",
            scraper,
            player,
            quality,
            info_only,
            download,
        )
        return None

    return _interactive_episode_picker(tmdb, show, scraper, player, quality, info_only, download, ep_start, ep_end)


# ---------------------------------------------------------------------------


def _handle_errors(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except TMDBAuthError as e:
            _print_error(str(e))
        except TMDBRateLimitError:
            _print_error("TMDB rate limit reached. Wait a moment and try again.")
        except TMDBConnectionError as e:
            _print_error(str(e))
        except TMDBNotFoundError as e:
            _print_error(str(e))
        except TMDBError as e:
            _print_error(str(e))
        except (ScraperError, PlayerError) as e:
            _print_error(str(e))
        except MissingAPIKey:
            _get_tmdb()
        except Exception as e:
            _print_error("Something went wrong.", str(e)[:500])

    return wrapper


def _pick_combined(items, message):
    """Picker for mixed TV/movie results; tags each entry with its type."""
    if not items:
        return None
    try:
        choices = []
        for item in items:
            mtype = item.get("_media_type", "tv")
            title = item.get("title") or item.get("name") or "?"
            date = item.get("release_date") or item.get("first_air_date") or ""
            year = (date or "")[:4]
            tag = "Movie" if mtype == "movie" else "TV"
            label = f"{title}  ({year})  [{tag}]"
            choices.append(questionary.Choice(title=label, value=item))
        return _select(message, choices)
    except Exception:
        # Fallback to a numbered table
        table = Table(border_style="dim")
        table.add_column("#", style="cyan")
        table.add_column("Title", style="white")
        table.add_column("Year", style="green")
        table.add_column("Type", style="yellow")
        for i, item in enumerate(items, 1):
            mtype = item.get("_media_type", "tv")
            title = item.get("title") or item.get("name") or "?"
            date = item.get("release_date") or item.get("first_air_date") or ""
            table.add_row(str(i), title, (date or "")[:4], "Movie" if mtype == "movie" else "TV")
        console.print(table)
        attempts = 0
        while True:
            try:
                choice = int(_prompt(f"{message} (enter number)", default="1"))
                if 1 <= choice <= len(items):
                    return items[choice - 1]
                console.print(f"[red]Pick a number between 1 and {len(items)}.[/red]")
            except ValueError:
                console.print("[red]Invalid input. Enter a number.[/red]")
            attempts += 1
            if attempts >= 10:
                console.print("[red]Too many invalid attempts.[/red]")
                return None


def _pick_with_arrows(items, title_key, subtitle_key, message):
    if not items:
        return None
    try:
        choices = []
        for item in items:
            if callable(title_key):
                title = str(title_key(item) or "?")
            else:
                title = str(item.get(title_key, "?") or "?")
            subtitle = ""
            if subtitle_key:
                if callable(subtitle_key):
                    subtitle = str(subtitle_key(item) or "")
                else:
                    subtitle = str(item.get(subtitle_key, "") or "")
            label = title if not subtitle else f"{title}  ({subtitle})"
            choices.append(questionary.Choice(title=label, value=item))
        return _select(message, choices)
    except Exception:
        return _pick_numbered(items, title_key, subtitle_key, message)


def _pick_numbered(items, title_key, subtitle_key, message):
    if not items:
        return None
    table = Table(border_style="dim")
    table.add_column("#", style="cyan", no_wrap=True)
    table.add_column("Title", style="white")
    if subtitle_key:
        table.add_column(subtitle_key.capitalize() if isinstance(subtitle_key, str) else "", style="green")

    for i, item in enumerate(items, 1):
        if callable(title_key):
            title = str(title_key(item) or "?")
        else:
            title = str(item.get(title_key, "?") or "?")
        row = [str(i), title]
        if subtitle_key:
            if callable(subtitle_key):
                row.append(str(subtitle_key(item) or ""))
            else:
                row.append(str(item.get(subtitle_key, "") or ""))
        table.add_row(*row)

    console.print(table)
    attempts = 0
    while True:
        try:
            choice = int(_prompt(f"{message} (enter number)", default="1"))
            if 1 <= choice <= len(items):
                return items[choice - 1]
            console.print(f"[red]Pick a number between 1 and {len(items)}.[/red]")
        except ValueError:
            console.print("[red]Invalid input. Enter a number.[/red]")
        attempts += 1
        if attempts >= 10:
            console.print("[red]Too many invalid attempts.[/red]")
            return None


def _parse_episode(ep_str):
    """Parse episode string. Returns (start, end) or (None, None)."""
    if not ep_str:
        return None, None
    parts = str(ep_str).split("-", 1)
    try:
        start = int(float(parts[0]))
    except ValueError:
        return None, None
    if len(parts) == 2:
        try:
            end = int(float(parts[1]))
        except ValueError:
            return None, None
        if end < start:
            return None, None
        return start, end
    return start, None


def _play_with_menu(
    show,
    season_num,
    ep_start,
    ep_end,
    ep_name,
    scraper,
    player,
    quality,
    info_only,
    download=False,
    translation=None,
):
    """Play episode(s), then show interactive menu until user quits."""

    from .history import set_history as _set_history

    def _save_history(ep):
        _set_history(show.get("name", "?"), season_num, ep, scraper=scraper, translation=translation, quality=quality)

    if ep_end is not None and ep_end > ep_start:
        if not download:
            _print_error("Episode ranges are only supported with --download.")
            return
        from .downloads import create as _track_create

        show_name = show.get("name", "?")
        range_track_id = _track_create(
            {
                "title": show_name,
                "url": "",
                "tv_id": show.get("id", 0),
                "season": season_num,
                "episode": f"{ep_start}-{ep_end}",
                "quality": quality or "",
                "referer": "",
                "scraper": scraper,
                "translation": translation or "",
            }
        )
        from .downloads import update as _track_update

        try:
            for ep_num in range(ep_start, ep_end + 1):
                ep_name = f"S{season_num:02d}E{ep_num:02d}"
                _resolve_and_play(
                    show,
                    season_num,
                    ep_num,
                    ep_name,
                    scraper,
                    player,
                    quality,
                    info_only,
                    download,
                    translation=translation,
                    range_track_id=range_track_id,
                )
                _save_history(ep_num)
                console.print()
        except KeyboardInterrupt:
            _track_update(range_track_id, status="interrupted")
            raise
        _track_update(range_track_id, status="completed")
        return

    ep_num = ep_start
    while True:
        proc = _resolve_and_play(
            show,
            season_num,
            ep_num,
            ep_name,
            scraper,
            player,
            quality,
            info_only,
            download,
            translation=translation,
        )

        if proc is None or info_only or download:
            return

        try:
            proc.wait()
        except AttributeError:
            return

        _save_history(ep_num)

        console.print()

        choices = [
            questionary.Choice(title="Next episode", value="next"),
            questionary.Choice(title="Previous episode", value="prev"),
            questionary.Choice(title="Replay", value="replay"),
        ]
        choices += [
            questionary.Choice(title="Change quality", value="quality"),
            questionary.Choice(title="Quit", value="quit"),
        ]
        try:
            choice = _select("Options", choices=choices)
        except Exception:
            return

        if not choice or choice == "quit":
            return
        elif choice == "next":
            ep_num += 1
            ep_name = f"S{season_num:02d}E{ep_num:02d}"
        elif choice == "prev":
            ep_num = max(1, ep_num - 1)
            ep_name = f"S{season_num:02d}E{ep_num:02d}"
        elif choice == "replay":
            pass
        elif choice == "quality":
            try:
                quality = _select(
                    "Quality",
                    choices=["480p", "720p", "1080p", "best", "worst"],
                    default=quality or "best",
                )
            except Exception:
                quality = Prompt.ask("Quality (480p, 720p, 1080p, best, worst)", default=quality or "best")


def _reject_non_english_audio(attempt_name, result):
    """True when the resolved stream's English audio cannot be proven.

    Anime is exempt: Japanese audio with English subs is expected there.
    Unverifiable muxed streams are refused too: a silent fallback to Italian
    audio (muxed sources carry no language metadata when their TS lacks
    descriptors) is worse than no source at all.
    """
    if attempt_name in ("anime", "anikoto"):
        return False
    if not result.m3u8_url:
        return False
    return not english_audio_ok(result.m3u8_url, result.referer)


def _resolve_and_play(
    show,
    season_num,
    ep_num,
    ep_name,
    scraper,
    player,
    quality,
    info_only,
    download=False,
    translation=None,
    range_track_id=None,
):
    show_name = show.get("name", "?")
    show_id = show["id"]

    config = load_config()
    scraper_name = scraper or config.get("default_scraper", "webstream")
    scraper_instance = get_scraper(scraper_name)
    if not scraper_instance:
        available = [s["name"] for s in list_scrapers()]
        _print_error(
            f"Unknown scraper: [bold]{scraper_name}[/bold]",
            f"Available: {', '.join(available)}",
        )
        return None

    # Fallback chain: try the chosen scraper, then every other scraper.
    # Only auto-fallback when no scraper was explicitly requested. The anime
    # pair (anidb <-> anikoto) always falls back to each other: anidb is
    # rate-limited and anikoto's CDN hosts rotate, so a show the episode list
    # came from may still need the other source at resolve time.
    all_names = [s["name"] for s in list_scrapers()]
    if scraper:
        fallback_names = [scraper_name]
        if scraper_name in ("anime", "anikoto"):
            fallback_names.append("anikoto" if scraper_name == "anime" else "anime")
    else:
        fallback_names = [scraper_name] + [n for n in all_names if n != scraper_name]

    console.print()

    last_error = None
    for attempt_name in fallback_names:
        attempt = get_scraper(attempt_name)
        if not attempt:
            continue
        try:
            with console.status(f"Resolving via [bold]{attempt_name}[/bold]...", spinner="dots"):
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    info = {"show": show_name, "tv_id": show_id}
                    if season_num is not None:
                        info["season"] = season_num
                    if ep_num is not None:
                        info["episode"] = ep_num
                    else:
                        info["media_type"] = "movie"
                    if quality:
                        info["quality"] = quality
                    if translation:
                        info["translation"] = translation
                    if download:
                        info["download"] = True
                    if show.get("anidb_id"):
                        info["anidb_id"] = show["anidb_id"]
                    if show.get("anikoto_id"):
                        info["anikoto_id"] = show["anikoto_id"]
                    future = pool.submit(attempt.resolve, info)
                    result = future.result(timeout=RESOLVE_TIMEOUT)
            if result:
                if _reject_non_english_audio(attempt_name, result):
                    last_error = (
                        f"Scraper [bold]{attempt_name}[/bold]: English audio could not be "
                        f"verified (stream may be Italian) — refused."
                    )
                    continue
                scraper_name = attempt_name
                break
            last_error = f"Scraper [bold]{attempt_name}[/bold] returned nothing."
        except concurrent.futures.TimeoutError:
            last_error = f"Scraper [bold]{attempt_name}[/bold] timed out after {RESOLVE_TIMEOUT}s."
        except ScraperError as e:
            last_error = str(e)
            continue
    else:
        if last_error:
            _print_error(last_error)
        else:
            _print_error(f"No streaming source found for {show_name} {ep_name}.")
        return None

    if not result:
        _print_error(f"Scraper [bold]{scraper_name}[/bold] returned nothing.")
        return None

    theme = get_theme()
    console.clear()
    console.print(
        Panel(
            f"[{theme['success']}]Stream ready![/{theme['success']}]  [bold]{result.title}[/bold]",
            border_style=theme["success"],
        )
    )

    console.print(f"  [{theme['dim']}]Source:[/{theme['dim']}] {scraper_name}")

    if info_only:
        if result.subtitle_url:
            console.print(f"  [{theme['dim']}]Subs:[/{theme['dim']}] English VTT")
        elif result.hide_subs:
            console.print(f"  [{theme['dim']}]Subs:[/{theme['dim']}] hidden (embedded tracks disabled)")
        else:
            console.print(f"  [{theme['dim']}]Subs:[/{theme['dim']}] none")
        console.print(f"  [{theme['dim']}]URL:[/{theme['dim']}] {result.m3u8_url}")
        return None

    if download:
        if range_track_id:
            track_id = range_track_id
        else:
            from .downloads import create as _track_create

            track_id = _track_create(
                {
                    "title": result.title,
                    "url": result.m3u8_url,
                    "tv_id": show_id,
                    "season": season_num,
                    "episode": ep_num,
                    "quality": quality,
                    "referer": result.referer,
                }
            )
        try:
            download_video(result.m3u8_url, title=result.title, referer=result.referer, track_id=track_id)
        except PlayerNotFoundError:
            _print_error(f"yt-dlp not found. Install it with: {ytdlp_install_hint()}")
            from .downloads import remove as _track_remove

            _track_remove(track_id)
        except PlayerLaunchError as e:
            _print_error(str(e))
            from .downloads import update as _track_update

            _track_update(track_id, status="error")
        except KeyboardInterrupt:
            raise
        return None

    player_choice = player or config.get("default_player", "auto")
    try:
        console.print(f"  [{theme['info']}]Opening in {player_choice.upper()}...[/{theme['info']}]")
        return play(
            result.m3u8_url,
            title=result.title,
            player=player_choice,
            season=season_num,
            episode=ep_num,
            referer=result.referer,
            subtitle_url=result.subtitle_url,
            hide_subs=result.hide_subs,
        )
    except PlayerNotFoundError as e:
        _print_error(str(e))
        return None
    except Exception as e:
        _print_error("Failed to launch player.", str(e))
        return None


def _play_movie(show, scraper, player, quality, info_only, download=False):
    """Resolve and play a movie (single stream, no season/episode)."""
    from .history import set_history as _set_history

    show_name = show.get("title", "?")
    show_id = show["id"]

    config = load_config()
    scraper_name = scraper or config.get("default_scraper", "webstream")
    scraper_instance = get_scraper(scraper_name)
    if not scraper_instance:
        available = [s["name"] for s in list_scrapers()]
        _print_error(
            f"Unknown scraper: [bold]{scraper_name}[/bold]",
            f"Available: {', '.join(available)}",
        )
        return

    console.print()

    movie_show = {"name": show_name, "id": show_id, "title": show_name}
    while True:
        # Pass the raw --scraper flag down so the fallback chain runs when no
        # explicit scraper was requested (same as the TV flow).
        proc = _resolve_and_play(
            movie_show,
            None,
            None,
            f"{show_name}",
            scraper,
            player,
            quality,
            info_only,
            download,
        )

        if proc is None or info_only or download:
            return

        try:
            proc.wait()
        except AttributeError:
            return

        _set_history(show_name, None, None, scraper=scraper, quality=quality)

        console.print()
        try:
            choice = _select(
                "Options",
                choices=[
                    questionary.Choice(title="Replay", value="replay"),
                    questionary.Choice(title="Change quality", value="quality"),
                    questionary.Choice(title="Quit", value="quit"),
                ],
            )
        except Exception:
            return

        if not choice or choice == "quit":
            return
        elif choice == "quality":
            try:
                quality = _select(
                    "Quality",
                    choices=["480p", "720p", "1080p", "best", "worst"],
                    default=quality or "best",
                )
            except Exception:
                quality = Prompt.ask("Quality (480p, 720p, 1080p, best, worst)", default=quality or "best")
        # "replay" falls through and loops with the same quality.


# ---------------------------------------------------------------------------
# custom group (allows `cinnamon <query>` as shortcut for search)
# ---------------------------------------------------------------------------


class CinnamonGroup(click.Group):
    def resolve_command(self, ctx, args):
        if not args:
            return super().resolve_command(ctx, args)
        parent = super()
        cmd = parent.get_command(ctx, args[0])
        if cmd is not None:
            return super().resolve_command(ctx, args)
        cmd = parent.get_command(ctx, "search")
        return "search", cmd, args


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@click.group(cls=CinnamonGroup, invoke_without_command=True)
@click.option("--setup", is_flag=True, help="Run the setup wizard")
@click.version_option(__version__, "--version", "-V")
@click.pass_context
def cli(ctx, setup):
    """Cinnamon - Stream TV shows, movies & anime from the command line."""
    if ctx.invoked_subcommand != "update":
        _check_for_updates()
    if setup:
        ctx.invoke(setup_cmd)
        return
    if ctx.invoked_subcommand is None:
        if not get_tmdb_api_key():
            console.clear()
            console.print(
                Panel.fit(
                    "[bold orange1]Welcome to Cinnamon![/bold orange1]",
                    border_style="bright_yellow",
                )
            )
            console.print()
            console.print("  [dim]Search & watch will use an experimental proxy (no key needed).[/dim]")
            console.print(
                "  [dim]Optional: set a TMDB key later with [cyan]cinnamon config set-api-key <key>[/cyan].[/dim]"
            )
        theme = get_theme()
        console.clear()
        console.print(
            Panel.fit(
                f"[bold {theme['accent']}]Cinna[/bold {theme['accent']}][bold]mon[/bold]  [dim]v{__version__}[/dim]",
                border_style=theme["panel"],
            )
        )
        console.print()
        query = _prompt(f"[bold]Search for a[/bold] [{theme['info']}]show or movie[/{theme['info']}]")
        if query and query.strip():
            ctx.invoke(search, query=(query.strip(),))
        else:
            # Empty input - show search history
            _show_search_history()


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


@cli.command("setup")
def setup_cmd():
    """Run the setup wizard."""
    _setup_wizard()


def _setup_wizard():
    cfg = load_config()
    theme = get_theme()

    console.clear()
    console.print(
        Panel.fit(
            "[bold]⚙ Cinnamon Setup[/bold]",
            border_style=theme["panel"],
        )
    )
    console.print()

    # --- TMDB API Key ---
    existing_key = get_tmdb_api_key()
    if existing_key:
        console.print(f"  [{theme['success']}]✓[/] TMDB API key found")
        if not Confirm.ask("  Replace it?", default=False):
            api_key = existing_key
        else:
            api_key = _setup_api_key()
    else:
        console.print("  No TMDB API key found.")
        console.print("  [dim]Without it, search & watch use an experimental 2embed proxy (less reliable).[/dim]")
        if Confirm.ask("  Add a TMDB API key now?", default=True):
            api_key = _setup_api_key()
        else:
            api_key = None

    if api_key and api_key != existing_key:
        cfg["tmdb_api_key"] = api_key
        save_config(cfg)

    # --- Default player ---
    console.print()
    try:
        player_choice = _select(
            "Default player:",
            choices=[
                questionary.Choice(title="auto  [dim]– detect mpv then VLC[/dim]", value="auto"),
                questionary.Choice(title="vlc", value="vlc"),
                questionary.Choice(title="mpv", value="mpv"),
            ],
            default=cfg.get("default_player", "auto"),
        )
        if player_choice:
            cfg["default_player"] = player_choice
    except Exception:
        pass

    # --- Theme ---
    console.print()
    try:
        theme_names = list(THEMES.keys())
        theme_choice = _select(
            "Color theme:",
            choices=[
                questionary.Choice(
                    title=_theme_preview(name),
                    value=name,
                )
                for name in theme_names
            ],
            default=cfg.get("theme", "cinnamon"),
        )
        if theme_choice:
            cfg["theme"] = theme_choice
    except Exception:
        pass

    save_config(cfg)
    theme = get_theme()

    console.clear()
    console.print(
        Panel.fit(
            f"[{theme['success']}]✓ Setup complete![/]",
            border_style=theme["panel"],
        )
    )
    console.print(f"  [{theme['info']}]cinnamon[/]  –  quick search")
    console.print(f"  [{theme['info']}]cinnamon <show>[/]  –  search & play")
    console.print(f"  [{theme['info']}]cinnamon watch[/]  –  browse episodes")
    console.print()


def _setup_api_key():
    console.print()
    steps = [
        ("1", "Sign up", "https://www.themoviedb.org/signup"),
        ("2", "Verify your email"),
        ("3", "Visit", "https://www.themoviedb.org/settings/api"),
        ("4", 'Click "Create" under "Request an API Key"'),
        ("5", 'Choose "Developer"'),
        ("6", 'Fill in the form (any app name - e.g. "cinnamon")'),
        ("7", 'Copy the "API Key (v3 auth)" value'),
    ]

    for num, action, *rest in steps:
        url = rest[0] if rest else None
        if url:
            console.print(f"  [cyan]{num}.[/cyan] {action}  [underline]{url}[/underline]")
        else:
            console.print(f"  [cyan]{num}.[/cyan] {action}")

    if Confirm.ask("\nOpen step 1 in your browser?", default=True):
        webbrowser.open("https://www.themoviedb.org/signup")

    console.print()
    api_key = Prompt.ask("[bold]Paste your TMDB API Key[/bold] [dim](leave empty to skip)[/dim]")
    if not api_key.strip():
        return None

    from .config import set_tmdb_api_key

    set_tmdb_api_key(api_key.strip())
    try:
        TMDBClient().search_tv("test")
        console.print("  [green]✓ API key verified![/green]")
        return api_key.strip()
    except CinnamonError:
        console.print("  [red]✗ Verification failed.[/red] Check key at https://www.themoviedb.org/settings/api")
        return api_key.strip()


def _theme_preview(name):
    descs = {"cinnamon": "warm orange & gold", "ocean": "cool blue & teal", "mono": "minimal white"}
    desc = descs.get(name, "")
    return f"{name}  —  {desc}"


# ---------------------------------------------------------------------------
# search  (also invoked via `cinnamon <query>` fallback)
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("query", nargs=-1, required=False)
@click.option(
    "-t",
    "--type",
    "media_type",
    type=click.Choice(["tv", "movie"]),
    default=None,
    help="tv or movie (defaults to both)",
)
@click.option("-s", "--season", type=int, help="Season number")
@click.option("-e", "--episode", "ep_str", help="Episode number or range (e.g. 1 or 1-10)")
@click.option("--scraper", help="Scraper name")
@click.option("--player", help="Player: vlc, mpv, or auto")
@click.option("-q", "--quality", help="Video quality: 480p, 720p, 1080p, best, worst")
@click.option("-d", "--download", is_flag=True, help="Download instead of streaming")
@click.option("--info-only", is_flag=True, help="Show the m3u8 URL without playing")
@_handle_errors
def search(query, media_type, season, ep_str, scraper, player, quality, download, info_only):
    """Search for a show or movie, pick one, and watch it."""
    _check_for_updates()

    ep_start, ep_end = _parse_episode(ep_str) if ep_str else (None, None)

    query_str = " ".join(query).replace("'", "") if query else None
    if not query_str:
        console.clear()
        query_str = Prompt.ask("[bold]Search for a[/bold] [cyan]show or movie[/cyan]")

    # Use unified search - include anime results unless media_type is explicitly set
    tmdb_only = media_type is not None
    while True:
        console.clear()
        show = _run_unified_search(query_str, tmdb_only=tmdb_only)

        if not show or show == _BACK:
            return

        outcome = _handle_search_selection(show, season, ep_str, player, quality, info_only, download, scraper)
        if outcome != _BACK:
            return
        # ESC unwound all the way out of the detail pickers — re-show results.


# ---------------------------------------------------------------------------
# watch
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--query", help="Search query (omit for interactive)")
@click.option("--id", "tmdb_id", type=int, help="TMDB show/movie ID")
@click.option(
    "-t",
    "--type",
    "media_type",
    type=click.Choice(["tv", "movie"]),
    default=None,
    help="tv or movie (defaults to both)",
)
@click.option("-s", "--season", type=int, help="Season number")
@click.option("-e", "--episode", "ep_str", help="Episode number or range (e.g. 1 or 1-10)")
@click.option("--scraper", help="Scraper name")
@click.option("--player", help="Player: vlc, mpv, or auto")
@click.option("-d", "--download", is_flag=True, help="Download instead of streaming")
@click.option("--info-only", is_flag=True, help="Show the m3u8 URL without playing")
@click.option("-q", "--quality", help="Video quality: 480p, 720p, 1080p, best, worst")
@_handle_errors
def watch(query, tmdb_id, media_type, season, ep_str, scraper, player, download, info_only, quality):
    """Browse episodes interactively and play one."""
    _check_for_updates()

    ep_start, ep_end = _parse_episode(ep_str) if ep_str else (None, None)

    # Explicit id given: skip TMDB entirely (no API key needed) and let the
    # scraper resolve the stream straight from the id.
    if tmdb_id and media_type == "movie":
        try:
            details = _get_tmdb().get_movie_details(tmdb_id)
            title = details.get("title", f"Movie {tmdb_id}")
        except Exception:
            title = f"Movie {tmdb_id}"
        show = {"title": title, "id": tmdb_id}
        _play_movie(show, scraper, player, quality, info_only, download)
        return
    if tmdb_id and media_type == "tv":
        try:
            details = _get_tmdb().get_tv_details(tmdb_id)
            name = details.get("name", f"Show {tmdb_id}")
        except Exception:
            name = f"Show {tmdb_id}"
        show = {"name": name, "id": tmdb_id}
        if season is not None and ep_start is not None:
            _play_with_menu(
                show,
                season,
                ep_start,
                ep_end,
                f"E{ep_start}",
                scraper,
                player,
                quality,
                info_only,
                download,
            )
        else:
            _interactive_episode_picker(
                _get_tmdb(),
                show,
                scraper,
                player,
                quality,
                info_only,
                ep_start=ep_start,
                ep_end=ep_end,
            )
        return

    # If query provided but no type, use unified search
    if query and media_type is None:
        while True:
            console.clear()
            show = _run_unified_search(query.strip().replace("'", ""))
            if not show or show == _BACK:
                return
            outcome = _handle_search_selection(show, season, ep_str, player, quality, info_only, download, scraper)
            if outcome != _BACK:
                return

    tmdb = _get_tmdb()

    # Explicit movie request.
    if media_type == "movie":
        while True:
            if not tmdb_id and query:
                results = tmdb.search_movie(query).get("results", [])
                show = _pick_with_arrows(results, "title", "release_date", "Select a movie:")
            else:
                query = _prompt("Search for a movie")
                results = tmdb.search_movie(query).get("results", [])
                show = _pick_with_arrows(results, "title", "release_date", "Select a movie:")
            if not show:
                return
            if show == _BACK:
                return
            _play_movie(show, scraper, player, quality, info_only, download)
            return

    # Explicit TV request (or a TMDB id with no type hint).
    if media_type == "tv" or (tmdb_id and media_type is None):
        while True:
            console.clear()
            if tmdb_id:
                # Explicit id given: skip the TMDB metadata lookup (no API key
                # needed); the scraper resolves the stream from the id.
                show = {"name": f"Show {tmdb_id}", "id": tmdb_id}
            elif query:
                results = tmdb.search_tv(query).get("results", [])
                show = _pick_with_arrows(results, "name", "first_air_date", "Select a show:")
                if not show:
                    return
                if show == _BACK:
                    return
            else:
                query = _prompt("Search for a show")
                results = tmdb.search_tv(query).get("results", [])
                show = _pick_with_arrows(results, "name", "first_air_date", "Select a show:")
                if not show:
                    return
                if show == _BACK:
                    return
            if scraper is None and _is_anime(show):
                scraper = "anime"
                _print_info("Detected anime — using [bold]anime[/bold] scraper")
            if season is not None and ep_start is not None:
                _play_with_menu(
                    show,
                    season,
                    ep_start,
                    ep_end,
                    f"E{ep_start}",
                    scraper,
                    player,
                    quality,
                    info_only,
                    download,
                )
                return
            outcome = _interactive_episode_picker(
                tmdb,
                show,
                scraper,
                player,
                quality,
                info_only,
                ep_start=ep_start,
                ep_end=ep_end,
            )
            if outcome != _BACK:
                return
            # ESC unwound out of the episode picker — re-show the show picker.

    # No query, no type, no id - prompt for search
    query = _prompt("[bold]Search for a[/bold] [cyan]show or movie[/cyan]")
    if not query or not query.strip():
        return
    query = query.strip()
    while True:
        console.clear()
        show = _run_unified_search(query.replace("'", ""))
        if not show or show == _BACK:
            return
        outcome = _handle_search_selection(show, season, ep_str, player, quality, info_only, download, scraper)
        if outcome != _BACK:
            return
        # ESC unwound out of the detail pickers — re-show results.


# ---------------------------------------------------------------------------
# shared: interactive episode picker + resolve + play
# ---------------------------------------------------------------------------


def _interactive_episode_picker(
    tmdb,
    show,
    scraper,
    player,
    quality,
    info_only,
    download=False,
    ep_start=None,
    ep_end=None,
):
    """Season -> episode picker. ESC steps back: episode -> season -> _BACK."""
    show_name = show.get("name", "?")
    show_id = show["id"]
    details = tmdb.get_tv_details(show_id)
    total = details.get("number_of_seasons", 0)
    if total == 0:
        _print_error(f"No season data for {show_name}.")
        return None

    theme = get_theme()
    while True:
        console.clear()
        console.print(
            Panel(
                f"[bold {theme['accent']}]{show_name}[/bold {theme['accent']}]",
                border_style=theme["border"],
            )
        )
        if total == 1:
            season_num = 1
            console.print("  [dim]Only one season — using Season 1[/dim]")
        else:
            try:
                season_choices = [questionary.Choice(title=f"Season {i}", value=i) for i in range(1, total + 1)]
                season_chosen = _select(
                    "Select a season:",
                    choices=season_choices,
                    instruction="(Use arrow keys, Esc: back)",
                )
                if season_chosen == _BACK:
                    return _BACK
                if not season_chosen:
                    return None
                season_num = season_chosen
            except Exception:
                season_num = Prompt.ask("Season", default="1")
                try:
                    season_num = int(season_num)
                except ValueError:
                    _print_error("Invalid season number.")
                    return None

        try:
            season_data = tmdb.get_season_details(show_id, season_num)
        except TMDBNotFoundError:
            _print_error(f"Season {season_num} not found for {show_name}.")
            return None

        episodes = season_data.get("episodes", [])
        if not episodes:
            _print_error(f"No episodes found for S{season_num}.")
            return None

        if ep_start is None:
            from .history import get_history as _get_history

            entries = _get_history(show_name)
            if entries:
                last = entries[0]
                if last.get("season") == season_num and last.get("episode"):
                    resume_ep = last["episode"] + 1
                    if not any(
                        isinstance(ep.get("episode_number"), int) and ep["episode_number"] == resume_ep
                        for ep in episodes
                    ):
                        resume_ep = last["episode"]
                    try:
                        answer = (
                            Prompt.ask(
                                f"  Resume from [bold]E{resume_ep:02d}[/bold]? [dim](y/n)[/dim]",
                                default="y",
                                show_default=False,
                            )
                            .strip()
                            .lower()
                        )
                        resume = answer in ("", "y", "yes")
                    except (EOFError, KeyboardInterrupt):
                        resume = True
                    if resume:
                        ep_start = resume_ep

        if ep_start is not None:
            ep_name = f"S{season_num:02d}E{ep_start:02d}"
            _play_with_menu(show, season_num, ep_start, ep_end, ep_name, scraper, player, quality, info_only, download)
            return None

        # Instant episode search/filter
        def _filter_episodes(eps, search_term):
            """Filter episodes by episode number or title."""
            if not search_term:
                return eps
            search_term = search_term.lower().strip()
            filtered = []
            for ep in eps:
                ep_num = ep.get("episode_number")
                ep_title = (ep.get("name") or "").lower()
                if isinstance(ep_num, int) and search_term in str(ep_num):
                    filtered.append(ep)
                elif search_term in ep_title:
                    filtered.append(ep)
            return filtered

        try:
            ep_choices = []
            for ep in episodes:
                ep_num = ep.get("episode_number", "?")
                ep_title = ep.get("name", f"Episode {ep_num}")
                label = f"E{ep_num:02d}  {ep_title}" if isinstance(ep_num, int) else f"{ep_num}  {ep_title}"
                ep_choices.append(questionary.Choice(title=label, value=ep))

            # Add a search/filter option at the top
            search_choice = questionary.Choice(title="[Search episodes by number/title...]", value="__search__")
            ep_choices.insert(0, search_choice)

            while True:
                ep_chosen = _select(
                    f"Season {season_num} - Select an episode:",
                    choices=ep_choices,
                    instruction="(Use arrow keys, Esc: back)",
                )
                if ep_chosen == _BACK:
                    break
                if not ep_chosen:
                    return None

                if ep_chosen == "__search__":
                    search_term = _prompt("Filter episodes (number or title)")
                    if search_term:
                        filtered = _filter_episodes(episodes, search_term)
                        if not filtered:
                            console.print(f'  [dim]No episodes match "{search_term}"[/dim]')
                            continue
                        # Rebuild choices with filtered episodes
                        ep_choices = []
                        for ep in filtered:
                            ep_num = ep.get("episode_number", "?")
                            ep_title = ep.get("name", f"Episode {ep_num}")
                            label = f"E{ep_num:02d}  {ep_title}" if isinstance(ep_num, int) else f"{ep_num}  {ep_title}"
                            ep_choices.append(questionary.Choice(title=label, value=ep))
                        ep_choices.insert(0, search_choice)
                        continue
                    continue
                break
        except Exception:
            ep_chosen = _pick_numbered(episodes, "name", "air_date", "Select an episode")
            if not ep_chosen:
                return None

        if ep_chosen == _BACK:
            if total == 1:
                return _BACK  # single season — ESC exits the picker entirely
            continue  # ESC — back to the season picker

        ep_num = ep_chosen["episode_number"]
        ep_name = ep_chosen.get("name", f"E{ep_num}")

        _play_with_menu(show, season_num, ep_num, None, ep_name, scraper, player, quality, info_only, download)
        return None


# ---------------------------------------------------------------------------
# play-url
# ---------------------------------------------------------------------------


def _play_direct(url, player, title):
    config = load_config()
    player_choice = player or config.get("default_player", "auto")

    try:
        play(url, title=title, player=player_choice)
        _print_success(f"Launched in {player_choice.upper()}.")
    except PlayerNotFoundError as e:
        _print_error(str(e))
    except ValueError as e:
        _print_error(str(e))


@cli.command("play-url")
@click.argument("url")
@click.option("--player", help="Player: vlc, mpv, or auto")
@click.option("--title", default="", help="Media title")
@_handle_errors
def play_url(url, player, title):
    """Play a direct m3u8 URL in VLC or mpv."""
    _play_direct(url, player, title)


@cli.command("play")
@click.argument("url")
@click.option("--player", help="Player: vlc, mpv, or auto")
@click.option("--title", default="", help="Media title")
@_handle_errors
def play_alias(url, player, title):
    """Play a direct m3u8 URL in VLC or mpv (alias for play-url)."""
    _play_direct(url, player, title)


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


@cli.command()
@_handle_errors
def resume():
    """List interrupted downloads and resume one."""
    from .downloads import list_all
    from .downloads import remove as _track_remove
    from .downloads import update as _track_update

    dls = list_all(status="interrupted")
    if not dls:
        _print_info("No interrupted downloads found.")
        return

    console.print()
    table = Table(border_style="dim")
    table.add_column("#", style="cyan")
    table.add_column("Title")
    table.add_column("Episodes")
    table.add_column("Quality", style="yellow")
    table.add_column("Progress", style="green")

    resume_indices = []
    for i, d in enumerate(dls, 1):
        ep = d.get("episode", "")
        season = d.get("season")
        ep_label = f"S{season}E{ep}" if season and ep else str(ep)
        if d.get("url") or (not d.get("url") and "-" in str(ep)):
            resume_indices.append(i)
        else:
            ep_label += " [dim](can't resume)[/dim]"
        table.add_row(str(i), d.get("title", "?"), ep_label, d.get("quality", "-"), "[yellow]interrupted[/yellow]")

    console.print(table)

    if not resume_indices:
        console.print("  [dim]No resumable entries found.[/dim]")
        if _prompt("  Remove these entries?", default="y").strip().lower() in ("y", "yes"):
            for d in dls:
                _track_remove(d["id"])
            _print_success("Cleaned up.")
        return

    choice = _prompt("Resume which download?", default=str(resume_indices[0]))
    try:
        d = dls[int(choice) - 1]
    except (ValueError, IndexError):
        return

    track_id = d["id"]
    url = d.get("url")
    title = d.get("title", "?")
    season = d.get("season")
    ep_raw = d.get("episode", "")

    if not url and "-" in str(ep_raw):
        ep_parts = str(ep_raw).split("-", 1)
        try:
            ep_start, ep_end = int(ep_parts[0]), int(ep_parts[1])
        except ValueError:
            _print_error("Invalid episode range in download entry.")
            return
        show_dict = {"name": title, "id": d.get("tv_id", 0)}
        scraper = d.get("scraper", "anime")
        quality = d.get("quality")
        translation = d.get("translation") or None
        _track_update(track_id, status="queued")
        _play_with_menu(
            show_dict,
            season or 1,
            ep_start,
            ep_end,
            "",
            scraper,
            None,
            quality,
            False,
            True,
            translation=translation,
        )
        return

    if not url:
        _print_error("Cannot resume this download entry (no URL).")
        return
    referer = d.get("referer")

    _track_update(track_id, status="queued")

    try:
        download_video(url, title=title, referer=referer, track_id=track_id)
    except PlayerNotFoundError:
        _print_error(f"yt-dlp not found. Install it with: {ytdlp_install_hint()}")
        _track_update(track_id, status="interrupted")
    except PlayerLaunchError as e:
        _print_error(str(e))
        _track_update(track_id, status="error")
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# download
# ---------------------------------------------------------------------------


@cli.group()
def download():
    """Manage downloads."""


@download.command("list")
def download_list():
    """Show all tracked downloads."""
    from .downloads import list_all
    from .downloads import remove as _track_remove

    all_dls = list_all()
    if not all_dls:
        _print_info("No downloads tracked.")
        return

    table = Table(border_style="dim")
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("Episodes")
    table.add_column("Quality", style="yellow")
    table.add_column("Status")
    table.add_column("Date")

    for d in all_dls:
        ep = d.get("episode", "")
        season = d.get("season")
        ep_label = f"S{season}E{ep}" if season and ep else str(ep)
        ts = d.get("timestamp", 0)
        import datetime

        date_label = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
        table.add_row(
            d.get("id", "?"),
            d.get("title", "?"),
            ep_label,
            d.get("quality", "-"),
            d.get("status", "?"),
            date_label,
        )

    console.print(table)

    if _prompt("Clear completed/interrupted?", default="n").strip().lower() in ("y", "yes"):
        for d in all_dls:
            if d["status"] in ("completed", "error"):
                _track_remove(d["id"])
        _print_success("Cleaned up.")


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


@cli.group()
def config():
    """View or change settings."""


@config.command("show")
def config_show():
    """Show current configuration."""
    cfg = load_config()
    masked = cfg.get("tmdb_api_key", "")
    if masked:
        if len(masked) > 10:
            masked = masked[:6] + "*" * (len(masked) - 6)
        else:
            masked = masked[:3] + "***"

    table = Table(border_style="dim")
    table.add_column("Setting", style="cyan")
    table.add_column("Value", style="white")

    table.add_row("TMDB API Key", masked or "[dim]not set[/dim]")
    table.add_row("Default scraper", cfg.get("default_scraper", "webstream"))
    table.add_row("Default player", cfg.get("default_player", "auto"))
    table.add_row("Theme", cfg.get("theme", "cinnamon"))

    scrapers_cfg = cfg.get("scrapers", {})
    for name, sc in scrapers_cfg.items():
        for k, v in sc.items():
            table.add_row(f"scraper.{name}.{k}", str(v))

    console.print(table)


@config.command("set-api-key")
@click.argument("api_key")
def config_set_api_key(api_key):
    """Set your TMDB API key."""
    from .config import set_tmdb_api_key

    set_tmdb_api_key(api_key)
    _print_success("TMDB API key saved.")


@config.command("show-api-key")
def config_show_api_key():
    """Show the active TMDB API key (env var or saved config) and its source."""
    import os

    env_key = os.getenv("TMDB_API_KEY")
    if env_key:
        console.print("  Source: [cyan]TMDB_API_KEY[/cyan] env var")
        console.print(f"  Key: [bold]{env_key}[/bold]")
        return
    from .config import get_tmdb_api_key

    key = get_tmdb_api_key()
    if key:
        console.print("  Source: [yellow]config.json[/yellow]")
        console.print(f"  Key: [bold]{key}[/bold]")
    else:
        _print_info("No TMDB API key set (env var or config).")


@config.command("default-scraper")
@click.argument("name")
def config_default_scraper(name):
    """Set the default scraper."""
    available = [s["name"] for s in list_scrapers()]
    if name not in available:
        _print_error(f"Unknown scraper: {name}", f"Available: {', '.join(available)}")
        return
    cfg = load_config()
    cfg["default_scraper"] = name
    save_config(cfg)
    _print_success(f"Default scraper set to [bold]{name}[/bold].")


@config.command("default-player")
@click.argument("player", type=click.Choice(["auto", "vlc", "mpv"]))
def config_default_player(player):
    """Set the default player (auto, vlc, or mpv)."""
    cfg = load_config()
    cfg["default_player"] = player
    save_config(cfg)
    _print_success(f"Default player set to [bold]{player}[/bold].")


@config.group("history")
def config_history():
    """View or change watch history tracking."""


@config_history.command("show")
def config_history_show():
    """Show whether watch history tracking is enabled."""
    cfg = load_config()
    enabled = cfg.get("history_enabled", True)
    status = "enabled" if enabled else "disabled"
    console.print(f"  Watch history tracking: [bold]{status}[/bold]")


@config_history.command("toggle")
@click.argument("state", type=click.Choice(["on", "off"]), required=False)
def config_history_toggle(state):
    """Enable or disable watch history tracking."""
    cfg = load_config()
    if state:
        cfg["history_enabled"] = state == "on"
    else:
        cfg["history_enabled"] = not cfg.get("history_enabled", True)
    save_config(cfg)
    status = "enabled" if cfg["history_enabled"] else "disabled"
    _print_success(f"Watch history tracking {status}.")


@config.group("scraper")
def config_scraper():
    """Configure a specific scraper."""


@config_scraper.command("set")
@click.argument("name")
@click.argument("key")
@click.argument("value")
def config_scraper_set(name, key, value):
    """Set a config option for a scraper."""
    available = [s["name"] for s in list_scrapers()]
    if name not in available:
        _print_error(f"Unknown scraper: {name}", f"Available: {', '.join(available)}")
        return
    set_scraper_config(name, key, value)
    _print_success(f"Scraper [bold]{name}[/bold] {key} = {value}")


@config_scraper.command("show")
@click.argument("name")
def config_scraper_show(name):
    """Show config for a specific scraper."""
    sc_cfg = get_scraper_config(name)
    if not sc_cfg:
        _print_info(f"No config set for scraper [bold]{name}[/bold].")
        return
    table = Table(border_style="dim")
    table.add_column("Key", style="cyan")
    table.add_column("Value", style="white")
    for k, v in sc_cfg.items():
        table.add_row(k, str(v))
    console.print(table)


# ---------------------------------------------------------------------------
# scrapers
# ---------------------------------------------------------------------------


@cli.command()
@_handle_errors
def scrapers():
    """List available scrapers."""
    all_scrapers = list_scrapers()
    if not all_scrapers:
        _print_info("No scrapers found.")
        return

    table = Table(border_style="dim")
    table.add_column("Name", style="cyan")
    table.add_column("Description")

    for s in all_scrapers:
        table.add_row(s["name"], s["description"])

    console.print(table)

    console.print(
        "\n[dim]Tip: Drop a .py scraper in[/dim]"
        f" [cyan]{get_ensured_dirs()[1]}[/cyan]"
        "\n[dim]or set[/dim] [cyan]CINNAMON_SCRAPERS_PATH[/cyan] [dim]env var.[/dim]"
    )


@cli.command()
@click.argument("query", nargs=-1, required=False)
@click.option("-s", "--season", type=int, help="Season number")
@click.option("-e", "--episode", "ep_str", help="Episode number or range (e.g. 1 or 1-10)")
@click.option("-d", "--download", is_flag=True, help="Download instead of streaming")
@click.option("--player", help="Player: vlc, mpv, or auto")
@click.option("-q", "--quality", help="Video quality: 480p, 720p, 1080p, best, worst")
@click.option("--info-only", is_flag=True, help="Show the stream URL without playing")
@click.option("--sub", "prefer_sub", is_flag=True, help="Prefer subtitled audio")
@click.option("--dub", "prefer_dub", is_flag=True, help="Prefer dubbed audio")
@_handle_errors
def anime(query, season, ep_str, download, player, quality, info_only, prefer_sub, prefer_dub):
    """Search anime via AniList (no API key needed) and stream from anidb."""
    _check_for_updates()

    query_str = " ".join(query).replace("'", "") if query else None
    if not query_str:
        query_str = Prompt.ask("[bold]Search for an[/bold] [magenta]anime[/magenta]")
    from .anilist import search_anime

    results = search_anime(query_str)
    if not results:
        narrowed = query_str.split()
        while not results and len(narrowed) > 1:
            narrowed = narrowed[:-1]
            results = search_anime(" ".join(narrowed))
        if not results:
            _print_info(f'No anime found for "{query_str}".')
            return

    def _title(m):
        return (
            m.get("title", {}).get("english")
            or m.get("title", {}).get("romaji")
            or m.get("title", {}).get("native", "?")
        )

    def _year(m):
        sd = m.get("startDate") or {}
        return str(sd.get("year", "")) if sd.get("year") else ""

    ql = query_str.lower().strip()

    def _relevance(m):
        t = _title(m).lower()
        if t == ql:
            return 0
        if t.startswith(ql):
            return 1
        if ql in t:
            return 2
        return 3

    results.sort(key=lambda m: (_relevance(m), _title(m).lower()))

    while True:  # ESC from the flow below re-shows this picker
        console.clear()
        show = _pick_with_arrows(results, _title, _year, "Select an anime:")

        if not show:
            return
        if show == _BACK:
            return

        show_name = _title(show)
        theme = get_theme()

        if show.get("format") == "MOVIE":
            console.print(f"  [{theme['info']}]Anime movie — playing directly[/{theme['info']}]")
            show_dict = {"name": show_name, "id": 0}

            if prefer_sub and prefer_dub:
                _print_info("Both --sub and --dub given; ignoring and asking.")
                prefer_sub = prefer_dub = False

            import requests as _req

            from .scrapers.anikoto import _anikoto_episodes, _find_show_anikoto, _find_show_anikoto_multi
            from .scrapers.anime import _anidb_episodes, _find_show

            session = _req.Session()
            session.headers.update({"User-Agent": "Mozilla/5.0"})
            anidb_id = _find_show(session, show_name)
            if not anidb_id:
                anidb_id = _find_show_anidb(session, show)
            anikoto_id = None
            tt = "sub"
            tt_keys = []
            if anidb_id:
                show_dict["anidb_id"] = anidb_id
                eps = _anidb_episodes(session, anidb_id)
                tt_keys = [k for k in eps if eps[k]]
            else:
                anikoto_id = _find_show_anikoto_multi(session, show) or _find_show_anikoto(session, show_name)
                if anikoto_id:
                    show_dict["anikoto_id"] = anikoto_id
                    eps = _anikoto_episodes(session, anikoto_id)
                    tt_keys = [k for k in eps if eps[k]]
            if tt_keys:
                if prefer_sub and "sub" in tt_keys:
                    tt = "sub"
                elif prefer_dub and "dub" in tt_keys:
                    tt = "dub"
                elif "sub" in tt_keys and len(tt_keys) > 1:
                    tt = _select(
                        "Translation:", choices=[questionary.Choice(title=k, value=k) for k in tt_keys], default="sub"
                    )
                    if tt == _BACK or tt is None:
                        return
                else:
                    tt = tt_keys[0]
                    console.print(f"  [dim]Only {tt} available[/dim]")

            movie_scraper = "anime" if anidb_id else "anikoto"
            proc = _resolve_and_play(
                show_dict,
                None,
                1,
                show_name,
                movie_scraper,
                player,
                quality,
                info_only,
                download,
                translation=tt,
            )
            if proc is None and not info_only and not download:
                tmdb_id = _anime_movie_tmdb_id(show_name, year=(show.get("startDate") or {}).get("year"))
                if tmdb_id:
                    _print_info("anidb has no direct stream — using [bold]webstream[/bold] for the movie.")
                    proc = _resolve_and_play(
                        {"name": show_name, "id": tmdb_id},
                        None,
                        None,
                        show_name,
                        "webstream",
                        player,
                        quality,
                        info_only,
                        download,
                    )
            if proc is not None and not info_only and not download:
                try:
                    proc.wait()
                except AttributeError:
                    pass
            return

        from .history import get_history as _get_history

        if not ep_str:
            entries = _get_history(show_name)
            if entries:
                last = entries[0]
                if last.get("episode"):
                    resume_ep = last["episode"] + 1
                    try:
                        answer = (
                            Prompt.ask(
                                f"  Resume from [bold]S{last.get('season', 1)}E{resume_ep}[/bold]? [dim](y/n)[/dim]",
                                default="y",
                                show_default=False,
                            )
                            .strip()
                            .lower()
                        )
                        resume = answer in ("", "y", "yes")
                    except (EOFError, KeyboardInterrupt):
                        resume = True
                    if resume:
                        ep_str = str(resume_ep)

            import requests as _req

            from .scrapers.anikoto import _anikoto_episodes, _find_show_anikoto, _find_show_anikoto_multi
            from .scrapers.anime import _anidb_episodes, _find_show

            session = _req.Session()
            session.headers.update({"User-Agent": "Mozilla/5.0"})

            anidb_id = _find_show(session, show_name)
            if not anidb_id:
                anidb_id = _find_show_anidb(session, show)

            anikoto_id = None
            episodes_detail = None
            if anidb_id:
                episodes_detail = _anidb_episodes(session, anidb_id)
            if not episodes_detail:
                anikoto_id = _find_show_anikoto_multi(session, show) or _find_show_anikoto(session, show_name)
                if anikoto_id:
                    episodes_detail = _anikoto_episodes(session, anikoto_id)

            if not anidb_id and not anikoto_id:
                _print_error(f'No match for "{show_name}" on anidb or anikoto.')
                return
            if not episodes_detail:
                _print_error("No episode data from the anime source.")
                return

            if prefer_sub and prefer_dub:
                _print_info("Both --sub and --dub given; ignoring and asking.")
                prefer_sub = prefer_dub = False
            translation = "sub" if prefer_sub else ("dub" if prefer_dub else None)
            outcome = _run_anime_flow(
                show_name,
                episodes_detail,
                season,
                ep_str,
                player,
                quality,
                info_only,
                download,
                translation=translation,
                anidb_id=anidb_id,
                anilist_id=show.get("id"),
                anikoto_id=anikoto_id,
            )
            if outcome != _BACK:
                return
            # ESC unwound out of the anime flow — re-show the AniList picker.


def _anime_movie_tmdb_id(show_name, year=None):
    """Best-effort lookup of a movie's TMDB id by title, for webstream fallback.

    anidb only carries the anime's name, not its TMDB id, so we search TMDB
    for the closest movie match and return its id. When the AniList year is
    known it is used as a tie-breaker.

    The keyless 2embed proxy (EmbedClient) returns the same real TMDB ids that
    vixsrc/vidlink use, so it is safe to fall back to it when no TMDB API key
    is configured — the returned id is genuine, not a guessed/renamed one. The
    final safety net is webstream itself: it verifies the id against vixsrc's
    playlist and falls back to vidlink, raising ScraperNoStreamError if neither
    serves the film. We additionally keep the vixsrc API check below as a
    pre-filter so we don't hand the player a dead id."""
    try:
        tmdb = _get_tmdb()
        results = tmdb.search_movie(show_name).get("results", [])
    except Exception:
        results = []
    if not results:
        # Try a normalized title (drop collection suffixes) — vixsrc indexes the
        # canonical TMDB entry, not the "...: The Movie" / " Movie" rename.
        norm = _normalize_movie_title(show_name)
        if norm and norm.lower() != show_name.lower():
            try:
                results = tmdb.search_movie(norm).get("results", [])
            except Exception:
                results = []
    if not results:
        return None
    q = show_name.lower().strip()
    nq = _normalize_movie_title(show_name).lower()
    scored = []
    for r in results:
        title = (r.get("title") or r.get("name") or "").lower().strip()
        if title != q and title != nq and q not in title and nq not in title and title not in q:
            continue
        score = 0
        if title in (q, nq):
            score = 3
        elif title.startswith(q) or q.startswith(title):
            score = 2
        elif q in title or nq in title or title in q:
            score = 1
        ryear = (r.get("release_date") or "")[:4]
        if year and ryear and str(year) == str(ryear):
            score += 2
        scored.append((score, r.get("popularity") or 0, r))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    # Return the best-scored TMDB id. Do NOT pre-filter against vixsrc's API:
    # vixsrc's movie id space diverges from TMDB for many anime films (the top
    # pick may 404 on vixsrc yet play fine via vidlink), and webstream already
    # verifies the id end-to-end (vixsrc playlist + vidlink fallback) and raises
    # ScraperNoStreamError if neither source serves it. Letting webstream do the
    # verification keeps the correct film instead of falling back to a wrong one
    # that merely happens to be indexed by vixsrc.
    for _, _, r in scored:
        mid = r.get("id")
        if mid:
            return mid
    return None


def _normalize_movie_title(name):
    """Strip collection/rename suffixes so the canonical TMDB id is found.

    e.g. "A Silent Voice: The Movie" -> "A Silent Voice". vixsrc indexes the
    base title, not the renamed TMDB entry."""
    import re

    n = (name or "").strip()
    n = re.sub(r"\s*:\s*the\s+movie$", "", n, flags=re.I)
    n = re.sub(r"\s*:\s*the\s+motion\s+picture$", "", n, flags=re.I)
    n = re.sub(r"\s*:\s*movie$", "", n, flags=re.I)
    n = re.sub(r"\s+movie$", "", n, flags=re.I)
    return n


def _format_airing_time(airing_at):
    """Format a future Unix timestamp into a human-readable relative time string."""
    import time as _time

    now = int(_time.time())
    diff = airing_at - now
    if diff <= 0:
        return "now"
    if diff < 3600:
        minutes = diff // 60
        return f"in {minutes}m"
    if diff < 86400:
        hours = diff // 3600
        return f"in {hours}h"
    if diff < 604800:
        days = diff // 86400
        return f"in {days}d"
    import datetime as _dt

    dt = _dt.datetime.fromtimestamp(airing_at, tz=_dt.timezone.utc)
    return dt.strftime("on %b %d")


def _format_airing_date(timestamp):
    """Format a past Unix timestamp as an aired-date string."""
    import datetime as _dt

    dt = _dt.datetime.fromtimestamp(timestamp, tz=_dt.timezone.utc)
    return dt.strftime("on %b %d")


def _run_anime_flow(
    show_name,
    episodes_detail,
    season=None,
    ep_str=None,
    player=None,
    quality=None,
    info_only=False,
    download=False,
    translation=None,
    anidb_id=None,
    anilist_id=None,
    anikoto_id=None,
):
    """Drive the episode picker from the anime source's *available* episodes
    (not TMDB's full list), so we never offer an episode the source doesn't
    have. anidb is the primary source; anikoto (anikoto_id) is the fallback.

    ESC steps back: episode -> translation -> season -> _BACK (to the caller,
    which re-shows the show picker)."""
    parsed = {}
    for key, eps in episodes_detail.items():
        if "|" in key:
            parts = key.split("|", 1)
            s = int(parts[0]) if parts[0].isdigit() else 1
            tt = parts[1] if len(parts) > 1 else "sub"
        else:
            s = 1
            tt = key
        parsed.setdefault(s, {})[tt] = eps

    season_fixed = season is not None
    arg_translation = translation

    # Fetch the airing schedule once up front; filtering by episode set happens
    # per translation below.
    airing_schedule = []
    if anilist_id:
        try:
            from .anilist import get_media_airing

            airing_schedule = get_media_airing(anilist_id)
        except Exception:
            airing_schedule = []

    theme = get_theme()
    while True:  # season level
        console.clear()
        console.print(
            Panel(
                f"[bold {theme['accent']}]{show_name}[/bold {theme['accent']}]",
                border_style=theme["border"],
            )
        )
        if season is None:
            season_keys = sorted(parsed.keys())
            if len(season_keys) > 1:
                season_chosen = _select(
                    "Select a season:",
                    choices=[questionary.Choice(title=f"Season {s}", value=s) for s in season_keys],
                    instruction="(Use arrow keys, Esc: back)",
                )
                if season_chosen == _BACK:
                    return _BACK
                if season_chosen is None:
                    return None
                season = season_chosen
            else:
                season = season_keys[0]
                if season != 1:
                    console.print(f"  [dim]Using Season {season}[/dim]")

        season_data = parsed.get(season)
        if not season_data:
            _print_error(f"No episodes for season {season}.")
            return None

        tt_keys = [k for k in season_data if season_data[k]]
        if not tt_keys:
            _print_error(f"No episodes available for season {season}.")
            return None

        revisiting = False
        while True:  # translation level
            console.clear()
            console.print(
                Panel(
                    f"[bold {theme['accent']}]{show_name}[/bold {theme['accent']}]",
                    border_style=theme["border"],
                )
            )
            if not revisiting and arg_translation and arg_translation in tt_keys:
                tt = arg_translation
            elif "sub" in tt_keys and len(tt_keys) > 1:
                default_tt = arg_translation if arg_translation in tt_keys else "sub"
                tt_chosen = _select(
                    "Translation:",
                    choices=[questionary.Choice(title=k, value=k) for k in tt_keys],
                    default=default_tt,
                    instruction="(Use arrow keys, Esc: back)",
                )
                if tt_chosen == _BACK:
                    if season_fixed or len(parsed) <= 1:
                        return _BACK  # nothing above — out to the show picker
                    season = None
                    break  # back to the season picker
                if tt_chosen is None:
                    return None
                tt = tt_chosen
            else:
                tt = tt_keys[0]
                console.print(f"  [dim]Only {tt} available[/dim]")

            episodes = [float(e) for e in season_data[tt]]
            available = set(episodes)
            max_ep = max(episodes)

            # Future / recently-aired episodes AniList knows about but anidb
            # doesn't have yet. Cap at 10 total to avoid clutter.
            airing_map = {}  # episode -> (airingAt, timeUntilAiring)
            now = time.time()
            for entry in airing_schedule:
                ep = entry.get("episode")
                airing_at = entry.get("airingAt", 0)
                if not ep or ep in available:
                    continue
                is_future = airing_at > now
                recently_aired = not is_future and (now - airing_at) <= 14 * 86400
                if not is_future and not recently_aired:
                    continue
                airing_map[ep] = (airing_at, entry.get("timeUntilAiring", 0))
            if len(airing_map) > 10:
                sorted_eps = sorted(airing_map.items(), key=lambda x: x[1][0])
                airing_map = dict(sorted_eps[:10])

            # Merge available + scheduled episodes for the picker
            all_known = sorted(available | set(airing_map.keys()))
            max_ep = max(all_known) if all_known else max_ep

            ep_start, ep_end = _parse_episode(ep_str) if ep_str else (None, None)

            if ep_start is not None:
                if ep_start not in available:
                    # Only fall back if it's a confirmed future episode
                    is_future = ep_start in airing_map and airing_map[ep_start][0] > time.time()
                    if is_future:
                        fallback = max_ep
                        _print_info(f"Episode {ep_start} not available yet — using E{fallback}.")
                        ep_start = fallback
                if ep_end is not None and ep_end > max_ep:
                    ep_end = max_ep
            else:
                try:
                    ep_choices = []
                    for e in all_known:
                        ep_label = f"Episode {int(e)}" if e == int(e) else f"Episode {e}"
                        if e in available:
                            ep_choices.append(questionary.Choice(title=ep_label, value=e))
                        elif e in airing_map:
                            airing_at, _ = airing_map[e]
                            if airing_at > time.time():
                                time_str = _format_airing_time(airing_at)
                                label = f"Airs {time_str}"
                            else:
                                label = f"Aired {_format_airing_date(airing_at)} — coming soon"
                            ep_choices.append(
                                questionary.Choice(
                                    title=ep_label,
                                    value=e,
                                    disabled=label,
                                )
                            )
                        else:
                            ep_choices.append(
                                questionary.Choice(
                                    title=f"Episode {e}",
                                    value=e,
                                    disabled="Not yet aired",
                                )
                            )
                    ep_chosen = _select(
                        "Select an episode:",
                        choices=ep_choices,
                        instruction="(Use arrow keys, Esc: back)",
                    )
                    if ep_chosen == _BACK:
                        revisiting = True
                        continue  # back to the translation picker
                    if ep_chosen is None:
                        return None
                    ep_start = int(ep_chosen)
                except Exception:
                    ep_start = Prompt.ask("Episode", default="1")
                    try:
                        ep_start = int(ep_start)
                    except ValueError:
                        _print_error("Invalid episode number.")
                        return None

            scraper = "anime" if anidb_id else "anikoto"

            show_dict = {"name": show_name, "id": 0}
            if anidb_id:
                show_dict["anidb_id"] = anidb_id
            if anikoto_id:
                show_dict["anikoto_id"] = anikoto_id
            ep_name = f"S{season:02d}E{ep_start:02d}"
            _play_with_menu(
                show_dict,
                season,
                ep_start,
                ep_end,
                ep_name,
                scraper,
                player,
                quality,
                info_only,
                download,
                translation=tt,
            )
            return None


@cli.command()
def update():
    """Check for and install the latest version of cinnamon from PyPI."""
    theme = get_theme()

    latest = _latest_version()
    if not latest:
        _print_error("Could not determine latest version from GitHub.", "Make sure you have internet access.")
        return

    current = __version__
    cur = tuple(map(int, current.split(".")))
    lat = tuple(map(int, latest.split(".")))

    if lat <= cur:
        _print_success(f"Already up to date ({current}).")
        return

    console.print(f"  [{theme['info']}]Updating:[/] {current} → [bold]{latest}[/bold]")
    console.print()

    target = "cinnamon-cli"
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "pip", "install", "--upgrade", target],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        for line in proc.stdout:
            console.print(f"  {line.rstrip()}")
        proc.wait()

        if proc.returncode == 0:
            cfg = load_config()
            cfg["_update_check"] = 0
            save_config(cfg)
            try:
                import importlib

                import cinnamon as _pkg

                importlib.reload(_pkg)
                new_version = _pkg.__version__
            except Exception:
                new_version = None
            if new_version and new_version != current:
                _print_success(f"Updated to {new_version}!")
            else:
                _print_error(
                    f"pip reported success but version is still {current}.",
                    "You may be installing into a different Python environment. Try: "
                    f"python -m pip install --upgrade {target}",
                )
        else:
            _print_error(f"Update failed (exit code {proc.returncode}).")
    except Exception as e:
        _print_error("Update failed.", str(e))


# ---------------------------------------------------------------------------
# schedule
# ---------------------------------------------------------------------------


@cli.group(invoke_without_command=True)
@click.pass_context
def schedule(ctx):
    """Show this week's trending TV shows and movies (requires TMDB key)."""
    _check_for_updates()
    if ctx.invoked_subcommand is None:
        _schedule_impl()


@schedule.command("anime")
@click.option("--days", type=int, default=7, help="Days ahead (default 7)")
@_handle_errors
def schedule_anime(days):
    """Show anime airing schedule from AniList (no API key needed)."""
    import datetime

    from .anilist import get_schedule

    entries = get_schedule(days=days)
    if not entries:
        _print_info(f"No anime airing in the next {days} day(s).")
        return

    now = datetime.datetime.now()

    def _day_key(entry):
        dt = datetime.datetime.fromtimestamp(entry["airing_at"])
        return dt.date()

    def _day_label(d):
        diff = (d - now.date()).days
        if diff == 0:
            return "Today"
        if diff == 1:
            return "Tomorrow"
        return d.strftime("%a %b %d")

    by_day = {}
    for e in entries:
        d = _day_key(e)
        by_day.setdefault(d, []).append(e)

    for day in by_day:
        by_day[day].sort(key=lambda x: (-(x.get("score") or 0), -(x.get("popularity") or 0)))

    sorted_days = list(reversed(sorted(by_day.keys())))

    theme = get_theme()
    heading = (
        f"[bold {theme['accent']}]Anime Schedule — next {days} day{'s' if days != 1 else ''}[/bold {theme['accent']}]"
    )
    console.print(Panel(heading, border_style=theme["border"]))

    for i, day in enumerate(sorted_days):
        entries = by_day[day]

        def _est_delay(pop):
            if pop >= 50000:
                return 45
            if pop >= 10000:
                return 90
            if pop >= 2000:
                return 180
            return 360

        day_table = Table(border_style="dim", show_header=False, box=None, padding=(0, 1, 0, 0))
        day_table.add_column("Time", no_wrap=True)
        day_table.add_column("Title", no_wrap=False)
        day_table.add_column("Ep", style="yellow", width=6, no_wrap=True)

        for e in entries:
            dt = datetime.datetime.fromtimestamp(e["airing_at"])
            time_label = dt.strftime("%I:%M %p")
            title = e.get("title_english") or e.get("title_romaji") or "?"
            if len(title) > 55:
                title = title[:52] + "..."
            ep = e.get("episode")
            fmt = e.get("format", "")
            ep_label = f"E{ep}" if ep and fmt != "MOVIE" else "—"
            ready_dt = dt + datetime.timedelta(minutes=_est_delay(e.get("popularity", 0)))
            time_label = f"[cyan]{time_label}[/] ~[dim]{ready_dt.strftime('%I:%M %p')}[/]"
            day_table.add_row(time_label, title, ep_label)

        day_panel = Panel(
            day_table,
            title=f"[bold {theme['accent']}]{_day_label(day)}[/bold {theme['accent']}]",
            border_style=theme["border"],
            padding=(0, 1),
        )
        console.print(day_panel)
        if i < len(sorted_days) - 1:
            console.print()


def _schedule_impl():
    try:
        tmdb = _get_tmdb()
    except MissingAPIKey:
        _print_info("A TMDB API key is required for the 'schedule' command.")
        _print_info("  Run: cinnamon config set-api-key <key>")
        _print_info("  Or use: cinnamon schedule anime (no key needed)")
        return

    if isinstance(tmdb, EmbedClient):
        _print_info("A TMDB API key is required for the 'schedule' command.")
        _print_info("  Run: cinnamon config set-api-key <key>")
        _print_info("  Or use: cinnamon schedule anime (no key needed)")
        return

    theme = get_theme()
    console.print(
        Panel(
            f"[bold {theme['accent']}]Trending This Week[/bold {theme['accent']}]",
            border_style=theme["border"],
        )
    )

    table = Table(border_style="dim")
    table.add_column("Title")
    table.add_column("Date", style="cyan")
    table.add_column("Type", style="green")
    table.add_column("Rating", style="yellow")

    tv_data = tmdb.get_trending("tv", "week")
    movie_data = tmdb.get_trending("movie", "week")

    rows = []
    for item in tv_data.get("results", []):
        rows.append(
            {
                "title": item.get("name", "?"),
                "date": item.get("first_air_date", ""),
                "type": "TV",
                "rating": item.get("vote_average", 0),
            }
        )
    for item in movie_data.get("results", []):
        rows.append(
            {
                "title": item.get("title", "?"),
                "date": item.get("release_date", ""),
                "type": "Movie",
                "rating": item.get("vote_average", 0),
            }
        )

    rows.sort(key=lambda r: r["rating"], reverse=True)

    for r in rows:
        rating_str = f"{r['rating']:.1f}" if r["rating"] else "—"
        table.add_row(r["title"], r["date"][:10], r["type"], rating_str)

    console.print(table)


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------


class HistoryGroup(click.Group):
    def resolve_command(self, ctx, args):
        if not args:
            return super().resolve_command(ctx, args)
        parent = super()
        cmd = parent.get_command(ctx, args[0])
        if cmd is not None:
            return super().resolve_command(ctx, args)
        cmd = parent.get_command(ctx, "list")
        return "list", cmd, args


@cli.group(cls=HistoryGroup, invoke_without_command=True)
@click.pass_context
def history(ctx):
    """View or manage watch history."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(history_list, query=None)


@history.command("list")
@click.argument("query", nargs=-1, required=False)
@_handle_errors
def history_list(query):
    """Show watch history and resume from last episode."""
    from .history import get_history, list_history

    q = " ".join(query) if query else None
    if q:
        entries = get_history(q)
        if not entries:
            tmdb = _get_tmdb()
            results = tmdb.search_tv(q).get("results", [])
            if not results:
                results = tmdb.search_movie(q).get("results", [])
            if results:
                title_key = "name" if results[0].get("name") else "title"
                matched = results[0].get(title_key, "")
                if matched:
                    entries = get_history(matched)
            if not entries:
                from .anilist import search_anime

                anilist_results = search_anime(q)
                if anilist_results:

                    def _title(m):
                        return (
                            m.get("title", {}).get("english")
                            or m.get("title", {}).get("romaji")
                            or m.get("title", {}).get("native", "?")
                        )

                    matched = _title(anilist_results[0])
                    if matched:
                        entries = get_history(matched)
            if not entries:
                _print_info(f'No history found for "{q}".')
                return

        table = Table(border_style="dim")
        table.add_column("#", style="cyan")
        table.add_column("Episode", style="green")
        table.add_column("Date", style="yellow")
        import datetime

        for i, e in enumerate(entries, 1):
            ts = e.get("timestamp", 0)
            date_label = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
            season = e.get("season")
            episode = e.get("episode")
            if season is not None and episode is not None:
                ep_label = f"S{season}E{episode}"
            else:
                ep_label = "[dim]—[/dim]"
            table.add_row(str(i), ep_label, date_label)

        console.print(table)

        last = entries[0]
        resume_ep = (last.get("episode") or 0) + 1
        try:
            answer = (
                Prompt.ask(
                    f"  Continue from [bold]S{last.get('season', 1)}E{resume_ep}[/bold]? [dim](y/n)[/dim]",
                    default="y",
                    show_default=False,
                )
                .strip()
                .lower()
            )
            if answer in ("", "y", "yes"):
                show_name = q
                show_id = 0
                tmdb = _get_tmdb()
                try:
                    results = tmdb.search_tv(q).get("results", [])
                    if results:
                        show_name = results[0].get("name", q)
                        show_id = results[0]["id"]
                except Exception:
                    pass
                _play_with_menu(
                    {"name": show_name, "id": show_id},
                    last.get("season", 1),
                    resume_ep,
                    None,
                    "",
                    last.get("scraper") or load_config().get("default_scraper", "webstream"),
                    None,
                    last.get("quality"),
                    False,
                    False,
                    translation=last.get("translation"),
                )
        except (EOFError, KeyboardInterrupt):
            pass
        return

    entries = list_history()
    if not entries:
        _print_info("No watch history yet.")
        return

    table = Table(border_style="dim")
    table.add_column("Show", style="cyan")
    table.add_column("Episode", style="green")
    table.add_column("Last watched", style="yellow")

    import datetime

    for e in entries:
        ts = e.get("timestamp", 0)
        date_label = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
        season = e.get("season")
        episode = e.get("episode")
        if season is not None and episode is not None:
            ep_label = f"S{season}E{episode}"
        else:
            ep_label = "[dim]—[/dim]"
        table.add_row(e.get("title", "?"), ep_label, date_label)

    console.print(table)


@history.command("clear")
@_handle_errors
def history_clear():
    """Clear all watch history."""
    from .history import clear_history

    clear_history()
    _print_success("Watch history cleared.")


@history.command("toggle")
@click.argument("state", type=click.Choice(["on", "off"]), required=False)
@_handle_errors
def history_toggle(state):
    """Enable or disable watch history tracking."""
    cfg = load_config()
    if state:
        cfg["history_enabled"] = state == "on"
    else:
        cfg["history_enabled"] = not cfg.get("history_enabled", True)
    save_config(cfg)
    status = "enabled" if cfg["history_enabled"] else "disabled"
    _print_success(f"Watch history tracking {status}.")


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cli()
