import os
import re
import shutil
import subprocess
import sys
import tempfile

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
    try:
        home = os.path.expanduser("~")
        conf_dir = os.path.join(home, ".config", "mpv")
        os.makedirs(conf_dir, exist_ok=True)
        conf_path = os.path.join(conf_dir, "mpv.conf")
        desired = "alang=eng\nslang=eng\n"
        if os.path.isfile(conf_path):
            with open(conf_path, encoding="utf-8") as f:
                existing = f.read()
            if "slang=eng" in existing and "sub-auto=all" in existing:
                # sub-auto=all makes mpv auto-load every stray subtitle file it
                # can find (e.g. Italian .srt files in the download folder) and
                # show them on top of the stream - wrong language, wrong cut.
                lines = [ln for ln in existing.splitlines() if ln.strip() != "sub-auto=all"]
                with open(conf_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines))
            elif "slang=eng" not in existing:
                with open(conf_path, "a", encoding="utf-8") as f:
                    f.write("\n" + desired)
        else:
            with open(conf_path, "w", encoding="utf-8") as f:
                f.write(desired)
    except OSError:
        pass


def _termux_open(url, app, referer=None, user_agent=None):
    """Launch an Android media app via an explicit `am start` VIEW intent.

    On Termux, mpv/vlc are Android apps, not CLI binaries. Relying on the
    pkg wrapper scripts is unreliable (VLC in particular never opens), so we
    invoke the activity manager directly.

    When a referer (or custom UA) is required, the URL is served through a
    tiny local proxy that injects those headers — many direct hosts
    (e.g. mp4upload) block hotlinked requests that lack the Referer, which
    would otherwise make the Android player fail to open the file.
    """
    components = {
        "mpv": "is.xyz.mpv/.MPVActivity",
        "vlc": "org.videolan.vlc/org.videolan.vlc.gui.video.VideoPlayerActivity",
    }
    comp = components.get(app)
    if not comp:
        raise PlayerLaunchError(app, f"Unknown Termux app: {app}")
    if app == "mpv":
        _termux_ensure_mpv_conf()

    if referer or user_agent:
        url = _termux_proxy_url(url, referer, user_agent)

    cmd = f'am start --user 0 -a android.intent.action.VIEW -d "{url}" -n {comp}'
    try:
        return subprocess.Popen(cmd, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise PlayerLaunchError(app, str(e))


def _termux_proxy_url(target_url, referer=None, user_agent=None):
    """Start a local HTTP proxy that forwards to target_url with injected
    headers, and return the local URL to hand to the Android player."""
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    _PROXY_HEADERS = {}
    if referer:
        _PROXY_HEADERS["Referer"] = referer
    if user_agent:
        _PROXY_HEADERS["User-Agent"] = user_agent

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                req = urllib.request.Request(target_url, headers=_PROXY_HEADERS)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    self.send_response(resp.status)
                    length = resp.headers.get("Content-Length")
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    self.send_header("Content-Type", ctype)
                    if length:
                        self.send_header("Content-Length", length)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
            except Exception:
                try:
                    self.send_error(502)
                except Exception:
                    pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}/video.mp4"


def _strip_embedded_subtitles(body):
    """Drop HLS embedded subtitle track declarations.

    Used when an external English VTT is attached: the player then cannot
    auto-select an embedded track — which is how Italian subtitles and
    mis-timed HLS WebVTT tracks slip into playback."""
    return "\n".join(line for line in body.splitlines() if "#EXT-X-MEDIA:TYPE=SUBTITLES" not in line)


def _referer_proxy_url(target_url, referer, strip_subs=False):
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
    """
    import base64
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    headers = {"Referer": referer, "Origin": referer, "User-Agent": DEFAULT_UA}

    def _enc(u):
        return base64.urlsafe_b64encode(u.encode()).decode()

    def _dec(tok):
        return base64.urlsafe_b64decode(tok.encode()).decode()

    def _rewrite_playlist(body, base_url, strip_subs=False):
        from urllib.parse import urljoin

        if strip_subs:
            body = _strip_embedded_subtitles(body)

        # Rewrite a bare absolute/relative URL (playlist media lines) to proxy.
        def repl(raw):
            if raw.startswith("http://127.0.0.1") or raw.startswith("https://127.0.0.1"):
                return raw
            if raw.startswith("http://") or raw.startswith("https://"):
                return f"http://127.0.0.1:{port}/_p/{_enc(raw)}"
            abs_url = urljoin(base_url, raw)
            return f"http://127.0.0.1:{port}/_p/{_enc(abs_url)}"

        out = []
        for line in body.splitlines():
            if line.startswith("#"):
                # Rewrite URI="..." and url="..." attributes inside tags.
                line = re.sub(
                    r'(URI=")([^"]+)(")',
                    lambda mm: (
                        mm.group(1) + f"http://127.0.0.1:{port}/_p/{_enc(urljoin(base_url, mm.group(2)))}" + mm.group(3)
                    ),
                    line,
                )
                line = re.sub(
                    r'(url=")([^"]+)(")',
                    lambda mm: (
                        mm.group(1) + f"http://127.0.0.1:{port}/_p/{_enc(urljoin(base_url, mm.group(2)))}" + mm.group(3)
                    ),
                    line,
                )
                out.append(line)
            elif line.strip():
                out.append(repl(line.strip()))
            else:
                out.append(line)
        return "\n".join(out)

    class _Handler(BaseHTTPRequestHandler):
        def _fetch(self, url):
            req = urllib.request.Request(url, headers=headers)
            return urllib.request.urlopen(req, timeout=30)

        def do_GET(self):
            try:
                if self.path.startswith("/_p/"):
                    real = _dec(self.path[len("/_p/") :])
                    with self._fetch(real) as resp:
                        ctype = resp.headers.get("Content-Type", "application/octet-stream")
                        body = resp.read()
                        # Rewrite nested playlists so their segments also proxy.
                        if "mpegurl" in ctype or real.endswith(".m3u8") or real.endswith(".mpd"):
                            try:
                                body = _rewrite_playlist(body.decode("utf-8", "replace"), real, strip_subs).encode()
                                ctype = "application/vnd.apple.mpegurl" if real.endswith(".m3u8") else ctype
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
                    if "mpegurl" in ctype or target_url.endswith(".m3u8") or target_url.endswith(".mpd"):
                        try:
                            body = _rewrite_playlist(body.decode("utf-8", "replace"), target_url, strip_subs).encode()
                            ctype = "application/vnd.apple.mpegurl" if target_url.endswith(".m3u8") else ctype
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
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}/_p/{_enc(target_url)}"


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


def play_vlc(url, title="", referer=None):
    exe = _vlc_path()
    if not exe:
        raise PlayerNotFoundError("vlc")
    if _in_termux():
        return _termux_open(url, "vlc", referer=referer, user_agent=DEFAULT_UA)
    cmd = [exe, "--play-and-exit", f"--meta-title={title}"]
    if referer:
        cmd.append(f"--http-referrer={referer}")
    cmd.append(url)
    return _launch("VLC", cmd)


def play_mpv(url, title="", referer=None, subtitle_url=None, hide_subs=False):
    exe = _mpv_path()
    if not exe:
        raise PlayerNotFoundError("mpv")
    if _in_termux():
        return _termux_open(url, "mpv", referer=referer, user_agent=DEFAULT_UA)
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
            url = _referer_proxy_url(url, referer, strip_subs=bool(subtitle_url))
            probe_url = url
    else:
        probe_url = None
    if subtitle_url:
        sub_path = _download_subtitle(subtitle_url)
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


def _download_subtitle(url):
    import requests

    content = None
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": DEFAULT_UA})
        r.raise_for_status()
        content = r.text
    except requests.exceptions.RequestException:
        raise PlayerLaunchError("mpv", "Subtitle download failed")
    if content.startswith("\ufeff"):
        content = content[1:]
    # vidlink serves WebVTT; name it .vtt so mpv parses it as such instead of
    # guessing from the previous .srt suffix. The _eng suffix also makes mpv
    # infer the track language, so --slang=eng selects it.
    suffix = ".vtt" if content.lstrip().startswith("WEBVTT") else ".srt"
    fd, path = tempfile.mkstemp(suffix=suffix, prefix="cinnamon_sub_eng_")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def download_video(url, title="", referer=None, output_dir=".", track_id=None):
    """Download an HLS stream using yt-dlp with a clean progress bar."""
    from .downloads import update as _track_update

    exe = _ytdlp_path()
    if not exe:
        raise PlayerNotFoundError("yt-dlp")

    safe = "".join(c if c.isalnum() or c in " .-_()" else "_" for c in title) or "video"
    outtmpl = os.path.join(output_dir, f"{safe}.%(ext)s")

    cmd = [
        exe,
        "--no-mtime",
        "--no-warnings",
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
    ]
    if referer:
        cmd += ["--referer", referer]
    cmd.append(url)

    if track_id:
        _track_update(track_id, status="downloading")

    print(f"Downloading to {os.path.abspath(output_dir)}", file=sys.stderr)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    import re

    last_pct = -1
    last_error = ""
    try:
        for line in proc.stdout:
            if "[download]" in line:
                m = re.search(r"(\d+\.?\d*)%\s+of\s+~?\s*([\d.]+)(\w+).*ETA\s+(\S+)", line)
                if not m:
                    m = re.search(r"(\d+\.?\d*)%\s+of\s+~?\s*([\d.]+)(\w+)", line)
                if m:
                    pct = float(m.group(1))
                    if int(pct) == last_pct:
                        continue
                    last_pct = int(pct)
                    size_val = float(m.group(2))
                    unit = m.group(3)
                    eta = m.group(4) if m.lastindex >= 4 else ""
                    bar_width = 25
                    filled = int(bar_width * pct / 100)
                    bar = "█" * filled + "░" * (bar_width - filled)
                    eta_str = f" ETA {eta}" if eta else ""
                    print(
                        f"\r  {bar}  {pct:>5.1f}%  {size_val:.1f}{unit}{eta_str}    ",
                        end="",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(f"\r  {line.rstrip():<50}", file=sys.stderr, flush=True)
            elif "ERROR:" in line or "WARNING:" in line:
                last_error = line.strip()
                print(f"  {line.rstrip()}", file=sys.stderr, flush=True)

        proc.wait()
        print(file=sys.stderr)

        if proc.returncode == 0:
            if track_id:
                _track_update(track_id, status="completed")
            print(f"  Done — {safe}", file=sys.stderr)
        else:
            detail = last_error or f"exit code {proc.returncode}"
            if track_id:
                _track_update(track_id, status="error")
            raise PlayerLaunchError("yt-dlp", detail)

    except KeyboardInterrupt:
        print(file=sys.stderr)
        if track_id:
            _track_update(track_id, status="interrupted")
        proc.kill()
        proc.wait()
        raise
    except PlayerLaunchError:
        if track_id:
            _track_update(track_id, status="error")
        raise


def play(url, title="", player="auto", season=None, episode=None, referer=None, subtitle_url=None, hide_subs=False):
    if player == "auto":
        mpv = _mpv_path()
        vlc = _vlc_path()
        if mpv:
            try:
                return play_mpv(url, title, referer, subtitle_url, hide_subs)
            except PlayerLaunchError:
                if not vlc:
                    raise
        if vlc:
            return play_vlc(url, title, referer)
        raise PlayerNotFoundError("auto")
    if player == "vlc":
        return play_vlc(url, title, referer)
    if player == "mpv":
        return play_mpv(url, title, referer, subtitle_url, hide_subs)
    raise ValueError(f"Unknown player: {player}. Use vlc, mpv, or auto.")
