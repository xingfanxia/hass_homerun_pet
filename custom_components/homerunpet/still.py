"""LOCAL PATCH (ax-home, 2026-11-23; PATCH-NOTES.md beside this file): a camera still.

One frame of the camera's own HLS stream, taken on request. The stream address carries
an access token, so it never leaves this process: the playlist and the newest segment
are fetched here over HTTPS, from EZVIZ's ys7.com hosts only (EZVIZ_DOMAIN), with the
session camera.py passes in (Home Assistant's shared client session, which verifies
certificates and host names), and the decoder,
ffmpeg run as our own subprocess, gets only media bytes on its stdin and gives one
JPEG on its stdout. Its command line holds no address; its stderr is discarded.

No Home Assistant import here: camera.py supplies the session, the decoder binary, the
coroutine that resolves the address and the way background tasks are started. Logs
carry exception class names, HTTP status codes and fixed phrases written below, never
an address, a token, a response body or a vendor's message.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Optional

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

TTL = 4.0  # s: a frame is answered again for this long
TIMEOUT = 7.0  # s: one capture (address + playlist + segment + decode), under the proxy's 10 s
RETRY = 30.0  # s: after a failed capture the placeholder, without trying
SOURCE_TTL = 1800.0  # s: reuse a live address (Ezviz grants it 3600 s)
MIN_JPEG = 1024  # a smaller "JPEG" is not a frame
MAX_PLAYLIST = 256 * 1024  # bytes, each playlist
MAX_MEDIA = 8 * 1024 * 1024  # bytes, init segment + media segment together
MAX_JPEG = 4 * 1024 * 1024  # bytes of decoder output
MAX_REDIRECTS = 3  # Ezviz sends the playlist through two 302s, each to another *.ys7.com host

# The only domain the stream's media and the vendor client's EZVIZ API calls may use: EZVIZ
# (萤石), the cloud these cameras stream through. The integration's API host is
# https://open.ys7.com (const.DEFAULT_YS_DOMAIN, the ysDomain HomeRun answers); the playlist
# it hands out redirects to other ys7.com hosts, which serve the segments (checked
# 2026-11-23 on all three cameras, PATCH-NOTES.md). Fixed here, not taken from a URL.
EZVIZ_DOMAIN = "ys7.com"

_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^",]*)')


class StillError(Exception):
    """A step refused or failed; ``reason`` is a fixed phrase from this file."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Refused(StillError):
    """The media did not meet the rules (scheme, host, size, format)."""


class HttpStatus(StillError):
    """An HTTP answer other than 200 or a followed redirect."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")


def ezviz_refusal(url: URL | str) -> Optional[str]:
    """None when ``url`` may be requested: HTTPS on EZVIZ_DOMAIN or a dot-separated
    subdomain of it (an IP address never is); else a fixed phrase saying why not.

    The host is the one the connection would use (yarl's raw_host: lower case, IDNA
    encoded), so a look-alike name cannot pass as ys7.com.
    """
    try:
        url = URL(url) if isinstance(url, str) else url
        host = (url.raw_host or "").lower()
    except ValueError:  # the vendor's answer is not a URL yarl reads
        return "not a URL"
    if url.scheme != "https":
        return "not https"
    host = host[:-1] if host.endswith(".") else host
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "an IP address, not an EZVIZ host"
    if not all(host.split(".")) or not (
        host == EZVIZ_DOMAIN or host.endswith("." + EZVIZ_DOMAIN)
    ):
        return "host outside EZVIZ's domain"
    return None


def _allowed(url: URL) -> URL:
    if (why := ezviz_refusal(url)) is not None:
        raise Refused(why)
    return url


async def _get(
    session: aiohttp.ClientSession, url: URL, limit: int, what: str
) -> tuple[URL, bytes]:
    """GET ``url`` (redirects followed by hand, each checked before it is requested), at
    most ``limit`` bytes."""
    for _ in range(MAX_REDIRECTS + 1):
        _allowed(url)
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status in _REDIRECT_STATUS:
                location = resp.headers.get("Location")
                if not location:
                    raise HttpStatus(resp.status)
                url = url.join(URL(location))
                continue
            if resp.status != 200:
                raise HttpStatus(resp.status)
            if resp.content_length is not None and resp.content_length > limit:
                raise Refused(f"{what} too large")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body += chunk
                if len(body) > limit:
                    raise Refused(f"{what} too large")
            return url, bytes(body)
    raise Refused("too many redirects")


def _attrs(line: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR.findall(line.split(":", 1)[1])}


def _parse(text: str) -> tuple[list[tuple[float, str]], list[tuple[str, Optional[dict], bool]]]:
    """(variants as (bandwidth, uri), segments as (uri, map attributes, byte range))."""
    lines = [ln.strip() for ln in text.splitlines()]
    if not lines or lines[0].lstrip("﻿") != "#EXTM3U":
        raise Refused("not a playlist")
    variants: list[tuple[float, str]] = []
    segments: list[tuple[str, Optional[dict], bool]] = []
    bandwidth: Optional[float] = None
    init: Optional[dict] = None
    byterange = False
    for line in lines[1:]:
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            try:
                bandwidth = float(_attrs(line).get("BANDWIDTH", "0"))
            except ValueError:
                bandwidth = 0.0
        elif line.startswith("#EXT-X-KEY:"):
            if _attrs(line).get("METHOD", "NONE") != "NONE":
                raise Refused("encrypted segments")
        elif line.startswith("#EXT-X-MAP:"):
            init = _attrs(line)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            byterange = True
        elif line.startswith("#"):
            continue
        elif bandwidth is not None:
            variants.append((bandwidth, line))
            bandwidth = None
        else:
            segments.append((line, init, byterange))
            byterange = False
    return variants, segments


async def fetch_newest_segment(session: aiohttp.ClientSession, source: str) -> tuple[bytes, str]:
    """The newest complete segment (behind its init segment when fMP4) and its format."""
    url, body = await _get(session, URL(source), MAX_PLAYLIST, "playlist")
    variants, segments = _parse(body.decode("utf-8", "replace"))
    if variants:  # a master playlist: the variant with the most bandwidth
        url, body = await _get(
            session, url.join(URL(max(variants)[1])), MAX_PLAYLIST, "playlist"
        )
        variants, segments = _parse(body.decode("utf-8", "replace"))
        if variants:
            raise Refused("master playlist inside a master playlist")
    if not segments:
        raise Refused("no segment yet")
    uri, init, byterange = segments[-1]
    if byterange or (init and "BYTERANGE" in init):
        raise Refused("byte-range segments")
    head = b""
    if init:
        if not init.get("URI"):
            raise Refused("init segment without URI")
        _, head = await _get(session, url.join(URL(init["URI"])), MAX_MEDIA, "segment")
    _, media = await _get(session, url.join(URL(uri)), MAX_MEDIA - len(head), "segment")
    if init:
        return head + media, "mov"
    if not (media[:1] == b"\x47" and len(media) > 376 and media[188] == 0x47 == media[376]):
        raise Refused("segment is not MPEG-TS")
    return media, "mpegts"


async def _feed(stdin: asyncio.StreamWriter, data: bytes) -> None:
    try:
        stdin.write(data)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # the decoder stopped reading: it has its frame, or its exit status says why
    finally:
        stdin.close()


async def _read(stdout: asyncio.StreamReader, limit: int) -> bytes:
    out = bytearray()
    while chunk := await stdout.read(65536):
        out += chunk
        if len(out) > limit:
            raise Refused("decoder output too large")
    return bytes(out)


def decoder_args(binary: str, fmt: str) -> list[str]:
    """ffmpeg reads one forced format from its stdin only (no protocol but pipe)."""
    return [
        binary, "-hide_banner", "-nostats", "-loglevel", "quiet",
        "-protocol_whitelist", "pipe", "-f", fmt, "-i", "pipe:0",
        "-map", "0:v:0", "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "4",
        "-f", "image2pipe", "pipe:1",
    ]  # fmt: skip


async def decode_jpeg(binary: str, media: bytes, fmt: str) -> bytes:
    """One JPEG from ``media``. Whatever ends this coroutine (its result, an error, the
    caller's deadline or a cancellation), the decoder has been killed and reaped first."""
    proc = await asyncio.create_subprocess_exec(
        *decoder_args(binary, fmt),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    feeder = asyncio.create_task(_feed(proc.stdin, media))
    try:
        image = await _read(proc.stdout, MAX_JPEG)
        status = await proc.wait()
    finally:
        if proc.returncode is None:
            try:
                proc.kill()  # SIGKILL before any await: nothing left running even if we
            except ProcessLookupError:  # are cancelled again while reaping it below
                pass
            await proc.wait()
        feeder.cancel()
        await asyncio.wait({feeder})
    if status != 0:
        raise StillError(f"decoder exit {status}")
    return image


class StillCapture:
    """One camera's still: the last frame, the one capture in flight, the live address.

    camera.py keeps one per device in ``hass.data`` (not on the entity), so an entity
    created by a reload finds the capture its predecessor started rather than starting a
    second decoder; the old entity's removal also ends that capture (``async_stop``), and
    from the start of that removal the old entity asks for nothing more (camera.py).
    """

    def __init__(self) -> None:
        self.frame: Optional[bytes] = None
        self.frame_at = 0.0
        self.retry_at = 0.0
        self.task: Optional[asyncio.Task] = None
        self.source: Optional[str] = None
        self.source_until = 0.0
        self.failed = False

    async def async_image(
        self,
        *,
        resolve: Callable[[], Awaitable[Optional[str]]],
        session: aiohttp.ClientSession,
        binary: str,
        spawn: Callable[[Coroutine[Any, Any, Optional[bytes]]], asyncio.Task],
        label: str,
    ) -> Optional[bytes]:
        """A recent frame, or None (the caller answers its placeholder).

        The last frame while it is younger than TTL; else the capture in flight (started
        if there is none), which every caller shares. After a failure, None for RETRY s.
        """
        now = time.monotonic()
        if self.frame and now - self.frame_at < TTL:
            return self.frame
        if now < self.retry_at:
            return None
        if self.task is None or self.task.done():
            self.task = spawn(self._capture(resolve, session, binary, label))
        task = self.task
        try:
            # shield: a caller that gives up does not cancel the capture others wait for
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and not (current and current.cancelling()):
                return None  # the capture was ended (async_stop), not this caller
            raise

    async def async_stop(self) -> None:
        """End the capture in flight (decoder killed and reaped); forget frame and address.

        The ended task stays in ``self.task`` until it is done, and it is done only once
        its decoder has been reaped (decode_jpeg), so nobody starts another capture, and a
        second decoder, for this camera meanwhile: a caller in between shares the ending
        task and gets None.
        """
        task = self.task
        if task and not task.done():
            task.cancel()
            await asyncio.wait({task})
        if self.task is task:
            self.task = None
        self.frame, self.source = None, None

    async def _capture(
        self,
        resolve: Callable[[], Awaitable[Optional[str]]],
        session: aiohttp.ClientSession,
        binary: str,
        label: str,
    ) -> Optional[bytes]:
        started = time.monotonic()
        image: Optional[bytes] = None
        reason = "no frame"
        try:
            async with asyncio.timeout(TIMEOUT):
                if not self.source or started > self.source_until:
                    self.source = await resolve() or None
                    self.source_until = started + SOURCE_TTL
                if self.source:
                    media, fmt = await fetch_newest_segment(session, self.source)
                    image = await decode_jpeg(binary, media, fmt)
                    del media
        except TimeoutError:
            reason = f"nothing in {TIMEOUT:.0f} s"
        except StillError as err:
            reason = f"{type(err).__name__}: {err.reason}"
        except Exception as err:  # noqa: BLE001 - the placeholder is the answer
            reason = type(err).__name__
        if image and image[:3] == b"\xff\xd8\xff" and len(image) >= MIN_JPEG:
            self.frame, self.frame_at = image, time.monotonic()
            self.failed = False
            _LOGGER.debug(
                "Still for %s: %d bytes in %.1f s", label, len(image), self.frame_at - started
            )
            return image
        self.frame, self.source = None, None  # a fresh address next time
        self.retry_at = time.monotonic() + RETRY
        log = _LOGGER.debug if self.failed else _LOGGER.warning
        self.failed = True
        log("No still from %s's stream (%s); the placeholder for %.0f s", label, reason, RETRY)
        return None
