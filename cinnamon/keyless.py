"""Keyless metadata fallback for when the 2embed API is down.

``EmbedClient`` (api.2embed.cc) mirrors TMDB and is the normal keyless
metadata source. It is still a single point of failure, so ``KeylessClient``
tries it first and falls back to Cinemeta (the official Stremio metadata
addon) when the service errors out.

Cinemeta is keyed by IMDb ids. Its metadata payload already carries
``moviedb_id``, so search results can be mapped back to the real TMDB ids the
scrapers need. For direct ``watch --id`` lookups (where only a TMDB id is
available) Wikidata supplies the reverse IMDb mapping.
"""

import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import requests

from .embedapi import _COUNTRY_FULL_TO_CODE, EmbedClient
from .errors import TMDBAPIError, TMDBError, TMDBNotFoundError
from .player import DEFAULT_UA

CINEMETA_BASE = "https://v3-cinemeta.strem.io"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
WIKIDATA_TIMEOUT = 20

# Search results are summaries without moviedb_id, so each candidate needs one
# /meta call. Keep the fan-out bounded: 12 results is plenty for the picker and
# these requests run in parallel.
_SEARCH_LIMIT = 12
_SEARCH_WORKERS = 8


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _country_codes(value):
    """Normalize Cinemeta's ``country`` string ("Japan, United States") to ISO
    codes, which is what ``_is_anime`` and the search formatter expect."""
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = value
    else:
        parts = []
    codes = []
    for part in parts:
        name = str(part).strip()
        if not name:
            continue
        code = _COUNTRY_FULL_TO_CODE.get(name, name)
        if code not in codes:
            codes.append(code)
    return codes


def _release_date(meta):
    released = meta.get("released")
    if isinstance(released, str) and len(released) >= 10:
        return released[:10]
    text = str(meta.get("releaseInfo") or meta.get("year") or "")
    match = re.search(r"\b(?:19|20)\d{2}\b", text)
    return f"{match.group(0)}-01-01" if match else ""


def _normalize_meta(meta, media_type):
    """Turn a Cinemeta ``/meta`` payload into a TMDB-shaped search result."""
    tmdb_id = _as_int(meta.get("moviedb_id"))
    if not tmdb_id:
        return None

    genres = meta.get("genre") or meta.get("genres") or []
    if isinstance(genres, str):
        genres = [genres]
    genre_ids = [16] if "Animation" in genres else []

    try:
        popularity = float(meta.get("popularity") or 0)
    except (TypeError, ValueError):
        popularity = 0.0

    title = meta.get("name") or meta.get("title") or f"TMDB {tmdb_id}"
    if media_type == "movie":
        return {
            "id": tmdb_id,
            "title": title,
            "release_date": _release_date(meta),
            "genre_ids": genre_ids,
            "popularity": popularity,
            "_media_type": "movie",
            "_source": "tmdb",
        }

    return {
        "id": tmdb_id,
        "name": title,
        "first_air_date": _release_date(meta),
        "origin_country": _country_codes(meta.get("country")),
        "original_language": "",
        "genre_ids": genre_ids,
        "popularity": popularity,
        "_media_type": "tv",
        "_source": "tmdb",
    }


class CinemetaClient:
    """Keyless TMDB-shaped metadata from Cinemeta, with Wikidata id mapping."""

    def __init__(self, session=None):
        self.session = session or requests.Session()
        self._headers = {"User-Agent": DEFAULT_UA, "Accept": "application/json"}
        self.session.headers.update(self._headers)
        self.timeout = 12
        self._meta_cache = {}
        self._imdb_cache = {}

    # -- HTTP ---------------------------------------------------------------

    def _get_json(self, url, params=None, headers=None, timeout=None):
        merged = dict(self._headers)
        merged.update(headers or {})
        try:
            resp = self.session.get(
                url,
                params=params,
                headers=merged,
                timeout=timeout or self.timeout,
            )
        except requests.RequestException as e:
            raise TMDBError(f"Cinemeta metadata fallback failed: {e}")

        if resp.status_code == 404:
            raise TMDBNotFoundError(url)
        if resp.status_code != 200:
            raise TMDBAPIError(resp.status_code, f"Cinemeta returned {resp.status_code}")
        try:
            return resp.json()
        except ValueError as e:
            raise TMDBAPIError(resp.status_code, f"Cinemeta returned invalid JSON: {e}")

    # -- Cinemeta payloads --------------------------------------------------

    def _meta(self, imdb_id, kind):
        key = (kind, imdb_id)
        if key in self._meta_cache:
            return self._meta_cache[key]
        payload = self._get_json(f"{CINEMETA_BASE}/meta/{kind}/{imdb_id}.json")
        meta = payload.get("meta") if isinstance(payload, dict) else None
        if not isinstance(meta, dict) or not (meta.get("name") or meta.get("title")):
            raise TMDBNotFoundError(f"Cinemeta {kind} {imdb_id}")
        self._meta_cache[key] = meta
        return meta

    def _enrich(self, metas):
        def fetch(meta):
            try:
                return self._meta(meta["id"], meta["type"])
            except TMDBNotFoundError:
                return None
            except TMDBError as e:
                return e

        workers = min(_SEARCH_WORKERS, len(metas))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            details = list(pool.map(fetch, metas))

        results = []
        first_error = None
        for detail in details:
            if isinstance(detail, TMDBError):
                first_error = first_error or detail
            elif detail:
                results.append(detail)
        if not results and first_error:
            raise first_error
        return results

    def _search(self, kind, media_type, query):
        if not query or not query.strip():
            return {"results": []}

        url = f"{CINEMETA_BASE}/catalog/{kind}/top/search={quote(query.strip(), safe='')}.json"
        payload = self._get_json(url)
        metas = payload.get("metas") if isinstance(payload, dict) else None
        if not isinstance(metas, list):
            return {"results": []}

        unique = []
        seen = set()
        for meta in metas:
            if not isinstance(meta, dict):
                continue
            imdb_id = meta.get("id")
            if not imdb_id or imdb_id in seen or meta.get("type") != kind:
                continue
            seen.add(imdb_id)
            unique.append(meta)
            if len(unique) >= _SEARCH_LIMIT:
                break

        if not unique:
            return {"results": []}

        results = []
        for meta in self._enrich(unique):
            item = _normalize_meta(meta, media_type)
            if not item:
                continue
            # Remember the TMDB -> IMDb mapping so a detail/season lookup right
            # after the search does not need a slow Wikidata round-trip.
            imdb_id = meta.get("imdb_id") or meta.get("id")
            if isinstance(imdb_id, str) and imdb_id.startswith("tt"):
                self._imdb_cache[(media_type, item["id"])] = imdb_id
            results.append(item)
        return {"results": results}

    # -- TMDB -> IMDb mapping ----------------------------------------------

    def _imdb_for_tmdb(self, tmdb_id, media_type):
        tid = _as_int(tmdb_id)
        if tid is None:
            raise TMDBNotFoundError(f"TMDB {media_type} {tmdb_id!r}")

        key = (media_type, tid)
        if key in self._imdb_cache:
            return self._imdb_cache[key]

        # Wikidata has separate properties for movie and TV TMDB ids.
        prop = "P4983" if media_type == "tv" else "P4947"
        query = f'SELECT ?imdb WHERE {{ ?item wdt:{prop} "{tid}". ?item wdt:P345 ?imdb. }} LIMIT 1'
        payload = self._get_json(
            WIKIDATA_SPARQL,
            params={"query": query, "format": "json"},
            headers={"Accept": "application/sparql-results+json"},
            timeout=WIKIDATA_TIMEOUT,
        )
        try:
            imdb_id = payload["results"]["bindings"][0]["imdb"]["value"]
        except (KeyError, IndexError, TypeError):
            raise TMDBNotFoundError(f"TMDB {media_type} {tid}")
        if not isinstance(imdb_id, str) or not imdb_id.startswith("tt"):
            raise TMDBNotFoundError(f"TMDB {media_type} {tid}")

        self._imdb_cache[key] = imdb_id
        return imdb_id

    # -- EmbedClient-compatible API ----------------------------------------

    def search_tv(self, query):
        return self._search("series", "tv", query)

    def search_movie(self, query):
        return self._search("movie", "movie", query)

    def get_tv_details(self, tv_id):
        tid = _as_int(tv_id)
        if tid is None:
            raise TMDBNotFoundError(f"TMDB tv {tv_id!r}")
        meta = self._meta(self._imdb_for_tmdb(tid, "tv"), "series")
        videos = meta.get("videos") or []
        season_numbers = sorted(
            {
                season
                for season in (_as_int(video.get("season")) for video in videos if isinstance(video, dict))
                if season and season > 0
            }
        )
        season_episodes = {}
        for video in videos:
            if not isinstance(video, dict):
                continue
            season = _as_int(video.get("season"))
            number = _as_int(video.get("number"))
            if season and season > 0 and number is not None:
                season_episodes.setdefault(season, set()).add(number)
        return {
            "id": tid,
            "name": meta.get("name") or f"Show {tid}",
            "number_of_seasons": max(season_numbers) if season_numbers else 0,
            "number_of_episodes": sum(len(episodes) for episodes in season_episodes.values()),
            "seasons": [
                {
                    "season_number": season,
                    "episode_count": len(season_episodes.get(season, ())),
                }
                for season in season_numbers
            ],
        }

    def get_season_details(self, tv_id, season_number):
        tid = _as_int(tv_id)
        wanted = _as_int(season_number)
        if tid is None or wanted is None:
            return {"episodes": []}
        meta = self._meta(self._imdb_for_tmdb(tid, "tv"), "series")
        episodes = []
        for video in meta.get("videos") or []:
            if not isinstance(video, dict) or _as_int(video.get("season")) != wanted:
                continue
            number = _as_int(video.get("number"))
            if number is None:
                continue
            episodes.append(
                {
                    "episode_number": number,
                    "name": video.get("name") or f"Episode {number}",
                    "air_date": (video.get("firstAired") or "")[:10],
                }
            )
        episodes.sort(key=lambda ep: ep["episode_number"])
        return {"episodes": episodes}

    def get_movie_details(self, movie_id):
        mid = _as_int(movie_id)
        if mid is None:
            raise TMDBNotFoundError(f"TMDB movie {movie_id!r}")
        meta = self._meta(self._imdb_for_tmdb(mid, "movie"), "movie")
        return {
            "id": mid,
            "title": meta.get("name") or meta.get("title") or f"Movie {mid}",
            "release_date": _release_date(meta),
        }


class KeylessClient(EmbedClient):
    """2embed metadata client with a Cinemeta fallback.

    Failing over is sticky for the rest of the process. Once 2embed is known to
    be down, later searches/details skip it instead of paying its timeout again.
    """

    max_retries = 1
    timeout = 8

    def __init__(self, fallback=None):
        super().__init__()
        self._fallback = fallback or CinemetaClient()
        self._primary_down = False

    def _call(self, method, *args):
        if not self._primary_down:
            try:
                result = getattr(EmbedClient, method)(self, *args)
                if method.startswith("search_") and not result.get("results"):
                    # 2embed answered, but its index was empty. Cinemeta may
                    # still have the title, so try it before giving up.
                    return getattr(self._fallback, method)(*args)
                return result
            except TMDBNotFoundError:
                # A single missing title does not mean the service is down.
                pass
            except (TMDBError, requests.RequestException, ValueError):
                self._primary_down = True
        return getattr(self._fallback, method)(*args)

    def search_tv(self, query):
        return self._call("search_tv", query)

    def search_movie(self, query):
        return self._call("search_movie", query)

    def get_tv_details(self, tv_id):
        return self._call("get_tv_details", tv_id)

    def get_season_details(self, tv_id, season_number):
        return self._call("get_season_details", tv_id, season_number)

    def get_movie_details(self, movie_id):
        return self._call("get_movie_details", movie_id)
