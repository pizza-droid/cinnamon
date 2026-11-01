"""HiAnime — https://hianime.at (sub & dub, ZokoAnime/MegaPlay embeds).

The site is a Laravel frontend with plain HTML search results and small JSON
endpoints:

  search      GET /search?keyword={q}
  episodes    GET /api/theme/episode/list/{animeId}
  servers     GET /api/theme/episode/servers?episodeId={episodeId}

Episode servers carry base64 embed URLs.  ZokoAnime embeds a direct HLS URL in
a base64/XOR payload and is preferred; MegaPlay embeds expose their source
through ``/stream/getSources`` (AES-wrapped).  Both are handled by
``scrapers/_embed.py``.
"""

import base64
import html as _html
import re
from urllib.parse import quote

import requests

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from ._embed import resolve_embed
from .base import BaseScraper, ScraperResult

BASE = "https://hianime.at"
TIMEOUT = 20

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


def _new_session(ua=None):
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": ua or _BROWSER_UA,
            "Accept": "application/json, text/html, */*",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def _get(session, url, referer=None, xhr=False):
    headers = {}
    if referer:
        headers["Referer"] = referer
    if xhr:
        headers["X-Requested-With"] = "XMLHttpRequest"
    try:
        return session.get(url, headers=headers, timeout=TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise ScraperNetworkError("hianime", f"Could not reach {url}: {e}")


def _json(session, url, referer=None):
    resp = _get(session, url, referer=referer, xhr=True)
    try:
        return resp.json()
    except ValueError:
        raise ScraperParseError("hianime", f"Non-JSON response from {url}")


def _clean_title(text):
    return _html.unescape(re.sub(r"\s+", " ", text or "")).strip()


def _normalize_name(text):
    text = _clean_title(text).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _simplify_query(text):
    return re.sub(r"[!?.,;:()\[\]{}@#$%^&*+=~`<>|/\\]", "", text).strip()


def _parse_search_html(page):
    """[{id, slug, title}] from a HiAnime search results page."""
    results = []
    seen = set()
    for match in re.finditer(r'<h3 class="film-name">\s*<a\b([^>]*)>(.*?)</a>', page, re.S):
        attrs, inner = match.group(1), match.group(2)
        href = re.search(r'href="([^"]+)"', attrs)
        if not href:
            continue
        slug_match = re.search(r"/([a-z0-9-]+)-(\d+)(?:[/?]|$)", href.group(1))
        if not slug_match:
            continue
        anime_id = int(slug_match.group(2))
        if anime_id in seen:
            continue
        title = re.search(r'title="([^"]*)"', attrs)
        title = _clean_title(title.group(1) if title else re.sub(r"<[^>]+>", "", inner))
        if not title:
            continue
        seen.add(anime_id)
        results.append({"id": anime_id, "slug": slug_match.group(1), "title": title})
    return results


def _hianime_search(session, query):
    resp = _get(session, f"{BASE}/search?keyword={quote(query)}", referer=BASE + "/")
    if resp.status_code != 200:
        raise ScraperNetworkError("hianime", f"Search returned HTTP {resp.status_code}")
    return _parse_search_html(resp.text)


def _rank_results(results, name):
    q = _normalize_name(name)
    q_compact = q.replace(" ", "")
    q_words = frozenset(w for w in q.split() if len(w) > 1)

    ranked = []
    for result in results:
        rn = _normalize_name(result["title"])
        r_compact = rn.replace(" ", "")
        if q == rn:
            score = 0
        elif result["slug"].replace("-", "") == q_compact:
            score = 1
        elif q_compact and (q_compact in r_compact or r_compact in q_compact):
            score = 2
        elif len(q_words) >= 2:
            shared = q_words & frozenset(rn.split())
            if len(shared) < max(len(q_words) // 2, 2):
                continue
            score = 2 + len(q_words) - len(shared)
        else:
            continue
        ranked.append((score, len(rn), result))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked]


def _episode_list(session, anime_id):
    """[(episode_id, number)] for an anime, in episode order."""
    data = _json(session, f"{BASE}/api/theme/episode/list/{anime_id}", referer=f"{BASE}/")
    html = data.get("html") or ""
    episodes = []
    seen = set()
    for match in re.finditer(r"<a\b([^>]*\bep-item\b[^>]*)>", html, re.S):
        attrs = match.group(1)
        ep_id = re.search(r'data-id="(\d+)"', attrs)
        number = re.search(r'data-number="([^"]+)"', attrs)
        if not ep_id or not number:
            continue
        try:
            num = float(number.group(1))
        except ValueError:
            continue
        if ep_id.group(1) in seen:
            continue
        seen.add(ep_id.group(1))
        episodes.append((ep_id.group(1), num))
    episodes.sort(key=lambda item: item[1])
    return episodes


def _servers(session, episode_id):
    """[{type, name, embed_url}] for one episode."""
    data = _json(
        session,
        f"{BASE}/api/theme/episode/servers?episodeId={episode_id}",
        referer=f"{BASE}/",
    )
    html = data.get("html") or ""
    servers = []
    for match in re.finditer(r"<div\b([^>]*\bserver-item\b[^>]*)>", html, re.S):
        attrs = match.group(1)

        def attr(name):
            found = re.search(rf'{name}="([^"]*)"', attrs)
            return found.group(1) if found else ""

        embed_hash = attr("data-hash")
        if not embed_hash:
            continue
        try:
            embed_url = base64.urlsafe_b64decode(embed_hash + "=" * (-len(embed_hash) % 4)).decode()
        except ValueError:
            continue
        servers.append(
            {
                "type": attr("data-type"),
                "name": attr("data-server-name"),
                "embed_url": embed_url,
            }
        )
    return servers


def _hianime_episodes(session, anime_id):
    """Episodes grouped for the anime picker: {"1|sub": [...], "1|dub": [...]}."""
    episodes = _episode_list(session, anime_id)
    if not episodes:
        return {}
    numbers = [num for _ep_id, num in episodes]
    try:
        server_types = {server["type"] for server in _servers(session, episodes[0][0])}
    except (ScraperNetworkError, ScraperParseError):
        server_types = {"sub"}
    detail = {}
    if server_types & {"sub", "hsub"}:
        detail["1|sub"] = numbers
    if "dub" in server_types:
        detail["1|dub"] = numbers
    if not detail:
        detail["1|sub"] = numbers
    return detail


def _find_show_hianime(session, name, episode=None):
    """Best-effort HiAnime anime id for a title."""
    name = _clean_title(name)
    if not name:
        return None
    queries = [name]
    simplified = _simplify_query(name)
    if simplified and simplified != name:
        queries.append(simplified)

    results = None
    last_error = None
    for query in queries:
        try:
            results = _hianime_search(session, query)
        except ScraperNetworkError as e:
            last_error = e
            continue
        if results:
            break
    if not results:
        if last_error is not None:
            raise last_error
        return None

    for result in _rank_results(results, name):
        if episode is None:
            return result["id"]
        try:
            episodes = _episode_list(session, result["id"])
        except (ScraperNetworkError, ScraperParseError):
            continue
        if any(num == float(episode) for _ep_id, num in episodes):
            return result["id"]
    return None


def _find_show_hianime_multi(session, show_dict, episode=None):
    """Try all AniList title variants (English, romaji, native)."""
    titles = show_dict.get("title") if isinstance(show_dict, dict) else None
    if not isinstance(titles, dict):
        titles = {}
    tried = set()
    for key in ("english", "romaji", "native"):
        name = titles.get(key)
        if not name:
            continue
        lowered = name.lower().strip()
        if lowered in tried:
            continue
        tried.add(lowered)
        try:
            anime_id = _find_show_hianime(session, name, episode=episode)
        except ScraperNetworkError:
            continue
        if anime_id:
            return anime_id
    return None


def _m3u8_ok(session, url, referer):
    try:
        resp = _get(session, url, referer=referer)
    except ScraperNetworkError:
        return False
    return resp.status_code == 200 and "#EXTM3U" in resp.text[:300]


class HiAnimeScraper(BaseScraper):
    name = "hianime"
    description = "Anime streams from hianime.at (sub & dub, ZokoAnime/MegaPlay)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        show_name = episode_info.get("show", "")
        try:
            episode = float(episode_info.get("episode", 1))
        except (TypeError, ValueError):
            episode = 1.0
        translation = episode_info.get("translation", "")

        if not show_name:
            raise ScraperParseError(self.name, "Missing show name in episode_info")

        session = _new_session()
        anime_id = episode_info.get("hianime_id")
        if not anime_id:
            anime_id = _find_show_hianime(session, show_name, episode=episode)
        if not anime_id:
            raise ScraperNoStreamError(self.name, f'No HiAnime match for "{show_name}"')

        episodes = _episode_list(session, anime_id)
        target = next((item for item in episodes if item[1] == episode), None)
        if target is None:
            if len(episodes) == 1:
                target = episodes[0]
            else:
                raise ScraperNoStreamError(self.name, f"No episode {episode:g} for {show_name}")

        servers = _servers(session, target[0])
        if translation == "dub":
            order = {"dub": 0, "sub": 1, "hsub": 2}
            wanted = {"dub"}
            if not any(server["type"] == "dub" for server in servers):
                wanted = {"dub", "sub", "hsub"}
        else:
            order = {"sub": 0, "hsub": 1, "dub": 2}
            wanted = {"sub", "hsub"}
            if not any(server["type"] in wanted for server in servers):
                wanted = {"sub", "hsub", "dub"}
        candidates = sorted(
            (server for server in servers if server["type"] in wanted),
            key=lambda server: order.get(server["type"], 9),
        )

        last_error = None
        for server in candidates[:4]:
            stream, subtitle, referer = resolve_embed(session, server["embed_url"])
            if not stream:
                last_error = f"{server['name']}: no source"
                continue
            if not _m3u8_ok(session, stream, referer):
                last_error = f"{server['name']}: playlist not reachable"
                continue
            label = "Dub" if server["type"] == "dub" else "Sub"
            return ScraperResult(
                title=f"{show_name} E{int(episode):02d} ({label})",
                m3u8_url=stream,
                referer=referer,
                user_agent=UA,
                subtitle_url=subtitle,
            )

        raise ScraperNoStreamError(
            self.name,
            f"No working server for {show_name} E{episode:g}" + (f" ({last_error})" if last_error else ""),
        )
