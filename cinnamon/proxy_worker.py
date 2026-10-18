"""Detached referer proxy for Termux playback.

`_termux_open` launches mpv/VLC as separate Android apps via `am start`,
which returns immediately. The CLI therefore usually exits (or Android
freezes it) while playback is still running, so the proxy that attaches
Referer/Origin/User-Agent headers to every playlist and segment request
cannot live inside it. This worker is spawned with a JSON config path,
starts the same proxy the CLI would have started, publishes its localhost
URL through a sibling `.url` file, and exits once playback has been idle
for a while.

Usage: python -m cinnamon.proxy_worker /path/to/config.json
"""

import json
import os
import sys
import time

# Idle window before the worker exits; overridable for tests.
IDLE_SECONDS = float(os.environ.get("CINNAMON_PROXY_IDLE", "1800"))


def main():
    cfg_path = sys.argv[1]
    with open(cfg_path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    os.unlink(cfg_path)

    from .player import _proxy_idle_seconds, _referer_proxy_url

    url = _referer_proxy_url(
        cfg["target_url"],
        cfg.get("referer"),
        strip_subs=cfg.get("strip_subs", False),
        audio_eng_only=cfg.get("audio_eng_only", False),
        sub_text=cfg.get("sub_text"),
        user_agent=cfg.get("user_agent"),
    )

    ready_path = cfg["ready_path"]
    tmp_path = ready_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(url)
    os.replace(tmp_path, ready_path)

    while _proxy_idle_seconds() < IDLE_SECONDS:
        time.sleep(0.5)
    os._exit(0)


if __name__ == "__main__":
    main()
