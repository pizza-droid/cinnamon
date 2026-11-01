import questionary
from rich.table import Table

from .config import load_config
from .errors import MissingAPIKey, ScraperError, TMDBAuthError
from .keyless import KeylessClient
from .playback import (
    _interactive_episode_picker,
    _parse_episode,
    _play_movie,
    _play_with_menu,
    _print_anime_counts,
    _print_movie_no_counts,
    _print_tv_counts,
    _run_anime_flow,
)
from .player import DEFAULT_UA
from .tmdb import TMDBClient
from .ui import _print_error, _print_info, _prompt, _resume_episode_prompt, _select, console

_ANIME_GENRE_ID = 16

_search_cache = {}
_search_history = []  # Track search queries in this session

_tmdb_client_instance = None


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


def _get_tmdb():
    global _tmdb_client_instance
    if _tmdb_client_instance is not None:
        return _tmdb_client_instance
    try:
        client = TMDBClient()
    except MissingAPIKey:
        # Keyless mode: 2embed first, Cinemeta when 2embed is down.
        _tmdb_client_instance = KeylessClient()
        return _tmdb_client_instance
    try:
        # Validate the key with a minimal request so a revoked/invalid key
        # falls back immediately instead of mid-search.
        client.search_tv("a")
    except TMDBAuthError:
        _tmdb_client_instance = KeylessClient()
        return _tmdb_client_instance
    _tmdb_client_instance = client
    return client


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
    import click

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
                # Late import: the `search` command lives in cli.py, which
                # imports this module at load time.
                from .cli import search

                ctx.invoke(search, query=(selected,))
    except (ValueError, EOFError, KeyboardInterrupt):
        pass


def _find_anime_source(session, show, show_name):
    """Find the primary (HiAnime) or fallback (Anikoto) anime source.

    Returns ``(hianime_id, anikoto_id, episodes_detail)``; either id is None
    when that source has no match, and episodes_detail is {} when none has a
    usable episode list.
    """
    from .scrapers.anikoto import _anikoto_episodes, _find_show_anikoto, _find_show_anikoto_multi
    from .scrapers.hianime import _find_show_hianime, _find_show_hianime_multi, _hianime_episodes

    try:
        hianime_id = _find_show_hianime_multi(session, show) or _find_show_hianime(session, show_name)
        if hianime_id:
            episodes = _hianime_episodes(session, hianime_id)
            if episodes:
                return hianime_id, None, episodes
    except ScraperError:
        # HiAnime is primary, but Anikoto is still a usable fallback when the
        # site or one of its mirrors is down.
        pass

    try:
        anikoto_id = _find_show_anikoto_multi(session, show) or _find_show_anikoto(session, show_name)
        if anikoto_id:
            episodes = _anikoto_episodes(session, anikoto_id)
            if episodes:
                return None, anikoto_id, episodes
    except ScraperError:
        pass
    return None, None, {}


def _handle_anime_selection(
    show: dict,
    season: int | None,
    ep_str: str | None,
    player: str | None,
    quality: str | None,
    info_only: bool,
    download: bool,
    scraper: str | None,
    counts_only: bool = False,
):
    """Route an anime result through the anime flow (HiAnime with Anikoto
    fallback)."""
    import requests as _req

    show_name = _format_search_result(show)[0]

    if counts_only and show.get("format") == "MOVIE":
        _print_movie_no_counts(show_name)
        return None

    session = _req.Session()
    session.headers.update({"User-Agent": DEFAULT_UA})

    hianime_id, anikoto_id, episodes_detail = _find_anime_source(session, show, show_name)
    if not hianime_id and not anikoto_id:
        _print_error(f'No match for "{show_name}" on HiAnime or Anikoto.')
        return
    if not episodes_detail:
        _print_error("No episode data from the anime source.")
        return

    if counts_only:
        _print_anime_counts(show_name, episodes_detail, season)
        return None

    # Check history for resume
    if not ep_str:
        ep_str = _resume_episode_prompt(show_name)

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
        anilist_id=anilist_id,
        hianime_id=hianime_id,
        anikoto_id=anikoto_id,
    )


def _handle_search_selection(
    show: dict,
    season: int | None,
    ep_str: str | None,
    player: str | None,
    quality: str | None,
    info_only: bool,
    download: bool,
    scraper: str | None,
    counts_only: bool = False,
):
    """Route a search result to the appropriate handler. Returns _BACK when
    the user pressed ESC all the way out of the detail pickers."""
    mtype = show.get("_media_type", "tv")

    tmdb = _get_tmdb()

    if mtype == "anime":
        return _handle_anime_selection(
            show,
            season,
            ep_str,
            player,
            quality,
            info_only,
            download,
            scraper,
            counts_only=counts_only,
        )

    # TV or Movie from TMDB
    if mtype == "movie":
        if counts_only:
            _print_movie_no_counts(show.get("title") or show.get("name") or "Movie")
            return None
        _play_movie(show, scraper, player, quality, info_only, download)
        return None

    if counts_only:
        _print_tv_counts(tmdb, show, season)
        return None

    # TV show
    ep_start, ep_end = _parse_episode(ep_str) if ep_str else (None, None)

    # Auto-detect anime
    if scraper is None and _is_anime(show):
        scraper = "hianime"
        _print_info("Detected anime — using [bold]hianime[/bold] scraper")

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
