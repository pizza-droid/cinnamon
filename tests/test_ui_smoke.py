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

import requests
from click.testing import CliRunner

import cinnamon.cli as c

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
    name = "webstream"
    description = "fake"

    def search(self, q):
        return []

    def resolve(self, info):
        return _FakeResult(title=f"{info.get('show', '?')} E{info.get('episode', 1):02d}")


def _install_fakes():
    c._get_tmdb = lambda: _FakeTMDB()
    c.get_scraper = lambda name: _FakeScraper()
    c.list_scrapers = lambda: [{"name": "webstream", "description": "fake", "builtin": True}]
    c.play = lambda *a, **k: _Proc()
    c.download_video = lambda *a, **k: None
    c.ytdlp_install_hint = lambda: "python -m pip install yt-dlp"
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
        name = "webstream"
        description = "fake failing"

        def search(self, q):
            return []

        def resolve(self, info):
            raise ScraperNoStreamError("webstream", "No HTTP stream found for X")

    class _Good:
        name = "dulo"
        description = "fake good"

        def search(self, q):
            return []

        def resolve(self, info):
            return _FakeResult(title=f"{info.get('show', '?')} (Auto)")

    def gs(name):
        if name == "webstream":
            return _Fail()
        if name == "dulo":
            return _Good()
        return None

    old = (c._get_tmdb, c.get_scraper, c.list_scrapers)
    try:
        _install_fakes()
        c.get_scraper = gs
        c.list_scrapers = lambda: [
            {"name": "webstream", "description": "f", "builtin": True},
            {"name": "dulo", "description": "g", "builtin": True},
        ]
        r = CliRunner().invoke(c.cli, ["watch", "--id", "10", "-t", "movie", "--info-only"], input="")
        assert r.exit_code == 0, r.output
        assert "Stream ready" in r.output, r.output
        print("[ ok ] movie fallback chain (webstream fails -> dulo)")
    finally:
        c._get_tmdb, c.get_scraper, c.list_scrapers = old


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


def test_anime_flow_anikoto_fallback():
    # anidb has no match -> the anime command falls back to anikoto
    import cinnamon.anilist as al
    import cinnamon.scrapers.anikoto as sak
    import cinnamon.scrapers.anime as sa

    sa._find_show = lambda s, n: None
    sa._anidb_episodes = lambda s, aid: {}
    c._find_show_anidb = lambda s, d: None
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
    assert res.headers.get("Referer") == "https://nextgencloudfabric.com/"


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


_MASTER_ENG = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English [CC]",LANGUAGE="eng",'
    'URI="https://cdn.example/subs/cc.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="eng",'
    'URI="https://cdn.example/subs/eng.m3u8"\n'
    "#EXT-X-VERSION:3"
)
_MASTER_ENG_AUDIO = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Italian",DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,'
    'LANGUAGE="ita",URI="https://cdn.example/a/ita.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,'
    'LANGUAGE="eng",URI="https://cdn.example/a/eng.m3u8"\n'
    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="eng",'
    'URI="https://cdn.example/subs/eng.m3u8"\n'
    "#EXT-X-VERSION:3"
)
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
_VIDLINK_STREAM = _json.dumps(
    {
        "stream": {
            "alternates": {"dash": {"playlist": "https://cdn.example/dash/manifest.mpd"}},
            "captions": [
                {"language": "ita", "url": "https://cdn.example/subs/ita.vtt"},
                {"language": "eng", "url": "https://cdn.example/subs/eng.vtt"},
            ],
        }
    }
)


class _WebRecSession(_FakeSession):
    """Records requested URLs; serves the given vixsrc master and its
    English subtitle playlist."""

    def __init__(self):
        super().__init__()
        self.requested = []

    def get(self, url, **kw):
        self.requested.append(url)
        if url.startswith("https://play.example/"):
            return _Resp(self.master)
        if url.startswith("https://cdn.example/subs/"):
            return _Resp("#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:3472,\nhttps://cdn.example/subs/eng.vtt\n")
        return super().get(url, **kw)


def _webstream_resolve(master=_MASTER_ENG, vixsrc_ok=True, movie=False):
    import cinnamon.scrapers.webstream as sw

    fake = _WebRecSession()
    fake.master = master
    routes = {
        "https://vixsrc.to/api/": _json.dumps({"src": "/embed/tv/xyz" if not movie else "/embed/movie/xyz"}),
        "https://vixsrc.to/embed/": (
            'var data = {"token":"tok","expires":"12345", url: "https://play.example/master.m3u8"};'
        ),
        "https://vidlink.pro/api/b/": _VIDLINK_STREAM,
    }
    if not vixsrc_ok:
        routes["https://vixsrc.to/api/"] = _json.dumps({"src": None})
    fake.routes = routes
    sw.requests.Session = lambda: fake
    info = {"show": "BB", "tv_id": 1396, "season": 1, "episode": 1}
    if movie:
        info = {"show": "Inception", "tv_id": 27205, "media_type": "movie"}
    return sw.WebStreamScraper().resolve(info), fake


def test_webstream_english_only():
    """webstream must only ever request/pass English: every vixsrc URL
    carries lang=en, vidlink pins audio=eng&subLang=eng, and the English
    subtitle track is the plain dialogue one, never a [CC] duplicate."""
    import cinnamon.scrapers.webstream as sw

    # vixsrc with English tracks -> vixsrc video + its own English VTT
    res, fake = _webstream_resolve()
    assert res.m3u8_url.startswith("https://play.example/master.m3u8?"), res.m3u8_url
    assert "lang=en" in res.m3u8_url, res.m3u8_url
    assert res.subtitle_url == "https://cdn.example/subs/eng.vtt", res.subtitle_url
    assert res.hide_subs is False
    assert not any(u.startswith("https://vidlink.pro") for u in fake.requested), "vidlink must not be consulted"
    for url in fake.requested:
        if "cdn.example/subs" in url:
            continue  # the English subtitle track itself carries no lang pin
        assert "lang=en" in url or "audio=eng" in url, f"non-English request: {url}"

    # vixsrc dead -> vidlink video, no captions (third-party subs are never used)
    res, fake = _webstream_resolve(vixsrc_ok=False)
    assert res.m3u8_url == "https://cdn.example/dash/manifest.mpd", res.m3u8_url
    assert res.subtitle_url is None
    assert res.hide_subs is False
    for url in fake.requested:
        assert "lang=en" in url or "audio=eng" in url, f"non-English request: {url}"
    assert any("audio=eng" in u and "subLang=eng" in u for u in fake.requested), "vidlink must pin audio=eng"
    assert all("ita" not in u for u in fake.requested), f"Italian URL requested: {fake.requested}"

    assert sw._vixsrc_english_sub_url(_MASTER_ENG) == "https://cdn.example/subs/eng.m3u8", "must prefer non-CC track"
    assert sw._vixsrc_english_sub_url(_MASTER_ITA) is None
    cc_only = '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="English [CC]",LANGUAGE="ENG",URI="cc.m3u8"'
    assert sw._vixsrc_english_sub_url(cc_only) == "cc.m3u8"

    fake = _WebRecSession()
    assert sw._vixsrc_sub_vtt_url(fake, "https://cdn.example/subs/eng.m3u8") == "https://cdn.example/subs/eng.vtt"
    fake.routes = {"https://down.example/nope": "#EXTM3U\n#EXT-X-VERSION:3"}
    assert sw._vixsrc_sub_vtt_url(fake, "https://down.example/nope") is None


def test_webstream_subtitle_pairing():
    """vixsrc streams are rejected unless English audio is on the table, so
    an Italian rendition can never reach the player:
    - muxed audio + English subs -> vixsrc + its own English VTT
    - muxed audio + only Italian subs -> rejected -> vidlink fallback
    - audio group with Italian as default -> rejected -> vidlink fallback
    - audio group, English default -> vixsrc + English VTT"""
    import cinnamon.scrapers.webstream as sw

    # muxed audio (no audio group) + English subs -> vixsrc + English VTT
    res, _ = _webstream_resolve()
    assert res.m3u8_url.startswith("https://play.example/master.m3u8?"), res.m3u8_url
    assert res.subtitle_url == "https://cdn.example/subs/eng.vtt", res.subtitle_url
    assert res.hide_subs is False

    # audio group with English as default -> vixsrc + English VTT
    res, _ = _webstream_resolve(master=_MASTER_ENG_AUDIO)
    assert res.m3u8_url.startswith("https://play.example/master.m3u8?"), res.m3u8_url
    assert res.subtitle_url == "https://cdn.example/subs/eng.vtt", res.subtitle_url
    assert res.hide_subs is False

    # muxed audio + only Italian subs -> rejected, vidlink fallback
    res, _ = _webstream_resolve(master=_MASTER_ITA)
    assert res.m3u8_url == "https://cdn.example/dash/manifest.mpd", res.m3u8_url
    assert res.subtitle_url is None

    # audio group with Italian as default -> rejected, vidlink fallback
    res, _ = _webstream_resolve(master=_MASTER_ITA_AUDIO)
    assert res.m3u8_url == "https://cdn.example/dash/manifest.mpd", res.m3u8_url
    assert res.subtitle_url is None

    # movie path follows the same rules
    res, _ = _webstream_resolve(master=_MASTER_ENG_AUDIO, movie=True)
    assert res.m3u8_url.startswith("https://play.example/master.m3u8?"), res.m3u8_url
    assert res.subtitle_url == "https://cdn.example/subs/eng.vtt", res.subtitle_url

    res, _ = _webstream_resolve(master=_MASTER_ITA, movie=True)
    assert res.m3u8_url == "https://cdn.example/dash/manifest.mpd", res.m3u8_url
    assert res.subtitle_url is None

    assert sw._vixsrc_audio_ok(_MASTER_ENG) is True
    assert sw._vixsrc_audio_ok(_MASTER_ENG_AUDIO) is True
    assert sw._vixsrc_audio_ok(_MASTER_ITA) is False
    assert sw._vixsrc_audio_ok(_MASTER_ITA_AUDIO) is False
    ita_only_audio = (
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Italiano",DEFAULT=YES,AUTOSELECT=YES,LANGUAGE="ita",URI="i.m3u8"'
    )
    assert sw._vixsrc_audio_ok(ita_only_audio) is False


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
    sp._download_subtitle = lambda url: "/tmp/cinnamon_sub_eng_1.vtt"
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
    sp._download_subtitle = lambda url: "/tmp/cinnamon_sub_eng_xxx.vtt"
    sp._fetch_subtitle_text = lambda url: "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nhi"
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
    Italian-first tracks from the playlist."""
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
        assert "--audio-lang eng" in joined
        assert "--sub-langs en.*" in joined
        assert "--embed-subs" in joined
        assert "--no-playlist" in joined
        assert "--referer https://ref/" in joined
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
_ITA_ONLY_AUDIO = (
    "#EXTM3U\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Italian",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,'
    'LANGUAGE="ita",URI="https://cdn.example/a/ita.m3u8"\n'
    "#EXT-X-VERSION:3"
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


def test_audio_chain_rejection():
    """A resolved stream whose English audio cannot be proven is rejected and
    the fallback chain continues; the final Source reflects the winner."""
    import cinnamon.scrapers.audio as sa

    class _Italian:
        name = "webstream"
        description = "fake ita"

        def search(self, q):
            return []

        def resolve(self, info):
            return _FakeResult(title="ITA", url="https://ita.example/master.m3u8")

    class _Unverifiable:
        name = "nova"
        description = "fake muxed"

        def search(self, q):
            return []

        def resolve(self, info):
            return _FakeResult(title="MUXED", url="https://mux.example/master.m3u8")

    class _Good:
        name = "dulo"
        description = "fake good"

        def search(self, q):
            return []

        def resolve(self, info):
            return _FakeResult(title="ENG", url="https://eng.example/master.m3u8")

    def gs(name):
        if name == "webstream":
            return _Italian()
        if name == "nova":
            return _Unverifiable()
        if name == "dulo":
            return _Good()
        return None

    sa.requests.Session = _audio_fake(
        {
            "https://ita.example/master.m3u8": _ITA_ONLY_AUDIO,
            "https://mux.example/master.m3u8": _MUXED_MASTER,
            "https://eng.example/master.m3u8": _MASTER_ENG_AUDIO,
        }
    )
    old = (c._get_tmdb, c.get_scraper, c.list_scrapers, c.english_audio_ok)
    try:
        _install_fakes()
        c.get_scraper = gs
        c.list_scrapers = lambda: [
            {"name": "webstream", "description": "f", "builtin": True},
            {"name": "nova", "description": "m", "builtin": True},
            {"name": "dulo", "description": "g", "builtin": True},
        ]
        c.english_audio_ok = sa.english_audio_ok
        r = CliRunner().invoke(c.cli, ["watch", "--id", "10", "-t", "movie", "--info-only"], input="")
        assert r.exit_code == 0, r.output
        assert "Stream ready" in r.output, r.output
        assert "Source: dulo" in r.output, r.output
        assert "Source: webstream" not in r.output, r.output
        assert "Source: nova" not in r.output, r.output
        print("[ ok ] resolve chain rejects Italian + unverifiable audio -> next scraper")
    finally:
        c._get_tmdb, c.get_scraper, c.list_scrapers, c.english_audio_ok = old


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
    c._setup_api_key = lambda: "fakekey"
    _run("setup", ["setup"], "y\n")


def test_tui_command_dead():
    # AGENTS.md says tui was removed; invoking it must not crash with ImportError
    _run("tui (should be safe)", ["tui"], "")


def test_q_style_builds():
    try:
        s = c._q_style()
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
        c._q_style()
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
    test_pressplayz_not_encoded()
    test_cornclick_resolve_unpacks_proxy()
    test_cornclick_no_sources()
    test_webstream_english_only()
    test_webstream_subtitle_pairing()
    test_player_mpv_subtitle_flags()
    test_player_strip_embedded_subtitles()
    test_player_audio_eng_only()
    test_player_inject_sub_track()
    test_player_vlc_flags()
    test_download_video_english_flags()
    test_audio_group_and_mpd()
    test_audio_muxed_ts()
    test_audio_probe_fail_closed()
    test_audio_chain_rejection()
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
