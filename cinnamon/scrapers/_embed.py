"""Resolve anime embed players shared by HiAnime and Anikoto.

Both sites mostly embed MegaPlay (``megaplay.buzz``), whose source endpoint now
returns an AES-CBC wrapped ``{"file": ...}`` envelope instead of a plain
``sources`` object.  HiAnime also offers ZokoAnime, which embeds the whole
player payload as a base64/XOR blob in the page.
"""

import base64
import json
import re
from urllib.parse import parse_qs, urlparse

import requests
from Crypto.Cipher import AES

from ..errors import ScraperNetworkError

TIMEOUT = 20
_MEGAPLAY_KEY = b"i?LMTAx0Q6,:}50U".ljust(32, b"\0")
_MEGAPLAY_IV = b"W0;27ToaUpl_P%'c"
_ZOKO_KEY = b"otaku-embed-v1"


def _origin(url):
    m = re.match(r"https?://[^/]+", url or "")
    return m.group(0) if m else ""


def _b64url_decode(text):
    text += "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text)


def _english_track(tracks):
    """Pick an English subtitle track from a player's track list.

    MegaPlay calls the URL ``file`` and tags it ``kind``; ZokoAnime uses
    ``src`` plus a two-letter ``lang``.
    """
    for track in tracks or []:
        if not isinstance(track, dict):
            continue
        url = track.get("file") or track.get("src")
        if not url:
            continue
        label = str(track.get("label") or "").lower()
        lang = str(track.get("lang") or "").lower()
        kind = str(track.get("kind") or "").lower()
        if (not kind or kind in ("captions", "subtitles")) and (
            "english" in label or label in ("en", "eng") or lang in ("en", "eng")
        ):
            return url
    for track in tracks or []:
        if isinstance(track, dict) and (track.get("file") or track.get("src")) and track.get("default"):
            return track.get("file") or track.get("src")
    return None


def _get(session, url, referer=None):
    headers = {}
    if referer:
        headers["Referer"] = referer
    try:
        return session.get(url, headers=headers, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("embed", f"Could not reach {url}: {e}")


def _megaplay_sources(session, embed_url):
    """Resolve a MegaPlay embed to (m3u8, subtitle, referer) or None."""
    origin = _origin(embed_url)
    if not origin:
        return None
    resp = _get(session, embed_url, referer=origin + "/")
    if resp.status_code != 200:
        return None
    html = resp.text
    match = re.search(r'id="megaplay-player"[^>]*data-id="(\d+)"', html)
    if not match:
        match = re.search(r'data-id="(\d+)"', html)
    if not match:
        return None

    params = {"id": match.group(1)}
    query = parse_qs(urlparse(embed_url).query)
    if query.get("s"):
        params["s"] = query["s"][0]
    try:
        data = session.get(
            f"{origin}/stream/getSources",
            params=params,
            timeout=TIMEOUT,
            headers={"Referer": embed_url, "X-Requested-With": "XMLHttpRequest"},
        ).json()
    except (requests.exceptions.RequestException, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    file_url = data.get("file")
    sources = data.get("sources")
    if not file_url and isinstance(sources, dict):
        file_url = sources.get("file")
    if not file_url and isinstance(sources, list):
        for source in sources:
            if isinstance(source, dict) and source.get("file"):
                file_url = source["file"]
                break

    if not file_url and data.get("enc"):
        try:
            raw = _b64url_decode(data["enc"])
            plain = AES.new(_MEGAPLAY_KEY, AES.MODE_CBC, _MEGAPLAY_IV).decrypt(raw)
            plain = plain[: -plain[-1]]
            file_url = json.loads(plain).get("file")
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            file_url = None

    if not file_url:
        return None
    return file_url, _english_track(data.get("tracks")), origin + "/"


def _zoko_sources(session, embed_url):
    """Resolve a ZokoAnime embed to (m3u8, subtitle, referer) or None."""
    origin = _origin(embed_url)
    if not origin:
        return None
    resp = _get(session, embed_url, referer=origin + "/")
    if resp.status_code != 200:
        return None
    match = re.search(r'window\.__P="([^"]+)"', resp.text)
    if not match:
        return None
    try:
        raw = _b64url_decode(match.group(1))
        plain = bytes(b ^ _ZOKO_KEY[i % len(_ZOKO_KEY)] for i, b in enumerate(raw))
        data = json.loads(plain.decode("utf-8"))
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("src"):
        return None
    subtitle = _english_track(data.get("subtitles"))
    return data["src"], subtitle, origin + "/"


def resolve_embed(session, embed_url):
    """Resolve a supported anime embed URL into (m3u8, subtitle, referer).

    Returns ``(None, None, origin)`` when the host or page layout is unknown so
    callers can try the next mirror instead of aborting the whole resolve.
    """
    host = (urlparse(embed_url).hostname or "").lower()
    if "zokoanime" in host:
        return _zoko_sources(session, embed_url) or (None, None, _origin(embed_url) + "/")
    if "megaplay" in host:
        return _megaplay_sources(session, embed_url) or (None, None, _origin(embed_url) + "/")

    # Some mirrors rotate hosts but keep the same player markup; try both.
    for resolver in (_zoko_sources, _megaplay_sources):
        result = resolver(session, embed_url)
        if result:
            return result
    return None, None, _origin(embed_url) + "/"
