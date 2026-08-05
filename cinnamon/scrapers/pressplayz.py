import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult
from .nova import _english_subtitle, _pick_source, _verify_playlist

TIMEOUT = 20


class PressPlayzScraper(BaseScraper):
    name = "pressplayz"
    description = "HTTP streams from vidspark.to (pressplayz's main server, no browser needed)"
    base = "https://vidspark.to"
    _player_key = "3a67e8866ae1d2bb9e81fe7f73315a56eb3bdf5e3e755c7554c8be6910aa6b13"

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
        session.headers.update(
            {
                "User-Agent": UA,
                "x-player-key": self._player_key,
                "Referer": f"{self.base}/",
            }
        )

        if media_type == "movie":
            path = f"/api/vidora/v1/movie/{tmdb_id}"
        elif media_type == "tv":
            path = f"/api/vidora/v1/tv/{tmdb_id}/{season}/{episode}"
        else:
            raise ScraperParseError(self.name, f"Unsupported media_type: {media_type}")

        try:
            resp = session.get(f"{self.base}{path}", timeout=TIMEOUT + 15)
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Sources request failed: {e}")

        if resp.status_code == 404:
            raise ScraperNoStreamError(self.name, "PressPlayz: title not available (not yet encoded)")
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"Sources API returned {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            raise ScraperNetworkError(self.name, "Non-JSON response from sources API")

        if not data.get("result"):
            raise ScraperNoStreamError(self.name, "PressPlayz: no stream result")

        sources = data.get("sources", []) or []
        source = _pick_source(sources, quality)
        if not source:
            raise ScraperNoStreamError(self.name, "No sources returned")

        url = source.get("url")
        try:
            _verify_playlist(session, url, self.name)
        except ScraperNetworkError as e:
            raise ScraperNoStreamError(self.name, str(e))

        tracks = source.get("tracks", []) or []
        sub_url = _english_subtitle(tracks)
        if sub_url and sub_url.startswith("/"):
            sub_url = self.base + sub_url
        label = quality.upper() if quality else str(source.get("quality", "Auto")).upper()
        title = f"{show}" if media_type == "movie" else f"{show} S{season:02d}E{episode:02d}"
        return ScraperResult(
            title=f"{title} ({label})",
            m3u8_url=url,
            referer=f"{self.base}/",
            user_agent=UA,
            subtitle_url=sub_url,
        )
