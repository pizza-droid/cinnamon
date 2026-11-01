import concurrent.futures
import re
import threading
import time
from urllib.request import Request, urlopen

import questionary
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from .config import get_theme, load_config
from .errors import (
    PlayerLaunchError,
    PlayerNotFoundError,
    ScraperError,
    TMDBNotFoundError,
)
from .player import DEFAULT_UA, download_video, play, ytdlp_install_hint
from .scrapers import get_scraper, list_scrapers
from .ui import _BACK, _print_error, _print_info, _prompt, _select, console

RESOLVE_TIMEOUT = 90

# Episode-range downloads resolve the next episode while the current one
# downloads. Keep the hand-off bounded so a stuck background resolve can never
# block the range forever, and discard prefetched stream URLs that have been
# waiting too long (signed CDN URLs can expire).
PREFETCH_WAIT = 10.0
PREFETCH_TTL = 600.0


def _resolve_with_timeout(attempt, info):
    """Resolve one scraper attempt in an abandonable daemon thread.

    A bare future/shutdown timeout is not enough: a scraper stuck in a socket
    call that outlives its own timeouts (pressplayz's CDN stalls like this)
    would still keep the caller waiting inside pool shutdown for minutes. A
    daemon thread can simply be left behind.
    """
    outcome = {}

    def _run():
        try:
            outcome["result"] = attempt.resolve(info)
        except BaseException as e:  # re-raised in the caller thread
            outcome["error"] = e

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(RESOLVE_TIMEOUT)
    if thread.is_alive():
        raise concurrent.futures.TimeoutError
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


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


def _season_counts_from_details(details):
    """Return [(season_number, episode_count_or_None), ...] from TV details."""
    counts = []
    raw = details.get("seasons")
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            number = item.get("season_number")
            if not isinstance(number, int) or number <= 0:
                continue
            count = item.get("episode_count")
            if count is not None:
                try:
                    count = int(count)
                except (TypeError, ValueError):
                    count = None
            counts.append((number, count))
    if counts:
        return sorted(counts)

    try:
        total = int(details.get("number_of_seasons") or 0)
    except (TypeError, ValueError):
        total = 0
    return [(number, None) for number in range(1, total + 1)]


def _print_counts(title, seasons, season=None):
    """Render the app's standard season/episode count panel and table."""
    theme = get_theme()
    total_episodes = sum(count or 0 for _, count in seasons)
    safe_title = escape(title)
    if season is None:
        heading = f"[bold {theme['accent']}]{safe_title}[/bold {theme['accent']}]"
        meta = f"[{theme['dim']}]Seasons:[/] {len(seasons)}   [{theme['dim']}]Episodes:[/] {total_episodes}"
    else:
        heading = f"[bold {theme['accent']}]{safe_title}[/bold {theme['accent']}]  [{theme['dim']}]— Season {season}[/]"
        meta = f"[{theme['dim']}]Episodes:[/] {total_episodes}"
    console.print(Panel(f"{heading}\n{meta}", border_style=theme["border"]))

    if season is None and len(seasons) > 1:
        table = Table(border_style="dim")
        table.add_column("Season", style="cyan")
        table.add_column("Episodes", justify="right")
        for number, count in seasons:
            table.add_row(f"Season {number}", str(count))
        table.add_row("[dim]Total[/dim]", f"[bold]{total_episodes}[/bold]")
        console.print(table)


def _print_tv_counts(tmdb, show, season=None, details=None):
    """Print TMDB season/episode totals for a TV show without resolving a stream."""
    show_id = show.get("id")
    title = show.get("name") or show.get("title") or f"Show {show_id}"
    if show_id is None:
        _print_error("No show id available for a count lookup.")
        return

    if details is None:
        try:
            details = tmdb.get_tv_details(show_id)
        except TMDBNotFoundError:
            _print_error(f"No metadata found for {title}.")
            return

    title = details.get("name") or title
    counts = _season_counts_from_details(details)
    if season is not None:
        counts = [(number, count) for number, count in counts if number == season]
        if not counts:
            _print_error(f"Season {season} not found for {title}.")
            return

    resolved = []
    for number, count in counts:
        if count is None:
            try:
                season_data = tmdb.get_season_details(show_id, number)
            except TMDBNotFoundError:
                count = 0
            else:
                count = len(season_data.get("episodes") or [])
        resolved.append((number, int(count or 0)))

    if not resolved:
        _print_error(f"No season data for {title}.")
        return
    _print_counts(title, resolved, season=season)


def _print_anime_counts(show_name, episodes_detail, season=None):
    """Count seasons/episodes available from the anime source."""
    by_season = {}
    for key, episodes in (episodes_detail or {}).items():
        season_part = str(key).split("|", 1)[0]
        try:
            number = int(season_part)
        except (TypeError, ValueError):
            number = 1
        if number <= 0:
            continue
        bucket = by_season.setdefault(number, set())
        for episode in episodes or []:
            try:
                bucket.add(float(episode))
            except (TypeError, ValueError):
                pass

    counts = [
        (number, len(episodes))
        for number, episodes in sorted(by_season.items())
        if episodes and (season is None or number == season)
    ]
    if not counts:
        if season is not None:
            _print_error(f"Season {season} not found for {show_name}.")
        else:
            _print_error(f"No episode data for {show_name}.")
        return
    _print_counts(show_name, counts, season=season)


def _print_movie_no_counts(title):
    _print_info(escape(title), "Movies have no seasons or episodes.")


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

    def _save_history(ep, played_scraper):
        _set_history(
            show.get("name", "?"),
            season_num,
            ep,
            scraper=played_scraper or scraper,
            translation=translation,
            quality=quality,
        )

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

        prefetch = None
        prefetch_enabled = True
        try:
            for ep_num in range(ep_start, ep_end + 1):
                ep_name = f"S{season_num:02d}E{ep_num:02d}"

                resolved = None
                if prefetch is not None:
                    resolved = _consume_prefetch(prefetch, ep_name)
                    if resolved is None:
                        # A hung or failed background lookup means the network
                        # is already struggling. Do not pile up more daemon
                        # resolves; use the normal sequential path for the
                        # rest of the range.
                        prefetch_enabled = False
                    prefetch = None

                def _start_next_resolve(_result, _scraper_name, current=ep_num):
                    nonlocal prefetch
                    if not prefetch_enabled or current >= ep_end or prefetch is not None:
                        return
                    next_ep = current + 1
                    prefetch = _ResolutionPrefetch(
                        show,
                        season_num,
                        next_ep,
                        f"S{season_num:02d}E{next_ep:02d}",
                        scraper,
                        quality,
                        download,
                        translation=translation,
                    )

                # _save_history needs the scraper that actually played, not the
                # requested one (the fallback chain may have moved on).
                _proc, result, attempt_name = _resolve_and_play(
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
                    resolved=resolved,
                    on_resolved=_start_next_resolve if prefetch_enabled and ep_num < ep_end else None,
                )
                _save_history(ep_num, attempt_name if result else None)
                console.print()
        except KeyboardInterrupt:
            _track_update(range_track_id, status="interrupted")
            raise
        finally:
            if prefetch is not None:
                prefetch.cancel()
        _track_update(range_track_id, status="completed")
        return

    ep_num = ep_start
    skipped_scrapers = []
    while True:
        proc, result, attempt_name = _resolve_and_play(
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
            skip_scrapers=skipped_scrapers,
        )

        if proc is None or info_only or download:
            return
        played = attempt_name if result else None

        try:
            proc.wait()
        except AttributeError:
            return

        _save_history(ep_num, played)

        console.print()

        choices = [
            questionary.Choice(title="Next episode", value="next"),
            questionary.Choice(title="Previous episode", value="prev"),
            questionary.Choice(title="Replay", value="replay"),
        ]
        if _next_scraper_name(skipped_scrapers + ([played] if played else []), scraper):
            choices.append(questionary.Choice(title="Skip scraper", value="skip"))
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
        elif choice == "skip":
            # Mark the scraper that just played as unusable and re-resolve with
            # it excluded from the fallback chain. Replay does NOT exclude it,
            # so re-watching still prefers the source that just worked.
            if played:
                skipped_scrapers.append(played)
            continue
        elif choice == "replay":
            pass
        elif choice == "quality":
            quality = _choose_quality(result, quality)


def _effective_scraper_name(requested):
    """Scraper to use, or None when an explicitly requested one no longer exists.

    A config `default_scraper` that points at a removed scraper (e.g. the
    retired webstream) silently falls back to the built-in default so existing
    setups keep working. An explicit --scraper flag is never guessed: an
    unknown name returns None and the caller errors."""
    if requested:
        return requested if get_scraper(requested) else None
    default = load_config().get("default_scraper", "nova")
    if get_scraper(default):
        return default
    return "nova"


def _master_resolutions(m3u8_url, referer, timeout=6, user_agent=None):
    """Parse the qualities an m3u8 master actually offers.

    Returns [(480, "480p"), (720, "720p"), ...] sorted ascending, or [] when
    the URL is unreachable or is not a master playlist (single-rendition media
    playlists and sources without renditions yield no resolutions)."""
    try:
        text = (
            urlopen(
                Request(
                    m3u8_url,
                    headers={"User-Agent": user_agent or DEFAULT_UA, "Referer": referer or ""},
                ),
                timeout=timeout,
            )
            .read()
            .decode("utf-8", "replace")
        )
    except Exception:
        return []
    heights = sorted({int(m) for m in re.findall(r"RESOLUTION=\d+x(\d+)", text)})
    return [(h, f"{h}p") for h in heights]


def _next_scraper_name(used, requested=None):
    """Next scraper a skip would try after the `used` ones, or None when spent.

    An explicit --scraper never auto-falls back, so once it (and its anime
    partner, when applicable) has been tried, skip is hidden — mirroring the
    fallback-chain rule in _resolve_and_play."""
    remaining = [s["name"] for s in list_scrapers() if s["name"] not in used]
    if not remaining:
        return None
    if requested:
        if requested in ("hianime", "anikoto"):
            pair = "anikoto" if requested == "hianime" else "hianime"
            return pair if pair in remaining else (requested if requested in remaining else None)
        return None
    return remaining[0]


def _choose_quality(result, current):
    """Menu of only the qualities the current stream offers (plus best/worst).

    The old hardcoded list advertised 480p/720p for sources whose masters only
    carry 1080p, letting users select a quality that does not exist. The master
    playlist of the resolved stream defines the choices."""
    options = ["best", "worst"]
    for _height, name in _master_resolutions(result.m3u8_url, result.referer, user_agent=result.user_agent):
        if name not in options:
            options.append(name)
    default = current if current in options else "best"
    try:
        return _select("Quality", choices=options, default=default)
    except Exception:
        return Prompt.ask(f"Quality ({', '.join(options)})", default=default)


def _resolve_episode(
    show,
    season_num,
    ep_num,
    ep_name,
    scraper,
    quality,
    download,
    translation=None,
    skip_scrapers=None,
    quiet=False,
    cancel_event=None,
):
    """Resolve one episode without downloading or playing it.

    Returns ``(result, scraper_name, error, error_detail)``. With ``quiet=True``
    this prints nothing, so it can run in the range-download prefetch thread.
    """
    show_name = show.get("name", "?")
    show_id = show["id"]

    scraper_name = _effective_scraper_name(scraper)
    if not scraper_name:
        available = [s["name"] for s in list_scrapers()]
        return (
            None,
            None,
            f"Unknown scraper: [bold]{scraper}[/bold]",
            f"Available: {', '.join(available)}",
        )

    # Fallback chain: try the chosen scraper, then every other scraper.
    # Only auto-fallback when no scraper was explicitly requested. The anime
    # pair (hianime <-> anikoto) always falls back to each other: HiAnime's
    # mirror hosts rotate, so a show whose episode list came from one source
    # may still need the other at resolve time.
    excluded = set(skip_scrapers or ())
    all_names = [s["name"] for s in list_scrapers() if s["name"] not in excluded]
    if scraper:
        fallback_names = [n for n in all_names if n == scraper_name]
        if scraper_name in ("hianime", "anikoto"):
            pair = "anikoto" if scraper_name == "hianime" else "hianime"
            if pair in all_names:
                fallback_names.append(pair)
    else:
        fallback_names = ([scraper_name] if scraper_name in all_names else []) + [
            n for n in all_names if n != scraper_name
        ]

    if not quiet:
        console.print()

    last_error = None
    for attempt_name in fallback_names:
        if cancel_event is not None and cancel_event.is_set():
            return (None, None, "Parallel resolve cancelled.", None)
        attempt = get_scraper(attempt_name)
        if not attempt:
            continue
        try:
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
            if show.get("hianime_id"):
                info["hianime_id"] = show["hianime_id"]
            if show.get("anikoto_id"):
                info["anikoto_id"] = show["anikoto_id"]
            if quiet:
                result = _resolve_with_timeout(attempt, info)
            else:
                with console.status(f"Resolving via [bold]{attempt_name}[/bold]...", spinner="dots"):
                    result = _resolve_with_timeout(attempt, info)
            if result:
                if cancel_event is not None and cancel_event.is_set():
                    return (None, None, "Parallel resolve cancelled.", None)
                return (result, attempt_name, None, None)
            last_error = f"Scraper [bold]{attempt_name}[/bold] returned nothing."
        except concurrent.futures.TimeoutError:
            last_error = f"Scraper [bold]{attempt_name}[/bold] timed out after {RESOLVE_TIMEOUT}s."
        except ScraperError as e:
            last_error = str(e)
            continue
        except Exception as e:
            if quiet:
                last_error = str(e)
                continue
            raise
    return (None, None, last_error, None)


class _ResolutionPrefetch:
    """Resolve the next episode in a daemon thread while the current downloads."""

    def __init__(
        self,
        show,
        season_num,
        ep_num,
        ep_name,
        scraper,
        quality,
        download,
        translation=None,
    ):
        self.ep_num = ep_num
        self.ep_name = ep_name
        self.result = None
        self.scraper_name = None
        self.error = None
        self.cancel_event = threading.Event()
        self.done = threading.Event()
        self.finished_at = None
        self._args = (show, season_num, ep_num, ep_name, scraper, quality, download)
        self._translation = translation
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"resolve-{ep_name}")
        self._thread.start()

    def _run(self):
        try:
            self.result, self.scraper_name, self.error, _ = _resolve_episode(
                *self._args,
                translation=self._translation,
                quiet=True,
                cancel_event=self.cancel_event,
            )
        except BaseException as exc:
            self.error = str(exc) or exc.__class__.__name__
        finally:
            self.finished_at = time.monotonic()
            self.done.set()

    def cancel(self):
        self.cancel_event.set()

    def wait(self, timeout):
        return self.done.wait(timeout)

    def join(self, timeout=None):
        self._thread.join(timeout)

    @property
    def age(self):
        if self.finished_at is None:
            return 0.0
        return time.monotonic() - self.finished_at

    def take(self):
        if not self.done.is_set():
            return None
        if self.error or self.result is None or not self.scraper_name:
            return None
        return self.result, self.scraper_name


def _consume_prefetch(prefetch, ep_name):
    """Wait briefly for a prefetched resolve, falling back when it is unusable."""
    if not prefetch.done.is_set():
        with console.status(f"Waiting for [bold]{ep_name}[/bold] to resolve...", spinner="dots"):
            prefetch.wait(PREFETCH_WAIT)

    resolved = prefetch.take()
    if resolved is None:
        prefetch.cancel()
        if prefetch.done.is_set():
            _print_info("Parallel resolve failed.", f"Resolving {ep_name} sequentially.")
        else:
            _print_info("Parallel resolve timed out.", f"Resolving {ep_name} sequentially.")
        return None

    if prefetch.age > PREFETCH_TTL:
        _print_info("Prefetched stream expired.", f"Resolving {ep_name} sequentially.")
        return None
    return resolved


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
    skip_scrapers=None,
    resolved=None,
    on_resolved=None,
):
    """Resolve and play one episode/movie, then return (proc, result, scraper_name).

    `skip_scrapers` (list of names already tried this session) is removed from
    the fallback chain so a "Skip scraper" menu choice really continues with
    the remaining sources. `resolved` supplies a result from the range-download
    prefetch; `on_resolved` runs once a usable result is available, before the
    download starts, so the caller can begin resolving the next episode."""
    show_name = show.get("name", "?")
    show_id = show["id"]

    config = load_config()

    if resolved is not None:
        result, scraper_name = resolved
    else:
        result, scraper_name, last_error, error_detail = _resolve_episode(
            show,
            season_num,
            ep_num,
            ep_name,
            scraper,
            quality,
            download,
            translation=translation,
            skip_scrapers=skip_scrapers,
        )
        if not result:
            if last_error:
                _print_error(last_error, error_detail)
            else:
                _print_error(f"No streaming source found for {show_name} {ep_name}.")
            return (None, None, None)

    if not result or not scraper_name:
        _print_error(f"No streaming source found for {show_name} {ep_name}.")
        return (None, None, None)

    if on_resolved is not None:
        on_resolved(result, scraper_name)

    theme = get_theme()
    console.clear()
    ready_label = "Download ready!" if download else "Stream ready!"
    console.print(
        Panel(
            f"[{theme['success']}]{ready_label}[/{theme['success']}]  [bold]{result.title}[/bold]",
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
        return (None, result, scraper_name)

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
                    "user_agent": result.user_agent,
                    "scraper": scraper_name,
                    "translation": translation,
                }
            )
        try:
            download_video(
                result.m3u8_url,
                title=result.title,
                referer=result.referer,
                track_id=track_id,
                user_agent=result.user_agent,
            )
        except PlayerNotFoundError:
            _print_error("yt-dlp not found.", f"Install it with: {ytdlp_install_hint()}")
            from .downloads import remove as _track_remove

            _track_remove(track_id)
        except PlayerLaunchError as e:
            _print_error("Download failed.", str(e))
            from .downloads import update as _track_update

            _track_update(track_id, status="error")
        except KeyboardInterrupt:
            raise
        return (None, result, scraper_name)

    player_choice = player or config.get("default_player", "auto")
    try:
        console.print(f"  [{theme['info']}]Opening in {player_choice.upper()}...[/{theme['info']}]")
        return (
            play(
                result.m3u8_url,
                title=result.title,
                player=player_choice,
                season=season_num,
                episode=ep_num,
                referer=result.referer,
                subtitle_url=result.subtitle_url,
                hide_subs=result.hide_subs,
                user_agent=result.user_agent,
            ),
            result,
            scraper_name,
        )
    except PlayerNotFoundError as e:
        _print_error(str(e))
        return (None, result, scraper_name)
    except Exception as e:
        _print_error("Failed to launch player.", str(e))
        return (None, result, scraper_name)


def _play_movie(show, scraper, player, quality, info_only, download=False):
    """Resolve and play a movie (single stream, no season/episode)."""
    from .history import set_history as _set_history

    show_name = show.get("title", "?")
    show_id = show["id"]

    scraper_name = _effective_scraper_name(scraper)
    if not scraper_name:
        available = [s["name"] for s in list_scrapers()]
        _print_error(
            f"Unknown scraper: [bold]{scraper}[/bold]",
            f"Available: {', '.join(available)}",
        )
        return

    console.print()

    movie_show = {"name": show_name, "id": show_id, "title": show_name}
    skipped_scrapers = []
    while True:
        # Pass the raw --scraper flag down so the fallback chain runs when no
        # explicit scraper was requested (same as the TV flow).
        proc, result, attempt_name = _resolve_and_play(
            movie_show,
            None,
            None,
            f"{show_name}",
            scraper,
            player,
            quality,
            info_only,
            download,
            skip_scrapers=skipped_scrapers,
        )

        if proc is None or info_only or download:
            return
        played = attempt_name if result else None

        try:
            proc.wait()
        except AttributeError:
            return

        _set_history(
            show_name,
            None,
            None,
            scraper=played or scraper,
            quality=quality,
        )

        console.print()
        choices = [
            questionary.Choice(title="Replay", value="replay"),
        ]
        if _next_scraper_name(skipped_scrapers + ([played] if played else []), scraper):
            choices.append(questionary.Choice(title="Skip scraper", value="skip"))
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
        elif choice == "skip":
            # Mark the scraper that just played as unusable and re-resolve with
            # it excluded from the fallback chain. Replay does NOT exclude it,
            # so re-watching still prefers the source that just worked.
            if played:
                skipped_scrapers.append(played)
            continue
        elif choice == "quality":
            quality = _choose_quality(result, quality)
        # "replay" falls through and loops with the same quality.


# ---------------------------------------------------------------------------
# shared: interactive episode picker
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

        try:
            ep_choices = []
            for ep in episodes:
                ep_num = ep.get("episode_number", "?")
                ep_title = ep.get("name", f"Episode {ep_num}")
                label = f"E{ep_num:02d}  {ep_title}" if isinstance(ep_num, int) else f"{ep_num}  {ep_title}"
                ep_choices.append(questionary.Choice(title=label, value=ep))

            ep_chosen = _select(
                f"Season {season_num} - Select an episode:",
                choices=ep_choices,
                instruction="(Type episode number/title to filter, arrows to move, Esc: back)",
                use_search_filter=True,
            )
            if ep_chosen == _BACK:
                break
            if not ep_chosen:
                return None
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


def _format_airing_time(airing_at):
    """Format a future Unix timestamp into a human-readable relative time string."""
    now = int(time.time())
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
    anilist_id=None,
    hianime_id=None,
    anikoto_id=None,
):
    """Drive the episode picker from the anime source's *available* episodes
    (not TMDB's full list), so we never offer an episode the source doesn't
    have. HiAnime is the primary source; anikoto is the fallback.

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

            # Future / recently-aired episodes AniList knows about but HiAnime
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
                        instruction="(Type episode number to filter, arrows to move, Esc: back)",
                        use_search_filter=True,
                    )
                    if ep_chosen == _BACK:
                        revisiting = True
                        continue  # back to the translation picker
                    if ep_chosen is None:
                        return None
                    ep_start = int(ep_chosen)
                    if ep_start not in available:
                        # Type-to-filter can land on a disabled (future) row;
                        # arrows can't, so validate the filtered selection too.
                        _print_info(f"Episode {ep_start} isn't available yet.")
                        continue
                except Exception:
                    ep_start = Prompt.ask("Episode", default="1")
                    try:
                        ep_start = int(ep_start)
                    except ValueError:
                        _print_error("Invalid episode number.")
                        return None

            scraper = "hianime" if hianime_id else "anikoto"

            show_dict = {"name": show_name, "id": 0}
            if hianime_id:
                show_dict["hianime_id"] = hianime_id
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
