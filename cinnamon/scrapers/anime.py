import contextlib
import re
import socket
import time as _time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..errors import ScraperNetworkError, ScraperNoStreamError, ScraperParseError
from ..player import DEFAULT_UA as UA
from .base import BaseScraper, ScraperResult


@contextlib.contextmanager
def _force_ipv4():
    """Temporarily make getaddrinfo prefer IPv4.

    anidb.app is served behind Cloudflare which publishes AAAA (IPv6)
    records first. On hosts without working IPv6, Python's getaddrinfo can
    intermittently fail with 'Errno 11002 getaddrinfo failed', so we bias
    resolution toward IPv4 for the duration of a request.
    """
    orig = socket.getaddrinfo

    def _prefer_v4(host, port, family=socket.AF_UNSPEC, type=0, proto=0, flags=0):
        try:
            return orig(host, port, socket.AF_INET, type, proto, flags)
        except socket.gaierror:
            return orig(host, port, family, type, proto, flags)

    socket.getaddrinfo = _prefer_v4
    try:
        yield
    finally:
        socket.getaddrinfo = orig


_BASE = "https://anidb.app"
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
TIMEOUT = 15

# Cloudflare rate-limits the site aggressively (we hit 403 challenges when
# bursting). Keep a small global gap between requests and re-seed the session
# cookie once when a request is challenged.
_MIN_GAP = 1.2
_LAST_REQUEST = 0.0


def _pace():
    global _LAST_REQUEST
    elapsed = _time.time() - _LAST_REQUEST
    if elapsed < _MIN_GAP:
        _time.sleep(_MIN_GAP - elapsed)


def _new_session(ua=None):
    """Build a requests.Session with retries, IPv4-biased DNS and a seeded
    anidb session cookie (the JSON API 403s without one)."""
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": ua or _BROWSER_UA,
            "Accept": "application/json, text/html, */*",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    retry = Retry(
        total=3,
        backoff_factor=1.0,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    _ensure_seeded(s)
    return s


def _ensure_seeded(session):
    """Fetch the homepage once so the session carries anidb_session / XSRF
    cookies. The /api/frontend/* endpoints answer 403 (Cloudflare challenge)
    without them. Seeding is skipped for sessions that already have cookies."""
    ua = session.headers.get("User-Agent", "")
    if not any(tok in ua for tok in ("Chrome/", "Firefox/", "Safari/")):
        session.headers["User-Agent"] = _BROWSER_UA
    if session.cookies.get("anidb_session"):
        return
    try:
        with _force_ipv4():
            session.get(_BASE + "/", timeout=TIMEOUT)
    except requests.RequestException:
        pass


def _get(session, path, referer=None, accept_json=False):
    """GET a page/endpoint with rate limiting, cookie re-seed and one retry on
    Cloudflare challenges (403/429)."""
    headers = {}
    if referer:
        headers["Referer"] = referer
    if accept_json:
        headers["X-Requested-With"] = "XMLHttpRequest"
    for attempt in range(2):
        _pace()
        try:
            with _force_ipv4():
                resp = session.get(_BASE + path, headers=headers, timeout=TIMEOUT)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ScraperNetworkError("anidb", f"Could not reach anidb.app (check your connection / DNS): {e}")
        if resp.status_code == 200:
            return resp
        if resp.status_code in (403, 429) and attempt == 0:
            # Cloudflare challenged us: drop the cookies and re-seed.
            _time.sleep(2.0)
            try:
                session.cookies.clear()
            except Exception:
                pass
            _ensure_seeded(session)
            continue
        raise ScraperNetworkError("anidb", f"GET {path} returned {resp.status_code}")
    raise ScraperNetworkError("anidb", f"GET {path} was challenged repeatedly")


def _api_get(session, path, referer=None):
    """JSON call to anidb's Laravel frontend API."""
    resp = _get(session, path, referer=referer, accept_json=True)
    try:
        return resp.json()
    except ValueError:
        raise ScraperParseError("anidb", f"Non-JSON response from {path}")


def _anidb_search(session, query):
    """Search the catalog (same results as /browse?q=...) and return a list of
    dicts: {slug, title, image, type}."""
    import urllib.parse

    url = f"/browse?q={urllib.parse.quote(query)}"
    resp = _get(session, url, referer=_BASE + "/")
    html = resp.text
    results = []
    seen = set()
    for m in re.finditer(
        r'<a href="https://anidb\\.app/anime/([a-z0-9-]+)" class="anime-card[^"]*" title="([^"]*)"',
        html,
    ):
        slug, title = m.group(1), m.group(2)
        if slug in seen:
            continue
        seen.add(slug)
        card = html[m.start() : m.start() + 3000]
        img = re.search(r'<img src="([^"]+)"', card)
        badge = re.search(r'class="badge[^"]*"[^>]*>\s*([A-Za-z][A-Za-z ]*)\s*</span>', card)
        results.append(
            {
                "slug": slug,
                "title": title or slug.replace("-", " "),
                "image": img.group(1) if img else "",
                "type": badge.group(1) if badge else "TV",
            }
        )
    return results


def _anidb_num_id(session, slug):
    """Numerical anime id for the API, from the detail page's watchPage() call
    (falls back to the numeric suffix every anidb slug carries)."""
    resp = _get(session, f"/anime/{slug}", referer=_BASE + "/")
    m = re.search(r"watchPage\((\d+)", resp.text)
    if m:
        return m.group(1)
    m = re.search(r"-(\d+)$", slug)
    if m:
        return m.group(1)
    raise ScraperParseError("anidb", f"Could not find numerical id for {slug}")


def _anidb_episode_list(session, slug):
    """Raw episode list: [{id, number, number2, filler}] for an anime slug."""
    if session is None:
        session = _new_session()
    num_id = _anidb_num_id(session, slug)
    data = _api_get(session, f"/api/frontend/anime/{num_id}/episodes", referer=_BASE + f"/anime/{slug}")
    episodes = data.get("episodes") or []
    return episodes


def _anidb_languages(session, ep_id, referer):
    """Audio tracks available for one episode: [{code, name, embed_url}]."""
    data = _api_get(session, f"/api/frontend/episode/{ep_id}/languages", referer=referer)
    return data.get("languages") or []


def _ep_number(ep):
    """The number anidb shows in its own picker (number2 = e.g. 1.5 recaps)."""
    n2 = ep.get("number2")
    if n2 is not None:
        return n2
    return ep.get("number")


def _pick_languages(langs):
    """Map the audio-track list to (sub, dub) entries.

    anidb.app mirrors animepahe's layout: 'jpn' is the Japanese track (subtitles
    burned in), 'eng' the English dub. Other codes (kor, chi, ...) count as
    subtitled unless an English dub exists."""
    by_code = {}
    for lang in langs:
        code = (lang.get("code") or "").lower()
        by_code.setdefault(code, lang)
    sub = by_code.get("jpn") or by_code.get("ja")
    dub = by_code.get("eng") or by_code.get("en")
    if sub is None:
        sub = next((lang for lang in langs if (lang.get("code") or "").lower() not in ("eng", "en")), None)
    return sub, dub


def _find_episode_id(episodes, ep_num):
    """Match an episode number (int/float, e.g. 8 or 8.5) to its id."""
    if not episodes:
        return None
    for ep in episodes:
        if _ep_number(ep) == ep_num:
            return ep.get("id")
    for ep in episodes:
        if ep.get("number") == ep_num:
            return ep.get("id")
    # Movies / single-episode titles: fall back to the only entry.
    if len(episodes) == 1:
        return episodes[0].get("id")
    return None


def _anidb_embed_stream(session, embed_url):
    """Extract the master m3u8 from an anidb /embed/ page (jwplayer setup)."""
    from urllib.parse import urlparse

    path = urlparse(embed_url).path or "/"
    resp = _get(session, path, referer=_BASE + "/")
    m = re.search(r"file:\s*['\"](https?://[^'\"]+\.m3u8[^'\"]*)['\"]", resp.text)
    return m.group(1) if m else None


def _anidb_episodes(session, slug):
    """Episodes grouped the way the anime picker expects:
    {"1|sub": [1, 2, ...], "1|dub": [...]} — translation keys are built from
    the audio tracks the show actually offers."""
    if session is None:
        session = _new_session()
    else:
        _ensure_seeded(session)
    episodes = _anidb_episode_list(session, slug)
    if not episodes:
        return {}
    sub_lang, dub_lang = _pick_languages(_anidb_languages(session, episodes[0]["id"], _BASE + f"/anime/{slug}"))
    detail = {}
    keys = []
    if sub_lang is not None:
        keys.append("sub")
    if dub_lang is not None:
        keys.append("dub")
    if not keys:
        keys = ["sub"]
    for ep in episodes:
        n = _ep_number(ep)
        for k in keys:
            detail.setdefault(f"1|{k}", []).append(n)
    return detail


def _find_show(session, name):
    """Best-effort match of a show name to an anidb slug."""
    if session is None:
        session = _new_session()
    else:
        _ensure_seeded(session)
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
            results = _anidb_search(session, q)
        except ScraperNetworkError as e:
            last_error = e
            continue
        if results:
            break
    if not results:
        if last_error is not None:
            raise last_error
        return None

    q = _normalize_name(name.lower())
    q_compact = q.replace(" ", "")
    q_words = frozenset(w for w in re.split(r"\W+", q) if len(w) > 1)

    scored = []
    scored_single = []
    for r in results:
        rn = _normalize_name(r.get("title", "").lower().strip())
        r_compact = rn.replace(" ", "")
        if q == rn:
            return r["slug"]
        shared = q_words & set(re.split(r"\W+", rn)) if q_words else frozenset()
        word_score = len(shared)
        if len(q_words) >= 2 and word_score >= max(len(q_words) // 2, 2):
            scored.append((word_score, r["slug"]))
        elif len(q_words) < 2 and (q_compact in r_compact or r_compact in q_compact):
            scored_single.append(r["slug"])

    if scored:
        scored.sort(key=lambda x: (-x[0], len(x[1])))
        return scored[0][1]
    if scored_single:
        return scored_single[0]
    return None


def _normalize_quotes(text: str) -> str:
    """Replace fancy/curly quotes with straight ASCII equivalents."""
    return (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "--")
    )


def _simplify_query(text: str) -> str:
    """Strip common punctuation that anidb's search may choke on."""
    return re.sub(r"[!?.,;:()\[\]{}@#$%^&*+=~`<>|/\\]", "", text).strip()


def _normalize_name(s):
    """Normalize Unicode characters commonly used in anime titles to ASCII."""
    return s.replace("\u00d7", "x")  # multiplication sign → x


class AnimeScraper(BaseScraper):
    name = "anime"
    description = "Anime streams from anidb.app (no browser needed)"

    def search(self, query):
        return []

    def resolve(self, episode_info):
        show_name = episode_info.get("show", "")
        episode = int(float(episode_info.get("episode", 1)))
        translation = episode_info.get("translation", "")

        if not show_name:
            raise ScraperParseError(self.name, "Missing show name in episode_info")

        deadline = _time.time() + 30
        session = _new_session()

        slug = episode_info.get("anidb_id")
        if not slug:
            if _time.time() >= deadline:
                raise ScraperNoStreamError(self.name, "Timeout searching anidb")
            slug = _find_show(session, show_name)
        if not slug:
            raise ScraperNoStreamError(self.name, f'No anidb match for "{show_name}"')

        if _time.time() >= deadline:
            raise ScraperNoStreamError(self.name, "Timeout fetching episodes")
        episodes = _anidb_episode_list(session, slug)
        ep_id = _find_episode_id(episodes, episode)
        if ep_id is None:
            raise ScraperNoStreamError(self.name, f"No episode {episode} for {show_name}")

        if _time.time() >= deadline:
            raise ScraperNoStreamError(self.name, "Timeout fetching sources")
        langs = _anidb_languages(session, ep_id, _BASE + f"/anime/{slug}")
        sub_lang, dub_lang = _pick_languages(langs)
        if translation == "dub":
            chosen = dub_lang or sub_lang
        elif translation == "sub":
            chosen = sub_lang or dub_lang
        else:
            chosen = langs[0] if langs else None
        if chosen is None or not chosen.get("embed_url"):
            raise ScraperNoStreamError(self.name, f"No playable track for {show_name} E{episode}")

        stream = _anidb_embed_stream(session, chosen["embed_url"])
        if not stream:
            raise ScraperNoStreamError(self.name, "Could not extract stream from embed page")

        label = "Dub" if translation == "dub" else "Sub"
        return ScraperResult(
            title=f"{show_name} E{episode:02d} ({label})",
            m3u8_url=stream,
            referer=_BASE + "/",
            user_agent=UA,
        )
