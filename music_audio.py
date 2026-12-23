"""FFmpeg / yt-dlp audio helpers: sources, option builders, URL freshness, lyrics."""
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Optional

from discord import FFmpegPCMAudio, PCMVolumeTransformer

log = logging.getLogger(__name__)

_EXPIRE_RE = re.compile(r"[?&]expire=(\d+)")


def stream_url_stale(url: Optional[str], now: float) -> bool:
    """Missing, a YouTube page, or a googlevideo URL past expire=."""
    if not url:
        return True
    if "googlevideo.com" in url:
        match = _EXPIRE_RE.search(url)
        if not match:
            return False
        return int(match.group(1)) <= now
    return "youtube.com" in url or "youtu.be" in url


# Opus-first: itag 251 (~130-160k VBR) beats AAC 140 (128k). Some clients only
# offer muxed formats, so fall back to itag 18 (360p AAC) before any larger video.
YTDL_FORMAT = "bestaudio[acodec=opus]/bestaudio/18/best[height<=480]/best"


# googlevideo fingerprints the HTTP client, and ffmpeg's default "Lavf/.." UA gets
# answered with "HTTP error 403 Forbidden" (discord.py then reports FFmpeg exit code 8
# and the track is skipped). Send the same browser UA yt-dlp extracts with, so the
# extraction request and the media fetch look like one client.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# Input side. -user_agent: googlevideo answers ffmpeg's default "Lavf/.." UA with
# HTTP 403 (see USER_AGENT). -reconnect*: ride out a dropped CDN connection in place,
# which beats after_play's refresh+resume because that one resumes from the position
# clock and so skips the silent seconds. Only 5xx is retried: a 403 on a signed URL is
# terminal, so retrying it just burns seconds and re-hammers a CDN already refusing this
# host. -reconnect_on_network_error is NOT on by default (help says false), so it is
# spelled out. -rw_timeout (microseconds) is the only stall bound ffmpeg 7 still
# exposes; 4s is ~4000x a healthy read, so it trips on a real stall without aborting a
# merely slow link. -probesize/-analyzeduration cap probing (ffmpeg defaults to 5MB):
# Muxed mp4 (itag 18) moov already describes both streams,
# so 64k/0 identifies the audio immediately (measured first PCM ~0.27s warm); probing
# 1M just downloads more of a throttled CDN file before the first frame. Do NOT add -buffer_size:
# it is a tcp/socket option and http inputs reject it ("Option buffer_size not found"),
# aborting the open. Do not add +nobuffer either: trading buffer for latency is what
# makes Discord bots stutter. -thread_queue_size and -fflags +genpts+discardcorrupt
# measured byte-identical (inert) on the WebM/Opus path and are gone.
FFMPEG_BEFORE = (
    f'-user_agent "{USER_AGENT}" '
    "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
    "-reconnect_on_network_error 1 -reconnect_on_http_error 5xx "
    "-rw_timeout 4000000 "
    "-nostdin -probesize 64k -analyzeduration 0"
)


# discord.py fixes the PCM output itself (-f s16le -ar 48000 -ac 2), which is what
# pins a source at any sample rate to Discord's 48kHz — so we only strip non-audio
# streams here and let -af effects get appended per play. Repeating -ar/-ac would
# just make ffmpeg warn about duplicate options on every track.
FFMPEG_OPTIONS = "-vn -sn -dn"


def warm_dns(url: Optional[str]) -> None:
    """Pre-resolve a stream host so ffmpeg's own lookup hits a warm resolver cache.

    Measured 2026-12-19: ffmpeg's first fetch of a fresh googlevideo URL stalled
    8-13s before even logging a TCP connection attempt (its getaddrinfo), while a
    Python getaddrinfo for the same host took ~0.05s and every ffmpeg fetch after
    it started in ~0.27s. Best-effort: failures are ffmpeg's to report, not ours.
    """
    host = urllib.parse.urlparse(url or "").hostname
    if not host:
        return
    try:
        socket.getaddrinfo(host, 443, 0, socket.SOCK_STREAM)
    except OSError:
        pass


def opus_bitrate(channel_bitrate: Optional[int]) -> int:
    """kbps for the encoder: match the channel, capped at 256.

    Encoding above the channel bitrate (e.g. 128 into a default 64 kbps
    channel) sends packets the channel is not provisioned for; Discord
    drops/throttles them and listeners hear silence or breakup. Unknown
    channel bitrate falls back to 128.
    """
    kbps = int(channel_bitrate or 0) // 1000
    if kbps <= 0:
        return 128
    return max(32, min(256, kbps))


class PlayClock:
    """Playback position estimate: seek offset + wall time not spent paused."""

    def __init__(self):
        self.offset = 0.0
        self.started: Optional[float] = None
        self.paused_at: Optional[float] = None

    def start(self, offset: float = 0.0, now: Optional[float] = None):
        self.offset = float(offset)
        self.started = time.monotonic() if now is None else now
        self.paused_at = None

    def pause(self, now: Optional[float] = None):
        if self.started is not None and self.paused_at is None:
            self.paused_at = time.monotonic() if now is None else now

    def resume(self, now: Optional[float] = None):
        if self.paused_at is not None and self.started is not None:
            now = time.monotonic() if now is None else now
            self.started += now - self.paused_at
            self.paused_at = None

    def position(self, now: Optional[float] = None) -> int:
        if self.started is None:
            return 0
        now = time.monotonic() if now is None else now
        end = self.paused_at if self.paused_at is not None else now
        return max(0, int(self.offset + end - self.started))


def should_reconnect(was_playing: bool, stopping: bool, humans_in_channel: int) -> bool:
    """Unexpected voice drop: only fight back if a song was live and someone is listening."""
    return bool(was_playing) and not stopping and humans_in_channel > 0


def should_advance(paused: bool, skipping: bool) -> bool:
    """A paused player never reads its source, so it cannot end naturally. An after-callback
    while paused means the voice client died (disconnect/stop): do not burn the next song."""
    return skipping or not paused


# YouTube bot-gate signatures: these need cookies (or a different client), not a newer yt-dlp.
_COOKIE_YTDLP_HINTS = ("sign in to confirm", "http error 403")

# Extractor-broken signatures: these clear up with a newer yt-dlp.
_STALE_YTDLP_HINTS = ("unable to extract", "nsig", "signature", "player response", "po token")

COOKIE_HINT = (
    "YouTube is gating every client; set YTDLP_COOKIES to a cookies.txt from a "
    "logged-in browser (see README), or try a proxy/VPN"
)


def needs_cookies(message: str) -> bool:
    low = (message or "").lower()
    return any(h in low for h in _COOKIE_YTDLP_HINTS)


def ytdlp_failure_hint(message: str) -> str:
    """Extra log text pointing at the real fix for a failed extraction."""
    if needs_cookies(message):
        return f" ({COOKIE_HINT})"
    low = (message or "").lower()
    if any(h in low for h in _STALE_YTDLP_HINTS):
        return " (looks like a stale yt-dlp; rebuild the image or run: pip install -U yt-dlp)"
    return ""


_EFFECT_AF = {
    # level=0 disables alimiter's auto-level. With it on the limiter normalises the
    # output back to 0dBFS (measured: peak 1.000 on a hot bass source), so the 0.95
    # limit is ignored and loud masters pump. Off, it is a clean -0.45dBFS ceiling.
    "bass": "bass=g=8,alimiter=limit=0.95:level=0",
    "nightcore": "asetrate=48000*1.25,aresample=48000",
}


def parse_seek(text: str) -> Optional[int]:
    """`90`, `1:30`, or `1:02:03` → seconds. None if it isn't a time."""
    parts = (text or "").strip().split(":")
    if not parts or len(parts) > 3:
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums) or any(n >= 60 for n in nums[1:]):
        return None
    total = 0
    for n in nums:
        total = total * 60 + n
    return total


def format_time(seconds: Optional[int]) -> str:
    """`90` -> `1:30`, `3723` -> `1:02:03`. `None` -> `--:--`."""
    if seconds is None:
        return "--:--"
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


_BAR_LENGTH = 20


def progress_bar(position: int, duration: Optional[int]) -> str:
    """`━━━●━━━` bar; a full bar when duration is unknown."""
    if not duration:
        return "━" * _BAR_LENGTH
    filled = int(_BAR_LENGTH * max(0, int(position)) / max(1, int(duration)))
    filled = max(0, min(filled, _BAR_LENGTH - 1))
    return "━" * filled + "●" + "─" * (_BAR_LENGTH - filled - 1)


def build_ffmpeg_options(base: dict, effect: str = "off", seek: int = 0) -> dict:
    """Copy. Shared default stays put."""
    before = base.get("before_options") or ""
    if seek > 0:
        before = f"{before} -ss {int(seek)}".strip()
    options = base.get("options") or "-vn"
    af = _EFFECT_AF.get(effect or "")
    if af:
        options = f"{options} -af {af}"
    return {"before_options": before, "options": options}


# Ordered client fallback list. yt-dlp tries each client in turn until one yields playable
# formats, so a gated client (LOGIN_REQUIRED / "Sign in to confirm") rolls over to the
# next. Override the whole list with YTDLP_PLAYER_CLIENT (comma-separated).
DEFAULT_PLAYER_CLIENTS = ("android_vr", "tv", "ios", "mweb")


def ytdl_client_options() -> dict:
    """Client identity plus opt-in escape hatches for hosts YouTube answers with 403.

    Always pins the browser UA so yt-dlp's extraction and the ffmpeg media fetch agree.
    YTDLP_COOKIES points at a Netscape cookies.txt (the reliable fix once YouTube
    blocks the host's IP). YTDLP_PLAYER_CLIENT overrides the ordered fallback list;
    by default we try android_vr, tv, ios, mweb in order, so YouTube gating one client
    (Dec 2026: visionos/tv_samsung are both LOGIN_REQUIRED) doesn't take the bot down.
    """
    opts = {"http_headers": {"User-Agent": USER_AGENT}}
    deno = shutil.which("deno") or os.path.expanduser("~/.local/bin/deno")
    if os.access(deno, os.X_OK):
        opts["js_runtimes"] = {"deno": {"path": deno}}
    cookies = os.getenv("YTDLP_COOKIES", "").strip()
    if cookies:
        # yt-dlp silently ignores an unreadable path, so say so rather than claiming
        # to use cookies that were never loaded.
        if os.access(cookies, os.R_OK):
            opts["cookiefile"] = cookies
            log.info("yt-dlp: using cookies from %s", cookies)
        else:
            log.warning("YTDLP_COOKIES %s is not readable; ignoring it", cookies)
    client = os.getenv("YTDLP_PLAYER_CLIENT", "").strip()
    clients = [c.strip() for c in client.split(",") if c.strip()] if client else list(DEFAULT_PLAYER_CLIENTS)
    opts["extractor_args"] = {"youtube": {"player_client": clients}}
    log.info("yt-dlp: player_client=%s", ",".join(clients))
    return opts


def fetch_lyrics(title: str) -> str:
    """Plain lyrics from LRCLIB, else synced. Empty string if nothing matches."""

    def get(url: str):
        req = urllib.request.Request(
            url, headers={"User-Agent": "JotaroBot/1.0 (discord)"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)

    def pick(data) -> str:
        if not isinstance(data, dict):
            return ""
        return (data.get("plainLyrics") or data.get("syncedLyrics") or "").strip()

    text = ""
    try:
        text = pick(get(
            "https://lrclib.net/api/get?" + urllib.parse.urlencode({"track_name": title})
        ))
    except Exception:
        text = ""
    if not text:
        try:
            data = get(
                "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": title})
            )
        except Exception:
            data = None
        if isinstance(data, list):
            for hit in data:
                text = pick(hit)
                if text:
                    break
    return text[:2000]


class _StrictExitMixin:
    """Surface a non-zero ffmpeg exit. discord.py checks too early if the process has not reaped."""

    def read(self) -> bytes:
        data = super().read()
        if data or self._current_error is not None:
            return data
        proc = getattr(self, "_process", None)
        if proc is None or not hasattr(proc, "wait"):
            return data
        if proc.poll() is None:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                return data
            self._check_process_returncode()
        return data


class TrackAudio(_StrictExitMixin, FFmpegPCMAudio):
    """PCM path: decode, volume/effects, re-encode by discord.py."""


class VolumeAudio(PCMVolumeTransformer):
    """Player reads _current_error on the wrapper; ffmpeg sets it on the inner source."""

    @property
    def _current_error(self):
        return getattr(self.original, "_current_error", None)
