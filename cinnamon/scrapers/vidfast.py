"""VidFast — vidfast.vc, a TMDB-keyed embed decoded through enc-dec.app.

The embed page carries an escaped `"en"` player token. The chain runs through
the public enc-dec.app oracle: stage=1 swaps the token for a cipher endpoint +
CSRF token, its reply goes back as stage=2 to get the servers URL, stream base
and a second CSRF token, and /dec-vidfast decrypts the mirror list. Each
mirror's answer decrypts to the master playlist URL.

The playlists and their segments are served only with `Referer:
https://vidfast.vc/` (403 otherwise) — mpv, VLC and yt-dlp pick that header up
through `ScraperResult.referer`. Masters are unencrypted fMP4 (up to 4K) and
mirrors are probed on their first segment like pressplayz edges, so a
placeholder mirror rotates out instead of playing.
"""

import re

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from .base import BaseScraper, ScraperResult
from .nova import _english_subtitle, _verify_playlist
from .pressplayz import _first_segment_serves_media

TIMEOUT = 20
BASE = "https://vidfast.vc"
ORACLE = "https://enc-dec.app/api"
# The first mirror (vRapid) almost always works; later ones rarely differ, so
# probing all six only adds latency when the site is having a bad day.
_MIRRORS_TO_TRY = 3
_EN_RE = re.compile(r'\\"(?:en|token)\\":\\"(.*?)\\"')
PAGE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)


def _oracle_stage(session, text, stage):
    """Exchange a blob through enc-dec.app's enc-vidfast stages."""
    try:
        resp = session.get(f"{ORACLE}/enc-vidfast", params={"text": text, "stage": stage}, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vidfast", f"Decoder request failed: {e}")
    if resp.status_code != 200:
        raise ScraperNetworkError("vidfast", f"Decoder returned {resp.status_code}")
    try:
        result = resp.json().get("result")
    except ValueError:
        raise ScraperNetworkError("vidfast", "Decoder answered non-JSON")
    if not isinstance(result, dict):
        raise ScraperNetworkError("vidfast", f"Decoder stage {stage} failed")
    return result


def _oracle_decrypt(session, text):
    """Decrypt one blob through enc-dec.app's dec-vidfast endpoint."""
    try:
        resp = session.post(f"{ORACLE}/dec-vidfast", json={"text": text}, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vidfast", f"Decoder request failed: {e}")
    if resp.status_code != 200:
        raise ScraperNetworkError("vidfast", f"Decoder returned {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError:
        raise ScraperNetworkError("vidfast", "Decoder answered non-JSON")
    if payload.get("status") != 200:
        raise ScraperNetworkError("vidfast", "Decoder rejected the payload")
    return payload.get("result")


def _cipher_post(session, url, csrf):
    """POST to a vidfast cipher endpoint; its answer is the next blob."""
    headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf}
    try:
        resp = session.post(url, headers=headers, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vidfast", f"Cipher endpoint request failed: {e}")
    if resp.status_code != 200:
        raise ScraperNetworkError("vidfast", f"Cipher endpoint returned {resp.status_code}")
    return resp.text


class VidFastScraper(BaseScraper):
    name = "vidfast"
    description = "HTTP streams from VidFast (TMDB ids, unencrypted fMP4 HLS)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        media_type = episode_info.get("media_type", "tv")
        tmdb_id = episode_info.get("tv_id") or episode_info.get("tmdb_id") or episode_info.get("movie_id")
        show = episode_info.get("show", "?")
        if not tmdb_id:
            raise ScraperParseError(self.name, "Missing tv_id/movie_id in episode_info")

        if media_type == "movie":
            page = f"{BASE}/movie/{tmdb_id}"
            label = show
        elif media_type == "tv":
            season = episode_info.get("season", 1)
            episode = episode_info.get("episode", 1)
            page = f"{BASE}/tv/{tmdb_id}/{season}/{episode}"
            label = f"{show} S{season:02d}E{episode:02d}"
        else:
            raise ScraperParseError(self.name, f"Unsupported media_type: {media_type}")

        session = requests.Session()
        session.headers.update({"User-Agent": PAGE_UA, "Referer": f"{BASE}/"})

        try:
            resp = session.get(page, timeout=TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Embed page request failed: {e}")
        if resp.status_code == 404:
            raise ScraperNoStreamError(self.name, "VidFast: title not in catalog")
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"Embed page returned {resp.status_code}")

        match = _EN_RE.search(resp.text)
        if not match:
            raise ScraperNoStreamError(self.name, "VidFast: title not in catalog (no player token)")

        step = _oracle_stage(session, match.group(1), 1)
        stage1_url, csrf1 = step.get("stage1"), step.get("token")
        if not stage1_url or not csrf1:
            raise ScraperNetworkError(self.name, "Decoder stage 1 incomplete")

        step = _oracle_stage(session, _cipher_post(session, stage1_url, csrf1), 2)
        servers_url, stream_base, csrf2 = step.get("servers"), step.get("stream"), step.get("token")
        if not servers_url or not stream_base or not csrf2:
            raise ScraperNetworkError(self.name, "Decoder stage 2 incomplete")

        servers = _oracle_decrypt(session, _cipher_post(session, servers_url, csrf2))
        if isinstance(servers, dict):
            servers = servers.get("servers") or servers.get("data") or []
        if not isinstance(servers, list) or not servers:
            raise ScraperNoStreamError(self.name, "VidFast: no mirrors in the server list")

        last_error = "No mirror delivered a stream"
        for server in servers[:_MIRRORS_TO_TRY]:
            name = str(server.get("name") or "?")
            data = server.get("data")
            if not data:
                continue
            try:
                stream = _oracle_decrypt(session, _cipher_post(session, f"{stream_base}/{data}", csrf2))
            except ScraperNetworkError as e:
                last_error = f"{name}: {e}"
                continue
            url = stream.get("url") if isinstance(stream, dict) else None
            if not url:
                last_error = f"{name}: no stream URL"
                continue
            try:
                _verify_playlist(session, url, self.name)
            except ScraperNetworkError as e:
                last_error = f"{name}: {e}"
                continue
            if _first_segment_serves_media(session, url) is False:
                last_error = f"{name}: placeholder segments"
                continue
            return ScraperResult(
                title=f"{label} ({name})",
                m3u8_url=url,
                referer=f"{BASE}/",
                user_agent=PAGE_UA,
                subtitle_url=_english_subtitle(stream.get("tracks") or []),
            )

        raise ScraperNoStreamError(self.name, last_error)
