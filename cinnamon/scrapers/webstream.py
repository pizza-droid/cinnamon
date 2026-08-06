import re
import time as _time

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from ._vidlink_crypto import encrypt_media_id
from .base import BaseScraper, ScraperResult

TIMEOUT = 15


def _verify_playlist(session, master_url, source):
    """Fetch the master playlist and confirm it is a real HLS playlist.

    vixsrc sometimes returns an error page (e.g. HTTP 502) instead of a
    playlist. Returning that to the player yields a silent black screen, so we
    raise ScraperNoStreamError to let the caller fall back to another source."""
    try:
        resp = session.get(master_url, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNoStreamError(source, f"Master playlist request failed: {e}")
    if resp.status_code != 200 or not resp.text.lstrip().startswith("#EXTM3U"):
        raise ScraperNoStreamError(source, f"Master playlist unavailable (status {resp.status_code}).")
    return resp


_EN_SUB_LANGS = ("eng", "en", "english")


def _vixsrc_english_sub_url(master_text):
    """URI of the English embedded subtitle playlist, or None.

    Prefers a plain dialogue track over a "[CC]" one when both exist."""
    eng = []
    for line in re.findall(r"#EXT-X-MEDIA:TYPE=SUBTITLES[^\n]*", master_text):
        lang = re.search(r'LANGUAGE="([^"]+)"', line)
        if not lang or lang.group(1).lower() not in _EN_SUB_LANGS:
            continue
        uri = re.search(r'URI="([^"]+)"', line)
        if uri:
            eng.append((uri.group(1), "cc" in line.lower()))
    if not eng:
        return None
    non_cc = [u for u, is_cc in eng if not is_cc]
    return (non_cc or [u for u, _ in eng])[0]


def _vixsrc_sub_vtt_url(session, sub_playlist_url):
    """vixsrc serves each subtitle track as an HLS playlist wrapping a single
    giant WebVTT segment; resolve it to the segment URL for direct download."""
    try:
        pl = session.get(sub_playlist_url, timeout=TIMEOUT).text
    except requests.exceptions.RequestException:
        return None
    seg = re.search(r"https?://\S+", pl)
    if not seg:
        return None
    return seg.group(0).rstrip()


def _vixsrc_audio_ok(master_text):
    """vixsrc (an Italian site) serves Italian-only renditions for titles it
    lacks English tracks for; no player flag can fix that, so such streams
    are rejected at resolve time.

    When the master declares an audio group, English audio must exist and no
    non-English track may be the default (mpv-android follows DEFAULT flags,
    desktop mpv is told --alang=eng). When audio is muxed into the video
    renditions (no audio group) the language is unknowable, so English
    subtitle tracks stand in as proof of an English rendition."""
    audio_lines = re.findall(r"#EXT-X-MEDIA:TYPE=AUDIO[^\n]*", master_text)
    if not audio_lines:
        return _vixsrc_english_sub_url(master_text) is not None
    langs = []
    defaults = []
    for line in audio_lines:
        lang = re.search(r'LANGUAGE="([^"]+)"', line)
        if lang:
            langs.append(lang.group(1).lower())
            if "DEFAULT=YES" in line:
                defaults.append(lang.group(1).lower())
    if not any(lang in _EN_SUB_LANGS for lang in langs):
        return False
    if defaults and any(lang not in _EN_SUB_LANGS for lang in defaults):
        return False
    return True


class WebStreamScraper(BaseScraper):
    name = "webstream"
    description = "HTTP streams from vixsrc.to and vidlink.pro (no browser needed)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        media_type = episode_info.get("media_type", "tv")
        tmdb_id = episode_info.get("tv_id") or episode_info.get("tmdb_id") or episode_info.get("movie_id")
        show = episode_info.get("show", "?")
        season = episode_info.get("season", 1)
        episode = episode_info.get("episode", 1)
        quality = episode_info.get("quality", "")
        # vixsrc first (sequential HLS that yt-dlp handles reliably); vidlink is the
        # fallback. vidlink's .mp4 CDN (bcdn/stormvv) rate-limits aggressively (HTTP
        # 429), so it is not preferred for downloads.

        if not tmdb_id:
            raise ScraperParseError(self.name, "Missing tmdb_id/movie_id/tv_id in episode_info")

        deadline = _time.time() + 30

        if media_type == "movie":
            vixsrc_ref = f"https://vixsrc.to/embed/movie/{tmdb_id}"
            vixsrc_url = None
            sub_url = None
            vidlink_url = None

            if _time.time() < deadline:
                try:
                    res = _try_vixsrc_movie(tmdb_id, quality)
                    if res:
                        vixsrc_url, sub_url = res
                except (ScraperNetworkError, ScraperNoStreamError):
                    pass

            if not vixsrc_url and _time.time() < deadline:
                try:
                    vidlink_url = _try_vidlink_movie(tmdb_id, quality)
                except (ScraperNetworkError, ScraperNoStreamError):
                    pass

            if vixsrc_url:
                label = quality.upper() if quality else "Auto"
                # vixsrc's own English WebVTT (same cut, verified English) is
                # the only subtitle source we trust; when it has none, play
                # with embedded tracks disabled rather than risk a non-English
                # or mis-timed track.
                return ScraperResult(
                    title=f"{show} ({label})",
                    m3u8_url=vixsrc_url,
                    referer=vixsrc_ref,
                    user_agent=UA,
                    subtitle_url=sub_url,
                    hide_subs=sub_url is None,
                )

            if vidlink_url:
                label = quality.upper() if quality else "Auto"
                return ScraperResult(
                    title=f"{show} ({label})",
                    m3u8_url=vidlink_url,
                    referer="https://vidlink.pro/",
                    user_agent=UA,
                )

            raise ScraperNoStreamError(self.name, f"No HTTP stream found for {show}")

        # TV
        vixsrc_ref = f"https://vixsrc.to/embed/tv/{tmdb_id}/{season}/{episode}"
        vixsrc_url = None
        sub_url = None
        vidlink_url = None

        if _time.time() < deadline:
            try:
                res = _try_vixsrc(tmdb_id, season, episode, quality)
                if res:
                    vixsrc_url, sub_url = res
            except (ScraperNetworkError, ScraperNoStreamError):
                pass

        if not vixsrc_url and _time.time() < deadline:
            try:
                vidlink_url = _try_vidlink(tmdb_id, season, episode, quality)
            except (ScraperNetworkError, ScraperNoStreamError):
                pass

        if vixsrc_url:
            label = quality.upper() if quality else "Auto"
            return ScraperResult(
                title=f"{show} S{season:02d}E{episode:02d} ({label})",
                m3u8_url=vixsrc_url,
                referer=vixsrc_ref,
                user_agent=UA,
                subtitle_url=sub_url,
                hide_subs=sub_url is None,
            )

        if vidlink_url:
            label = quality.upper() if quality else "Auto"
            return ScraperResult(
                title=f"{show} S{season:02d}E{episode:02d} ({label})",
                m3u8_url=vidlink_url,
                referer="https://vidlink.pro/",
                user_agent=UA,
            )

        raise ScraperNoStreamError(self.name, f"No HTTP stream found for {show}")


_QUALITY_RENDITIONS = {"480p": "480p", "720p": "720p", "1080p": "1080p", "best": "", "worst": "worst"}


def _try_vixsrc(tmdb_id, season, episode, quality="") -> tuple[str, str | None] | None:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    api_url = f"https://vixsrc.to/api/tv/{tmdb_id}/{season}/{episode}?lang=en"
    try:
        embed_resp = session.get(
            api_url,
            timeout=TIMEOUT,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": "https://vixsrc.to",
            },
        )
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vixsrc", f"API request failed: {e}")
    if embed_resp.status_code != 200:
        raise ScraperNetworkError("vixsrc", f"API returned {embed_resp.status_code}")
    embed_src = embed_resp.json().get("src")
    if not embed_src:
        raise ScraperNetworkError("vixsrc", "No src in API response")

    full_embed = "https://vixsrc.to" + embed_src
    sep = "&" if "?" in full_embed else "?"
    full_embed += f"{sep}lang=en"
    try:
        html = session.get(
            full_embed,
            timeout=TIMEOUT,
            headers={
                "Accept": "text/html,application/xhtml+xml,*/*",
            },
        ).text
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vixsrc", f"Embed page request failed: {e}")

    token = re.search(r'token["\']\s*:\s*["\']([^"\']+)', html)
    expires = re.search(r'expires["\']\s*:\s*["\']([^"\']+)', html)
    playlist = re.search(r'url\s*:\s*["\']([^"\']+)', html)
    if not (token and expires and playlist):
        raise ScraperNetworkError("vixsrc", "Could not extract token/playlist from embed page")

    sep = "&" if "?" in playlist.group(1) else "?"
    master_url = f"{playlist.group(1)}{sep}token={token.group(1)}&expires={expires.group(1)}&h=1&lang=en"

    master_resp = _verify_playlist(session, master_url, "vixsrc")
    if not _vixsrc_audio_ok(master_resp.text):
        raise ScraperNoStreamError("vixsrc", "Only non-English audio is available for this title on vixsrc")
    eng_sub_playlist = _vixsrc_english_sub_url(master_resp.text)
    sub_url = _vixsrc_sub_vtt_url(session, eng_sub_playlist) if eng_sub_playlist else None

    if not quality:
        return (master_url, sub_url)

    # Parse master playlist and filter by quality
    variants = re.findall(
        r"#EXT-X-STREAM-INF:.*?RESOLUTION=\d+x(\d+).*?\n(https?://\S+)",
        master_resp.text,
    )
    if not variants:
        return (master_url, sub_url)

    target = quality.replace("p", "")
    if quality == "best":
        match = max(variants, key=lambda v: int(v[0]))
    elif quality == "worst":
        match = min(variants, key=lambda v: int(v[0]))
    else:
        matches = [v for v in variants if v[0] == target]
        match = matches[0] if matches else max(variants, key=lambda v: int(v[0]))

    return (match[1], sub_url)


def _vidlink_dash_url(data):
    """vidlink's direct .mp4 qualities are frequently served truncated/broken
    by its CDN, but the DASH manifest under stream.alternates.dash.playlist is
    a full, playable stream that mpv opens natively. Prefer it whenever present."""
    dash = data.get("stream", {}).get("alternates", {}).get("dash", {})
    playlist = dash.get("playlist") or ""
    if ".mpd" in playlist.lower():
        return playlist
    return None


def _vidlink_quality_url(data, quality=""):
    """vidlink returns direct mp4 URLs per resolution under stream.qualities."""
    qualities = data.get("stream", {}).get("qualities", {})
    if not qualities:
        raise ScraperNetworkError("vidlink", "No qualities in stream response")
    if quality and quality not in ("best", "worst"):
        target = quality.replace("p", "")
        if target in qualities:
            return qualities[target]["url"]
    if quality == "worst":
        res = min(qualities, key=lambda r: int(r))
    else:
        res = max(qualities, key=lambda r: int(r))
    return qualities[res]["url"]


def _try_vidlink(tmdb_id, season, episode, quality="") -> str | None:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    encoded = _encrypt_vidlink_id(tmdb_id, session)

    stream_url = f"https://vidlink.pro/api/b/tv/{encoded}/{season}/{episode}?multiLang=0&audio=eng&subLang=eng"
    stream_resp = session.get(
        stream_url,
        timeout=TIMEOUT,
        headers={
            "Referer": "https://vidlink.pro/",
        },
    )
    if stream_resp.status_code != 200:
        raise ScraperNetworkError("vidlink", f"Stream API returned {stream_resp.status_code}")

    try:
        data = stream_resp.json()
    except ValueError:
        raise ScraperNetworkError("vidlink", "Non-JSON response from stream API")

    if not isinstance(data, dict) or not data.get("stream"):
        raise ScraperNetworkError("vidlink", "No stream in response")

    return _vidlink_dash_url(data) or _vidlink_quality_url(data, quality)


def _try_vixsrc_movie(tmdb_id, quality="") -> tuple[str, str | None] | None:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    api_url = f"https://vixsrc.to/api/movie/{tmdb_id}?lang=en"
    try:
        embed_resp = session.get(
            api_url,
            timeout=TIMEOUT,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": "https://vixsrc.to",
            },
        )
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vixsrc", f"API request failed: {e}")
    if embed_resp.status_code != 200:
        raise ScraperNetworkError("vixsrc", f"API returned {embed_resp.status_code}")
    embed_src = embed_resp.json().get("src")
    if not embed_src:
        raise ScraperNetworkError("vixsrc", "No src in API response")

    full_embed = "https://vixsrc.to" + embed_src
    sep = "&" if "?" in full_embed else "?"
    full_embed += f"{sep}lang=en"
    try:
        html = session.get(
            full_embed,
            timeout=TIMEOUT,
            headers={
                "Accept": "text/html,application/xhtml+xml,*/*",
            },
        ).text
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("vixsrc", f"Embed page request failed: {e}")

    token = re.search(r'token["\']\s*:\s*["\']([^"\']+)', html)
    expires = re.search(r'expires["\']\s*:\s*["\']([^"\']+)', html)
    playlist = re.search(r'url\s*:\s*["\']([^"\']+)', html)
    if not (token and expires and playlist):
        raise ScraperNetworkError("vixsrc", "Could not extract token/playlist from embed page")

    sep = "&" if "?" in playlist.group(1) else "?"
    master_url = f"{playlist.group(1)}{sep}token={token.group(1)}&expires={expires.group(1)}&h=1&lang=en"

    master_resp = _verify_playlist(session, master_url, "vixsrc")
    if not _vixsrc_audio_ok(master_resp.text):
        raise ScraperNoStreamError("vixsrc", "Only non-English audio is available for this title on vixsrc")
    eng_sub_playlist = _vixsrc_english_sub_url(master_resp.text)
    sub_url = _vixsrc_sub_vtt_url(session, eng_sub_playlist) if eng_sub_playlist else None

    if not quality:
        return (master_url, sub_url)

    variants = re.findall(
        r"#EXT-X-STREAM-INF:.*?RESOLUTION=\d+x(\d+).*?\n(https?://\S+)",
        master_resp.text,
    )
    if not variants:
        return (master_url, sub_url)

    target = quality.replace("p", "")
    if quality == "best":
        match = max(variants, key=lambda v: int(v[0]))
    elif quality == "worst":
        match = min(variants, key=lambda v: int(v[0]))
    else:
        matches = [v for v in variants if v[0] == target]
        match = matches[0] if matches else max(variants, key=lambda v: int(v[0]))

    return (match[1], sub_url)


def _encrypt_vidlink_id(tmdb_id, session):
    """Mint a vidlink token locally; fall back to enc-dec.app if that fails."""
    try:
        return encrypt_media_id(tmdb_id)
    except Exception:
        pass
    enc = session.get(
        f"https://enc-dec.app/api/enc-vidlink?text={tmdb_id}",
        timeout=TIMEOUT,
    )
    if enc.status_code != 200:
        raise ScraperNetworkError("vidlink", f"Encryption API returned {enc.status_code}")
    try:
        encoded = enc.json().get("result")
    except ValueError:
        raise ScraperNetworkError("vidlink", "Non-JSON response from encryption API")
    if not encoded:
        raise ScraperNetworkError("vidlink", "No encrypted ID from API")
    return encoded


def _try_vidlink_movie(tmdb_id, quality="") -> str | None:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    encoded = _encrypt_vidlink_id(tmdb_id, session)

    stream_url = f"https://vidlink.pro/api/b/movie/{encoded}?multiLang=0&audio=eng&subLang=eng"
    stream_resp = session.get(
        stream_url,
        timeout=TIMEOUT,
        headers={
            "Referer": "https://vidlink.pro/",
        },
    )
    if stream_resp.status_code != 200:
        raise ScraperNetworkError("vidlink", f"Stream API returned {stream_resp.status_code}")

    try:
        data = stream_resp.json()
    except ValueError:
        raise ScraperNetworkError("vidlink", "Non-JSON response from stream API")

    if not isinstance(data, dict) or not data.get("stream"):
        raise ScraperNetworkError("vidlink", "No stream in response")

    return _vidlink_dash_url(data) or _vidlink_quality_url(data, quality)
