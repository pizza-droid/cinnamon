# AllAnime — https://www.allanime.to (API: allanime.day)
import re

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult

TIMEOUT = 20

_API_BASE = "https://api.allanime.day"
_API_MIRRORS = [
    "https://api.allanime.day",
    "https://api.mkissa.net",
]
_REFERER = "https://www.allanime.to"

_EPISODE_GQL = (
    "query($showId: String!, $translationType: VaildTranslationTypeEnumType!, $episodeString: String!) "
    "{ episode(showId: $showId, translationType: $translationType, episodeString: $episodeString) "
    "{ episodeString sourceUrls } }"
)

# Hex-XOR decode for obfuscated provider paths (media-cli approach)
_XOR_KEY = 0x38


def _decode_source_url(encoded):
    """Decode an obfuscated provider URL (hex-XOR with 0x38)."""
    if not encoded.startswith("--"):
        return encoded
    hex_str = encoded[2:]
    decoded = []
    for i in range(0, len(hex_str) - 1, 2):
        byte = int(hex_str[i : i + 2], 16) ^ _XOR_KEY
        decoded.append(chr(byte))
    path = "".join(decoded)
    return path.replace("/clock", "/clock.json")


def _pick_source(sources, quality=""):
    """Pick best source from AllAnime's sourceUrls list."""
    if not sources:
        return None
    # Prioritize known good providers
    preferred = ("Ak", "S-mp4", "Luf-Mp4", "Yt-mp4")
    ranked = []
    for pref in preferred:
        for s in sources:
            name = s.get("sourceName", "")
            if name == pref:
                ranked.append(s)
    for s in sources:
        if s not in ranked:
            ranked.append(s)
    return ranked[0] if ranked else None


class AllAnimeScraper(BaseScraper):
    name = "allanime"
    description = "Anime streams from AllAnime (large library, sub & dub)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        show_name = episode_info.get("show", "")
        show_id = episode_info.get("allanime_id")
        episode = int(float(episode_info.get("episode", 1)))
        translation = episode_info.get("translation", "sub")

        if not show_name and not show_id:
            raise ScraperParseError(self.name, "Missing show name or allanime_id")

        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": UA,
                "Referer": _REFERER,
                "Origin": _REFERER,
                "Content-Type": "application/json",
            }
        )

        if not show_id:
            show_id = self._find_show(session, show_name)
            if not show_id:
                raise ScraperNoStreamError(self.name, f'No AllAnime match for "{show_name}"')

        # Resolve episode sources
        trans_type = translation if translation in ("sub", "dub") else "sub"
        last_error = None
        for base in _API_MIRRORS:
            try:
                sources, referer = self._get_sources(session, base, show_id, episode, trans_type)
                if sources:
                    return self._pick_and_build(sources, referer, show_name, episode, translation, quality="")
            except (ScraperNetworkError, ScraperNoStreamError) as e:
                last_error = e
                continue

        if last_error:
            raise last_error
        raise ScraperNoStreamError(self.name, f"No stream found for {show_name} E{episode}")

    def _find_show(self, session, name):
        """Search AllAnime for a show and return its _id."""
        query = (
            "query($search:SearchInput $limit:Int $page:Int "
            "$translationType:VaildTranslationTypeEnumType $countryOrigin:VaildCountryOriginEnumType) "
            "{ shows(search:$search limit:$limit page:$page translationType:$translationType "
            "countryOrigin:$countryOrigin) { edges { _id name englishName } } }"
        )
        variables = {
            "search": {"allowAdult": False, "allowUnknown": False, "query": name},
            "limit": 10,
            "page": 1,
            "translationType": "sub",
            "countryOrigin": "ALL",
        }

        for base in _API_MIRRORS:
            try:
                resp = session.post(
                    base,
                    json={"query": query, "variables": variables},
                    timeout=TIMEOUT,
                )
            except requests.exceptions.RequestException:
                continue
            if resp.status_code != 200:
                continue
            try:
                data = resp.json()
            except ValueError:
                continue
            edges = data.get("data", {}).get("shows", {}).get("edges", [])
            if not edges:
                continue

            q_lower = name.lower().strip()
            for edge in edges:
                en = (edge.get("englishName") or "").lower().strip()
                nm = (edge.get("name") or "").lower().strip()
                if q_lower == en or q_lower == nm:
                    return edge["_id"]
            return edges[0]["_id"]

        return None

    def _get_sources(self, session, base, show_id, episode, trans_type):
        """Fetch source URLs for an episode via the fallback GraphQL query."""
        variables = {
            "showId": show_id,
            "translationType": trans_type,
            "episodeString": str(episode),
        }
        resp = session.post(
            base,
            json={"query": _EPISODE_GQL, "variables": variables},
            timeout=TIMEOUT + 10,
        )
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"API returned {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            raise ScraperNetworkError(self.name, "Non-JSON response")

        episode_data = data.get("data", {}).get("episode", {})
        source_urls = episode_data.get("sourceUrls") or []
        if not source_urls:
            raise ScraperNoStreamError(self.name, "No source URLs returned")

        return source_urls, base

    def _pick_and_build(self, sources, referer_base, show_name, episode, translation, quality=""):
        """Pick a source, resolve its stream URL, and return a ScraperResult."""
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": UA,
                "Referer": _REFERER,
                "Origin": _REFERER,
            }
        )

        source = _pick_source(sources)
        if not source:
            raise ScraperNoStreamError(self.name, "No usable source")

        raw_url = source.get("sourceUrl", "")

        if raw_url.startswith("--"):
            decoded = _decode_source_url(raw_url)
            if not decoded.startswith("http"):
                url = referer_base.rstrip("/") + decoded
            else:
                url = decoded
        elif raw_url.startswith("http"):
            url = raw_url
        else:
            url = referer_base.rstrip("/") + raw_url

        try:
            resp = session.get(url, timeout=TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Source fetch failed: {e}")

        if resp.status_code != 200:
            raise ScraperNoStreamError(self.name, f"Source returned {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            # Might be a direct URL or HTML page
            if "m3u8" in resp.text:
                m3u8_match = re.search(r'https?://[^\s"\']+\.m3u8[^\s"\']*', resp.text)
                if m3u8_match:
                    return self._build_result(
                        m3u8_match.group(0), referer_base, show_name, episode, translation, quality
                    )
            raise ScraperNoStreamError(self.name, "Could not parse source response")

        result_data = data.get("result") or data
        links = result_data.get("links") or []
        if not links:
            raise ScraperNoStreamError(self.name, "No stream links in response")

        link = links[0]
        stream_url = link.get("link", "")
        if not stream_url:
            raise ScraperNoStreamError(self.name, "Empty stream URL")

        stream_referer = result_data.get("headers", {}).get("Referer") or referer_base
        return self._build_result(
            stream_url, stream_referer, show_name, episode, translation, quality, link.get("resolutionStr")
        )

    def _build_result(self, m3u8_url, referer, show_name, episode, translation, quality="", res_label=""):
        label = quality.upper() if quality else (res_label.upper() if res_label else "Auto")
        tt = "Dub" if translation == "dub" else "Sub"
        return ScraperResult(
            title=f"{show_name} E{episode:02d} ({tt} {label})",
            m3u8_url=m3u8_url,
            referer=referer,
            user_agent=UA,
        )
