import time

from . import __version__
from .config import get_theme, load_config, save_config
from .ui import console

_UPDATE_CHECK_CACHE = 86400  # 24 hours
_UPDATE_CHECKED = False  # in-process dedup

_UPDATE_REPO = "pizza-droid/cinnamon"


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
