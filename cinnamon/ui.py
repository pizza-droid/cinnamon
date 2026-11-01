import questionary
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from .config import get_theme

console = Console()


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
    sentinel so the caller can step back to the previous menu.

    Pass ``use_search_filter=True`` for live type-to-filter lists; the filter
    updates on every keystroke, so typing an episode number narrows the list
    instantly."""
    kwargs.setdefault("pointer", _POINTER)
    if kwargs.get("use_search_filter"):
        # questionary refuses to combine search filtering with j/k navigation
        # because those letters become filter input.
        kwargs.setdefault("use_jk_keys", False)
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


def _resume_episode_prompt(show_name):
    """Ask whether to continue a show from its last watched episode + 1.

    Returns "N" (the episode number as a string) on yes — or on EOF/interrupt,
    where defaulting to yes keeps automation and flaky TTYs moving — and None
    when there is no usable history or the user declines."""
    from .history import get_history

    entries = get_history(show_name)
    if not entries:
        return None
    last = entries[0]
    if not last.get("episode"):
        return None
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
            return str(resume_ep)
        return None
    except (EOFError, KeyboardInterrupt):
        return str(resume_ep)
