"""Resolve-time English-audio verification.

The English-only policy is enforced here: a stream is acceptable only when
its English audio can be PROVEN. Everything else — provably Italian, or
muxed audio whose language is unreadable or untagged — is refused, so the
fallback chain moves on to a source that actually speaks English.

Language sources, cheapest first:
- HLS master with an audio group: the #EXT-X-MEDIA:TYPE=AUDIO lines declare
  every language (vixsrc style). English presence wins: the playback proxy
  strips the non-English tracks afterwards.
- DASH manifest: the lang attribute on audio adaptations.
- Muxed HLS (no audio group): the audio lives inside the TS segments — the
  first segment's header packets are downloaded (Range request), decrypted
  with the playlist's AES-128 key when present, and the PAT/PMT parsed for
  ISO 639 language descriptors.

Anime scrapers are exempt in the resolve chain: Japanese audio with English
subs is their stock trade, and the policy targets non-English dubs such as
Italian.
"""

import re
from urllib.parse import urljoin

import requests

from ..player import DEFAULT_UA

_EN_LANGS = {"en", "eng"}
_TS_PACKET = 188
_HEADER_BYTES = 262144  # PAT/PMT live in the first packets of a segment
_AUDIO_STREAM_TYPES = (0x03, 0x04, 0x0F, 0x11, 0x81, 0x86, 0x87)


def english_audio_ok(stream_url, referer=None):
    """True only when the stream provably carries English audio. False when
    the audio is non-English, untagged, or unreadable — never risk Italian."""
    langs = audio_languages(stream_url, referer)
    return bool(langs) and bool(langs & _EN_LANGS)


def audio_languages(stream_url, referer=None, timeout=15):
    """Set of lowercase audio language codes; None when undeterminable;
    empty set when the stream provably has no audio at all."""
    if not stream_url.startswith("http"):
        return None
    text = _fetch_text(stream_url, referer, timeout)
    if text is None:
        return None
    if ".mpd" in stream_url or "<MPD" in text or "dash" in text[:400].lower():
        return _mpd_languages(text)
    if not text.lstrip().startswith("#EXTM3U"):
        return None
    langs = _hls_audio_languages(text)
    if langs is not None:
        return langs or None
    return _muxed_languages(stream_url, text, referer, timeout)


def _hls_audio_languages(text):
    """Set of lowercase language codes from an HLS master's audio-group
    declarations; None when the master declares no audio groups (muxed audio,
    unknowable at playlist level)."""
    audio_lines = [ln for ln in text.splitlines() if "#EXT-X-MEDIA:TYPE=AUDIO" in ln]
    if not audio_lines:
        return None
    langs = set()
    for ln in audio_lines:
        m = re.search(r'LANGUAGE="([^"]+)"', ln)
        if m:
            langs.add(m.group(1).lower())
    return langs or None


def _mpd_languages(text):
    langs = set()
    for m in re.finditer(r"<AdaptationSet\b[^>]*>", text):
        tag = m.group(0)
        if re.search(r'contentType="audio"|mimeType="audio', tag):
            lm = re.search(r'lang="([^"]+)"', tag)
            if lm:
                langs.add(lm.group(1).lower())
    return langs or None


def _muxed_languages(playlist_url, playlist_text, referer, timeout):
    url, text = playlist_url, playlist_text
    for _ in range(3):
        if "#EXT-X-STREAM-INF" not in text:
            break
        lines = text.splitlines()
        for i, ln in enumerate(lines):
            if ln.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines) and lines[i + 1].startswith("http"):
                url = urljoin(playlist_url, lines[i + 1].strip())
                text = _fetch_text(url, referer, timeout)
                if text is None:
                    return None
                break
        else:
            return None
    seg = next((ln.strip() for ln in text.splitlines() if ln.startswith("http")), None)
    if not seg:
        return None
    data = _fetch_partial(urljoin(url, seg), referer, timeout)
    if data is None:
        return None
    key_url, iv = _hls_key(text, url)
    if key_url:
        key = _fetch_key(key_url, referer, timeout)
        if key is None:
            return None
        data = _decrypt(data, key, iv)
    langs, saw_audio = _ts_audio_languages(data)
    if not saw_audio:
        return set()
    return set(langs) or None


def _hls_key(text, base_url):
    m = re.search(r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)"(?:,IV=0x([0-9A-Fa-f]+))?', text)
    if not m:
        return None, None
    key_url = urljoin(base_url, m.group(1))
    iv = bytes.fromhex(m.group(2)) if m.group(2) else None
    if iv is None:
        seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
        seq = int(seq.group(1)) if seq else 0
        iv = seq.to_bytes(16, "big")
    return key_url, iv


def _http_get(url, **kw):
    return requests.Session().get(url, **kw)


def _fetch_text(url, referer, timeout):
    try:
        return _http_get(url, headers=_headers(referer), timeout=timeout).text
    except requests.exceptions.RequestException:
        return None


def _fetch_partial(url, referer, timeout):
    try:
        headers = _headers(referer)
        headers["Range"] = f"bytes=0-{_HEADER_BYTES - 1}"
        r = _http_get(url, headers=headers, timeout=timeout, stream=True)
        if r.status_code not in (200, 206):
            return None
        return r.content[:_HEADER_BYTES]
    except requests.exceptions.RequestException:
        return None


def _fetch_key(url, referer, timeout):
    try:
        return _http_get(url, headers=_headers(referer), timeout=timeout).content[:16]
    except requests.exceptions.RequestException:
        return None


def _headers(referer):
    headers = {"User-Agent": DEFAULT_UA}
    if referer:
        headers["Referer"] = referer
    return headers


def _decrypt(data, key, iv):
    from Crypto.Cipher import AES

    n = len(data) // 16 * 16
    if not n:
        return b""
    return AES.new(key, AES.MODE_CBC, iv).decrypt(data[:n])


def _ts_audio_languages(data, packets=80):
    """Parse leading TS packets: PAT -> PMT -> ISO 639 language descriptors.
    Returns (languages, saw_audio)."""
    langs = []
    saw_audio = False
    pmt_pid = None
    seen = set()
    for i in range(0, min(len(data), packets * _TS_PACKET), _TS_PACKET):
        pkt = data[i : i + _TS_PACKET]
        if len(pkt) < _TS_PACKET or pkt[0] != 0x47:
            continue
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if pid in seen:
            continue
        seen.add(pid)
        body = _ts_body(pkt)
        if body is None or len(body) < 14:
            continue
        if pid == 0 and body[1] == 0x00:
            pmt_pid = int.from_bytes(body[11:13], "big") & 0x1FFF
        elif pmt_pid is not None and pid == pmt_pid and body[1] == 0x02:
            section_len = ((body[2] & 0x0F) << 8) | body[3]
            prog_info_len = ((body[11] & 0x0F) << 8) | body[12]
            pos = 13 + prog_info_len
            end = min(len(body), 4 + section_len)
            while pos + 5 <= end:
                stype = body[pos]
                es_info_len = ((body[pos + 3] & 0x0F) << 8) | body[pos + 4]
                desc_end = min(pos + 5 + es_info_len, end)
                if stype in _AUDIO_STREAM_TYPES:
                    saw_audio = True
                    d = pos + 5
                    while d + 2 <= desc_end:
                        tag, ln = body[d], body[d + 1]
                        if tag in (0x0A, 0x59) and ln >= 3 and d + 2 + 3 <= desc_end:
                            try:
                                langs.append(body[d + 2 : d + 5].decode("ascii").lower())
                            except UnicodeDecodeError:
                                pass
                            break
                        d += 2 + ln
                pos = desc_end
    return langs, saw_audio


def _ts_body(pkt):
    """TS packet payload, skipping the adaptation field when present; the
    payload starts with the pointer_field (0 for PSI) in PSI packets."""
    afc = (pkt[3] >> 4) & 0x3
    if afc == 0:
        return None
    off = 4
    if afc & 0x2:
        off += 1 + pkt[4]
    return pkt[off:]
