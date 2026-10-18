"""RiveStream — provider API served by https://scrapper.rivestream.app.

The API returns sources wrapped in proxy.valhallastream.com/m3u8?url=...&
headers=...; the wrapper 403s unknown clients, so the scraper unwraps it and
returns the CDN URL directly. The embedded Referer/Origin (bingr.one for
apogee, cinejoy.pk for vanguard, ...) is handed to the player via
ScraperResult so its proxy re-sends those headers on every segment request.
"""

import json
from urllib.parse import parse_qs, urlparse

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult
from .nova import _verify_playlist

TIMEOUT = 25

_API = "https://scrapper.rivestream.app/api"
# Providers most likely to carry English 1080p+/4K streams, in preference
# order; any other providers the API lists are appended after these.
_PREFERRED = ("apogee", "vanguard", "mirage", "prometheus", "citadel", "apollo", "velocity")
_MAX_PROVIDERS = 8


def _unwrap(url):
    """CDN URL + headers from a proxy.valhallastream.com wrapper."""
    if "proxy.valhallastream.com" not in url:
        return url, {}
    query = parse_qs(urlparse(url).query)
    upstream = (query.get("url") or [""])[0]
    headers = {}
    if query.get("headers"):
        try:
            headers = json.loads(query["headers"][0])
        except ValueError:
            pass
    return (upstream or url), headers


def _resolution(source):
    quality = str(source.get("quality", "") or "").lower()
    if "4k" in quality or "2160" in quality:
        return 2160
    digits = "".join(c for c in quality if c.isdigit())
    return int(digits) if digits else 0


def _ordered_sources(sources, quality=""):
    """Provider sources ordered by the quality hint (best first by default)."""
    if quality and quality not in ("best", "worst"):
        target = quality.replace("p", "")
        matching = [s for s in sources if target in str(s.get("quality", "")).lower()]
        return matching or sources[:1]
    return sorted(sources, key=_resolution, reverse=quality != "worst")


class RiveScraper(BaseScraper):
    name = "rive"
    description = "HTTP streams from RiveStream (aggregated providers, movies & TV)"

    def search(self, query):
        return []

    def _provider_order(self, session):
        try:
            resp = session.get(f"{_API}/providers", timeout=TIMEOUT)
            available = [p for p in (resp.json().get("data") or []) if isinstance(p, str)]
        except (requests.exceptions.RequestException, ValueError, AttributeError):
            available = []
        if not available:
            return list(_PREFERRED)
        known = [p for p in _PREFERRED if p in available]
        others = [p for p in available if p not in _PREFERRED]
        return (known + others)[:_MAX_PROVIDERS]

    def resolve(self, episode_info):
        show = episode_info.get("show", "?")
        tmdb_id = episode_info.get("tv_id") or episode_info.get("tmdb_id") or episode_info.get("movie_id")
        if not tmdb_id:
            raise ScraperParseError(self.name, "Missing tv_id/movie_id in episode_info")
        media_type = episode_info.get("media_type", "tv")
        quality = episode_info.get("quality", "")

        if media_type == "movie":
            label = show
        else:
            season = episode_info.get("season", 1)
            episode = episode_info.get("episode", 1)
            label = f"{show} S{season:02d}E{episode:02d}"

        session = requests.Session()
        session.headers.update({"User-Agent": UA})

        last_error = None
        for provider in self._provider_order(session):
            params = {"provider": provider, "id": str(tmdb_id)}
            if media_type != "movie":
                params["season"] = str(season)
                params["episode"] = str(episode)
            try:
                resp = session.get(f"{_API}/provider", params=params, timeout=TIMEOUT + 10)
            except requests.exceptions.RequestException as e:
                last_error = f"{provider}: {e}"
                continue
            if resp.status_code != 200:
                last_error = f"{provider} returned HTTP {resp.status_code}"
                continue
            try:
                sources = (resp.json().get("data") or {}).get("sources") or []
            except (ValueError, AttributeError):
                last_error = f"{provider} returned a non-JSON body"
                continue
            for source in _ordered_sources(sources, quality):
                url = str(source.get("url") or "")
                if not url.startswith("http"):
                    continue
                upstream, headers = _unwrap(url)
                referer = headers.get("Referer")
                try:
                    _verify_playlist(session, upstream, self.name, headers={"Referer": referer} if referer else None)
                except ScraperNetworkError as e:
                    last_error = str(e)
                    continue
                return ScraperResult(
                    title=f"{label} ({source.get('quality') or 'auto'})",
                    m3u8_url=upstream,
                    referer=referer,
                    user_agent=UA,
                )
        raise ScraperNoStreamError(self.name, last_error or "No streaming sources found")
