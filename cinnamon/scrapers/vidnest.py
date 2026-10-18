"""VidNest — new.vidnest.fun, a TMDB-keyed multi-server aggregator.

Response envelopes are AES-256-GCM encrypted client-side: the key is
SHA256(f"{nonce}|{secret}") with the per-request `_n` nonce, the IV is the
first 12 bytes of the decoded blob and the GCM tag the last 16 bytes. The
secret is a constant in VidNest's frontend bundle (vns_*.js). Each server
returns either a direct `url` or a `streams` list; English copies win.

Only the allmovies backend serves video: yflix and rogflix hand out HLS
playlists whose "segments" are blank PNG slides from TikTok's ad CDN, one
per four seconds for the runtime of the title. Those resolve as valid
#EXTM3U yet show nothing, so they must not be played or used as fallbacks.
"""

import base64
import hashlib
import json
import os

import requests
from Crypto.Cipher import AES

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult
from .nova import _verify_playlist

TIMEOUT = 20

BASE = "https://new.vidnest.fun"
SITE = "https://vidnest.fun/"
# Constant from the site's frontend bundle.
_SECRET = "F9k2mR8vL4qP7wY1zN0fG3bS6tH5jC8d_x4R7vN2mP9qL1"
_SERVERS = ("allmovies",)


def _b64url_decode(text):
    text += "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text)


def _decrypt(envelope, request_nonce=""):
    """Decrypt one {"v":2, "d", "n"} response into its payload dict."""
    nonce = str(envelope.get("n") or request_nonce)
    raw = _b64url_decode(envelope["d"])
    key = hashlib.sha256(f"{nonce}|{_SECRET}".encode()).digest()
    plain = AES.new(key, AES.MODE_GCM, nonce=raw[:12]).decrypt_and_verify(raw[12:-16], raw[-16:])
    return json.loads(plain)


def _candidates(payload):
    """(url, referer) pairs from a decrypted server payload, English first."""
    out = []
    url = payload.get("url")
    if isinstance(url, str) and url.startswith("http"):
        out.append((url, (payload.get("headers") or {}).get("Referer")))
    for stream in payload.get("streams") or []:
        if not isinstance(stream, dict):
            continue
        if str(stream.get("language", "")).lower() not in ("", "english", "eng"):
            continue
        url = stream.get("url")
        if isinstance(url, str) and url.startswith("http"):
            out.append((url, (stream.get("headers") or {}).get("Referer")))
    return out


class VidNestScraper(BaseScraper):
    name = "vidnest"
    description = "HTTP streams from VidNest (TMDB ids, English-first HLS)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        show = episode_info.get("show", "?")
        tmdb_id = episode_info.get("tv_id") or episode_info.get("tmdb_id") or episode_info.get("movie_id")
        if not tmdb_id:
            raise ScraperParseError(self.name, "Missing tv_id/movie_id in episode_info")
        media_type = episode_info.get("media_type", "tv")
        if media_type == "movie":
            path = f"movie/{tmdb_id}"
            label = show
        else:
            season = episode_info.get("season", 1)
            episode = episode_info.get("episode", 1)
            path = f"tv/{tmdb_id}/{season}/{episode}"
            label = f"{show} S{season:02d}E{episode:02d}"

        session = requests.Session()
        session.headers.update({"User-Agent": UA, "Referer": SITE, "Origin": SITE.rstrip("/")})

        last_error = None
        for server in _SERVERS:
            nonce = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
            try:
                resp = session.get(f"{BASE}/{server}/{path}", params={"_n": nonce}, timeout=TIMEOUT)
            except requests.exceptions.RequestException as e:
                last_error = f"{server}: {e}"
                continue
            if resp.status_code != 200:
                last_error = f"{server} returned HTTP {resp.status_code}"
                continue
            try:
                payload = _decrypt(resp.json(), nonce)
            except (ValueError, KeyError, TypeError):
                last_error = f"{server} payload could not be decoded"
                continue
            for url, referer in _candidates(payload):
                try:
                    _verify_playlist(session, url, self.name, headers={"Referer": referer} if referer else None)
                except ScraperNetworkError as e:
                    last_error = str(e)
                    continue
                return ScraperResult(
                    title=f"{label} ({server})",
                    m3u8_url=url,
                    referer=referer,
                    user_agent=UA,
                )
        raise ScraperNoStreamError(self.name, last_error or "No sources returned")
