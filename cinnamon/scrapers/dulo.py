import json
import re
import time

import requests

from ..errors import (
    ScraperNetworkError,
    ScraperNoStreamError,
    ScraperParseError,
)
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult

TIMEOUT = 20
MAX_SOURCES = 3


def _parse_sse(text):
    """Parse an SSE (text/event-stream) payload into [(event, data), ...]."""
    events = []
    for block in text.split("\n\n"):
        ev = None
        datas = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                datas.append(line[5:].strip())
        if ev and datas:
            for d in datas:
                try:
                    events.append((ev, json.loads(d)))
                except ValueError:
                    pass
    return events


def _pick_source(sources, quality=""):
    """Choose a source from the API's source list, honoring a quality hint.

    Every dulo source is advertised as 1080p, so an explicit quality request
    falls back to parsing the master playlist variants instead (handled by
    the caller); here we just prefer sources that match and cap the list."""
    if not sources:
        return None
    if quality and quality not in ("best", "worst"):
        target = quality.replace("p", "")
        for s in sources:
            q = str(s.get("quality", "")).replace("p", "")
            if q == target:
                return s
    return sources[0]


class DuloScraper(BaseScraper):
    name = "dulo"
    description = "HTTP streams from dulo.cx (own Cloudflare worker CDN, no browser needed)"
    base = "https://dulo.cx"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        media_type = episode_info.get("media_type", "tv")
        tmdb_id = episode_info.get("tv_id") or episode_info.get("tmdb_id") or episode_info.get("movie_id")
        show = episode_info.get("show", "?")
        season = episode_info.get("season", 1)
        episode = episode_info.get("episode", 1)
        quality = episode_info.get("quality", "")

        if not tmdb_id:
            raise ScraperParseError(self.name, "Missing tmdb_id/movie_id/tv_id in episode_info")

        session = requests.Session()
        session.headers.update({"User-Agent": UA})

        try:
            sess = session.get(f"{self.base}/api/session", timeout=TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Session request failed: {e}")
        if sess.status_code == 403:
            raise ScraperNoStreamError(self.name, "Session blocked (turnstile/challenge required)")
        if sess.status_code != 200:
            raise ScraperNetworkError(self.name, f"Session API returned {sess.status_code}")

        body = {"type": media_type, "tmdbId": tmdb_id}
        if media_type == "tv":
            body["season"] = season
            body["episode"] = episode
        elif media_type == "movie":
            pass
        else:
            raise ScraperParseError(self.name, f"Unsupported media_type: {media_type}")

        try:
            resp = session.post(
                f"{self.base}/api/source",
                json=body,
                timeout=TIMEOUT + 15,
                headers={
                    "Accept": "text/event-stream",
                    "Origin": self.base,
                    "Referer": f"{self.base}/",
                },
            )
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Source request failed: {e}")

        if resp.status_code == 403:
            raise ScraperNoStreamError(self.name, "Source request forbidden (session expired)")
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"Source API returned {resp.status_code}")

        text = resp.text
        if text.lstrip().startswith("{"):
            try:
                err = resp.json().get("error")
            except ValueError:
                err = None
            if err:
                raise ScraperNoStreamError(self.name, f"dulo error: {err}")

        sources = []
        for ev, data in _parse_sse(text):
            if ev == "sources":
                sources.extend(data.get("sources", []) or [])
            elif ev == "error" and isinstance(data, dict):
                code = data.get("code") or data.get("error")
                if code:
                    raise ScraperNoStreamError(self.name, f"dulo error: {code}")

        if not sources:
            raise ScraperNoStreamError(self.name, "No sources returned")

        last_error = None
        for source in sources[:MAX_SOURCES]:
            url = source.get("url")
            if not url:
                continue
            try:
                if not _verify_playlist(session, url):
                    last_error = "Master playlist unavailable"
                    continue
            except ScraperNetworkError as e:
                last_error = str(e)
                continue

            src_quality = str(source.get("quality", "") or "").upper()
            label = quality.upper() if quality else (src_quality or "Auto")
            title = f"{show}" if media_type == "movie" else f"{show} S{season:02d}E{episode:02d}"
            return ScraperResult(
                title=f"{title} ({label})",
                m3u8_url=url,
                referer=f"{self.base}/",
                user_agent=UA,
            )

        if last_error:
            raise ScraperNoStreamError(self.name, last_error)
        raise ScraperNoStreamError(self.name, "No valid source found")


def _verify_playlist(session, master_url):
    try:
        resp = session.get(master_url, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("dulo", f"Master playlist request failed: {e}")
    if resp.status_code != 200 or not resp.text.lstrip().startswith("#EXTM3U"):
        raise ScraperNetworkError("dulo", f"Master playlist unavailable (status {resp.status_code}).")
    return True
