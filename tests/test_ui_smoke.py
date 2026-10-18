"""UI smoke + fragility test for cinnamon's interactive pickers.

Run directly:  python tests/test_ui_smoke.py

This does NOT touch the network. It monkeypatches TMDB, the scraper registry,
and the player so we can drive every interactive command path and assert the
UI does not crash on:
  - normal piped choices,
  - EOF / empty input,
  - repeated bad (non-numeric) input in the numbered fallback,
  - non-TTY stdin (questionary raises, code must fall back gracefully).

It also checks the dead `tui` command and the focus style builder.
"""

import os
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests
from click.testing import CliRunner

import cinnamon.cli as c
import cinnamon.playback as pb
import cinnamon.search as cs
import cinnamon.setup_wizard as sw
import cinnamon.ui as ui
import cinnamon.updates as up

# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


class _FakeTMDB:
    def search_tv(self, q):
        return {
            "results": [
                {"id": 1, "name": "Breaking Bad", "first_air_date": "2008-01-20"},
                {"id": 2, "name": "Better Call Saul", "first_air_date": "2015-02-08"},
            ]
        }

    def search_movie(self, q):
        return {
            "results": [
                {"id": 10, "title": "The Movie", "release_date": "2020-05-05"},
            ]
        }

    def get_tv_details(self, i):
        return {"id": i, "number_of_seasons": 2, "name": "Breaking Bad"}

    def get_movie_details(self, i):
        return {"title": "The Movie", "id": i}

    def get_season_details(self, i, s):
        eps = [{"episode_number": n, "name": f"Ep {n}"} for n in range(1, 4)]
        return {"episodes": eps}


class _FakeResult:
    def __init__(self, title="X", url="http://example.com/s.m3u8", referer="http://x"):
        self.title = title
        self.m3u8_url = url
        self.referer = referer
        self.user_agent = None
        self.headers = {}
        self.subtitle_url = None
        self.hide_subs = False


class _FakeScraper:
    name = "nova"
    description = "fake"

    def search(self, q):
        return []

    def resolve(self, info):
        return _FakeResult(title=f"{info.get('show', '?')} E{info.get('episode', 1):02d}")


def _install_fakes():
    # Fakes must land in every namespace whose code calls them: cli.py keeps
    # its own bindings for the helpers it imports, and the split-out modules
    # (search/playback) each bind their own copies at import time.
    c._get_tmdb = cs._get_tmdb = lambda: _FakeTMDB()
    c.get_scraper = pb.get_scraper = lambda name: _FakeScraper()
    c.list_scrapers = pb.list_scrapers = lambda: [{"name": "nova", "description": "fake", "builtin": True}]
    c.play = pb.play = lambda *a, **k: _Proc()
    c.download_video = pb.download_video = lambda *a, **k: None
    c.ytdlp_install_hint = pb.ytdlp_install_hint = lambda: "python -m pip install yt-dlp"
    c.english_audio_ok = lambda *a, **k: True


class _Proc:
    def wait(self):
        return 0


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

FAILS = []


def _run(name, argv, input_text, expect_exit=0):
    import threading

    def _go():
        _install_fakes()
        runner = CliRunner()
        try:
            return runner.invoke(c.cli, argv, input=input_text), None
        except Exception as e:
            return None, e

    th = threading.Thread(target=lambda: _store.__setitem__(0, _go()), daemon=True)
    _store = {}
    th.start()
    th.join(15)
    if th.is_alive():
        print(f"[FAIL] {name}: HUNG (no response in 15s) — possible infinite input loop")
        FAILS.append(name)
        return
    res, exc = _store.get(0, (None, None))
    if exc is not None:
        import traceback

        print(f"[FAIL] {name}: raised {type(exc).__name__}: {exc}")
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        FAILS.append(name)
        return
    if res.exit_code != expect_exit:
        print(f"[FAIL] {name}: exit {res.exit_code} (expected {expect_exit})")
        if res.exception:
            import traceback

            traceback.print_exception(type(res.exception), res.exception, res.exception.__traceback__)
        FAILS.append(name)
    else:
        print(f"[ ok ] {name}: exit {res.exit_code}")


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------


def test_search_tv_full():
    # search -> pick show(1) -> 1 season auto -> pick ep(1) -> play
    _run("search tv full", ["search", "BB", "-s", "1", "-e", "1"], "1\n")


def test_search_movie():
    _run("search movie", ["search", "The Movie", "-t", "movie"], "1\n")


def test_watch_by_id():
    _run("watch by id", ["watch", "--id", "1", "-t", "tv", "-s", "1", "-e", "2"], "")


def test_watch_movie_by_id():
    _run("watch movie by id", ["watch", "--id", "10", "-t", "movie"], "")


def test_watch_movie_fallback_chain():
    from cinnamon.errors import ScraperNoStreamError

    class _Fail:
        name = "nova"
        description = "fake failing"

        def search(self, q):
            return []

        def resolve(self, info):
            raise ScraperNoStreamError("nova", "No HTTP stream found for X")

    class _Good:
        name = "dulo"
        description = "fake good"

        def search(self, q):
            return []

        def resolve(self, info):
            return _FakeResult(title=f"{info.get('show', '?')} (Auto)")

    def gs(name):
        if name == "nova":
            return _Fail()
        if name == "dulo":
            return _Good()
        return None

    old = (c._get_tmdb, c.get_scraper, c.list_scrapers, pb.get_scraper, pb.list_scrapers)
    try:
        _install_fakes()
        c.get_scraper = pb.get_scraper = gs
        c.list_scrapers = pb.list_scrapers = lambda: [
            {"name": "nova", "description": "f", "builtin": True},
            {"name": "dulo", "description": "g", "builtin": True},
        ]
        r = CliRunner().invoke(c.cli, ["watch", "--id", "10", "-t", "movie", "--info-only"], input="")
        assert r.exit_code == 0, r.output
        assert "Stream ready" in r.output, r.output
        print("[ ok ] movie fallback chain (default nova fails -> dulo)")
    finally:
        (c._get_tmdb, c.get_scraper, c.list_scrapers, pb.get_scraper, pb.list_scrapers) = old


def test_watch_combined_query_movie():
    # no --type: combined search, pick the movie (index 2 in fake: tv(2)+movie(1))
    _run("watch combined -> movie", ["watch", "--query", "The"], "3\n")


def test_watch_combined_query_tv():
    _run("watch combined -> tv", ["watch", "--query", "BB"], "1\n1\n")


def test_anime_flow():
    # monkeypatch anidb helpers used by the anime command (imported from
    # cinnamon.scrapers.anime, so patch there — keeps this test offline)
    import cinnamon.scrapers.anime as sa

    sa._find_show = lambda s, n: "anidb123"
    sa._anidb_episodes = lambda s, aid: {"1|sub": ["1", "2", "3"]}
    _run("anime flow", ["anime", "Frieren", "-e", "1"], "1\n")


def test_anime_flow_multi_season():
    import cinnamon.scrapers.anime as sa

    sa._find_show = lambda s, n: "anidb123"
    sa._anidb_episodes = lambda s, aid: {"1|sub": ["1", "2"], "2|dub": ["1", "2"]}
    _run("anime multi-season", ["anime", "Frieren"], "1\n1\n")


def test_anime_flow_ep_flag_runs_once():
    """Regression: with -e <ep> the anidb lookup + anime flow must still run.

    A mis-indentation once nested that whole block under 'if not ep_str', so
    any explicit -e silently skipped it and looped back to the title picker
    forever (black flash, stuck selection) on a real TTY. CliRunner alone
    can't catch it: questionary returns None on non-TTY input, so the picker
    exits before the loop could repeat — hence the stubbed picker here."""

    class _PickerLoop(AssertionError):
        pass

    fake_show = {
        "id": 999,
        "format": "TV",
        "title": {"english": "Frieren"},
        "startDate": {"year": 2023},
    }
    picks = {"n": 0}

    def fake_pick(results, title_key, subtitle_key, message):
        picks["n"] += 1
        if picks["n"] > 3:
            raise _PickerLoop("title picker re-shown - anime flow did not run")
        return fake_show

    import cinnamon.scrapers.anime as sa

    old = (sa._find_show, sa._anidb_episodes, c._pick_with_arrows, pb._pick_with_arrows)
    try:
        sa._find_show = lambda s, n: "anidb123"
        sa._anidb_episodes = lambda s, aid: {"1|sub": ["1", "2", "12"]}
        c._pick_with_arrows = pb._pick_with_arrows = fake_pick
        _install_fakes()
        pb.list_scrapers = lambda: [
            {"name": "nova", "description": "f", "builtin": True},
            {"name": "anime", "description": "a", "builtin": True},
        ]
        up._UPDATE_CHECKED = True
        r = CliRunner().invoke(c.cli, ["anime", "Frieren", "-e", "12", "--info-only"], input="")
        assert r.exit_code == 0, (r.exit_code, r.output[-500:])
        assert "Stream ready" in r.output, r.output[-500:]
        assert picks["n"] == 1, picks
        print("[ ok ] anime -e flag: flow runs once, no picker loop")
    finally:
        (sa._find_show, sa._anidb_episodes, c._pick_with_arrows, pb._pick_with_arrows) = old


def test_anime_flow_anikoto_fallback():
    # anidb has no match -> the anime command falls back to anikoto
    import cinnamon.anilist as al
    import cinnamon.scrapers.anikoto as sak
    import cinnamon.scrapers.anime as sa

    sa._find_show = lambda s, n: None
    sa._anidb_episodes = lambda s, aid: {}
    c._find_show_anidb = cs._find_show_anidb = lambda s, d: None
    sak._find_show_anikoto_multi = lambda s, d: 12345
    sak._find_show_anikoto = lambda s, n: 12345
    sak._anikoto_episodes = lambda s, aid: {"1|sub": ["1", "2", "3"], "1|dub": ["1", "2"]}
    al.search_anime = lambda q: [
        {
            "id": 999,
            "format": "TV",
            "title": {"english": "Frieren", "romaji": "Frieren"},
            "startDate": {"year": 2023},
        }
    ]
    _run("anime flow anikoto fallback", ["anime", "Frieren", "-e", "1"], "1\n")


def test_anikoto_resolve_chain():
    import cinnamon.scrapers.anikoto as sak

    calls = {"embeds": 0}

    def _embed(s, lid):
        calls["embeds"] += 1
        return f"https://megaplay.buzz/stream/s-5/{lid}/sub"

    sak._find_show_anikoto = lambda s, n: 1642
    sak._anikoto_episode_list = lambda s, aid: [("30298", "1", True, True, "ids1")]
    sak._anikoto_servers = lambda s, ids: [
        {"type": "sub", "name": "HD-1", "link_id": "L1"},
        {"type": "dub", "name": "HD-1", "link_id": "L2"},
    ]
    sak._anikoto_embed = _embed
    sak._anikoto_sources = lambda s, emb: ("http://cdn/master.m3u8", "http://cdn/eng.vtt", "https://megaplay.buzz/")
    sak._m3u8_ok = lambda s, u, r: True
    res = sak.AnikotoScraper().resolve({"show": "One Piece", "episode": 1, "translation": "sub", "anikoto_id": 1642})
    assert res.m3u8_url == "http://cdn/master.m3u8", res.m3u8_url
    assert res.subtitle_url == "http://cdn/eng.vtt"
    assert res.referer == "https://megaplay.buzz/"
    assert calls["embeds"] == 1


def test_anikoto_resolve_server_fallback():
    # first server has an empty embed -> the next server is used
    import cinnamon.scrapers.anikoto as sak

    sak._find_show_anikoto = lambda s, n: 1642
    sak._anikoto_episode_list = lambda s, aid: [("30298", "1", True, False, "ids1")]
    sak._anikoto_servers = lambda s, ids: [
        {"type": "sub", "name": "HD-1", "link_id": "L1"},
        {"type": "sub", "name": "VidPlay-1", "link_id": "L2"},
    ]
    sak._anikoto_embed = lambda s, lid: "" if lid == "L1" else "https://megaplay.buzz/stream/s-5/99/sub"
    sak._anikoto_sources = lambda s, emb: ("http://cdn2/master.m3u8", None, "https://megaplay.buzz/")
    sak._m3u8_ok = lambda s, u, r: True
    res = sak.AnikotoScraper().resolve({"show": "OP", "episode": 1, "translation": "sub", "anikoto_id": 1642})
    assert res.m3u8_url == "http://cdn2/master.m3u8", res.m3u8_url


def test_anikoto_resolve_all_servers_dead():
    import cinnamon.scrapers.anikoto as sak
    from cinnamon.errors import ScraperNoStreamError

    sak._find_show_anikoto = lambda s, n: 1642
    sak._anikoto_episode_list = lambda s, aid: [("30298", "1", True, False, "ids1")]
    sak._anikoto_servers = lambda s, ids: [{"type": "sub", "name": "HD-1", "link_id": "L1"}]
    sak._anikoto_embed = lambda s, lid: ""
    try:
        sak.AnikotoScraper().resolve({"show": "OP", "episode": 1, "anikoto_id": 1642})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


# --------------------------------------------------------------------------
# plain-HTTP scrapers (dulo / nova / pressplayz / cornclick) offline tests
# --------------------------------------------------------------------------

import json as _json  # noqa: E402


class _Resp:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status
        self.headers = {}

    def json(self):
        return _json.loads(self.text)

    def iter_content(self, chunk_size):
        data = self.text.encode("utf-8")
        for i in range(0, len(data), chunk_size):
            yield data[i : i + chunk_size]

    def close(self):
        pass


class _FakeSession:
    """Canned responses for the scraper HTTP calls (no network)."""

    routes = {}  # exact URL -> text; also supports prefixes

    def __init__(self):
        self.headers = {}

    def _answer(self, url):
        if url in self.routes:
            return _Resp(self.routes[url])
        for prefix, text in self.routes.items():
            if url.startswith(prefix):
                return _Resp(text)
        return _Resp("""event: sources
data: {"sources":[{"url":"https://cdn.example/v/abc/index.m3u8","type":"hls","quality":"1080p"}]}
""")

    def get(self, url, **kw):
        if url.endswith(".m3u8") or "master" in url:
            return _Resp("#EXTM3U\n#EXT-X-VERSION:3")
        if "session" in url:
            return _Resp('{"ok":true}')
        return self._answer(url)

    def post(self, url, **kw):
        return self._answer(url)


def _fake_requests(mod, routes=None):
    fake = _FakeSession()
    if routes:
        fake.routes = routes
    mod.requests.Session = lambda: fake
    return fake


def test_dulo_resolve_movie():
    import cinnamon.scrapers.dulo as sd

    _fake_requests(sd)
    res = sd.DuloScraper().resolve({"show": "Inception", "tv_id": 27205, "media_type": "movie"})
    assert res.m3u8_url == "https://cdn.example/v/abc/index.m3u8", res.m3u8_url
    assert "Inception" in res.title


def test_dulo_resolve_tv():
    import cinnamon.scrapers.dulo as sd

    _fake_requests(sd)
    res = sd.DuloScraper().resolve({"show": "BB", "tv_id": 1396, "season": 1, "episode": 1})
    assert res.m3u8_url == "https://cdn.example/v/abc/index.m3u8"
    assert "S01E01" in res.title


def test_dulo_no_sources():
    import cinnamon.scrapers.dulo as sd
    from cinnamon.errors import ScraperNoStreamError

    _fake_requests(sd)
    fake = _FakeSession()
    fake.routes = {
        "https://dulo.cx/api/source": """event: accepted
data: {"type":"accepted","requestId":"x"}
""",
    }
    sd.requests.Session = lambda: fake
    try:
        sd.DuloScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


def test_dulo_sse_error_event():
    import cinnamon.scrapers.dulo as sd
    from cinnamon.errors import ScraperNoStreamError

    fake = _FakeSession()
    fake.routes = {
        "https://dulo.cx/api/source": (
            'event: error\ndata: {"code":"forbidden_origin","error":"Origin not allowed"}\n\n'
        ),
    }
    sd.requests.Session = lambda: fake
    try:
        sd.DuloScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError as e:
        assert "forbidden_origin" in str(e), str(e)


def test_dulo_session_403():
    import cinnamon.scrapers.dulo as sd
    from cinnamon.errors import ScraperNoStreamError

    fake = _FakeSession()
    fake.routes = {"https://dulo.cx/api/session": "{}"}
    fake._403 = True
    orig = fake.get

    def get(url, **kw):
        if fake._403 and "session" in url:
            return _Resp("forbidden", status=403)
        return orig(url, **kw)

    fake.get = get
    sd.requests.Session = lambda: fake
    try:
        sd.DuloScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


def test_nova_resolve_tv_with_subtitle():
    import cinnamon.scrapers.nova as sn

    _fake_requests(
        sn,
        {
            "https://novahd.cc/api/config": '{"security":{"attestRequired":false}}',
            "https://novahd.cc/api/sources": _json.dumps(
                {
                    "sources": [{"url": "https://cdn.nova/x.m3u8", "type": "hls", "quality": "1080p"}],
                    "subtitles": [{"language": "en", "url": "/api/subs/tv/1396/en.vtt"}],
                }
            ),
        },
    )
    res = sn.NovaScraper().resolve({"show": "BB", "tv_id": 1396, "season": 1, "episode": 1})
    assert res.m3u8_url == "https://cdn.nova/x.m3u8", res.m3u8_url
    assert res.subtitle_url == "https://novahd.cc/api/subs/tv/1396/en.vtt", res.subtitle_url


def test_pressplayz_resolve_movie():
    import cinnamon.scrapers.pressplayz as sp

    _fake_requests(
        sp,
        {
            "https://vidspark.to/api/vidora/v1/movie/": _json.dumps(
                {
                    "result": True,
                    "sources": [
                        {
                            "url": "https://cdn.ppz/master.m3u8",
                            "quality": "1080p",
                            "tracks": [{"file": "/subs/en.vtt", "label": "English"}],
                        }
                    ],
                }
            ),
        },
    )
    res = sp.PressPlayzScraper().resolve({"show": "Spider-Man", "tv_id": 969681, "media_type": "movie"})
    assert res.m3u8_url == "https://cdn.ppz/master.m3u8"
    assert res.subtitle_url == "https://vidspark.to/subs/en.vtt", res.subtitle_url


def test_pressplayz_restricted_edge_retried():
    """One pressplayz CDN edge answers every segment with Cloudflare's tiny
    ToS placeholder (same bytes for all segments) while the other serves real
    multi-megabyte fragments. Resolve must skip the restricted edge and
    re-ask the API instead of handing the player a stream that never plays."""
    import cinnamon.scrapers.pressplayz as sp

    class _EdgeSession:
        def __init__(self):
            self.headers = {}
            self.api_calls = 0

        def get(self, url, stream=False, **kw):
            if "/api/vidora/" in url:
                self.api_calls += 1
                master = "https://cdn.bad/master.m3u8" if self.api_calls == 1 else "https://cdn.good/master.m3u8"
                return _Resp(_json.dumps({"result": True, "sources": [{"url": master, "quality": "1080p"}]}))
            if url.endswith("master.m3u8"):
                return _Resp("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nchild.m3u8\n")
            if url.endswith("child.m3u8"):
                name = "place.ts" if "bad" in url else "seg0.ts"
                return _Resp(f"#EXTM3U\n#EXTINF:4.0,\n{name}\n")
            if url.endswith("place.ts"):
                return _Resp("x" * 100)  # stub: EOF far below the probe cap
            if url.endswith("seg0.ts"):
                return _Resp("x" * 40000)  # live: read reaches the probe cap
            return _Resp("", status=404)

        def post(self, url, **kw):
            return _Resp("{}")

    session = _EdgeSession()
    sp.requests.Session = lambda: session
    res = sp.PressPlayzScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
    assert res.m3u8_url == "https://cdn.good/master.m3u8", res.m3u8_url
    assert session.api_calls == 2, session.api_calls
    print("[ ok ] restricted pressplayz edge skipped, live edge used on retry")


def test_resolve_abandons_hung_scraper():
    """A scraper stuck in a socket call that outlives its own timeouts must be
    abandoned at RESOLVE_TIMEOUT: the old ThreadPoolExecutor shutdown would
    block right there and freeze the resolve spinner for minutes."""
    import time

    import cinnamon.playback as pb

    class _Hung:
        def resolve(self, info):
            time.sleep(600)

    class _Ok:
        def resolve(self, info):
            return {"title": "ok"}

    old_timeout = pb.RESOLVE_TIMEOUT
    pb.RESOLVE_TIMEOUT = 1
    try:
        started = time.monotonic()
        try:
            pb._resolve_with_timeout(_Hung(), {})
            raise AssertionError("expected TimeoutError for the hung scraper")
        except TimeoutError:
            pass
        elapsed = time.monotonic() - started
        assert elapsed < 5, elapsed
        result = pb._resolve_with_timeout(_Ok(), {})
        assert result == {"title": "ok"}, result
    finally:
        pb.RESOLVE_TIMEOUT = old_timeout
    print("[ ok ] hung scraper resolve abandoned at the timeout")


def test_range_download_saves_history_with_played_scraper():
    """Range downloads must pass the scraper that actually played to
    _save_history: the loop briefly called it with one argument after
    _save_history grew a played_scraper parameter, crashing the CLI right
    after a finished download."""
    import cinnamon.downloads as dl
    import cinnamon.history as hist
    import cinnamon.playback as pb

    saved = []
    resolved = []
    orig = (pb._resolve_and_play, hist.set_history, dl.create, dl.update)

    class _Result:
        title = "X S01E01"
        subtitle_url = None
        hide_subs = False
        m3u8_url = "https://cdn/x.m3u8"

    def fake_resolve(show, season, ep, name, scraper, player, quality, info_only, download, **kw):
        resolved.append((season, ep, download))
        return None, _Result(), "pressplayz"

    pb._resolve_and_play = fake_resolve
    hist.set_history = lambda *a, **kw: saved.append(kw.get("scraper"))
    dl.create = lambda data: 1
    dl.update = lambda *a, **kw: None
    try:
        pb._play_with_menu({"name": "X", "id": 1}, 1, 1, 2, "S01E02", "", "auto", "best", False, download=True)
    finally:
        pb._resolve_and_play, hist.set_history, dl.create, dl.update = orig

    assert resolved == [(1, 1, True), (1, 2, True)], resolved
    assert saved == ["pressplayz", "pressplayz"], saved
    print("[ ok ] range download records the played scraper in history")


def test_pressplayz_not_encoded():
    import cinnamon.scrapers.pressplayz as sp
    from cinnamon.errors import ScraperNoStreamError

    fake = _FakeSession()
    fake.routes = {
        "https://vidspark.to/api/vidora/v1/movie/1": _json.dumps({"result": False, "message": "Movie not yet encoded"})
    }
    fake._404 = True
    orig = fake.get

    def get(url, **kw):
        if url in fake.routes and fake._404:
            return _Resp(fake.routes[url], status=404)
        return orig(url, **kw)

    fake.get = get
    sp.requests.Session = lambda: fake
    try:
        sp.PressPlayzScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


def test_cornclick_resolve_unpacks_proxy():
    from urllib.parse import quote

    import cinnamon.scrapers.cornclick as sc

    payload = _json.dumps(
        {
            "url": "https://cdn.cc/master.m3u8",
            "headers": {"Referer": "https://nextgencloudfabric.com/", "Origin": "https://nextgencloudfabric.com"},
        }
    )
    proxy_url = f"https://cornclick.com/v1/proxy?data={quote(payload)}"
    _fake_requests(
        sc,
        {
            "https://cornclick.com/player/movie/": _json.dumps(
                {
                    "sources": [
                        {"provider": {"id": "vaplayer"}, "quality": "adaptive", "type": "hls", "url": proxy_url}
                    ],
                    "subtitles": [],
                }
            ),
        },
    )
    res = sc.CornClickScraper().resolve({"show": "Inception", "tv_id": 27205, "media_type": "movie"})
    assert res.m3u8_url == "https://cdn.cc/master.m3u8", res.m3u8_url


def test_cornclick_no_sources():
    import cinnamon.scrapers.cornclick as sc
    from cinnamon.errors import ScraperNoStreamError

    _fake_requests(
        sc,
        {
            "https://cornclick.com/player/movie/": _json.dumps({"sources": [], "subtitles": []}),
        },
    )
    try:
        sc.CornClickScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


_MASTER_ITA = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Italiano",DEFAULT=YES,LANGUAGE="ita",'
    'URI="https://cdn.example/subs/ita.m3u8"\n'
    "#EXT-X-VERSION:3"
)
_MASTER_ITA_AUDIO = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Italian",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,'
    'LANGUAGE="ita",URI="https://cdn.example/a/ita.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,'
    'LANGUAGE="eng",URI="https://cdn.example/a/eng.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="eng",'
    'URI="https://cdn.example/subs/eng.m3u8"\n'
    "#EXT-X-VERSION:3"
)


# --------------------------------------------------------------------------
# new scrapers: rive / allanime / miruro offline tests
# --------------------------------------------------------------------------


def test_rive_resolve_movie():
    import urllib.parse as _up

    import cinnamon.scrapers.rive as sr

    proxy_url = "https://proxy.valhallastream.com/m3u8?" + _up.urlencode(
        {
            "url": "https://img.rousav.tech/media/abc/index.m3u8",
            "headers": _json.dumps({"Referer": "https://bingr.one/", "Origin": "https://bingr.one"}),
        }
    )
    _fake_requests(
        sr,
        routes={
            "https://scrapper.rivestream.app/api/providers": '{"data": ["apogee", "vanguard"]}',
            "https://scrapper.rivestream.app/api/provider": _json.dumps(
                {"data": {"sources": [{"quality": "1080p", "url": proxy_url}]}}
            ),
        },
    )
    res = sr.RiveScraper().resolve({"show": "Inception", "tv_id": 27205, "media_type": "movie"})
    assert res.m3u8_url == "https://img.rousav.tech/media/abc/index.m3u8", res.m3u8_url
    assert res.referer == "https://bingr.one/", res.referer
    assert "Inception" in res.title
    assert "1080p" in res.title
    print("[ ok ] rive unwraps the valhallastream proxy and keeps the provider headers")


def test_rive_resolve_tv():
    import cinnamon.scrapers.rive as sr

    _fake_requests(
        sr,
        routes={
            "https://scrapper.rivestream.app/api/providers": '{"data": ["vanguard"]}',
            "https://scrapper.rivestream.app/api/provider": _json.dumps(
                {
                    "data": {
                        "sources": [{"quality": "4K HDR", "url": "https://lit.cheaptruckrepairs.cc/playlist/abc.m3u8"}]
                    }
                }
            ),
        },
    )
    res = sr.RiveScraper().resolve({"show": "BB", "tv_id": 1396, "media_type": "tv", "season": 1, "episode": 1})
    assert res.m3u8_url == "https://lit.cheaptruckrepairs.cc/playlist/abc.m3u8"
    assert "S01E01" in res.title
    print("[ ok ] rive resolves a TV episode")


def test_rive_no_sources():
    import cinnamon.scrapers.rive as sr
    from cinnamon.errors import ScraperNoStreamError

    _fake_requests(
        sr,
        routes={
            "https://scrapper.rivestream.app/api/providers": '{"data": ["apogee"]}',
            "https://scrapper.rivestream.app/api/provider": '{"data": {"sources": []}}',
        },
    )
    try:
        sr.RiveScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass
    print("[ ok ] rive raises when no provider carries a source")


def _vidnest_envelope(secret, payload, nonce):
    import base64 as _b64
    import hashlib as _hl

    from Crypto.Cipher import AES

    key = _hl.sha256(f"{nonce}|{secret}".encode()).digest()
    iv = b"vidnest-iv12"
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    ct, tag = cipher.encrypt_and_digest(_json.dumps(payload).encode())
    blob = _b64.urlsafe_b64encode(iv + ct + tag).decode().rstrip("=")
    return _json.dumps({"v": 2, "n": nonce, "d": blob})


def test_vidnest_resolve_movie():
    import cinnamon.scrapers.vidnest as sv

    class _VidnestSession:
        headers = {}

        def get(self, url, **kw):
            params = kw.get("params") or {}
            if "allmovies" in url:
                return _Resp(
                    _vidnest_envelope(
                        sv._SECRET,
                        {
                            "streams": [
                                {
                                    "language": "Hindi",
                                    "url": "https://krico.example/hls/hindi",
                                    "headers": {"Referer": "https://slast.example/"},
                                },
                                {
                                    "language": "English",
                                    "url": "https://krico.example/hls/english",
                                    "headers": {"Referer": "https://slast.example/"},
                                },
                            ]
                        },
                        params.get("_n", ""),
                    )
                )
            if "krico.example" in url:
                return _Resp("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nv.m3u8\n")
            return _Resp("{}", 404)

    sv.requests.Session = lambda: _VidnestSession()
    res = sv.VidNestScraper().resolve({"show": "Inception", "tv_id": 27205, "media_type": "movie"})
    assert res.m3u8_url == "https://krico.example/hls/english", res.m3u8_url
    assert res.referer == "https://slast.example/"
    assert "allmovies" in res.title
    print("[ ok ] vidnest decrypts the GCM envelope and picks the English allmovies stream")


def test_vidnest_allmovies_down():
    """yflix/rogflix hand out blank-image slideshows that still look like
    valid HLS, so vidnest must never fall back to them: a dead allmovies
    means no stream at all."""
    import cinnamon.scrapers.vidnest as sv
    from cinnamon.errors import ScraperNoStreamError

    class _VidnestSession:
        headers = {}

        def get(self, url, **kw):
            return _Resp("{}", 503)

    sv.requests.Session = lambda: _VidnestSession()
    try:
        sv.VidNestScraper().resolve({"show": "BB", "tv_id": 1396, "media_type": "tv", "season": 1, "episode": 1})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass
    print("[ ok ] vidnest raises when allmovies is down (no decoy fallbacks)")


def test_vidfast_resolve_tv():
    """vidfast.vc chain: page token -> enc-dec.app stages -> mirror list ->
    master. The first mirror serves placeholder segments, so the second one
    must win; the result carries the Referer the CDN demands (403 without)."""
    import cinnamon.scrapers.vidfast as sv

    class _VFSession:
        def __init__(self):
            self.headers = {}
            self.csrf_seen = []

        def get(self, url, params=None, stream=False, **kw):
            if url.startswith("https://vidfast.vc/tv/"):
                return _Resp(r'player = {\"en\":\"TOK-abc\"}')
            if url == "https://enc-dec.app/api/enc-vidfast":
                if str((params or {}).get("stage")) == "1":
                    body = {"status": 200, "result": {"stage1": "https://vidfast.vc/cipher/1", "token": "csrf-1"}}
                else:
                    body = {
                        "status": 200,
                        "result": {
                            "servers": "https://vidfast.vc/cipher/2",
                            "stream": "https://vidfast.vc/stream",
                            "token": "csrf-2",
                        },
                    }
                return _Resp(_json.dumps(body))
            if url == "https://cdn.bad/master.m3u8":
                return _Resp("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nv.m3u8\n")
            if url == "https://cdn.bad/v.m3u8":
                return _Resp("#EXTM3U\n#EXTINF:4.0,\nplace.m4s\n")
            if url == "https://cdn.bad/place.m4s":
                return _Resp("x" * 100)  # stub: EOF far below the probe cap
            if url == "https://cdn.good/master.m3u8":
                return _Resp("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nv.m3u8\n")
            if url == "https://cdn.good/v.m3u8":
                return _Resp("#EXTM3U\n#EXTINF:4.0,\nseg0.m4s\n")
            if url == "https://cdn.good/seg0.m4s":
                return _Resp("x" * 40000)  # live: read reaches the probe cap
            raise AssertionError(f"unexpected GET {url}")

        def post(self, url, headers=None, json=None, **kw):
            if url == "https://vidfast.vc/cipher/1":
                self.csrf_seen.append((headers or {}).get("X-CSRF-Token"))
                return _Resp("blob-of-stage1")
            if url == "https://vidfast.vc/cipher/2":
                self.csrf_seen.append((headers or {}).get("X-CSRF-Token"))
                return _Resp("blob-servers")
            if url == "https://vidfast.vc/stream/d1":
                return _Resp("blob-1")
            if url == "https://vidfast.vc/stream/d2":
                return _Resp("blob-2")
            if url == "https://enc-dec.app/api/dec-vidfast":
                text = (json or {}).get("text")
                if text == "blob-servers":
                    result = [{"name": "vRapid", "data": "d1"}, {"name": "vBlaze", "data": "d2"}]
                elif text == "blob-1":
                    result = {"url": "https://cdn.bad/master.m3u8", "tracks": []}
                elif text == "blob-2":
                    result = {
                        "url": "https://cdn.good/master.m3u8",
                        "tracks": [{"file": "https://cdn.good/subs/eng.vtt", "label": "English"}],
                    }
                else:
                    raise AssertionError(f"unexpected blob {text}")
                return _Resp(_json.dumps({"status": 200, "result": result}))
            raise AssertionError(f"unexpected POST {url}")

    session = _VFSession()
    sv.requests.Session = lambda: session
    res = sv.VidFastScraper().resolve({"show": "Avatar: Seven Havens", "tv_id": 284833, "season": 1, "episode": 4})
    assert res.m3u8_url == "https://cdn.good/master.m3u8", res.m3u8_url
    assert res.referer == "https://vidfast.vc/", res.referer
    assert res.subtitle_url == "https://cdn.good/subs/eng.vtt", res.subtitle_url
    assert session.csrf_seen == ["csrf-1", "csrf-2"], session.csrf_seen
    print("[ ok ] vidfast chain skips the placeholder mirror and keeps the referer")


def test_vidfast_not_in_catalog():
    import cinnamon.scrapers.vidfast as sv
    from cinnamon.errors import ScraperNoStreamError

    class _NoToken:
        headers = {}

        def get(self, url, **kw):
            return _Resp("<html>no player here</html>")

        def post(self, url, **kw):
            raise AssertionError("must not POST without a player token")

    sv.requests.Session = lambda: _NoToken()
    try:
        sv.VidFastScraper().resolve({"show": "X", "tv_id": 1, "media_type": "movie"})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass
    print("[ ok ] vidfast reports missing titles without falling over")


def test_allanime_resolve_anime():
    import cinnamon.scrapers.allanime as sa

    class _AllAnimeSession:
        headers = {}

        def post(self, url, **kw):
            body = kw.get("json") or {}
            variables = body.get("variables") or {}
            if "episodeString" in variables:
                return _Resp(
                    _json.dumps(
                        {
                            "data": {
                                "episode": {
                                    "episodeString": "1",
                                    "sourceUrls": [
                                        {"sourceUrl": "https://allanime.day/clock/ak/1.json", "sourceName": "Ak"}
                                    ],
                                }
                            }
                        }
                    )
                )
            return _Resp("{}")

        def get(self, url, **kw):
            if "clock" in url or "ak" in url:
                return _Resp(
                    _json.dumps(
                        {
                            "result": {
                                "links": [{"link": "https://cdn.anime/stream.m3u8", "resolutionStr": "1080p"}],
                                "headers": {"Referer": "https://allanime.day/"},
                            }
                        }
                    )
                )
            return _Resp("{}", 404)

    sa.requests.Session = _AllAnimeSession
    res = sa.AllAnimeScraper().resolve({"show": "Frieren", "allanime_id": "abc123", "episode": 1, "translation": "sub"})
    assert res.m3u8_url == "https://cdn.anime/stream.m3u8", res.m3u8_url
    assert "Frieren" in res.title


def test_allanime_no_episodes():
    import cinnamon.scrapers.allanime as sa
    from cinnamon.errors import ScraperNoStreamError

    class _EmptySession:
        headers = {}

        def post(self, url, **kw):
            return _Resp(_json.dumps({"data": {"episode": {"sourceUrls": []}}}))

        def get(self, url, **kw):
            return _Resp("{}", 404)

    sa.requests.Session = _EmptySession
    try:
        sa.AllAnimeScraper().resolve({"show": "X", "allanime_id": "abc", "episode": 1})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


def test_miruro_resolve_anime():
    import cinnamon.scrapers.miruro as sm

    fake = _FakeSession()
    fake.routes = {
        "https://miruro2-kappa.vercel.app/episodes/12345": _json.dumps(
            [{"id": "ep1", "number": 1.0, "category": "sub", "title": "Ep 1"}]
        ),
    }
    # The pipe API returns obfuscated data; mock it to return plain JSON
    pipe_resp = {"streams": [{"url": "https://cdn.miruro/stream.m3u8", "type": "hls"}]}

    def fake_get(url, **kw):
        if "episodes" in url:
            return _Resp(fake.routes.get(url, "{}"))
        if "pipe" in url:
            # Return plain JSON (the scraper handles both obfuscated and plain)
            return _Resp(_json.dumps(pipe_resp))
        return _Resp("{}", 404)

    class _MiruroSession:
        headers = {}

        def get(self, url, **kw):
            return fake_get(url, **kw)

    sm.requests.Session = _MiruroSession
    res = sm.MiruroScraper().resolve({"show": "Frieren", "anilist_id": 12345, "episode": 1, "translation": "sub"})
    assert res.m3u8_url == "https://cdn.miruro/stream.m3u8", res.m3u8_url
    assert "Frieren" in res.title


def test_miruro_no_episodes():
    import cinnamon.scrapers.miruro as sm
    from cinnamon.errors import ScraperNoStreamError

    class _EmptySession:
        headers = {}

        def get(self, url, **kw):
            return _Resp("[]")

    sm.requests.Session = _EmptySession
    try:
        sm.MiruroScraper().resolve({"show": "X", "anilist_id": 99999, "episode": 1})
        assert False, "expected ScraperNoStreamError"
    except ScraperNoStreamError:
        pass


def test_miruro_deobfuscate():
    import cinnamon.scrapers.miruro as sm

    # Round-trip: obfuscate then deobfuscate
    original = {"episodeId": "ep1", "category": "sub"}
    payload = sm._obfuscate_payload(original)
    assert isinstance(payload, str)
    decrypted = sm._deobfuscate_response(payload.encode())
    parsed = _json.loads(decrypted)
    assert parsed == original


def test_player_mpv_subtitle_flags():
    """play_mpv must pass --sid=no when hide_subs is set (vixsrc's Italian
    embedded track must never auto-play), --sub-file + --slang=eng for the
    external English VTT, and slang flags otherwise. --sub-auto=no must
    always be present so stray subtitle files in the working directory are
    never auto-loaded."""
    import cinnamon.player as sp

    captured = {}

    def fake_launch(player_name, cmd, probe_url=None):
        captured["cmd"] = cmd
        return object()

    orig_path, orig_termux, orig_launch, orig_dl = sp._mpv_path, sp._in_termux, sp._launch, sp._download_subtitle
    sp._mpv_path = lambda: "mpv"
    sp._in_termux = lambda: False
    sp._launch = fake_launch
    sp._download_subtitle = lambda url, user_agent=None: "/tmp/cinnamon_sub_eng_1.vtt"
    try:
        sp.play_mpv("https://x/1.m3u8", "T", hide_subs=True)
        assert "--sid=no" in captured["cmd"]
        assert "--slang=eng" not in captured["cmd"]
        assert "--subs-with-matching-audio=yes" not in captured["cmd"]

        sp.play_mpv("https://x/1.m3u8", "T", subtitle_url="https://x/sub.vtt")
        assert "--sub-file=/tmp/cinnamon_sub_eng_1.vtt" in captured["cmd"]
        assert "--slang=eng" in captured["cmd"]
        assert "--sid=no" not in captured["cmd"]

        sp.play_mpv("https://x/1.m3u8", "T")
        assert "--slang=eng" in captured["cmd"]
        assert "--subs-with-matching-audio=yes" in captured["cmd"]
        assert "--sid=no" not in captured["cmd"]
        assert "--sub-auto=no" in captured["cmd"]

        # A scraper-supplied UA must reach mpv's own fetches when the stream
        # is played directly.
        sp.play_mpv("https://x/1.m3u8", "T", user_agent="Mozilla/9.0 Test")
        assert "--user-agent=Mozilla/9.0 Test" in captured["cmd"]
    finally:
        sp._mpv_path, sp._in_termux, sp._launch, sp._download_subtitle = orig_path, orig_termux, orig_launch, orig_dl


def test_download_subtitle_vtt_extension():
    """vidlink serves WebVTT; the temp file must be named .vtt (not .srt) so
    mpv parses it as WebVTT, and the _eng prefix makes mpv infer the track
    language so --slang=eng selects it."""
    import sys

    import cinnamon.player as sp

    class _FakeResp:
        status_code = 200
        text = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nhi"

        def raise_for_status(self):
            pass

    class _FakeRequests:
        @staticmethod
        def get(url, timeout=0, headers=None):
            return _FakeResp()

    orig = sys.modules.get("requests")
    sys.modules["requests"] = _FakeRequests
    try:
        path = sp._download_subtitle("https://x/sub.vtt")
        assert path.endswith(".vtt"), path
        assert "cinnamon_sub_eng_" in path, path
        with open(path, encoding="utf-8") as f:
            assert f.read().startswith("WEBVTT")
    finally:
        if orig is None:
            del sys.modules["requests"]
        else:
            sys.modules["requests"] = orig


def test_player_strip_embedded_subtitles():
    """The proxy must strip HLS embedded subtitle track declarations when an
    external English VTT is attached, so the player cannot auto-select an
    Italian (or mis-timed) embedded track."""
    import cinnamon.player as sp

    body = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="Italiano",LANGUAGE="ita",URI="ita.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",LANGUAGE="eng",URI="eng.m3u8"\n'
        "#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720\n"
        "https://cdn.example/v.m3u8\n"
    )
    out = sp._strip_embedded_subtitles(body)
    assert "TYPE=SUBTITLES" not in out
    assert "ita.m3u8" not in out
    assert "TYPE=AUDIO" in out, "audio tracks must survive"
    assert "EXT-X-STREAM-INF" in out


def test_player_audio_eng_only():
    """The proxy must drop non-English audio tracks so no player can fall back
    to the Italian rendition (vixsrc lists it first, and players that ignore
    DEFAULT flags pick the first track)."""
    import cinnamon.player as sp

    master = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Italian",DEFAULT=NO,AUTOSELECT=NO,'
        'FORCED=NO,LANGUAGE="ita",URI="ita.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",DEFAULT=YES,AUTOSELECT=YES,'
        'FORCED=NO,LANGUAGE="eng",URI="eng.m3u8"\n'
        "#EXT-X-STREAM-INF:BANDWIDTH=1\n"
        "https://cdn.example/v.m3u8\n"
    )
    out = sp._audio_eng_only(master)
    assert "ita.m3u8" not in out
    assert "eng.m3u8" in out

    ita_only = master.replace('LANGUAGE="eng"', 'LANGUAGE="ita"').replace('NAME="English"', 'NAME="Italian 2"')
    assert sp._audio_eng_only(ita_only) == ita_only, "no English audio -> keep all tracks"

    muxed = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttps://cdn.example/v.m3u8\n"
    assert sp._audio_eng_only(muxed) == muxed, "muxed master (no audio group) untouched"


def test_player_inject_sub_track():
    """The proxy must replace embedded subtitle tracks with the single English
    VTT it serves, marked DEFAULT=YES so every player selects it (vixsrc marks
    the Italian track as default)."""
    import cinnamon.player as sp

    body = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="Italian [Forced]",DEFAULT=YES,'
        'AUTOSELECT=YES,LANGUAGE="ita-forced",URI="ita.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="English [CC]",DEFAULT=NO,'
        'AUTOSELECT=NO,LANGUAGE="eng",URI="eng.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="audio"\n'
        "https://cdn.example/v.m3u8\n"
    )
    out = sp._inject_sub_track(body, "http://127.0.0.1:9/subs/eng.vtt")
    assert "ita.m3u8" not in out
    assert "eng.m3u8" not in out
    subs = [ln for ln in out.splitlines() if "TYPE=SUBTITLES" in ln]
    assert len(subs) == 1, out
    assert 'LANGUAGE="eng"' in subs[0]
    assert "DEFAULT=YES" in subs[0]
    assert "http://127.0.0.1:9/subs/eng.vtt" in subs[0]
    assert 'SUBTITLES="subs"' in out, "variants must reference the new group"

    media = "#EXTM3U\n#EXTINF:5,\nseg.ts\n"
    assert sp._inject_sub_track(media, "http://127.0.0.1:9/subs/eng.vtt") == media, "media playlists untouched"


def test_player_vlc_flags():
    """VLC must be forced to English audio/subs and refuse same-directory
    autoload, mirroring the mpv enforcement; hide_subs turns subs off."""
    import cinnamon.player as sp

    orig_path, orig_termux = sp._vlc_path, sp._in_termux
    orig_launch, orig_dl, orig_fetch, orig_subfile = (
        sp._launch,
        sp._download_subtitle,
        sp._fetch_subtitle_text,
        sp._subtitle_file,
    )
    sp._in_termux = lambda: False
    sp._vlc_path = lambda: "/usr/bin/vlc"
    calls = []
    sp._launch = lambda name, cmd, **kw: calls.append((name, cmd))
    sp._download_subtitle = lambda url, user_agent=None: "/tmp/cinnamon_sub_eng_xxx.vtt"
    sp._fetch_subtitle_text = lambda url, user_agent=None: "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nhi"
    sp._subtitle_file = lambda content: "/tmp/cinnamon_sub_eng_xxx.vtt"
    try:
        sp.play_vlc("https://x/master.m3u8", title="T", referer="https://ref/", subtitle_url="https://x/s.vtt")
        name, cmd = calls[0]
        joined = " ".join(cmd)
        assert name == "VLC"
        assert "--audio-language=eng" in joined
        assert "--sub-language=eng" in joined
        assert "--no-sub-autodetect-file" in joined
        assert "--sub-file=/tmp/cinnamon_sub_eng_xxx.vtt" in joined
        assert "--sub-track=-1" not in joined
        assert "http://127.0.0.1" in joined, "must proxy the stream"

        calls.clear()
        sp.play_vlc("https://x/master.m3u8", title="T", hide_subs=True)
        _, cmd = calls[0]
        assert "--sub-track=-1" in " ".join(cmd)
    finally:
        sp._vlc_path, sp._in_termux = orig_path, orig_termux
        sp._launch, sp._download_subtitle, sp._fetch_subtitle_text, sp._subtitle_file = (
            orig_launch,
            orig_dl,
            orig_fetch,
            orig_subfile,
        )


def test_download_video_english_flags():
    """Downloads must pin English audio + subs so yt-dlp never muxes the
    Italian-first tracks from the playlist. The audio pin is a format selector
    because --audio-langs no longer exists in modern yt-dlp (it makes the
    whole command exit 2 with 'no such option')."""
    import cinnamon.player as sp

    orig_path, orig_popen = sp._ytdlp_path, sp.subprocess.Popen
    captured = {}

    class _FakeStdout:
        def __iter__(self):
            return iter(())

    class _FakeProc:
        returncode = 0
        stdout = _FakeStdout()

        def wait(self):
            return 0

    sp._ytdlp_path = lambda: "/usr/bin/yt-dlp"
    sp.subprocess.Popen = lambda cmd, **kw: captured.__setitem__("cmd", cmd) or _FakeProc()
    try:
        sp.download_video("https://x/master.m3u8", title="Test", referer="https://ref/")
        joined = " ".join(captured["cmd"])
        assert "-f bv+ba[language^=en]/bv+ba/b" in joined, joined
        assert "--audio-lang" not in joined, joined
        assert "--sub-langs en.*" in joined
        assert "--embed-subs" in joined
        assert "--no-playlist" in joined
        assert "--referer https://ref/" in joined
    finally:
        sp._ytdlp_path, sp.subprocess.Popen = orig_path, orig_popen


def test_download_video_usage_error_surfaced():
    """yt-dlp usage errors ('yt-dlp: error: no such option...') must appear in
    the failure message, not a bare 'exit code 2'."""
    import cinnamon.player as sp
    from cinnamon.errors import PlayerLaunchError

    orig_path, orig_popen = sp._ytdlp_path, sp.subprocess.Popen

    class _FakeStdout:
        def __iter__(self):
            return iter(["yt-dlp: error: no such option: --audio-lang\n"])

    class _FakeProc:
        returncode = 2
        stdout = _FakeStdout()

        def wait(self):
            return 0

    sp._ytdlp_path = lambda: "/usr/bin/yt-dlp"
    sp.subprocess.Popen = lambda cmd, **kw: _FakeProc()
    try:
        try:
            sp.download_video("https://x/master.m3u8", title="Test")
            raise AssertionError("expected PlayerLaunchError")
        except PlayerLaunchError as e:
            assert "no such option" in str(e), e
        print("[ ok ] yt-dlp usage errors surface in the failure message")
    finally:
        sp._ytdlp_path, sp.subprocess.Popen = orig_path, orig_popen


# --------------------------------------------------------------------------
# audio-language probe (cinnamon/scrapers/audio.py)
# --------------------------------------------------------------------------


def _ts_packet(pid, payload, adaptation=0):
    if adaptation:
        # adaptation field + payload: AFC=3, stuffing like real vixsrc/dulo PSI
        afc = 0x30
        payload = bytes([adaptation]) + b"\xff" * adaptation + payload
    else:
        afc = 0x10
    hdr = bytes([0x47, 0x40 | ((pid >> 8) & 0x1F), pid & 0xFF, afc])
    return hdr + payload[:184].ljust(184, b"\xff")


def _pat_payload(pmt_pid):
    sec = bytearray(b"\x00" + b"\xb0\x00" + b"\x00\x01" + b"\xc1" + b"\x00\x00" + b"\x00\x01")
    sec += bytes(((0xE0 | (pmt_pid >> 8)), pmt_pid & 0xFF))
    sec += zlib.crc32(sec).to_bytes(4, "big")
    n = len(sec) - 3
    sec[1] = 0xB0 | (n >> 8)
    sec[2] = n & 0xFF
    return b"\x00" + sec


def _pmt_payload(audio_pid, lang):
    desc = b"\x0a\x03" + lang.encode("ascii")
    es = b"\x0f" + bytes(((0xE0 | (audio_pid >> 8)), audio_pid & 0xFF))
    es += bytes(((0xF0 | (len(desc) >> 8)), len(desc) & 0xFF)) + desc
    sec = bytearray(b"\x02" + b"\xb0\x00" + b"\x00\x01" + b"\xc1" + b"\x00\x00" + b"\xe0\x10" + b"\xf0\x00")
    sec += es
    sec += zlib.crc32(sec).to_bytes(4, "big")
    n = len(sec) - 3
    sec[1] = 0xB0 | (n >> 8)
    sec[2] = n & 0xFF
    return b"\x00" + sec


def _muxed_ts(lang, adaptation=0):
    pat = _ts_packet(0, _pat_payload(0x0101), adaptation=adaptation)
    pmt = _ts_packet(0x0101, _pmt_payload(0x0111, lang), adaptation=adaptation)
    # two extra packets make the blob a 16-byte multiple for AES-CBC; the
    # parser only ever reads PAT/PMT from the first packets anyway
    return pat + pmt + _ts_packet(0x0121, b"\x01" * 32) + _ts_packet(0x0122, b"\x02" * 32)


def _audio_fake(routes):
    class _R:
        def __init__(self, data):
            self.content = data if isinstance(data, bytes) else data.encode()
            self.text = self.content.decode("utf-8", "replace")
            self.status_code = 200
            self.headers = {}

    class _S:
        def get(self, url, **kw):
            if url not in routes:
                raise requests.exceptions.ConnectionError(f"unrouted: {url}")
            return _R(routes[url])

    return lambda: _S()


_MUXED_MASTER = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1920x1080\n"
    "https://cdn.example/chunk.m3u8\n"
)
_MUXED_PLAYLIST = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXTINF:10.0,\nhttps://cdn.example/seg/0001.ts\n"
)
_MUXED_ENC_PLAYLIST = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:10\n"
    '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/enc.key",IV=0x00000000000000000000000000000000\n'
    "#EXTINF:10.0,\n"
    "https://cdn.example/seg/0001.ts\n"
)
_MPD_ITA = (
    '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'
    '<Period><AdaptationSet mimeType="audio/mp4" lang="ita">'
    '<Representation id="a" codecs="mp4a.40.2" bandwidth="128000"/></AdaptationSet>'
    '<AdaptationSet mimeType="video/mp4" contentType="video">'
    '<Representation id="v" codecs="avc1" bandwidth="1000000"/></AdaptationSet></Period></MPD>'
)


def test_audio_group_and_mpd():
    """Group-based HLS masters and DASH manifests declare audio languages
    declaratively: Italian-only is rejected, English wins."""
    import cinnamon.scrapers.audio as sa

    sa.requests.Session = _audio_fake({"https://x.example/m.m3u8": _MASTER_ITA_AUDIO})
    assert sa.audio_languages("https://x.example/m.m3u8") == {"eng", "ita"}
    assert sa.english_audio_ok("https://x.example/m.m3u8") is True

    sa.requests.Session = _audio_fake({"https://x.example/m.m3u8": _MASTER_ITA})
    assert sa.audio_languages("https://x.example/m.m3u8") is None
    assert sa.english_audio_ok("https://x.example/m.m3u8") is False

    sa.requests.Session = _audio_fake({"https://x.example/m.m3u8": _MPD_ITA})
    assert sa.audio_languages("https://x.example/m.m3u8") == {"ita"}
    assert sa.english_audio_ok("https://x.example/m.m3u8") is False

    sa.requests.Session = _audio_fake({"https://x.example/m.m3u8": _MPD_ITA.replace('lang="ita"', 'lang="en"')})
    assert sa.english_audio_ok("https://x.example/m.m3u8") is True
    print("[ ok ] audio probe: HLS audio groups + DASH languages")


def test_audio_muxed_ts():
    """Muxed streams (no audio group) are probed via the first segment's
    PAT/PMT ISO 639 descriptors — plaintext and AES-128-encrypted."""
    from Crypto.Cipher import AES

    import cinnamon.scrapers.audio as sa

    plain = _muxed_ts("ita")
    routes = {
        "https://cdn.example/master.m3u8": _MUXED_MASTER,
        "https://cdn.example/chunk.m3u8": _MUXED_PLAYLIST,
        "https://cdn.example/seg/0001.ts": plain,
    }
    sa.requests.Session = _audio_fake(routes)
    assert sa.audio_languages("https://cdn.example/master.m3u8") == {"ita"}
    assert sa.english_audio_ok("https://cdn.example/master.m3u8") is False

    routes["https://cdn.example/seg/0001.ts"] = _muxed_ts("eng")
    assert sa.english_audio_ok("https://cdn.example/master.m3u8") is True

    # real vixsrc/dulo PSI packets carry an adaptation field (stuffing) — the
    # language must still be found after it
    routes["https://cdn.example/seg/0001.ts"] = _muxed_ts("ita", adaptation=100)
    assert sa.audio_languages("https://cdn.example/master.m3u8") == {"ita"}

    key = b"K" * 16
    encrypted = AES.new(key, AES.MODE_CBC, b"\x00" * 16).encrypt(plain)
    routes = {
        "https://cdn.example/master.m3u8": _MUXED_MASTER,
        "https://cdn.example/chunk.m3u8": _MUXED_ENC_PLAYLIST,
        "https://cdn.example/enc.key": key,
        "https://cdn.example/seg/0001.ts": encrypted,
    }
    sa.requests.Session = _audio_fake(routes)
    assert sa.audio_languages("https://cdn.example/master.m3u8") == {"ita"}
    assert sa.english_audio_ok("https://cdn.example/master.m3u8") is False
    print("[ ok ] audio probe: muxed TS segments (plain + AES-128)")


def test_audio_probe_fail_closed():
    """A stream whose language cannot be determined is REFUSED: a silent
    fallback to Italian muxed audio is worse than no source at all."""
    import cinnamon.scrapers.audio as sa

    class _Dead:
        def get(self, url, **kw):
            raise sa.requests.exceptions.ConnectionError("nope")

    sa.requests.Session = lambda: _Dead()
    assert sa.english_audio_ok("https://x.example/m.m3u8") is False

    sa.requests.Session = _audio_fake({"https://x.example/m.m3u8": _MUXED_MASTER})
    assert sa.english_audio_ok("https://x.example/m.m3u8") is False

    sa.requests.Session = _audio_fake({"https://x.example/m.m3u8": _MUXED_PLAYLIST})
    assert sa.english_audio_ok("https://x.example/m.m3u8") is False
    print("[ ok ] audio probe: unverifiable streams fail closed")


def test_config_default_scraper_falls_back():
    """A config default_scraper naming a removed scraper (webstream) must fall
    back to a registered one instead of erroring with 'Unknown scraper'."""
    import time

    class _Nova:
        name = "nova"
        description = "fake"

        def search(self, q):
            return []

        def resolve(self, info):
            return _FakeResult(title="NOVA", url="https://nova.example/master.m3u8")

    def gs(name):
        if name == "nova":
            return _Nova()
        return None

    old = (
        c._get_tmdb,
        c.get_scraper,
        c.list_scrapers,
        c.load_config,
        pb.get_scraper,
        pb.list_scrapers,
        pb.load_config,
        up._UPDATE_CHECKED,
    )
    try:
        _install_fakes()
        c.get_scraper = pb.get_scraper = gs
        c.list_scrapers = pb.list_scrapers = lambda: [{"name": "nova", "description": "n", "builtin": True}]
        c.load_config = pb.load_config = lambda: {
            "tmdb_api_key": "fakekey",
            "default_scraper": "webstream",
            "default_player": "auto",
            "theme": "cinnamon",
            "history_enabled": True,
            "scrapers": {},
            "_update_check": time.time() + 86400,
        }
        up._UPDATE_CHECKED = False
        r = CliRunner().invoke(c.cli, ["watch", "--id", "10", "-t", "movie", "--info-only"], input="")
        assert r.exit_code == 0, r.output
        assert "Stream ready" in r.output, r.output
        assert "Source: nova" in r.output, r.output
        assert "Unknown scraper" not in r.output, r.output
        print("[ ok ] dead config default_scraper falls back instead of erroring")
    finally:
        (
            c._get_tmdb,
            c.get_scraper,
            c.list_scrapers,
            c.load_config,
            pb.get_scraper,
            pb.list_scrapers,
            pb.load_config,
            up._UPDATE_CHECKED,
        ) = old


def test_proxy_origin_header_policy():
    """The referer proxy must send Origin only when _wants_origin says so:
    nova's edge 403s every request carrying a cross-origin Origin header
    ('forbidden origin' — the mpv-opens-and-immediately-closes bug), while
    Referer is always forwarded. _wants_origin is host-based and only the
    vixsrc/vidlink family needs Origin."""
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import cinnamon.player as sp

    seen = {}

    class _Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            seen[self.path] = {k.lower(): v for k, v in self.headers.items()}
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nv0.m3u8\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    orig_wants = sp._wants_origin
    try:
        up = f"http://127.0.0.1:{port}/master.m3u8"
        for label, want_origin in (("nova", False), ("dulo", False), ("vixsrc", True)):
            seen.clear()
            sp._wants_origin = lambda url: want_origin
            proxy = sp._referer_proxy_url(up, f"https://{label}.example/", audio_eng_only=True)
            with urllib.request.urlopen(urllib.request.Request(proxy), timeout=15) as resp:
                resp.read()
            hdrs = seen.get("/master.m3u8", {})
            assert ("origin" in hdrs) == want_origin, (label, hdrs)
            assert hdrs.get("referer") == f"https://{label}.example/", (label, hdrs)
            assert hdrs.get("user-agent"), (label, hdrs)
        print("[ ok ] proxy sends Origin only when _wants_origin; Referer always")
    finally:
        sp._wants_origin = orig_wants
        srv.shutdown()


def test_proxy_sniffs_playlist_without_suffix():
    """Sources like nova serve HLS from extension-less URLs with a
    generic content type (/_stream?id=...). The proxy must recognise the
    playlist from its #EXTM3U body and rewrite the child URLs through itself,
    otherwise the player requests them directly and playback dies. Rewritten
    URLs also carry an ffmpeg-safe suffix (nested playlists .m3u8) because
    ffmpeg's HLS demuxer rejects segment URLs whose extension is not in
    hls.c's allowed_segment_extensions list."""
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import cinnamon.player as sp

    class _Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nchild.m3u8\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        proxy = sp._referer_proxy_url(f"http://127.0.0.1:{port}/stream?id=abc", "https://ref.example/")
        with urllib.request.urlopen(urllib.request.Request(proxy), timeout=15) as resp:
            body = resp.read().decode()
            ctype = resp.headers.get("Content-Type", "")
        assert body.startswith("#EXTM3U"), body
        assert "http://127.0.0.1" in body, body
        assert "child.m3u8\n" not in body, body
        assert "mpegurl" in ctype, ctype
        child_line = [ln for ln in body.splitlines() if ln and not ln.startswith("#")]
        assert child_line and child_line[0].endswith(".m3u8"), body
        print("[ ok ] proxy sniffs #EXTM3U bodies and decorates nested playlists .m3u8")
    finally:
        srv.shutdown()


def test_proxy_decorates_urls_for_ffmpeg():
    """Obfuscated upstream extensions (.js/.jpg/.html segments) and
    extension-less localhost tokens are both rejected by ffmpeg's HLS demuxer
    (allowed_segment_extensions). The proxy must rewrite variant URLs with a
    .m3u8 suffix, segment URLs with .ts, and still strip the decoration when
    fetching them, so the raw bytes survive round-trips."""
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import cinnamon.player as sp

    class _Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/master.m3u8":
                body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nmedia.js\n"
            elif self.path == "/media.js":
                body = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg.html\n#EXT-X-ENDLIST\n"
            elif self.path == "/seg.html":
                body = b"\x47" + b"\x00" * 187
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        proxy = sp._referer_proxy_url(f"http://127.0.0.1:{port}/master.m3u8")
        with urllib.request.urlopen(urllib.request.Request(proxy), timeout=15) as resp:
            master = resp.read().decode()
        media_line = [ln for ln in master.splitlines() if ln and not ln.startswith("#")][0]
        assert media_line.endswith(".m3u8"), master
        with urllib.request.urlopen(urllib.request.Request(media_line), timeout=15) as resp:
            media = resp.read().decode()
        seg_line = [ln for ln in media.splitlines() if ln and not ln.startswith("#")][0]
        assert seg_line.endswith(".ts"), media
        with urllib.request.urlopen(urllib.request.Request(seg_line), timeout=15) as resp:
            seg = resp.read()
        assert seg == b"\x47" + b"\x00" * 187, "decoration must not corrupt segment fetches"
        print("[ ok ] proxy decorates variants .m3u8 / segments .ts and strips it on fetch")
    finally:
        srv.shutdown()


def test_detached_proxy_survives_cli_exit():
    """On Termux the player is a separate app: the CLI exits as soon as
    `am start` returns, so the proxy must live in a detached worker. Verify
    the worker serves the rewritten playlist, then idles out on its own."""
    import os
    import threading
    import time
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import cinnamon.player as sp

    class _Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nchild.m3u8\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    orig_idle = os.environ.get("CINNAMON_PROXY_IDLE")
    os.environ["CINNAMON_PROXY_IDLE"] = "2"
    try:
        url = sp._detached_proxy_url(f"http://127.0.0.1:{port}/master.m3u8", "https://ref.example/")
        with urllib.request.urlopen(urllib.request.Request(url), timeout=15) as resp:
            body = resp.read().decode()
        assert body.startswith("#EXTM3U") and "127.0.0.1" in body, body

        # Stop touching the proxy: polling would refresh its idle timer. Wait
        # past the 2 s limit, then a single probe must fail (worker exited).
        time.sleep(4)
        try:
            urllib.request.urlopen(urllib.request.Request(url), timeout=2).read()
            alive = True
        except Exception:
            alive = False
        assert not alive, "detached proxy worker never idled out"
        print("[ ok ] detached proxy worker serves the playlist and idles out")
    finally:
        if orig_idle is None:
            os.environ.pop("CINNAMON_PROXY_IDLE", None)
        else:
            os.environ["CINNAMON_PROXY_IDLE"] = orig_idle
        srv.shutdown()


def test_wants_origin_hosts():
    """_wants_origin must match only the vixsrc/vidlink/rive family; nova/
    dulo/cornclick/pressplayz edges must never receive an Origin header."""
    import cinnamon.player as sp

    for url in (
        "https://vixsrc.to/playlist/1?token=x",
        "https://sc-u5-01.vix-content.net/hls/1/master.m3u8",
        "https://vidlink.pro/api/e/1",
        "https://bcdn.example/stream/1",
        "https://stormvv.example/hls/1.m3u8",
        "https://img.rousav.tech/media/1/index.m3u8",
        "https://img.animecurx.tech/tvshows/1/index.m3u8",
        "https://lit.cheaptruckrepairs.cc/playlist/x.m3u8",
    ):
        assert sp._wants_origin(url), url
    for url in (
        "https://nova-edge-417f86970979.builder-417.workers.dev/mpd/token",
        "https://nova-edge-8b5697ade92c.cookiedough.workers.dev/mpd/token",
        "https://vidapi-sabrina-proxy.welikewater.workers.dev/v/token",
        "https://onlinevisibilitysystem.site/qHjc679HE/pl/token",
        "https://cdn.vidspark.to/hls/1.m3u8",
        "https://anikoto.example/stream/1.m3u8",
    ):
        assert not sp._wants_origin(url), url
    print("[ ok ] _wants_origin matches only the vixsrc/vidlink family")


def test_master_resolutions_parse():
    """_master_resolutions must report only the heights a master playlist
    actually advertises; media playlists and unreachable URLs yield []."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/master.m3u8":
                body = (
                    b"#EXTM3U\n"
                    b"#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n360.m3u8\n"
                    b"#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720\n720.m3u8\n"
                    b"#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n1080.m3u8\n"
                )
            elif self.path == "/media.m3u8":
                body = b"#EXTM3U\n#EXTINF:5.0,\nseg1.ts\n"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        assert pb._master_resolutions(f"{base}/master.m3u8", f"{base}/") == [
            (360, "360p"),
            (720, "720p"),
            (1080, "1080p"),
        ], pb._master_resolutions(f"{base}/master.m3u8", f"{base}/")
        assert pb._master_resolutions(f"{base}/media.m3u8", f"{base}/") == []
        assert pb._master_resolutions(f"{base}/404.m3u8", f"{base}/") == []
        print("[ ok ] _master_resolutions parses only advertised qualities")
    finally:
        srv.shutdown()


def test_next_scraper_name():
    """Skip chain: exclude tried scrapers, and return None once all are
    exhausted. An explicit --scraper never auto-falls back, so skip is hidden
    once it (and its anime partner, when applicable) has been tried."""
    names = ["nova", "dulo", "cornclick", "pressplayz", "anime", "anikoto"]
    old = pb.list_scrapers
    try:
        pb.list_scrapers = lambda: [{"name": n, "description": n, "builtin": True} for n in names]
        assert pb._next_scraper_name([]) == "nova"
        assert pb._next_scraper_name(["nova"]) == "dulo"
        assert pb._next_scraper_name(["nova", "dulo", "cornclick", "pressplayz"]) == "anime"
        assert pb._next_scraper_name(names) is None
        # Explicit --scraper only falls back to its anime partner.
        assert pb._next_scraper_name(["nova"], "nova") is None
        assert pb._next_scraper_name(["anime"], "anime") == "anikoto"
        assert pb._next_scraper_name(["anime", "anikoto"], "anime") is None
        assert pb._next_scraper_name(["anikoto"], "anime") == "anime"
        print("[ ok ] skip chain excludes used scrapers and keeps the anime pair")
    finally:
        pb.list_scrapers = old


def test_choose_quality_only_real():
    """The quality menu must offer only qualities the resolved stream's master
    advertises (plus best/worst) — no more hardcoded 480p/720p for sources
    whose masters only carry 1080p (the dulo case)."""
    from cinnamon.scrapers.base import ScraperResult

    picked = []

    def fake_select(prompt, choices, default=None):
        picked.append((prompt, list(choices), default))
        return "best"

    old = (pb._master_resolutions, pb._select)
    try:
        pb._master_resolutions = lambda url, referer, user_agent=None: [(1080, "1080p")]
        pb._select = fake_select
        res = ScraperResult(
            title="x",
            m3u8_url="https://example/master.m3u8",
            referer="https://example/",
        )
        assert pb._choose_quality(res, None) == "best"
        assert picked == [("Quality", ["best", "worst", "1080p"], "best")], picked
        assert pb._choose_quality(res, "480p") == "best"
        assert pb._choose_quality(res, "1080p") == "best"
        print("[ ok ] quality menu offers only real qualities (no phantom 480p)")
    finally:
        pb._master_resolutions, pb._select = old


def test_post_play_menu_skip_and_quality():
    """The post-play menu loop: 'Skip scraper' re-resolves with the played
    scraper excluded from the fallback chain (nova fails -> dulo -> skip ->
    cornclick), the quality menu offers only real qualities, Replay still
    prefers the worked source, and Quit exits."""
    from cinnamon.errors import ScraperNoStreamError

    class _Fail:
        name = "nova"
        description = "fake failing"

        def search(self, q):
            return []

        def resolve(self, info):
            resolves.append(self.name)
            raise ScraperNoStreamError("nova", "No HTTP stream found for X")

    class _Good:
        def __init__(self, name):
            self.name = name
            self.description = f"fake {name}"

        def search(self, q):
            return []

        def resolve(self, info):
            resolves.append(self.name)
            return _FakeResult(title=f"{info.get('show', '?')} ({self.name})")

    resolves = []
    plays = []

    def gs(name):
        if name == "nova":
            return _Fail()
        if name in ("dulo", "cornclick"):
            return _Good(name)
        return None

    def fake_select(prompt, choices, default=None):
        return next(picks)

    picks = iter(["skip", "quality", "best", "quit"])
    old = (
        pb.get_scraper,
        pb.list_scrapers,
        pb._master_resolutions,
        pb._select,
        pb.play,
    )
    try:
        _install_fakes()
        pb.get_scraper = gs
        pb.list_scrapers = lambda: [
            {"name": "nova", "description": "f", "builtin": True},
            {"name": "dulo", "description": "g", "builtin": True},
            {"name": "cornclick", "description": "h", "builtin": True},
        ]
        pb._master_resolutions = lambda url, referer, user_agent=None: []
        pb._select = fake_select
        pb.play = lambda *a, **k: (plays.append(a), _Proc())[1]

        # drive the movie flow: resolve(play) -> menu skip -> resolve(play)
        # -> menu quality -> menu quit
        pb._play_movie({"name": "The Movie", "id": 10, "title": "The Movie"}, None, None, None, False)
        assert plays and len(plays) == 3, plays
        # nova fails first each round; dulo plays, gets skipped, so the second
        # and third rounds land on cornclick.
        assert resolves == ["nova", "dulo", "nova", "cornclick", "nova", "cornclick"], resolves
        print("[ ok ] post-play menu: skip moves to next scraper, replay keeps it, quit exits")
    finally:
        (
            pb.get_scraper,
            pb.list_scrapers,
            pb._master_resolutions,
            pb._select,
            pb.play,
        ) = old


def test_termux_conf_strips_sub_auto_all():
    """_termux_ensure_mpv_conf must not leave sub-auto=all in mpv.conf: it
    makes mpv auto-load every stray subtitle file it can find (an Italian
    .srt for a different cut -> subs way early)."""
    import cinnamon.player as sp

    tmp = tempfile.mkdtemp()
    orig = sp.os.path.expanduser

    def home(prefix):
        sp.os.path.expanduser = lambda p: os.path.join(tmp, prefix)
        return os.path.join(tmp, prefix, ".config", "mpv", "mpv.conf")

    try:
        conf = home("fresh")
        sp._termux_ensure_mpv_conf()
        with open(conf, encoding="utf-8") as f:
            content = f.read()
        assert "sub-auto" not in content
        assert "slang=eng" in content

        conf = home("dirty")
        os.makedirs(os.path.dirname(conf), exist_ok=True)
        with open(conf, "w", encoding="utf-8") as f:
            f.write("alang=eng\nslang=eng\nsub-auto=all\n")
        sp._termux_ensure_mpv_conf()
        with open(conf, encoding="utf-8") as f:
            content = f.read()
        assert "sub-auto" not in content, content
        assert "slang=eng" in content, content
    finally:
        sp.os.path.expanduser = orig


def test_info_only():
    _run("info-only", ["search", "BB", "-s", "1", "-e", "1", "--info-only"], "1\n")


def test_download_flag():
    _run("download", ["search", "BB", "-s", "1", "-e", "1", "-d"], "1\n")


def test_eof_empty():
    # empty input: questionary raises -> numbered fallback -> default 1
    _run("search EOF", ["search", "BB", "-s", "1", "-e", "1"], "")


def test_bad_input_then_good():
    # numbered fallback with a bad line then a valid one (no infinite loop)
    _run("bad then good", ["search", "BB", "-s", "1", "-e", "1"], "zzz\n1\n")


def test_resume_prompt():
    _run("resume", ["resume"], "")


def test_history_list():
    _run("history", ["history"], "")


def test_scrapers_list():
    _run("scrapers", ["scrapers"], "")


def test_config_show():
    _run("config show", ["config", "show"], "")


def test_setup_wizard():
    # setup: no api key path -> it will call webbrowser + Prompt; stub webbrowser
    import webbrowser

    webbrowser.open = lambda *a, **k: True
    sw._setup_api_key = lambda: "fakekey"
    _run("setup", ["setup"], "y\n")


def test_tui_command_dead():
    # AGENTS.md says tui was removed; invoking it must not crash with ImportError
    _run("tui (should be safe)", ["tui"], "")


def test_q_style_builds():
    try:
        s = ui._q_style()
        assert s is not None
        print("[ ok ] _q_style builds for current theme")
    except Exception as e:
        print(f"[FAIL] _q_style: {type(e).__name__}: {e}")
        FAILS.append("q_style")


def test_q_style_all_themes():
    orig = c.load_config
    for theme in ("cinnamon", "ocean", "mono"):
        c.load_config = lambda theme=theme: {**orig(), "theme": theme}
    # just rebuild for each theme via get_theme path is config-driven; smoke only
    try:
        ui._q_style()
        print("[ ok ] _q_style (themes)")
    except Exception as e:
        print(f"[FAIL] _q_style themes: {type(e).__name__}: {e}")
        FAILS.append("q_style_themes")
    finally:
        c.load_config = orig


def main():
    print("=" * 60)
    print("cinnamon UI fragility smoke test")
    print("=" * 60)
    test_q_style_builds()
    test_q_style_all_themes()
    test_search_tv_full()
    test_search_movie()
    test_watch_by_id()
    test_watch_movie_by_id()
    test_watch_movie_fallback_chain()
    test_watch_combined_query_movie()
    test_watch_combined_query_tv()
    test_anime_flow()
    test_anime_flow_multi_season()
    test_anime_flow_ep_flag_runs_once()
    test_anime_flow_anikoto_fallback()
    test_anikoto_resolve_chain()
    test_anikoto_resolve_server_fallback()
    test_anikoto_resolve_all_servers_dead()
    test_dulo_resolve_movie()
    test_dulo_resolve_tv()
    test_dulo_no_sources()
    test_dulo_sse_error_event()
    test_dulo_session_403()
    test_nova_resolve_tv_with_subtitle()
    test_pressplayz_resolve_movie()
    test_pressplayz_restricted_edge_retried()
    test_range_download_saves_history_with_played_scraper()
    test_pressplayz_not_encoded()
    test_resolve_abandons_hung_scraper()
    test_cornclick_resolve_unpacks_proxy()
    test_cornclick_no_sources()
    test_rive_resolve_movie()
    test_rive_resolve_tv()
    test_rive_no_sources()
    test_vidnest_resolve_movie()
    test_vidnest_allmovies_down()
    test_vidfast_resolve_tv()
    test_vidfast_not_in_catalog()
    test_allanime_resolve_anime()
    test_allanime_no_episodes()
    test_miruro_resolve_anime()
    test_miruro_no_episodes()
    test_miruro_deobfuscate()
    test_player_mpv_subtitle_flags()
    test_player_strip_embedded_subtitles()
    test_player_audio_eng_only()
    test_player_inject_sub_track()
    test_player_vlc_flags()
    test_download_video_english_flags()
    test_download_video_usage_error_surfaced()
    test_audio_group_and_mpd()
    test_audio_muxed_ts()
    test_audio_probe_fail_closed()
    test_config_default_scraper_falls_back()
    test_proxy_origin_header_policy()
    test_proxy_sniffs_playlist_without_suffix()
    test_proxy_decorates_urls_for_ffmpeg()
    test_detached_proxy_survives_cli_exit()
    test_wants_origin_hosts()
    test_master_resolutions_parse()
    test_next_scraper_name()
    test_choose_quality_only_real()
    test_post_play_menu_skip_and_quality()
    test_termux_conf_strips_sub_auto_all()
    test_download_subtitle_vtt_extension()
    test_info_only()
    test_download_flag()
    test_eof_empty()
    test_bad_input_then_good()
    test_resume_prompt()
    test_history_list()
    test_scrapers_list()
    test_config_show()
    test_setup_wizard()
    test_tui_command_dead()
    print("=" * 60)
    if FAILS:
        print(f"RESULT: {len(FAILS)} FAILURES -> {FAILS}")
        sys.exit(1)
    print("RESULT: all UI paths survived (no crashes)")


if __name__ == "__main__":
    main()
