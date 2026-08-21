import json
import re
import uuid

import requests

from ..errors import (
    ScraperNetworkError,
    ScraperNoStreamError,
    ScraperParseError,
)
from ..player import DEFAULT_UA as UA
from .audio import _hls_audio_languages, _mpd_languages
from .base import BaseScraper, ScraperResult

TIMEOUT = 20
MAX_SOURCES = 5

_EN_LANGS = {"en", "eng", "english"}


def _ndjson_objects(text):
    """Parse a (possibly NDJSON / keepalive) response into JSON objects."""
    objects = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line == ":" or line == ":":
            continue
        try:
            objects.append(json.loads(line))
        except ValueError:
            continue
    return objects


def _pick_source(sources, quality=""):
    """Choose a source, honoring a quality hint and the source language.

    nova's API labels sources by language (English/Hindi/French/...), but
    the streams themselves are often muxed TS with no in-band language tags,
    so the English-audio probe cannot tell them apart (an English-print mux
    can still carry Italian audio). Prefer sources the API labels English,
    then unlabeled ones; never prefer an explicitly non-English source when
    an unlabeled one exists."""
    hls = [s for s in sources if s.get("type") == "hls"] or sources
    if not hls:
        return None

    def _lang(s):
        return (s.get("language") or "").strip().lower()

    def _res(s):
        m = re.search(r"(\d+)", str(s.get("quality", "")))
        return int(m.group(1)) if m else 0

    def _pick(cands):
        if quality and quality not in ("best", "worst"):
            target = quality.replace("p", "")
            for s in cands:
                q = str(s.get("quality", "")).lower()
                if target in q and "hevc" not in q:
                    return s
        if quality == "best":
            return max(cands, key=_res)
        if quality == "worst":
            return min(cands, key=_res)
        return cands[0]

    english = [s for s in hls if _lang(s) in _EN_LANGS]
    if english:
        return _pick(english)
    neutral = [s for s in hls if not _lang(s)]
    if neutral:
        return _pick(neutral)
    return _pick(hls)


def _verify_playlist(session, master_url, source, headers=None):
    try:
        resp = session.get(master_url, timeout=TIMEOUT, headers=headers)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError(source, f"Master playlist request failed: {e}")
    if resp.status_code != 200 or not resp.text.lstrip().startswith("#EXTM3U"):
        raise ScraperNetworkError(source, f"Master playlist unavailable (status {resp.status_code}).")
    return True


def _declares_english(session, master_url):
    """True when the master playlist itself declares English audio.

    nova's per-source language labels are unreliable (the same file comes
    back labeled English, Hindi, or nothing depending on the snapshot), and
    the streams carry no in-band audio language tags (muxed TS without
    descriptors, fMP4 with und). The one trustworthy signal left is an
    English audio-group declaration in the master playlist itself."""
    try:
        resp = session.get(master_url, timeout=TIMEOUT)
    except requests.exceptions.RequestException:
        return False
    if resp.status_code != 200:
        return False
    text = resp.text
    if "<MPD" in text[:400]:
        langs = _mpd_languages(text)
    elif text.lstrip().startswith("#EXTM3U"):
        langs = _hls_audio_languages(text)
    else:
        return False
    return bool(langs) and bool(langs & _EN_LANGS)


class NovaScraper(BaseScraper):
    name = "nova"
    description = "HTTP streams from novahd.cc (direct CDN HLS, no browser needed)"
    base = "https://novahd.cc"

    def search(self, query):
        session = requests.Session()
        session.headers.update({"User-Agent": UA, "x-nova-visitor": str(uuid.uuid4())})
        try:
            resp = session.get(
                f"{self.base}/api/search",
                params={"search": query, "page": 1},
                timeout=TIMEOUT,
            )
        except requests.exceptions.RequestException:
            return []
        if resp.status_code != 200:
            return []
        try:
            data = resp.json()
        except ValueError:
            return []
        out = []
        for item in data.get("results", []) or []:
            out.append(
                {
                    "title": item.get("title"),
                    "id": item.get("tmdbId"),
                    "media_type": "tv" if item.get("type") == "show" else item.get("type"),
                }
            )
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
        session.headers.update({"User-Agent": UA, "x-nova-visitor": str(uuid.uuid4())})

        try:
            cfg = session.get(f"{self.base}/api/config", timeout=TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Config request failed: {e}")
        if cfg.status_code == 200:
            try:
                if cfg.json().get("security", {}).get("attestRequired"):
                    raise ScraperNoStreamError(self.name, "Nova requires a turnstile attestation right now")
            except ValueError:
                pass

        params = {"type": "movie", "tmdbId": tmdb_id}
        if media_type == "tv":
            params = {"type": "show", "tmdbId": tmdb_id, "season": season, "episode": episode}
        elif media_type == "movie":
            pass
        else:
            raise ScraperParseError(self.name, f"Unsupported media_type: {media_type}")

        try:
            resp = session.get(
                f"{self.base}/api/sources",
                params=params,
                timeout=TIMEOUT + 15,
                headers={"Accept": "application/x-ndjson"},
            )
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Sources request failed: {e}")

        if resp.status_code == 410:
            raise ScraperNoStreamError(self.name, "Nova: this title has been removed")
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"Sources API returned {resp.status_code}")

        text = resp.text
        if text.lstrip().startswith("{"):
            try:
                err = resp.json().get("error")
            except ValueError:
                err = None
            if err:
                raise ScraperNoStreamError(self.name, f"Nova error: {err}")

        sources = []
        subtitles = []
        for obj in _ndjson_objects(text):
            sources.extend(obj.get("sources", []) or [])
            subtitles.extend(obj.get("subtitles", []) or [])

        source = _pick_source(sources, quality)
        if source and not _declares_english(session, source.get("url")):
            for cand in sources:
                if cand is source or cand.get("type") != "hls":
                    continue
                if _declares_english(session, cand.get("url")):
                    source = cand
                    break
        if not source:
            raise ScraperNoStreamError(self.name, "No sources returned")

        url = source.get("url")
        try:
            _verify_playlist(session, url, self.name)
        except ScraperNetworkError as e:
            raise ScraperNoStreamError(self.name, str(e))

        sub_url = _english_subtitle(subtitles)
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


def _english_subtitle(subtitles):
    def _u(sub):
        return sub.get("url") or sub.get("file")

    eng = None
    for sub in subtitles or []:
        lang = (sub.get("language") or sub.get("lang") or sub.get("label") or "").strip().lower()
        if lang in ("en", "eng", "english"):
            return _u(sub)
        if not eng and _u(sub):
            eng = sub
    return _u(eng) if eng else None
