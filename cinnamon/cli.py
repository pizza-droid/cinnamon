import subprocess
import sys
from functools import wraps

import click
import questionary
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from . import __version__
from .config import (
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
from .playback import (
    _interactive_episode_picker,
    _parse_episode,
    _pick_with_arrows,
    _play_movie,
    _play_with_menu,
    _print_anime_counts,
    _print_movie_no_counts,
    _print_tv_counts,
    _resolve_and_play,
    _run_anime_flow,
)
from .player import download_video, play, ytdlp_install_hint
from .scrapers import get_scraper, list_scrapers
from .search import (
    _find_anime_source,
    _get_tmdb,
    _handle_search_selection,
    _is_anime,
    _run_unified_search,
    _show_search_history,
)
from .setup_wizard import _setup_wizard
from .ui import (
    _BACK,
    _print_error,
    _print_info,
    _print_success,
    _prompt,
    _resume_episode_prompt,
    _select,
    console,
)
from .updates import _check_for_updates, _latest_version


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
            console.print("  [dim]Search & watch use experimental 2embed metadata.[/dim]")
            console.print("  [dim]Cinemeta is the backup metadata source (no key needed).[/dim]")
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
@click.option(
    "--count",
    "counts_only",
    is_flag=True,
    help="Show season and episode counts (optionally for --season), then exit",
)
@_handle_errors
def search(query, media_type, season, ep_str, scraper, player, quality, download, info_only, counts_only):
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

        outcome = _handle_search_selection(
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
@click.option(
    "--count",
    "counts_only",
    is_flag=True,
    help="Show season and episode counts (optionally for --season), then exit",
)
@click.option("-q", "--quality", help="Video quality: 480p, 720p, 1080p, best, worst")
@_handle_errors
def watch(query, tmdb_id, media_type, season, ep_str, scraper, player, download, info_only, counts_only, quality):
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
        if counts_only:
            _print_movie_no_counts(title)
            return
        _play_movie(show, scraper, player, quality, info_only, download)
        return
    if tmdb_id and media_type == "tv":
        tmdb = _get_tmdb()
        details = None
        try:
            details = tmdb.get_tv_details(tmdb_id)
            name = details.get("name", f"Show {tmdb_id}")
        except Exception:
            name = f"Show {tmdb_id}"
        show = {"name": name, "id": tmdb_id}
        if counts_only:
            _print_tv_counts(tmdb, show, season, details=details)
            return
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
                tmdb,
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
            outcome = _handle_search_selection(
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
            if counts_only:
                _print_movie_no_counts(show.get("title") or show.get("name") or "Movie")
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
            if counts_only:
                _print_tv_counts(tmdb, show, season)
                return
            if scraper is None and _is_anime(show):
                scraper = "hianime"
                _print_info("Detected anime — using [bold]hianime[/bold] scraper")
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
        outcome = _handle_search_selection(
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
        if outcome != _BACK:
            return
        # ESC unwound out of the detail pickers — re-show results.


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


def _download_status_label(status, theme):
    colors = {
        "completed": theme["success"],
        "error": theme["error"],
        "downloading": theme["info"],
        "interrupted": theme["accent2"],
        "queued": theme["dim"],
    }
    return f"[{colors.get(status, theme['dim'])}]{status}[/]"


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

    theme = get_theme()
    console.print()
    table = Table(border_style=theme["dim"])
    table.add_column("#", style=theme["accent"])
    table.add_column("Title")
    table.add_column("Episodes")
    table.add_column("Quality", style=theme["accent2"])
    table.add_column("Status")

    resume_indices = []
    for i, d in enumerate(dls, 1):
        ep = d.get("episode", "")
        season = d.get("season")
        ep_label = f"S{season}E{ep}" if season and ep else str(ep)
        if d.get("url") or (not d.get("url") and "-" in str(ep)):
            resume_indices.append(i)
        else:
            ep_label += f" [{theme['dim']}](can't resume)[/{theme['dim']}]"
        table.add_row(
            str(i),
            d.get("title", "?"),
            ep_label,
            d.get("quality", "-"),
            _download_status_label("interrupted", theme),
        )

    console.print(table)

    if not resume_indices:
        console.print(f"  [{theme['dim']}]No resumable entries found.[/{theme['dim']}]")
        if _prompt(f"  [{theme['dim']}]Remove these entries?[/{theme['dim']}]", default="y").strip().lower() in (
            "y",
            "yes",
        ):
            for d in dls:
                _track_remove(d["id"])
            _print_success("Cleaned up.")
        return

    choice = _prompt(f"[{theme['dim']}]Resume which download?[/{theme['dim']}]", default=str(resume_indices[0]))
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
        scraper = d.get("scraper", "hianime")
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
    user_agent = d.get("user_agent")

    _track_update(track_id, status="queued")

    try:
        download_video(url, title=title, referer=referer, track_id=track_id, user_agent=user_agent)
    except PlayerNotFoundError:
        _print_error("yt-dlp not found.", f"Install it with: {ytdlp_install_hint()}")
        _track_update(track_id, status="interrupted")
    except PlayerLaunchError as e:
        _print_error("Download failed.", str(e))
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
    import datetime

    from .downloads import list_all
    from .downloads import remove as _track_remove

    all_dls = list_all()
    if not all_dls:
        _print_info("No downloads tracked.")
        return

    theme = get_theme()
    table = Table(border_style=theme["dim"])
    table.add_column("ID", style=theme["accent"])
    table.add_column("Title")
    table.add_column("Episodes")
    table.add_column("Quality", style=theme["accent2"])
    table.add_column("Status")
    table.add_column("Date", style=theme["dim"])

    for d in all_dls:
        ep = d.get("episode", "")
        season = d.get("season")
        ep_label = f"S{season}E{ep}" if season and ep else str(ep)
        ts = d.get("timestamp", 0)
        date_label = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
        table.add_row(
            d.get("id", "?"),
            d.get("title", "?"),
            ep_label,
            d.get("quality", "-"),
            _download_status_label(d.get("status", "?"), theme),
            date_label,
        )

    console.print(table)

    if _prompt(f"[{theme['dim']}]Clear completed/failed entries?[/{theme['dim']}]", default="n").strip().lower() in (
        "y",
        "yes",
    ):
        for d in all_dls:
            if d.get("status") in ("completed", "error"):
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
    table.add_row("Default scraper", cfg.get("default_scraper", "nova"))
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


def _set_history_tracking(state):
    """Shared body of `config history toggle` and `history toggle`."""
    cfg = load_config()
    if state:
        cfg["history_enabled"] = state == "on"
    else:
        cfg["history_enabled"] = not cfg.get("history_enabled", True)
    save_config(cfg)
    status = "enabled" if cfg["history_enabled"] else "disabled"
    _print_success(f"Watch history tracking {status}.")


@config_history.command("toggle")
@click.argument("state", type=click.Choice(["on", "off"]), required=False)
def config_history_toggle(state):
    """Enable or disable watch history tracking."""
    _set_history_tracking(state)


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
@click.option(
    "--count",
    "counts_only",
    is_flag=True,
    help="Show season and episode counts (optionally for --season), then exit",
)
@click.option("--sub", "prefer_sub", is_flag=True, help="Prefer subtitled audio")
@click.option("--dub", "prefer_dub", is_flag=True, help="Prefer dubbed audio")
@_handle_errors
def anime(query, season, ep_str, download, player, quality, info_only, counts_only, prefer_sub, prefer_dub):
    """Search anime via AniList (no API key needed) and stream from HiAnime."""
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

        if counts_only and show.get("format") == "MOVIE":
            _print_movie_no_counts(show_name)
            return

        import requests as _req

        from .player import DEFAULT_UA

        session = _req.Session()
        session.headers.update({"User-Agent": DEFAULT_UA})
        hianime_id, anikoto_id, episodes_detail = _find_anime_source(session, show, show_name)

        if counts_only:
            _print_anime_counts(show_name, episodes_detail, season)
            return

        if show.get("format") == "MOVIE":
            console.print(f"  [{theme['info']}]Anime movie — playing directly[/{theme['info']}]")
            show_dict = {"name": show_name, "id": 0}
            if hianime_id:
                show_dict["hianime_id"] = hianime_id
            if anikoto_id:
                show_dict["anikoto_id"] = anikoto_id
            if not hianime_id and not anikoto_id:
                _print_error(f'No match for "{show_name}" on HiAnime or Anikoto.')
                return

            if prefer_sub and prefer_dub:
                _print_info("Both --sub and --dub given; ignoring and asking.")
                prefer_sub = prefer_dub = False

            translations = []
            for key in episodes_detail:
                if not episodes_detail[key]:
                    continue
                trans = key.split("|")[-1]
                if trans not in translations:
                    translations.append(trans)
            tt = translations[0] if translations else "sub"
            if prefer_sub and "sub" in translations:
                tt = "sub"
            elif prefer_dub and "dub" in translations:
                tt = "dub"
            elif len(translations) > 1:
                tt = _select(
                    "Translation:",
                    choices=[questionary.Choice(title=k, value=k) for k in translations],
                    default="sub",
                )
                if tt == _BACK or tt is None:
                    return
            elif translations:
                console.print(f"  [dim]Only {tt} available[/dim]")

            movie_scraper = "hianime" if hianime_id else "anikoto"
            proc, _movie_result, _movie_attempt = _resolve_and_play(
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
            if proc is not None and not info_only and not download:
                try:
                    proc.wait()
                except AttributeError:
                    pass
            return

        if not ep_str:
            ep_str = _resume_episode_prompt(show_name)

        if not hianime_id and not anikoto_id:
            _print_error(f'No match for "{show_name}" on HiAnime or Anikoto.')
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
            anilist_id=show.get("id"),
            hianime_id=hianime_id,
            anikoto_id=anikoto_id,
        )
        if outcome != _BACK:
            return
        # ESC unwound out of the anime flow — re-show the AniList picker.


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
                resume_scraper = last.get("scraper") or load_config().get("default_scraper", "nova")
                if not get_scraper(resume_scraper):
                    resume_scraper = None
                _play_with_menu(
                    {"name": show_name, "id": show_id},
                    last.get("season", 1),
                    resume_ep,
                    None,
                    "",
                    resume_scraper,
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
    _set_history_tracking(state)


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cli()
