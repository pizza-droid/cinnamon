import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from .errors import PlayerLaunchError, PlayerNotFoundError


def _in_termux():
    return bool(os.environ.get("TERMUX_VERSION")) or os.path.isdir("/data/data/com.termux")


def _platform_os():
    if _in_termux():
        return "termux"
    return sys.platform


def _platform_ua():
    if _platform_os() == "win32":
        return "Windows NT 10.0; Win64; x64"
    if _platform_os() == "darwin":
        return "Macintosh; Intel Mac OS X 10_15_7"
    if _platform_os() == "termux":
        return "Linux; Android 10; Termux"
    return "X11; Linux x86_64"


DEFAULT_UA = f"Mozilla/5.0 ({_platform_ua()}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"


def _search_path(names):
    for name in names:
        path = shutil.which(name)
        if path:
            if _in_termux():
                # Running the absolute Termux path (e.g. /data/data/com.termux/...)
                # can fail with Exec format error; invoke via PATH name instead.
                return name
            return path

    common = []

    if _platform_os() == "win32":
        common += [
            r"C:\Program Files\mpv\mpv.exe",
            r"C:\Tools\mpv\mpv.exe",
            os.path.expandvars(r"%USERPROFILE%\scoop\apps\mpv\current\mpv.exe"),
            os.path.expandvars(r"%USERPROFILE%\mpv\mpv.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\mpv\mpv.exe"),
            os.path.expandvars(r"%HOMEDRIVE%%HOMEPATH%\mpv\mpv.exe"),
            os.path.expandvars(r"%ProgramFiles%\VideoLAN\VLC\vlc.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\VideoLAN\VLC\vlc.exe"),
        ]
    elif _platform_os() == "darwin":
        home = os.path.expanduser("~")
        common += [
            "/Applications/VLC.app/Contents/MacOS/VLC",
            "/usr/local/bin/mpv",
            "/usr/local/bin/vlc",
            "/opt/homebrew/bin/mpv",
            "/opt/homebrew/bin/vlc",
            "/opt/homebrew/bin/yt-dlp",
            os.path.join(home, "homebrew", "bin", "mpv"),
            os.path.join(home, "homebrew", "bin", "vlc"),
            os.path.join(home, "homebrew", "bin", "yt-dlp"),
        ]
    elif _platform_os() == "termux":
        prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
        common += [
            os.path.join(prefix, "bin", "mpv"),
            os.path.join(prefix, "bin", "vlc"),
            os.path.join(prefix, "bin", "yt-dlp"),
        ]
    else:
        common += [
            "/usr/bin/mpv",
            "/usr/bin/vlc",
            "/usr/bin/yt-dlp",
            "/usr/local/bin/mpv",
            "/usr/local/bin/vlc",
            "/usr/local/bin/yt-dlp",
            "/snap/bin/mpv",
            "/snap/bin/vlc",
        ]

    for candidate in common:
        if os.path.isfile(candidate):
            return candidate
    return None


def _vlc_path():
    return _search_path(["vlc.exe", "vlc"])


def _mpv_path():
    return _search_path(["mpv.exe", "mpv"])


def _ytdlp_path():
    for name in ("yt-dlp.exe", "yt-dlp"):
        path = shutil.which(name)
        if path:
            if _in_termux():
                return name
            return path

    candidates = []
    if _platform_os() == "win32":
        candidates = [
            os.path.expandvars(r"%USERPROFILE%\scoop\apps\yt-dlp\current\yt-dlp.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\yt-dlp\yt-dlp.exe"),
        ]
    elif _platform_os() == "darwin":
        candidates = [
            "/opt/homebrew/bin/yt-dlp",
            "/usr/local/bin/yt-dlp",
        ]
    elif _platform_os() == "termux":
        prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
        candidates = [os.path.join(prefix, "bin", "yt-dlp")]
    else:
        candidates = [
            "/usr/bin/yt-dlp",
            "/usr/local/bin/yt-dlp",
            "/snap/bin/yt-dlp",
        ]

    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def ytdlp_install_hint():
    if _platform_os() == "win32":
        return "scoop install yt-dlp"
    if _platform_os() == "darwin":
        return "brew install yt-dlp"
    if _platform_os() == "termux":
        return "pkg install yt-dlp"
    return "python -m pip install yt-dlp"


def _termux_ensure_mpv_conf():
    """Create mpv-android's config so English audio + subtitles are on by default.

    mpv-android (Termux) does not accept CLI flags via the VIEW intent, so the
    only reliable way to make subtitles show automatically is its mpv.conf.
    True pixel-burn-in is not possible for live HLS playback; auto-selecting
    the English subtitle track is the practical equivalent.
    """
    desired = "alang=eng\nslang=eng\n"

    def _ensure(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                existing = f.read()
            if "slang=eng" in existing and "sub-auto=all" in existing:
                # sub-auto=all makes mpv auto-load every stray subtitle file it
                # can find (e.g. Italian .srt files in the download folder) and
                # show them on top of the stream - wrong language, wrong cut.
                lines = [ln for ln in existing.splitlines() if ln.strip() != "sub-auto=all"]
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines))
            elif "slang=eng" not in existing:
                with open(path, "a", encoding="utf-8") as f:
                    f.write("\n" + desired)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(desired)

    try:
        _ensure(os.path.join(os.path.expanduser("~"), ".config", "mpv", "mpv.conf"))
    except OSError:
        pass
    # mpv-android reads its config from its app-private dir, not Termux home.
    # Best effort only — scoped storage can block this on newer Android, and
    # the playlist rewrite in _referer_proxy_url makes it redundant anyway.
    try:
        _ensure("/storage/emulated/0/Android/data/is.xyz.mpv/files/mpv.conf")
    except OSError:
        pass


def _play_log(line):
    """Append one line to the playback trace log (~/.config/cinnamon/play.log).

    Records the am start command and every URL the player fetches through the
    local proxy. Used to verify which renditions (audio/subtitle) the player
    actually requested — vixsrc's Italian audio track is only reachable via
    its rendition URL, so the log shows at a glance which language played."""
    try:
        path = os.path.join(os.path.expanduser("~"), ".config", "cinnamon", "play.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def _termux_open(url, app, referer=None, subtitle_url=None, hide_subs=False, user_agent=None):
    """Launch an Android media app via an explicit `am start` VIEW intent.

    On Termux, mpv/vlc are Android apps, not CLI binaries. Relying on the
    pkg wrapper scripts is unreliable (VLC in particular never opens), so we
    invoke the activity manager directly.

    The VIEW intent cannot carry player flags, so language enforcement
    happens by rewriting the playlist: non-English audio tracks are dropped,
    embedded subtitle tracks are replaced with the single English VTT (or
    removed entirely when hide_subs is set). Referer-gated hosts (e.g.
    mp4upload) get the same proxying so child segment requests carry the
    required headers — served from a detached worker process so playback
    survives this CLI exiting or being backgrounded."""
    components = {
        "mpv": "is.xyz.mpv/.MPVActivity",
        "vlc": "org.videolan.vlc/org.videolan.vlc.gui.video.VideoPlayerActivity",
    }
    comp = components.get(app)
    if not comp:
        raise PlayerLaunchError(app, f"Unknown Termux app: {app}")
    if app == "mpv":
        _termux_ensure_mpv_conf()

    low = url.lower()
    hlsish = any(s in low for s in (".m3u8", ".mpd", "/playlist/", "master.m3u8"))
    if referer or hlsish or subtitle_url or hide_subs:
        sub_text = _fetch_subtitle_text(subtitle_url, user_agent) if subtitle_url else None
        url = _detached_proxy_url(
            url,
            referer,
            strip_subs=bool(subtitle_url) or hide_subs,
            audio_eng_only=hlsish,
            sub_text=sub_text,
            user_agent=user_agent,
        )

    cmd = f'am start --user 0 -a android.intent.action.VIEW -d "{url}" -n {comp}'
    _play_log(f"AM: {cmd}\n")
    try:
        return subprocess.Popen(cmd, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise PlayerLaunchError(app, str(e))


def _strip_embedded_subtitles(body):
    """Drop HLS embedded subtitle track declarations.

    Used when an external English VTT is attached: the player then cannot
    auto-select an embedded track — which is how Italian subtitles and
    mis-timed HLS WebVTT tracks slip into playback."""
    return "\n".join(line for line in body.splitlines() if "#EXT-X-MEDIA:TYPE=SUBTITLES" not in line)


def _audio_eng_only(body):
    """Drop non-English HLS audio track declarations.

    vixsrc lists the Italian audio rendition first in the master playlist, so
    any player that ignores DEFAULT flags (or picks the first track) ends up
    with Italian audio. Removing every non-English audio track leaves the
    English rendition as the only selectable one. If no English audio track is
    declared (muxed single-audio streams), keep everything: a master with zero
    audio tracks would break playback entirely."""
    lines = body.splitlines()
    if not any("TYPE=AUDIO" in line and re.search(r'LANGUAGE="(?:eng|en)"', line, re.I) for line in lines):
        return body
    return "\n".join(
        line for line in lines if "TYPE=AUDIO" not in line or re.search(r'LANGUAGE="(?:eng|en)"', line, re.I)
    )


def _inject_sub_track(body, sub_uri):
    """Replace an HLS master's embedded subtitle tracks with a single English
    track served at sub_uri, marked DEFAULT=YES so every player selects it no
    matter how the source playlist ordered its tracks (e.g. vixsrc marks the
    Italian track as default). Masters without video variants are left alone,
    as are DASH manifests (injection is HLS-specific)."""
    if "#EXT-X-STREAM-INF" not in body:
        return body
    lines = _strip_embedded_subtitles(body).splitlines()
    out = []
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF") and 'SUBTITLES="' not in line:
            line += ',SUBTITLES="subs"'
        out.append(line)
    out.append(
        f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",DEFAULT=YES,'
        f'AUTOSELECT=YES,FORCED=NO,LANGUAGE="eng",URI="{sub_uri}"'
    )
    return "\n".join(out)


_ORIGIN_HOSTS = (
    "vixsrc",
    "vix-content",
    "vidlink",
    "stormvv",
    "bcdn",
    # RiveStream's per-provider CDNs: apogee/vanguard streams reject requests
    # without the provider site's Origin (bingr.one / cinejoy.pk), which the
    # proxy derives from the scraper's referer.
    "rousav.tech",
    "animecurx.tech",
    "cheaptruckrepairs.cc",
)

# Updated by every proxy request; the detached worker uses it to exit once
# playback has stopped. The in-process server used by tests/desktop also
# updates it, harmlessly.
_PROXY_ACTIVITY = time.monotonic()


def _proxy_idle_seconds():
    return time.monotonic() - _PROXY_ACTIVITY


def _wants_origin(target_url):
    """True for the vixsrc/vidlink/rive family, whose segment hosts reject
    hotlinks lacking an Origin header. Every other CDN either ignores it or
    — like nova's edge — refuses any request that carries a cross-origin
    Origin (403 'forbidden origin')."""
    low = target_url.lower()
    if any(h in low for h in _ORIGIN_HOSTS):
        return True

    return any(h in low for h in _ORIGIN_HOSTS)


def _referer_proxy_url(
    target_url, referer=None, strip_subs=False, audio_eng_only=False, sub_text=None, user_agent=None
):
    """Desktop equivalent of the Termux proxy — but HLS/DASH aware.

    Some CDNs (vidlink's stormvv/bcdn, vixsrc's segment hosts) are fronted by
    Cloudflare and reject hotlinked requests that lack a Referer/Origin, serving
    a "video restricted" interstitial *video* instead of the real segments. That
    interstitial plays in the player and then closes — exactly the "cloudflare
    plays a video with text then stops" symptom.

    mpv's --http-header-fields only attaches the Referer to the top-level
    request, NOT to the child segment/playlist requests HLS/DASH spawn, so the
    proxy must sit in front of the *whole* stream. This proxy rewrites every
    URL inside a playlist (.m3u8/.mpd) to point back at itself, and injects the
    Referer/Origin on every upstream fetch — so the player only ever talks to
    127.0.0.1 and the real CDN always sees the required headers.

    `user_agent` overrides the UA sent upstream on every fetch (some CDNs gate
    streams/subtitles on a desktop-browser UA; scrapers pass theirs through
    ScraperResult.user_agent).
    """
    import base64
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    headers = {"User-Agent": user_agent or DEFAULT_UA}
    if referer:
        headers["Referer"] = referer
        # VidSpark's direct HLS URLs use rotating third-party CDN hosts, so
        # their hostnames cannot identify the provider. Those streams still
        # require VidSpark's Origin alongside the Referer.
        from urllib.parse import urlparse

        vidspark_origin = (urlparse(referer).hostname or "").lower() == "vidspark.to"
        if _wants_origin(target_url) or vidspark_origin:
            headers["Origin"] = referer

    def _enc(u):
        return base64.urlsafe_b64encode(u.encode()).decode()

    def _dec(tok):
        return base64.urlsafe_b64decode(tok.encode()).decode()

    def _rewrite_playlist(body, base_url, strip_subs=False, audio_eng_only=False, sub_uri=None):
        from urllib.parse import urljoin

        if audio_eng_only:
            body = _audio_eng_only(body)
        if sub_uri:
            body = _inject_sub_track(body, sub_uri)
        elif strip_subs:
            body = _strip_embedded_subtitles(body)

        # ffmpeg's HLS demuxer refuses to fetch segment URLs whose extension
        # is absent from hls.c's allowed_segment_extensions list; encoded
        # localhost tokens have no usable extension, and plenty of upstreams
        # obfuscate theirs (.js/.jpg/.html/.image). So tag every rewritten URL
        # with the extension its position implies: nested playlists .m3u8,
        # fMP4 init sections .mp4, everything else .ts. Content is probed, so
        # a TS payload behind .ts and an fMP4 payload behind .ts both demux.
        def repl(raw, suffix):
            if raw.startswith("http://127.0.0.1") or raw.startswith("https://127.0.0.1"):
                return raw
            if raw.startswith("http://") or raw.startswith("https://"):
                return f"http://127.0.0.1:{port}/_p/{_enc(raw)}{suffix}"
            abs_url = urljoin(base_url, raw)
            return f"http://127.0.0.1:{port}/_p/{_enc(abs_url)}{suffix}"

        out = []
        next_suffix = ".ts"
        for line in body.splitlines():
            if line.startswith("#"):
                if line.startswith("#EXT-X-STREAM-INF"):
                    # The URL on the next line is a nested media playlist.
                    next_suffix = ".m3u8"
                elif line.startswith(("#EXTINF", "#EXT-X-PART", "#EXT-X-PRELOAD-HINT")):
                    next_suffix = ".ts"
                # URI="..." attributes: EXT-X-MEDIA points at a nested
                # playlist, EXT-X-MAP at the fMP4 init section, keys/parts at
                # byte blobs.
                if line.startswith(("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF")):
                    attr_suffix = ".m3u8"
                elif line.startswith("#EXT-X-MAP"):
                    attr_suffix = ".mp4"
                else:
                    attr_suffix = ".ts"

                # Rewrite URI="..." and url="..." attributes inside tags.
                def wrap(mm, suffix=attr_suffix):
                    raw = urljoin(base_url, mm.group(2))
                    if raw.startswith("http://127.0.0.1") or raw.startswith("https://127.0.0.1"):
                        return mm.group(1) + raw + mm.group(3)
                    return mm.group(1) + f"http://127.0.0.1:{port}/_p/{_enc(raw)}{suffix}" + mm.group(3)

                line = re.sub(r'(URI=")([^"]+)(")', wrap, line)
                line = re.sub(r'(url=")([^"]+)(")', wrap, line)
                out.append(line)
            elif line.strip():
                out.append(repl(line.strip(), next_suffix))
            else:
                out.append(line)
        return "\n".join(out)

    class _Handler(BaseHTTPRequestHandler):
        def _fetch(self, url):
            req = urllib.request.Request(url, headers=headers)
            return urllib.request.urlopen(req, timeout=30)

        def do_GET(self):
            global _PROXY_ACTIVITY
            _PROXY_ACTIVITY = time.monotonic()
            try:
                _play_log(f"GET {self.path}\n")
                sub_uri = f"http://127.0.0.1:{port}/subs/eng.vtt"
                # Serve the injected English subtitle track.
                if self.path == "/subs/eng.vtt":
                    if sub_bytes is None:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/vtt")
                    self.send_header("Content-Length", str(len(sub_bytes)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(sub_bytes)
                    return
                if self.path.startswith("/_p/"):
                    token = self.path[len("/_p/") :]
                    # The rewriter appends an ffmpeg-safe extension; base64url
                    # tokens cannot contain '.', so everything from the first
                    # dot on is that decoration.
                    real = _dec(token.split(".", 1)[0])
                    with self._fetch(real) as resp:
                        ctype = resp.headers.get("Content-Type", "application/octet-stream")
                        body = resp.read()
                        # Rewrite nested playlists so their segments also proxy.
                        # Some sources serve HLS under URLs without an .m3u8
                        # suffix and a generic content type, so the body itself
                        # decides whether this is a playlist.
                        is_hls = "mpegurl" in ctype or real.endswith(".m3u8") or body.lstrip()[:7] == b"#EXTM3U"
                        if is_hls or "dash" in ctype or real.endswith(".mpd"):
                            try:
                                body = _rewrite_playlist(
                                    body.decode("utf-8", "replace"),
                                    real,
                                    strip_subs,
                                    audio_eng_only,
                                    sub_uri if is_hls else None,
                                ).encode()
                                ctype = "application/vnd.apple.mpegurl" if is_hls else ctype
                            except Exception:
                                pass
                        self.send_response(resp.status)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Access-Control-Allow-Origin", "*")
                        self.end_headers()
                        self.wfile.write(body)
                    return
                # Initial request: serve the target directly.
                with self._fetch(target_url) as resp:
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    body = resp.read()
                    # See the /_p/ branch: the body decides whether this is a
                    # playlist, since some HLS URLs carry no .m3u8 suffix.
                    is_hls = "mpegurl" in ctype or target_url.endswith(".m3u8") or body.lstrip()[:7] == b"#EXTM3U"
                    if is_hls or "dash" in ctype or target_url.endswith(".mpd"):
                        try:
                            body = _rewrite_playlist(
                                body.decode("utf-8", "replace"),
                                target_url,
                                strip_subs,
                                audio_eng_only,
                                sub_uri if is_hls else None,
                            ).encode()
                            ctype = "application/vnd.apple.mpegurl" if is_hls else ctype
                        except Exception:
                            pass
                    self.send_response(resp.status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(body)
            except Exception:
                try:
                    self.send_error(502)
                except Exception:
                    pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    sub_bytes = sub_text.encode("utf-8") if sub_text else None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}/_p/{_enc(target_url)}"


def _detached_proxy_url(
    target_url, referer=None, strip_subs=False, audio_eng_only=False, sub_text=None, user_agent=None
):
    """Serve the stream from a separate process.

    On Termux the player is another Android app launched through `am start`,
    which returns immediately: the CLI typically exits (or Android freezes
    it) while mpv is still playing. An in-process proxy dies at that moment
    and the player stalls, so the proxy is spawned as a detached worker that
    keeps serving until playback has been idle for a while."""
    import json

    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "cinnamon")
    try:
        os.makedirs(cache_dir, exist_ok=True)
        fd, cfg_path = tempfile.mkstemp(prefix="proxy-", suffix=".json", dir=cache_dir)
        ready_path = cfg_path + ".url"
        config = {
            "target_url": target_url,
            "referer": referer,
            "strip_subs": strip_subs,
            "audio_eng_only": audio_eng_only,
            "sub_text": sub_text,
            "user_agent": user_agent,
            "ready_path": ready_path,
        }
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(config, fh)
        # Keep the worker's stderr around: a silent crash here would drop the
        # proxy back in-process, where Termux backgrounding can kill playback.
        log_path = os.path.join(cache_dir, "proxy-worker.log")
        with open(log_path, "ab") as log_fh:
            subprocess.Popen(
                [sys.executable, "-m", "cinnamon.proxy_worker", cfg_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_fh,
                start_new_session=True,
                close_fds=True,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if os.path.exists(ready_path):
                with open(ready_path, encoding="utf-8") as fh:
                    url = fh.read().strip()
                os.unlink(ready_path)
                if url:
                    return url
                break
            time.sleep(0.05)
    except OSError:
        pass
    # Fallback: keep serving in-process (works while the CLI stays alive).
    return _referer_proxy_url(
        target_url,
        referer,
        strip_subs=strip_subs,
        audio_eng_only=audio_eng_only,
        sub_text=sub_text,
        user_agent=user_agent,
    )


def _probe_local_video(local_url, timeout=8.0):
    """Validate that a local proxy URL actually serves playable media.

    Some CDNs (vidlink's bcdn/stormvv front, vixsrc) return an error page or a
    truncated/dead response instead of media. The player then opens the file,
    fails to decode it, and exits 0 with no error — which is indistinguishable
    from a successful launch. Probing first lets us surface a clear "source is
    down" message instead of a confusing "Failed to launch player".

    Accepts both direct video (video/*) and playlist manifests (.m3u8/.mpd,
    which the proxy rewrites to point back at itself)."""
    import urllib.request

    _PLAYLIST_TYPES = (
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "application/dash+xml",
        "application/vnd.apple.mpegurl.adaptive",
        "text/plain",
        "text/xml",
    )
    try:
        req = urllib.request.Request(local_url, headers={"Range": "bytes=0-65535"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "").lower()
            data = resp.read(8192)
            if resp.status not in (200, 206) or not data:
                return False
            # Reject obvious HTML/error pages (Cloudflare interstitial, etc.).
            if b"<html" in data[:512].lower() or b"cloudflare" in data[:512].lower():
                return False
            if (
                ctype.startswith("video/")
                or ctype.startswith("audio/")
                or ctype.startswith("image/")
                or any(ctype.startswith(t) for t in _PLAYLIST_TYPES)
                or ctype.startswith("application/")
            ):
                return True
            return False
    except urllib.error.HTTPError as e:
        # A 502 from the referer proxy almost always means the upstream CDN
        # rate-limited the probe request (vidlink's bcdn/stormvv front returns
        # HTTP 429 aggressively — see AGENTS.md). That is transient throttling,
        # not a dead source, so treat it as inconclusive and let the player
        # attempt the (re-tried) fetch. Genuinely dead HLS/DASH sources are
        # still caught by the HTML/cloudflare interstitial and empty-body checks
        # when the proxy returns a 200 with a non-media body.
        if e.code == 502:
            return True
        return False
    except Exception:
        return False


def _launch(player_name, cmd, probe_url=None):
    """Launch a desktop player and verify it actually started.

    If the process exits within a short grace period (e.g. no $DISPLAY on a
    headless/WSL box, or missing libs), capture its stderr and raise a clear
    PlayerLaunchError instead of returning a dead process that the caller then
    blocks on forever. `probe_url`, when given, is validated as playable video
    beforehand so dead sources fail with a clear message rather than "player
    failed to launch"."""
    if probe_url is not None and not _probe_local_video(probe_url):
        raise PlayerLaunchError(
            player_name,
            "the stream returned no playable media (the source may be down, "
            "geo-blocked, or the signed URL expired). Try another scraper, "
            "quality, or title.",
        )
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError as e:
        hint = (
            f" — try reinstalling with: pkg install {player_name}"
            if "Exec format" in str(e) or "No such file" in str(e)
            else ""
        )
        raise PlayerLaunchError(player_name, str(e) + hint)

    # Give the player a moment to fail (missing display, codec, etc.). Use a
    # generous window so a slow-to-start stream (cold CDN, localhost referer
    # proxy, or Cloudflare buffering) isn't mistaken for a dead stream.
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        # Still alive after 5s — it started successfully. Detach stderr.
        if proc.poll() is not None:
            # Exited in the gap between the timeout firing and us checking.
            pass
        elif proc.stderr and not proc.stderr.closed:
            try:
                proc.stderr.close()
            except OSError:
                pass
        return proc

    # Exited during the grace period: it failed to start (or the stream died
    # instantly, e.g. a dead signed URL). mpv exits 0 with no stderr in that
    # case, so distinguish a genuine launch failure from an empty/dead stream.
    err = ""
    try:
        if proc.stderr:
            err = proc.stderr.read().decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        pass
    msg = f"{player_name} exited immediately"
    if "DISPLAY" in err or "display" in err.lower() or "X11" in err or "Wayland" in err:
        msg += " — no display found. Set $DISPLAY (e.g. an X server on :0) or run from a desktop session."
    elif err:
        msg += f": {err[:300]}"
    else:
        msg += (
            " — the stream could not be loaded (source may be down or blocked). Try another scraper, quality, or title."
        )
    raise PlayerLaunchError(player_name, msg)


def play_vlc(url, title="", referer=None, subtitle_url=None, hide_subs=False, user_agent=None):
    exe = _vlc_path()
    if not exe:
        raise PlayerNotFoundError("vlc")
    if _in_termux():
        return _termux_open(
            url, "vlc", referer=referer, subtitle_url=subtitle_url, hide_subs=hide_subs, user_agent=user_agent
        )
    cmd = [
        exe,
        "--play-and-exit",
        f"--meta-title={title}",
        "--audio-language=eng",
        "--sub-language=eng",
        # VLC auto-loads same-directory subtitle files like mpv's sub-auto=all.
        "--no-sub-autodetect-file",
    ]
    if user_agent:
        cmd.append(f"--http-user-agent={user_agent}")
    sub_text = _fetch_subtitle_text(subtitle_url, user_agent) if subtitle_url else None
    if subtitle_url and sub_text is None:
        raise PlayerLaunchError("vlc", "Subtitle download failed")
    if sub_text:
        cmd.append(f"--sub-file={_subtitle_file(sub_text)}")
    elif hide_subs:
        # Only non-English embedded tracks exist; turn subtitles off.
        cmd.append("--sub-track=-1")
    if referer:
        # VLC cannot attach per-request headers either, so the stream is
        # proxied like the mpv path: only English audio remains and embedded
        # subtitle tracks are replaced by the single English VTT.
        url = _referer_proxy_url(
            url, referer, strip_subs=True, audio_eng_only=True, sub_text=sub_text, user_agent=user_agent
        )
    cmd.append(url)
    return _launch("VLC", cmd)


def play_mpv(url, title="", referer=None, subtitle_url=None, hide_subs=False, user_agent=None):
    exe = _mpv_path()
    if not exe:
        raise PlayerNotFoundError("mpv")
    if _in_termux():
        return _termux_open(
            url, "mpv", referer=referer, subtitle_url=subtitle_url, hide_subs=hide_subs, user_agent=user_agent
        )
    cmd = [
        exe,
        f"--title={title}",
        "--alang=eng",
        # Override any mpv.conf sub-auto=all/exact/fuzzy: mpv must never
        # auto-load stray subtitle files from the working directory (that is
        # how an Italian .srt for a different cut ends up on screen).
        "--sub-auto=no",
        "--force-window",
        "--cache=yes",
        "--cache-secs=300",
        "--ytdl=no",
        "--network-timeout=20",
        "--keep-open=no",
    ]
    if user_agent:
        cmd.append(f"--user-agent={user_agent}")
    if referer:
        # All Referer-gated CDNs (vidlink's bcdn/stormvv, vixsrc's segment
        # hosts — both Cloudflare-fronted) reject hotlinks lacking a
        # Referer/Origin and instead serve a "video restricted" interstitial
        # *video*. mpv only attaches --http-header-fields to the top-level
        # request, never to the child segment/playlist requests HLS/DASH
        # spawn, so for playlists the proxy must sit in front of the entire
        # stream (rewriting every segment through itself). For a *direct* media
        # file (.mp4/.mkv/...) there are no child segments, so the proxy just
        # double-fetches and trips vidlink's aggressive 429 rate-limit; in that
        # case attach the Referer via --http-header-fields and let mpv fetch
        # the URL directly.
        _low = url.split("?")[0].lower()
        if _low.endswith((".mp4", ".m4v", ".mkv", ".mov", ".webm", ".mp3", ".aac", ".ogg")):
            cmd.append(f"--http-header-fields=Referer:{referer}")
            probe_url = None
        else:
            url = _referer_proxy_url(
                url, referer, strip_subs=bool(subtitle_url), audio_eng_only=True, user_agent=user_agent
            )
            probe_url = url
    else:
        probe_url = None
    if subtitle_url:
        sub_path = _download_subtitle(subtitle_url, user_agent)
        cmd += [f"--sub-file={sub_path}", "--slang=eng"]
        # The stream's embedded subtitle tracks are stripped from the master
        # playlist (via the proxy above) so the external English VTT is the
        # only track mpv can select — no Italian, no mis-timed HLS WebVTT.
    elif hide_subs:
        # The stream only carries non-English (e.g. Italian) embedded tracks;
        # --sid=no beats relying on mpv to skip them, since mpv auto-selects
        # the default track when --slang=eng finds no match.
        cmd += ["--sid=no"]
    else:
        cmd += ["--slang=eng", "--subs-with-matching-audio=yes"]
    cmd.append(url)
    return _launch("mpv", cmd, probe_url=probe_url)


def _fetch_subtitle_text(url, user_agent=None):
    """Fetch a subtitle file's text (English VTT from the scraper), or None
    on any failure — callers degrade to no-subtitles rather than crash."""
    import requests

    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": user_agent or DEFAULT_UA})
        r.raise_for_status()
        content = r.text
        return content[1:] if content.startswith("\ufeff") else content
    except requests.exceptions.RequestException:
        return None


def _subtitle_file(content):
    # vidlink serves WebVTT; name it .vtt so mpv parses it as such instead of
    # guessing from the previous .srt suffix. The _eng suffix also makes mpv
    # infer the track language, so --slang=eng selects it.
    suffix = ".vtt" if content.lstrip().startswith("WEBVTT") else ".srt"
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="cinnamon_sub_eng_")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def _download_subtitle(url, user_agent=None):
    content = _fetch_subtitle_text(url, user_agent)
    if content is None:
        raise PlayerLaunchError("mpv", "Subtitle download failed")
    return _subtitle_file(content)


_DOWNLOAD_PATH_PATTERNS = (
    re.compile(r"\[download\] Destination: (.+?)\s*$"),
    re.compile(r'\[Merger\] Merging formats into "(.+)"'),
    re.compile(r"\[download\] (.+?) has already been downloaded"),
    re.compile(r'\[EmbedSubtitle\] Embedding subtitles in "(.+)"'),
)

_DOWNLOAD_PROGRESS_RE = re.compile(
    r"(?P<pct>\d+(?:\.\d+)?)%\s+of\s+~?\s*(?P<size>[\d.]+)\s*(?P<unit>\w+)"
    r"(?:\s+at\s+(?P<speed>\S+(?:\s+B/s)?))?"
    r"(?:\s+ETA\s+(?P<eta>\S+))?"
)


def _parse_download_progress(line):
    """Return (percent, total size, speed, ETA) from a yt-dlp progress line."""
    match = _DOWNLOAD_PROGRESS_RE.search(line)
    if not match:
        return None
    return (
        float(match.group("pct")),
        f"{match.group('size')}{match.group('unit')}",
        (match.group("speed") or "").strip(),
        match.group("eta") or "",
    )


def _format_bytes(size):
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _find_downloaded_file(output_dir, safe, candidates):
    """Pick the final media file from yt-dlp's destination/merge messages."""
    for raw in reversed(candidates):
        path = raw.strip().strip("\"'")
        if not path:
            continue
        if not os.path.isabs(path):
            path = os.path.abspath(path)
        if os.path.isfile(path) and not path.endswith((".part", ".ytdl", ".temp")):
            return path

    folder = os.path.abspath(output_dir)
    try:
        matches = [
            path
            for path in glob.glob(os.path.join(folder, f"{safe}.*"))
            if os.path.isfile(path) and not path.endswith((".part", ".ytdl", ".temp"))
        ]
    except OSError:
        matches = []
    if matches:
        return max(matches, key=os.path.getmtime)
    return None


def download_video(url, title="", referer=None, output_dir=".", track_id=None, user_agent=None):
    """Download an HLS stream using yt-dlp with a themed progress bar."""
    from rich.markup import escape
    from rich.progress import BarColumn, Progress, TextColumn

    from .config import get_theme
    from .downloads import update as _track_update
    from .ui import _print_success, console

    exe = _ytdlp_path()
    if not exe:
        raise PlayerNotFoundError("yt-dlp")

    safe = "".join(c if c.isalnum() or c in " .-_()" else "_" for c in title) or "video"
    outtmpl = os.path.join(output_dir, f"{safe}.%(ext)s")

    cmd = [
        exe,
        "--no-mtime",
        "--no-warnings",
        # Progress updates arrive immediately instead of being held back
        # until a carriage-return-delimited line finally gets a newline.
        "--newline",
        "-o",
        outtmpl,
        "--retries",
        "10",
        "--fragment-retries",
        "10",
        "--retry-sleep",
        "2",
        "--socket-timeout",
        "60",
        # Fragments download in parallel: pressplayz-class CDNs throttle a
        # single connection to a few MB/s but serve several times that across
        # four parallel fragment streams.
        "--concurrent-fragments",
        "4",
        # English audio only. Playlists list non-English tracks first (vixsrc),
        # and yt-dlp's default selection follows playlist order — without a
        # language pin the download would be Italian. The dedicated
        # --audio-langs flag was removed from modern yt-dlp, so the pin lives
        # in the format selector: English audio when the stream declares one,
        # falling back to any audio (single-track HLS declares no language).
        "-f",
        "bv+ba[language^=en]/bv+ba/b",
        "--write-subs",
        "--sub-langs",
        "en.*",
        "--embed-subs",
        "--no-playlist",
    ]
    if referer:
        cmd += ["--referer", referer]
    if user_agent:
        cmd += ["--user-agent", user_agent]
    cmd.append(url)

    if track_id:
        _track_update(track_id, status="downloading")

    theme = get_theme()
    folder = os.path.abspath(output_dir)
    console.print(f"  [{theme['dim']}]Saving to:[/] [{theme['accent2']}]{escape(folder)}[/]")

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    progress = Progress(
        TextColumn(f"  [{theme['accent']}]Downloading[/]"),
        BarColumn(
            bar_width=25,
            style=theme["dim"],
            complete_style=theme["accent"],
            finished_style=theme["success"],
        ),
        TextColumn("[progress.percentage]{task.percentage:>5.1f}%", style=theme["accent"]),
        TextColumn(f"[{theme['dim']}]{{task.fields[size]}}[/]"),
        TextColumn(f"[{theme['accent2']}]{{task.fields[speed]}}[/]"),
        TextColumn(f"[{theme['dim']}]{{task.fields[eta]}}[/]"),
        console=console,
        transient=True,
    )

    last_error = ""
    candidates = []
    try:
        with progress:
            task = progress.add_task("Downloading", total=100, size="", speed="", eta="")
            for line in proc.stdout:
                stripped = line.rstrip()
                for pattern in _DOWNLOAD_PATH_PATTERNS:
                    match = pattern.search(stripped)
                    if match:
                        candidates.append(match.group(1))
                        break

                if "ERROR:" in line or "WARNING:" in line or "error:" in line:
                    last_error = stripped
                    progress.console.print(f"  [{theme['error']}]{escape(stripped)}[/]")
                elif "[download]" in line:
                    update = _parse_download_progress(stripped)
                    if update:
                        pct, size_label, speed_label, eta_label = update
                        progress.update(
                            task,
                            completed=min(pct, 100.0),
                            size=size_label,
                            speed=speed_label,
                            eta=f"ETA {eta_label}" if eta_label else "",
                        )

            proc.wait()

        final_path = _find_downloaded_file(output_dir, safe, candidates)
        if proc.returncode == 0:
            if track_id:
                _track_update(track_id, status="completed")
            if final_path:
                destination = escape(final_path)
                detail = f"Saved to: {destination}"
                try:
                    detail += f"\nSize: {_format_bytes(os.path.getsize(final_path))}"
                except OSError:
                    pass
            else:
                detail = f"Saved in: {escape(folder)}"
            _print_success(
                f"Download complete!  [bold]{escape(title or safe)}[/bold]",
                detail,
            )
            return final_path

        detail = last_error or f"exit code {proc.returncode}"
        if track_id:
            _track_update(track_id, status="error")
        raise PlayerLaunchError("yt-dlp", detail)

    except KeyboardInterrupt:
        if track_id:
            _track_update(track_id, status="interrupted")
        proc.kill()
        proc.wait()
        raise
    except PlayerLaunchError:
        if track_id:
            _track_update(track_id, status="error")
        raise


def play(
    url,
    title="",
    player="auto",
    season=None,
    episode=None,
    referer=None,
    subtitle_url=None,
    hide_subs=False,
    user_agent=None,
):
    if player == "auto":
        mpv = _mpv_path()
        vlc = _vlc_path()
        if mpv:
            try:
                return play_mpv(url, title, referer, subtitle_url, hide_subs, user_agent)
            except PlayerLaunchError:
                if not vlc:
                    raise
        if vlc:
            return play_vlc(url, title, referer, subtitle_url, hide_subs, user_agent)
        raise PlayerNotFoundError("auto")
    if player == "vlc":
        return play_vlc(url, title, referer, subtitle_url, hide_subs, user_agent)
    if player == "mpv":
        return play_mpv(url, title, referer, subtitle_url, hide_subs, user_agent)
    raise ValueError(f"Unknown player: {player}. Use vlc, mpv, or auto.")
