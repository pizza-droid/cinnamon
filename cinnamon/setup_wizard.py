import webbrowser

import questionary
from rich.panel import Panel
from rich.prompt import Confirm, Prompt

from .config import THEMES, get_theme, get_tmdb_api_key, load_config, save_config
from .errors import CinnamonError
from .tmdb import TMDBClient
from .ui import _select, console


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
        console.print("  [dim]Without it, search & watch use an experimental 2embed proxy (Cinemeta as backup).[/dim]")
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
