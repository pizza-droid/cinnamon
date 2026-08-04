import json
import re

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult
from .nova import _english_subtitle, _pick_source, _verify_playlist

TIMEOUT = 20


class CornClickScraper(BaseScraper):
    name = "cornclick"
    description = "HTTP streams from cornclick.com (direct HLS via CDN proxy, no browser needed)"
    base = "https://cornclick.com"

    def search(self, query):
        session = requests.Session()
        session.headers.update({"User-Agent": UA, "Accept": "application/json"})
        try:
            resp = session.get(f"{self.base}/api/search", params={"q": query}, timeout=TIMEOUT)
        except requests.exceptions.RequestException:
            return []
        if resp.status_code != 200:
            return []
        try:
            data = resp.json()
        except ValueError:
            return []
        out = []
        for item in data.get("movies", []) or []:
            out.append({"title": item.get("title"), "id": item.get("tmdb_id"), "media_type": "movie"})
        for item in data.get("tvshows", []) or []:
            out.append({"title": item.get("title"), "id": item.get("tmdb_id"), "media_type": "tv"})
        return out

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
        session.headers.update({"User-Agent": UA, "Accept": "application/json"})

        if media_type == "movie":
            path = f"/player/movie/{tmdb_id}"
        elif media_type == "tv":
            path = f"/player/tv/{tmdb_id}/{season}/{episode}"
        else:
            raise ScraperParseError(self.name, f"Unsupported media_type: {media_type}")

        try:
            resp = session.get(f"{self.base}{path}", timeout=TIMEOUT + 15)
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Player request failed: {e}")
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"Player API returned {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            raise ScraperNetworkError(self.name, "Non-JSON response from player API")

        sources = data.get("sources", []) or []
        source = _pick_source(sources, quality)
        if not source:
            raise ScraperNoStreamError(self.name, "No sources returned")

        url, headers = _unpack_cornclick_source(source)
        try:
            _verify_playlist(session, url, self.name, headers=headers)
        except ScraperNetworkError as e:
            raise ScraperNoStreamError(self.name, str(e))

        subtitles = data.get("subtitles", []) or []
        sub_url = _english_subtitle(subtitles)
        if sub_url and sub_url.startswith("/"):
            sub_url = self.base + sub_url
        label = quality.upper() if quality else str(source.get("quality", "Auto")).upper()
        title = f"{show}" if media_type == "movie" else f"{show} S{season:02d}E{episode:02d}"
        return ScraperResult(
            title=f"{title} ({label})",
            m3u8_url=url,
            referer=self.base + "/",
            user_agent=UA,
            headers=headers,
            subtitle_url=sub_url,
        )


def _unpack_cornclick_source(source):
    """Cornclick sources are either first-party proxy URLs (encapsulating the
    CDN headers) or direct CDN URLs. Decode the proxy payload so the real URL
    and its Referer/Origin headers can be passed to the player directly."""
    url = source.get("url") or ""
    m = re.search(r"https://cornclick\.com/v1/proxy\?data=([^&]+)", url)
    if not m:
        return url, {}
    try:
        payload = json.loads(requests.utils.unquote(m.group(1)))
    except ValueError:
        return url, {}
    return payload.get("url") or url, dict(payload.get("headers") or {})
