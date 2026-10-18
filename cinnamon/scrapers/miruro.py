# Miruro — https://www.miruro.bz
import base64
import gzip
import json

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult

TIMEOUT = 20

_API_BASE = "https://miruro2-kappa.vercel.app"
_ORIGIN = "https://www.miruro.bz"
_OBFUSCATION_KEY = b"71951034f8fbcf53d89db52ceb3dc22c"


def _obfuscate_payload(data_dict):
    """XOR-encrypt a JSON payload for Miruro's pipe API."""
    raw = json.dumps(data_dict, separators=(",", ":")).encode()
    key_bytes = _OBFUSCATION_KEY
    encrypted = bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(raw))
    return base64.urlsafe_b64encode(encrypted).decode().rstrip("=")


def _deobfuscate_response(data_bytes):
    """XOR-decrypt Miruro's pipe API response."""
    # Re-pad base64
    padded = data_bytes + b"=" * (4 - len(data_bytes) % 4) if len(data_bytes) % 4 else data_bytes
    decoded = base64.urlsafe_b64decode(padded)
    key_bytes = _OBFUSCATION_KEY
    decrypted = bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(decoded))
    # Check for gzip magic
    if len(decrypted) >= 2 and decrypted[0] == 0x1F and decrypted[1] == 0x8B:
        decrypted = gzip.decompress(decrypted)
    return decrypted.decode("utf-8", "replace")


class MiruroScraper(BaseScraper):
    name = "miruro"
    description = "Anime streams from Miruro (large library, sub & dub)"

    def search(self, query):
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": UA,
                "Referer": _ORIGIN,
                "Origin": _ORIGIN,
            }
        )
        try:
            resp = session.get(f"{_API_BASE}/search", params={"q": query}, timeout=TIMEOUT)
        except requests.exceptions.RequestException:
            return []
        if resp.status_code != 200:
            return []
        try:
            data = resp.json()
        except ValueError:
            return []
        results = []
        for item in data.get("results", []) or []:
            results.append(
                {
                    "title": item.get("name") or item.get("englishName", "?"),
                    "id": item.get("id"),
                    "media_type": "anime",
                    "miruro_id": item.get("id"),
                }
            )
        return results

    def resolve(self, episode_info):
        show_name = episode_info.get("show", "")
        episode = int(float(episode_info.get("episode", 1)))
        translation = episode_info.get("translation", "sub")
        anilist_id = episode_info.get("anilist_id") or episode_info.get("miruro_id")

        if not anilist_id:
            raise ScraperParseError(self.name, "Missing anilist_id/miruro_id in episode_info")

        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": UA,
                "Referer": _ORIGIN,
                "Origin": _ORIGIN,
            }
        )

        # Get episode list to find the episode_id
        episodes = self._get_episodes(session, anilist_id)
        if not episodes:
            raise ScraperNoStreamError(self.name, f"No episodes found for {show_name}")

        category = translation if translation in ("sub", "dub") else "sub"
        ep_data = None
        for ep in episodes:
            ep_num = ep.get("number")
            if ep_num is not None and float(ep_num) == float(episode):
                if ep.get("category") == category:
                    ep_data = ep
                    break
        if not ep_data:
            # Fallback: match any category
            for ep in episodes:
                ep_num = ep.get("number")
                if ep_num is not None and float(ep_num) == float(episode):
                    ep_data = ep
                    category = ep.get("category", "sub")
                    break
        if not ep_data:
            raise ScraperNoStreamError(self.name, f"Episode {episode} not found")

        episode_id = ep_data.get("id")
        if not episode_id:
            raise ScraperNoStreamError(self.name, "Episode has no ID")

        # Resolve stream via pipe API
        streams = self._get_streams(session, episode_id, category)

        stream_url = None
        for s in streams:
            url = s.get("url", "")
            if url and url.startswith("http"):
                stream_url = url
                break
        if not stream_url:
            raise ScraperNoStreamError(self.name, "No valid stream URL")

        subtitle_url = None
        subtitles = ep_data.get("subtitles") or []
        for sub in subtitles:
            lang = (sub.get("language") or sub.get("lang") or "").lower()
            if lang in ("en", "eng", "english"):
                subtitle_url = sub.get("file") or sub.get("url")
                break

        referer = streams[0].get("referer") or _ORIGIN
        tt = "Dub" if category == "dub" else "Sub"
        return ScraperResult(
            title=f"{show_name} E{episode:02d} ({tt})",
            m3u8_url=stream_url,
            referer=referer,
            user_agent=UA,
            subtitle_url=subtitle_url,
        )

    def _get_episodes(self, session, anilist_id):
        """Fetch episode list from Miruro."""
        try:
            resp = session.get(
                f"{_API_BASE}/episodes/{anilist_id}",
                timeout=TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Episodes request failed: {e}")
        if resp.status_code != 200:
            raise ScraperNetworkError(self.name, f"Episodes returned {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise ScraperParseError(self.name, "Non-JSON episodes response")

    def _get_streams(self, session, episode_id, category):
        """Resolve stream URLs via Miruro's obfuscated pipe API."""
        payload = _obfuscate_payload({"episodeId": episode_id, "category": category})

        headers = {
            "x-obfuscated": "2",
            "User-Agent": UA,
            "Referer": _ORIGIN,
            "Origin": _ORIGIN,
        }

        try:
            resp = session.get(
                f"{_ORIGIN}/api/secure/pipe",
                params={"e": payload},
                headers=headers,
                timeout=TIMEOUT + 10,
            )
        except requests.exceptions.RequestException as e:
            raise ScraperNetworkError(self.name, f"Stream resolution failed: {e}")

        if resp.status_code != 200:
            raise ScraperNoStreamError(self.name, f"Pipe API returned {resp.status_code}")

        try:
            body = resp.json()
        except ValueError:
            # Try deobfuscation
            try:
                decrypted = _deobfuscate_response(resp.content)
                body = json.loads(decrypted)
            except Exception:
                raise ScraperNoStreamError(self.name, "Could not decode stream response")

        streams = body.get("streams") or body.get("sources") or []
        if not streams:
            raise ScraperNoStreamError(self.name, "No streams in response")

        return streams
