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


def _termux_open(url, app, referer=None, subtitle_url=None, hide_subs=False):
    """Launch an Android media app via an explicit `am start` VIEW intent.

    On Termux, mpv/vlc are Android apps, not CLI binaries. Relying on the
    pkg wrapper scripts is unreliable (VLC in particular never opens), so we
    invoke the activity manager directly.

    The VIEW intent cannot carry player flags, so language enforcement
    happens by rewriting the playlist: non-English audio tracks are dropped,
    embedded subtitle tracks are replaced with the single English VTT (or
    removed entirely when hide_subs is set). Referer-gated hosts (e.g.
    mp4upload) get the same proxying so child segment requests carry the
    required headers.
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

    low = url.lower()
    hlsish = any(s in low for s in (".m3u8", ".mpd", "/playlist/", "master.m3u8"))
    if referer or hlsish or subtitle_url or hide_subs:
        sub_text = _fetch_subtitle_text(subtitle_url) if subtitle_url else None
        url = _referer_proxy_url(
            url,
            referer,
            strip_subs=bool(subtitle_url) or hide_subs,
            audio_eng_only=hlsish,
            sub_text=sub_text,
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


_ORIGIN_HOSTS = ("vixsrc", "vix-content", "vidlink", "stormvv", "bcdn")


def _wants_origin(target_url):
    """True for the vixsrc/vidlink family, whose segment hosts reject
    hotlinks lacking an Origin header. Every other CDN either ignores it or
    — like nova's edge — refuses any request that carries a cross-origin
    Origin (403 'forbidden origin')."""
    low = target_url.lower()
    return any(h in low for h in _ORIGIN_HOSTS)


def _referer_proxy_url(target_url, referer=None, strip_subs=False, audio_eng_only=False, sub_text=None):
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

    headers = {"User-Agent": DEFAULT_UA}
    if referer:
        headers["Referer"] = referer
        if _wants_origin(target_url):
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
                def wrap(mm):
                    raw = urljoin(base_url, mm.group(2))
                    if raw.startswith("http://127.0.0.1") or raw.startswith("https://127.0.0.1"):
                        return mm.group(1) + raw + mm.group(3)
                    return mm.group(1) + f"http://127.0.0.1:{port}/_p/{_enc(raw)}" + mm.group(3)

                line = re.sub(r'(URI=")([^"]+)(")', wrap, line)
                line = re.sub(r'(url=")([^"]+)(")', wrap, line)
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
                    real = _dec(self.path[len("/_p/") :])
                    with self._fetch(real) as resp:
                        ctype = resp.headers.get("Content-Type", "application/octet-stream")
                        body = resp.read()
                        # Rewrite nested playlists so their segments also proxy.
                        if "mpegurl" in ctype or real.endswith(".m3u8") or real.endswith(".mpd"):
                            try:
                                body = _rewrite_playlist(
                                    body.decode("utf-8", "replace"),
                                    real,
                                    strip_subs,
                                    audio_eng_only,
                                    sub_uri if "mpegurl" in ctype or real.endswith(".m3u8") else None,
                                ).encode()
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
                            body = _rewrite_playlist(
                                body.decode("utf-8", "replace"),
                                target_url,
                                strip_subs,
                                audio_eng_only,
                                sub_uri if "mpegurl" in ctype or target_url.endswith(".m3u8") else None,
                            ).encode()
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
    sub_bytes = sub_text.encode("utf-8") if sub_text else None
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


def play_vlc(url, title="", referer=None, subtitle_url=None, hide_subs=False):
    exe = _vlc_path()
    if not exe:
        raise PlayerNotFoundError("vlc")
    if _in_termux():
        return _termux_open(url, "vlc", referer=referer, subtitle_url=subtitle_url, hide_subs=hide_subs)
    cmd = [
        exe,
        "--play-and-exit",
        f"--meta-title={title}",
        "--audio-language=eng",
        "--sub-language=eng",
        # VLC auto-loads same-directory subtitle files like mpv's sub-auto=all.
        "--no-sub-autodetect-file",
    ]
    sub_text = _fetch_subtitle_text(subtitle_url) if subtitle_url else None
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
        url = _referer_proxy_url(url, referer, strip_subs=True, audio_eng_only=True, sub_text=sub_text)
    cmd.append(url)
    return _launch("VLC", cmd)


def play_mpv(url, title="", referer=None, subtitle_url=None, hide_subs=False):
    exe = _mpv_path()
    if not exe:
        raise PlayerNotFoundError("mpv")
    if _in_termux():
        return _termux_open(url, "mpv", referer=referer, subtitle_url=subtitle_url, hide_subs=hide_subs)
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
            url = _referer_proxy_url(url, referer, strip_subs=bool(subtitle_url), audio_eng_only=True)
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


def _fetch_subtitle_text(url):
    """Fetch a subtitle file's text (English VTT from the scraper), or None
    on any failure — callers degrade to no-subtitles rather than crash."""
    import requests

    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": DEFAULT_UA})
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


def _download_subtitle(url):
    content = _fetch_subtitle_text(url)
    if content is None:
        raise PlayerLaunchError("mpv", "Subtitle download failed")
    return _subtitle_file(content)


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
            elif "ERROR:" in line or "WARNING:" in line or "error:" in line:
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
            return play_vlc(url, title, referer, subtitle_url, hide_subs)
        raise PlayerNotFoundError("auto")
    if player == "vlc":
        return play_vlc(url, title, referer, subtitle_url, hide_subs)
    if player == "mpv":
        return play_mpv(url, title, referer, subtitle_url, hide_subs)
    raise ValueError(f"Unknown player: {player}. Use vlc, mpv, or auto.")
