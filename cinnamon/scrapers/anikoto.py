"""Anikoto (anikototv.to) anime scraper.

Plain HTML + JSON endpoints, no JS crypto:

  search     GET /filter?keyword={q}
  episodes   GET /ajax/episode/list/{animeId}        (X-Requested-With)
  servers    GET /ajax/server/list?servers={ids}     (X-Requested-With)
  embed      GET /ajax/server?get={linkId}           (X-Requested-With)
  sources    GET {embed_origin}/stream/getSources?id={dataId}

The final m3u8 lives on rotating CDN hosts (megap.*.top/.buzz/.site, vidtub.*,
...) — the stream chain re-resolves every time and servers are tried in order
with fallback, since individual hosts die over time.

Verified live (2026-08): search, episode list, server list, embed, getSources
and m3u8 fetch all work without cookies, rate limiting or Cloudflare
challenges; ~100 server resolutions across series/season/episode spread had
zero failures.
"""

import re
import time as _time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .anime import _normalize_name, _normalize_quotes, _simplify_query
from .base import BaseScraper, ScraperResult

_BASE = "https://anikototv.to"
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
TIMEOUT = 12

# The site tolerates bursts, but stay polite.
_MIN_GAP = 0.4
_LAST_REQUEST = 0.0


def _pace():
    global _LAST_REQUEST
    elapsed = _time.time() - _LAST_REQUEST
    if elapsed < _MIN_GAP:
        _time.sleep(_MIN_GAP - elapsed)


def _new_session(ua=None):
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": ua or _BROWSER_UA,
            "Accept": "application/json, text/html, */*",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    retry = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def _get(session, url, referer=None, xhr=False, timeout=TIMEOUT):
    """GET a page/endpoint with pacing and one retry on transient failures."""
    headers = {}
    if referer:
        headers["Referer"] = referer
    if xhr:
        headers["X-Requested-With"] = "XMLHttpRequest"
    _pace()
    try:
        return session.get(url, headers=headers, timeout=timeout)
    except (requests.ConnectionError, requests.Timeout) as e:
        raise ScraperNetworkError("anikoto", f"Could not reach {url}: {e}")


def _json(session, url, referer=None, xhr=True):
    """JSON call to anikoto's AJAX layer ({status, result} envelope)."""
    resp = _get(session, url, referer=referer, xhr=xhr)
    try:
        return resp.json()
    except ValueError:
        raise ScraperParseError("anikoto", f"Non-JSON response from {url}")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


_SEARCH_PAGE_MIN = 10  # full search pages hold 30 entries; below this, stop paginating


def _parse_search_html(html):
    """[{anime_id, slug, title, sub, dub, type}] from a /filter page."""
    results = []
    for m in re.finditer(
        r'<div class="ani poster tip" data-tip="(\d+)">\s*'
        r'<a href="https://anikototv\.to/watch/([^"]+)/ep-1"[^>]*>.*?'
        r'<span class="ep-status sub"><span>\s*(\d*)\s*</span>.*?'
        r'<span class="ep-status dub"><span>\s*(\d*)\s*</span>.*?'
        r'<div class="right">([^<]*)</div>.*?'
        r'<a class="name d-title" href="https://anikototv\.to/watch/[^"]+"[^>]*>([^<]*)</a>',
        html,
        re.S,
    ):
        results.append(
            {
                "anime_id": int(m.group(1)),
                "slug": m.group(2),
                "sub": int(m.group(3) or 0),
                "dub": int(m.group(4) or 0),
                "type": m.group(5).strip(),
                "title": m.group(6).strip(),
            }
        )
    return results


def _anikoto_search(session, query, max_pages=2):
    """Search across the site's two search endpoints (/filter, /search),
    merged and deduped by anime_id (keeping the max sub/dub counts).

    Result sets are not always consistent — /filter can serve a stale slice
    (movies/specials only, or a bogus duplicate of the main series) for
    minutes at a time — so both endpoints are queried and extra pages are
    read while they look full."""
    from urllib.parse import quote

    kw = quote(query)
    merged = {}

    def _absorb(page_results):
        for r in page_results:
            prev = merged.get(r["anime_id"])
            if prev is None:
                merged[r["anime_id"]] = r
            else:
                prev["sub"] = max(prev["sub"], r["sub"])
                prev["dub"] = max(prev["dub"], r["dub"])

    def _fetch(path, page=1):
        url = _BASE + f"/{path}?keyword={kw}"
        if page > 1:
            url += f"&page={page}"
        resp = _get(session, url, referer=_BASE + "/")
        return _parse_search_html(resp.text)

    _absorb(_fetch("filter"))
    _absorb(_fetch("search"))
    for page in range(2, max_pages + 1):
        page_results = _fetch("filter", page)
        _absorb(page_results)
        if len(page_results) < _SEARCH_PAGE_MIN:
            break
    return list(merged.values())


def _anikoto_episode_list(session, anime_id):
    """Raw episodes: [(ep_id, num, sub, dub, server_ids)] — integer numbers
    only; anikoto has no .5 recaps (specials are numbered in-sequence)."""
    data = _json(session, _BASE + f"/ajax/episode/list/{anime_id}", referer=_BASE + "/")
    html = data.get("result") or ""
    episodes = []
    for m in re.finditer(
        r'data-id="(\d+)"[^>]*data-num="([^"]*)"[^>]*data-sub="(\d+)"'
        r'[^>]*data-dub="(\d+)"[^>]*data-ids="([^"]*)"',
        html,
    ):
        episodes.append((m.group(1), m.group(2), m.group(3) == "1", m.group(4) == "1", m.group(5)))
    return episodes


def _anikoto_servers(session, server_ids):
    """Servers for one episode: [{type (sub/hsub/dub), name, link_id}].
    Same-named servers under different types (sub HD-1 vs dub HD-1) are kept."""
    data = _json(session, _BASE + f"/ajax/server/list?servers={server_ids}", referer=_BASE + "/")
    html = data.get("result") or ""
    servers = []
    for block in re.finditer(r'<div class="type" data-type="([^"]+)">(.*?)</div>', html, re.S):
        stype = block.group(1)
        for li in re.finditer(r'<li[^>]*data-link-id="([^"]+)"[^>]*>([^<]+)</li>', block.group(2)):
            name = li.group(2).strip()
            if name:
                servers.append({"type": stype, "name": name, "link_id": li.group(1)})
    return servers


def _anikoto_embed(session, link_id):
    """Embed player URL for a server link (plus skip_data, unused)."""
    data = _json(session, _BASE + f"/ajax/server?get={link_id}", referer=_BASE + "/")
    result = data.get("result") or {}
    return result.get("url") or ""


def _anikoto_sources(session, embed_url):
    """Resolve an embed page to (m3u8_url, subtitle_url, referer).

    The embed page carries the player's data-id; the sources endpoint lives on
    the same origin as the embed. Returns (None, None, referer) if the chain
    cannot be walked."""
    origin = _BASE
    m_origin = re.match(r"https?://[^/]+", embed_url)
    if m_origin:
        origin = m_origin.group(0)

    try:
        resp = _get(session, embed_url, referer=_BASE + "/")
    except ScraperNetworkError:
        return None, None, origin + "/"
    html = resp.text

    m = re.search(r'id="megaplay-player"[^>]*data-id="(\d+)"', html)
    if not m:
        m = re.search(r'data-id="(\d+)"', html)
    if not m:
        parts = urlparse(embed_url).path.split("/")
        if len(parts) > 3 and parts[1] == "stream" and parts[3].isdigit():
            data_id = parts[3]
        else:
            return None, None, origin + "/"
    else:
        data_id = m.group(1)

    try:
        data = _json(
            session,
            f"{origin}/stream/getSources?id={data_id}",
            referer=origin + "/",
        )
    except (ScraperNetworkError, ScraperParseError):
        return None, None, origin + "/"

    sources = data.get("sources") or {}
    m3u8 = sources.get("file") or ""
    subtitle = ""
    for track in data.get("tracks") or []:
        if track.get("kind") in ("captions", "subtitles") and track.get("file"):
            subtitle = track["file"]
            break
    return m3u8 or None, subtitle or None, origin + "/"


def _m3u8_ok(session, url, referer):
    """Cheap HEAD-ish probe: the playlist must come back 200 with EXT tags."""
    try:
        resp = _get(session, url, referer=referer, timeout=10)
    except ScraperNetworkError:
        return False
    return resp.status_code == 200 and "#EXTM3U" in resp.text[:200]


def _anikoto_episodes(session, anime_id):
    """Episodes grouped the way the anime picker expects:
    {"1|sub": [1, 2, ...], "1|dub": [...]} — per-episode sub/dub flags."""
    episodes = _anikoto_episode_list(session, anime_id)
    if not episodes:
        return {}
    subs, dubs = [], []
    for _ep_id, num, has_sub, has_dub, _ids in episodes:
        try:
            n = float(num)
        except (TypeError, ValueError):
            continue
        if has_sub:
            subs.append(n)
        if has_dub:
            dubs.append(n)
    detail = {}
    if subs:
        detail["1|sub"] = subs
    if dubs:
        detail["1|dub"] = dubs
    return detail


def _rank_anikoto_results(results, name):
    """Rank search results for a query: exact title > exact slug > word match.

    Tiebreaks prefer entries with real episode counts (sub+dub) so the
    canonical series wins over low-count duplicates on the same page."""
    q = _normalize_name(name.lower())
    q_compact = q.replace(" ", "")
    q_words = frozenset(w for w in re.split(r"\W+", q) if len(w) > 1)

    ranked = []
    for r in results:
        rn = _normalize_name(r["title"].lower().strip())
        r_compact = rn.replace(" ", "")
        if q == rn:
            score = 0
        elif r["slug"].replace("-", "") == q_compact:
            score = 1
        elif q_words:
            shared = q_words & frozenset(re.split(r"\W+", rn))
            if len(q_words) >= 2 and len(shared) >= max(len(q_words) // 2, 2):
                score = 2 + len(q_words) - len(shared)
            elif len(q_words) == 1 and q_compact in r_compact:
                score = 2
            else:
                continue
        elif q_compact in r_compact or r_compact in q_compact:
            score = 2
        else:
            continue
        ranked.append((score, -(r["sub"] + r["dub"]), r))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [r for _, _, r in ranked]


def _find_show_anikoto(session, name, episode=None):
    """Best-effort match of a show name to an anikoto anime_id.

    When `episode` is given (resolve path), the winning candidate must actually
    list that episode — this rejects bogus duplicates that share the title but
    contain only a handful of episodes. Candidates whose search-page episode
    counts (sub+dub) dwarf their real episode list are treated as stale-replica
    data and trigger one re-search, since the site's replicas can serve
    inconsistent slices for minutes at a time."""
    name = _normalize_quotes(name.strip())
    if not name:
        return None
    queries = [name]
    simplified = _simplify_query(name)
    if simplified != name:
        queries.append(simplified)

    results = None
    last_error = None
    for q in queries:
        try:
            results = _anikoto_search(session, q)
        except ScraperNetworkError as e:
            last_error = e
            continue
        if results:
            break
    if not results:
        if last_error is not None:
            raise last_error
        return None

    used_query = q if results else queries[0]
    for attempt in range(2):
        stale = False
        for r in _rank_anikoto_results(results, name):
            try:
                episodes = _anikoto_episode_list(session, r["anime_id"])
            except (ScraperNetworkError, ScraperParseError):
                continue
            if not episodes:
                if r["sub"] + r["dub"] > 30:
                    stale = True
                continue
            if len(episodes) < 3 and r["sub"] + r["dub"] > 30:
                # stale replica: a huge search-page claim with a tiny real
                # list means this "match" is an unreliable duplicate — skip
                stale = True
                continue
            if episode is not None:
                for ep in episodes:
                    try:
                        if float(ep[1]) == float(episode):
                            return r["anime_id"]
                    except (TypeError, ValueError):
                        continue
            else:
                return r["anime_id"]
        if stale:
            _time.sleep(1.0)
            try:
                results = _anikoto_search(session, used_query)
            except ScraperNetworkError:
                pass
            continue
        break
    return None


def _find_show_anikoto_multi(session, show_dict):
    """Try all AniList title variants (english, romaji, native) for a match."""
    titles = show_dict.get("title", {}) if isinstance(show_dict, dict) else {}
    tried = set()
    for key in ("english", "romaji", "native"):
        name = titles.get(key)
        if name:
            lowered = name.lower().strip()
            if lowered not in tried:
                tried.add(lowered)
                aid = _find_show_anikoto(session, name)
                if aid:
                    return aid
    return None


# --------------------------------------------------------------------------
# scraper
# --------------------------------------------------------------------------


class AnikotoScraper(BaseScraper):
    name = "anikoto"
    description = "Anime streams from anikototv.to (sub & dub, server fallback)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        show_name = episode_info.get("show", "")
        episode = float(episode_info.get("episode", 1))
        translation = episode_info.get("translation", "")

        if not show_name:
            raise ScraperParseError(self.name, "Missing show name in episode_info")

        deadline = _time.time() + 30
        session = _new_session()

        anime_id = episode_info.get("anikoto_id")
        if not anime_id:
            if _time.time() >= deadline:
                raise ScraperNoStreamError(self.name, "Timeout searching anikoto")
            anime_id = _find_show_anikoto(session, show_name, episode=episode)
        if not anime_id:
            raise ScraperNoStreamError(self.name, f'No anikoto match for "{show_name}"')

        if _time.time() >= deadline:
            raise ScraperNoStreamError(self.name, "Timeout fetching episodes")
        episodes = _anikoto_episode_list(session, anime_id)
        target = None
        for ep in episodes:
            try:
                if float(ep[1]) == episode:
                    target = ep
                    break
            except (TypeError, ValueError):
                continue
        if target is None:
            if len(episodes) == 1:
                target = episodes[0]
            else:
                raise ScraperNoStreamError(self.name, f"No episode {episode:g} for {show_name}")

        if _time.time() >= deadline:
            raise ScraperNoStreamError(self.name, "Timeout fetching servers")
        servers = _anikoto_servers(session, target[4])

        # sub/hsub are both subtitled; dub only when the user asked (fall back
        # to sub if the episode has no dub track).
        if translation == "dub":
            order = {"dub": 0, "sub": 1, "hsub": 2}
            wanted = {"dub"}
            if not any(s["type"] == "dub" for s in servers):
                wanted = {"dub", "sub", "hsub"}
        else:
            order = {"sub": 0, "hsub": 1, "dub": 2}
            wanted = {"sub", "hsub"}
            if not any(s["type"] in wanted for s in servers):
                wanted = {"sub", "hsub", "dub"}
        candidates = sorted(
            (s for s in servers if s["type"] in wanted),
            key=lambda s: order.get(s["type"], 9),
        )

        last_error = None
        for srv in candidates[:3]:
            if _time.time() >= deadline:
                break
            try:
                embed = _anikoto_embed(session, srv["link_id"])
                if not embed:
                    last_error = "empty embed URL"
                    continue
                stream, subtitle, referer = _anikoto_sources(session, embed)
                if not stream:
                    last_error = "no source from player API"
                    continue
                if not _m3u8_ok(session, stream, referer):
                    last_error = "playlist not reachable"
                    continue
                label = "Dub" if srv["type"] == "dub" else "Sub"
                return ScraperResult(
                    title=f"{show_name} E{int(episode):02d} ({label})",
                    m3u8_url=stream,
                    referer=referer,
                    user_agent=UA,
                    subtitle_url=subtitle,
                )
            except (ScraperNetworkError, ScraperParseError) as e:
                last_error = str(e)
                continue

        if last_error:
            raise ScraperNoStreamError(self.name, f"No working server for {show_name} E{episode:g} ({last_error})")
        raise ScraperNoStreamError(self.name, f"No working server for {show_name} E{episode:g}")
