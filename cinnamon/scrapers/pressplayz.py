import time
from urllib.parse import urljoin

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult
from .nova import _english_subtitle, _pick_source, _verify_playlist

TIMEOUT = 20

# One pressplayz CDN edge is Cloudflare-restricted and answers every media
# segment with the same ~12 KB placeholder (an image/MP4 ToS notice), while
# the live edge serves multi-megabyte fragments. Unlike a playlist-level
# check, reading at most this much of the first segment tells them apart:
# reaching the cap means real video, EOF before it means a stub. Re-resolving
# rotates the edge, so restricted answers are retried a few times.
_MEDIA_PROBE_BYTES = 32 * 1024
_RESOLVE_ATTEMPTS = 5
_RESOLVE_DEADLINE = 75  # seconds; a stalling API must not hang the resolve forever


def _first_segment_url(session, master_url):
    """First media-segment URL of a master playlist (or a media playlist)."""
    try:
        resp = session.get(master_url, timeout=TIMEOUT)
    except requests.exceptions.RequestException:
        return None
    if resp.status_code != 200 or not resp.text.lstrip().startswith("#EXTM3U"):
        return None
    lines = [line.strip() for line in resp.text.splitlines()]
    urls = [line for line in lines if line and not line.startswith("#")]
    if not urls:
        return None
    if any(line.startswith("#EXT-X-STREAM-INF") for line in lines):
        child_url = urljoin(master_url, urls[0])
        try:
            child = session.get(child_url, timeout=TIMEOUT)
        except requests.exceptions.RequestException:
            return None
        if child.status_code != 200:
            return None
        urls = [line.strip() for line in child.text.splitlines() if line.strip() and not line.startswith("#")]
        if not urls:
            return None
        return urljoin(child_url, urls[0])
    return urljoin(master_url, urls[0])


def _first_segment_serves_media(session, master_url):
    """True/False when the first segment clearly is/isn't video, None when it
    cannot be probed (an unreadable playlist stays trusted)."""
    seg_url = _first_segment_url(session, master_url)
    if not seg_url:
        return None
    try:
        resp = session.get(seg_url, stream=True, timeout=TIMEOUT)
    except requests.exceptions.RequestException:
        return None
    try:
        if resp.status_code != 200:
            return False
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype.startswith("image/"):
            return False
        length = resp.headers.get("Content-Length")
        if length and length.isdigit():
            return int(length) >= _MEDIA_PROBE_BYTES
        total = 0
        for chunk in resp.iter_content(8192):
            total += len(chunk)
            if total >= _MEDIA_PROBE_BYTES:
                return True
        return False
    finally:
        resp.close()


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

        source = None
        problem = "No sources returned"
        tried_urls = set()
        last_net_error = None
        deadline = time.monotonic() + _RESOLVE_DEADLINE
        for _attempt in range(_RESOLVE_ATTEMPTS):
            if time.monotonic() >= deadline:
                break
            try:
                resp = session.get(f"{self.base}{path}", timeout=TIMEOUT)
                last_net_error = None
            except requests.exceptions.RequestException as e:
                # The API drops or stalls connections under load; a single
                # hiccup must not end the resolve while retries remain.
                last_net_error = e
                time.sleep(1)
                continue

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
                problem = "No sources returned"
                continue

            url = source.get("url")
            if url in tried_urls:
                # The API handed the same edge back; another probe would
                # return the same verdict.
                source = None
                break
            tried_urls.add(url)

            try:
                _verify_playlist(session, url, self.name)
            except ScraperNetworkError as e:
                raise ScraperNoStreamError(self.name, str(e))

            if _first_segment_serves_media(session, url) is not False:
                break
            problem = "CDN edge is restricted (placeholder stream)"
            source = None

        if not source:
            if last_net_error is not None:
                raise ScraperNetworkError(self.name, f"Sources request failed: {last_net_error}")
            raise ScraperNoStreamError(self.name, f"PressPlayz: {problem}")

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
