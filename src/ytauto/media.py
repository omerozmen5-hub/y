"""Stock media for every scene: stock videos, then stock photos, then a generated background.

Stock footage comes from the providers listed in ``cfg.media.providers``, in that order
of preference (default: Pixabay, then Pexels). A provider is only used when its API key
is set: ``PIXABAY_API_KEY`` or ``PEXELS_API_KEY``. Pixabay is the primary source because
Pexels paused issuing new API keys (2026-09-30); a Pexels key that already exists keeps
working. Without any key every scene gets a generated background.

:func:`fetch_scene_media` returns one :class:`SceneMedia` per narrated scene, in the
order of ``narration.scenes`` and with the same ``index``:

* ``kind="video"``: MP4 clips. The videos of the first provider are searched with each
  of the scene's search terms in turn, then those of the next provider, and clips are
  downloaded until their real durations (measured with
  :func:`ytauto.ffmpeg_utils.probe_duration`), each counted as at most the clip cap
  (:data:`CLIP_CAP_SECONDS`, for pacing: a cut every few seconds), add up to the
  scene's narration duration. If the libraries run dry first, the clips found are used
  as they are when their full length covers the scene (the renderer then shows more of
  each clip). Only when even their full length is too short are they repeated in order
  until it covers the scene; the renderer continues a repeated clip where it left off.
* ``kind="image"``: photos (first provider, then the next), re-encoded as plain RGB
  JPEGs (EXIF rotation applied), meant to be animated with a Ken Burns effect. Used
  when no footage was found, or when the full length of the footage found covers less
  than :data:`MIN_VIDEO_COVERAGE` of the scene.
* ``kind="generated"`` with ``paths=[]``: nothing usable was found or no provider has
  an API key. The renderer draws an animated gradient instead.

Footage choice: of each video, the smallest rendition that fills the frame without
upscaling is downloaded (1920x1080 for a 1920x1080 frame even when 4K exists), never
one above 2160p. Pixabay's video search has no orientation filter and portrait clips
are rare there, so for Shorts its portrait clips are tried first and landscape clips are
accepted too (the renderer centre-crops them to the portrait frame).

Running out of footage never fails the pipeline. API errors, rate limits, broken
downloads and files ffprobe cannot read all fall through to the next fallback. Searches
and downloads are retried with exponential backoff; HTTP 429 honours ``Retry-After``
(and, for Pixabay, ``X-RateLimit-Reset``). When Pixabay reports that no requests are
left in its window (``X-RateLimit-Remaining: 0``), the next request waits for the
window to reset (at most :data:`RATE_LIMIT_WAIT_CAP_SECONDS`). If a provider keeps
failing (rejected key, long rate limit, repeated errors) it is switched off for the
rest of the run, so a dead service cannot stall the pipeline; the next provider and
the other fallbacks still work.

Search responses are cached on disk in ``cfg.media.cache_dir`` for
``cfg.media.cache_ttl_hours`` (default 24 hours, as Pixabay's API terms require), keyed
by provider, endpoint and request parameters (never the API key). Cached Pixabay photo
searches are used for at most 23 hours (:data:`PIXABAY_PHOTO_LINK_LIFETIME_SECONDS`)
because their image links expire. Expired and corrupt cache files are ignored and
deleted; files are written atomically. Within a run, search results are also cached
per query, and a video (or photo) of a provider is downloaded at most once, so the
same footage is never used in two scenes. Media files are written to
``<workdir>/media/``.

API keys never reach the logs or error messages. Pixabay takes its key in the query
string, so request URLs that appear in exception messages, in this module's log
records and in urllib3's debug logs are redacted (``key=[REDACTED]``).

Each ``SceneMedia.credit`` holds the attribution for that scene, e.g. ``"Video by Jane
Doe on Pixabay: https://pixabay.com/videos/ocean-waves-12345/"`` (the link to the video
or photo page is added when the API returns a valid one). Several credits are joined
with ``"; "``. :func:`credits_text` turns the credits of a whole video into a block for
the YouTube description, headed by links to the providers whose media was used, as
the Pexels and Pixabay API guidelines ask.
"""
from __future__ import annotations

import abc
import email.utils
import hashlib
import json
import logging
import math
import os
import random
import re
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, TypeVar

import requests
from PIL import Image, ImageOps

from .config import STOCK_KEY_ENV, Config, StockProvider
from .ffmpeg_utils import probe_duration
from .models import Format, Narration, SceneMedia, VideoScript

logger = logging.getLogger(__name__)

Orientation = Literal["landscape", "portrait", "square"]
MediaKind = Literal["video", "image"]

# --- providers -----------------------------------------------------------------------------
PROVIDER_NAMES: dict[StockProvider, str] = {"pixabay": "Pixabay", "pexels": "Pexels"}
PROVIDER_URLS: dict[StockProvider, str] = {"pixabay": "https://pixabay.com", "pexels": "https://www.pexels.com"}
MAX_QUERY_CHARS = 100  # longest search query sent (Pixabay's limit for its URL-encoded q)

# --- Pixabay API (https://pixabay.com/api/docs/) -------------------------------------------
PIXABAY_VIDEO_SEARCH_URL = "https://pixabay.com/api/videos/"
PIXABAY_PHOTO_SEARCH_URL = "https://pixabay.com/api/"
PIXABAY_PER_PAGE = 20  # the API accepts 3-200
# Renditions of every Pixabay video: large ~3840x2160 (often missing: empty URL, size 0),
# medium ~1920x1080 (1280x720 for old videos, always present), small ~1280x720, tiny ~960x540.
PIXABAY_VIDEO_RENDITIONS = ("large", "medium", "small", "tiny")
PIXABAY_PHOTO_ORIENTATION: dict[Orientation, str] = {"landscape": "horizontal", "portrait": "vertical", "square": "all"}
RATE_LIMIT_WAIT_CAP_SECONDS = 65.0  # Pixabay's window is 60 s; never wait longer than this for it
# Photo links in Pixabay responses (largeImageURL) are temporary: they work for about a
# day. Cached photo searches are therefore used for at most 23 hours, whatever
# media.cache_ttl_hours says, so their links are still valid while a run downloads them.
PIXABAY_PHOTO_LINK_LIFETIME_SECONDS = 23 * 3600.0

# --- Pexels API (https://www.pexels.com/api/documentation/) --------------------------------
PEXELS_VIDEO_SEARCH_URL = "https://api.pexels.com/videos/search"
PEXELS_PHOTO_SEARCH_URL = "https://api.pexels.com/v1/search"
PEXELS_PER_PAGE = 15
PEXELS_SIZE = "medium"  # Pexels' minimum size filter: medium = Full HD videos / 12 MP photos

# --- HTTP ----------------------------------------------------------------------------------
CONNECT_TIMEOUT_SECONDS = 10.0
READ_TIMEOUT_SECONDS = 60.0  # longest silence allowed between two reads, not a total limit
MAX_RETRIES = 3  # retries after the first attempt, for every search and every download
BACKOFF_BASE_SECONDS = 1.0  # delay before retry n: base * 2**(n-1), plus up to 25 % jitter
RATE_LIMIT_BACKOFF_BASE_SECONDS = 5.0  # the same, for HTTP 429 without a Retry-After header
BACKOFF_MAX_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 60.0  # a longer Retry-After switches the provider off for this run
API_FAILURE_LIMIT = 3  # consecutive failed searches before a provider is switched off
DOWNLOAD_FAILURE_LIMIT = 5  # consecutive failed downloads (per provider and media kind) before giving up
MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
ERROR_DETAIL_CHARS = 200  # how much of an API error response is quoted in messages
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})

# --- search response cache -----------------------------------------------------------------
CACHE_CLOCK_SKEW_SECONDS = 300.0  # entries up to this far "in the future" still count as fresh
CACHE_TEMP_MAX_AGE_SECONDS = 3600.0  # leftovers of interrupted writes older than this are deleted

# --- footage selection ---------------------------------------------------------------------
MIN_CLIP_SECONDS = 4.0  # shortest stock video considered (duration reported by the API)
MIN_PROBED_SECONDS = 2.0  # a downloaded clip shorter than this (measured) is discarded
CLIP_CAP_SECONDS: dict[str, float] = {"long": 7.0, "short": 6.0}  # most of one clip used per cut
DEFAULT_CLIP_CAP_SECONDS = 7.0
PREFERRED_MAX_SOURCE_SECONDS = 60.0  # longer videos are tried last: big downloads, 7 s used
MAX_SOURCE_SHORT_SIDE = 2160  # never download files above 2160p
MAX_UPSCALE = 1.5  # skip files that would have to be enlarged more than this to fill the frame
# A landscape clip centre-cropped into a portrait frame (Pixabay, Shorts): the crop of a
# 1920x1080 clip is enlarged 1.78x to fill 1080x1920. Smaller clips would look too soft.
MAX_UPSCALE_CROPPED = 1.8
MAX_PREFERRED_FPS = 31.0  # higher frame rates only win when nothing else has that resolution
MAX_CLIPS_PER_SCENE = 12
MAX_PATHS_PER_SCENE = 60  # bound for repeated clips when footage is scarce
MIN_VIDEO_COVERAGE = 0.5  # footage covering less of the scene than this loses to photos
MAX_IMAGES_PER_SCENE = 8
MIN_IMAGE_SHORT_SIDE = 480
JPEG_QUALITY = 92
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")  # formats accepted from the photo CDNs
MEDIA_SUBDIR = "media"

# --- credits -------------------------------------------------------------------------------
# Pexels and Pixabay API guidelines: show a prominent link to the site and credit the
# creators, ideally with a link to the video or photo page. YouTube turns plain URLs in
# descriptions into links.
CREDITS_MAX_CHARS = 2000
CREDIT_SEPARATOR = "; "
MAX_NAME_CHARS = 80
MAX_PAGE_URL_CHARS = 200
CREDITS_FALLBACK_HEADER = "Stock footage credits:"  # for credits that name no known provider

# Photo renditions to try, best first. "large2x" fits 1880x1300 and keeps the photo's own
# aspect ratio; "portrait" (800x1200) and "landscape" (1200x627) are cropped and smaller.
_PEXELS_PHOTO_SOURCES: dict[Orientation, tuple[str, ...]] = {
    "landscape": ("large2x", "landscape", "large", "original"),
    "portrait": ("large2x", "portrait", "large", "original"),
    "square": ("large2x", "large", "original"),
}
_RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    requests.ConnectionError,  # includes ConnectTimeout, ProxyError, SSLError
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# A video/photo page as the APIs return it, e.g. https://www.pexels.com/video/ocean-waves-1093662/
# or https://pixabay.com/videos/ocean-waves-12345/
_PAGE_URL_RES: dict[StockProvider, re.Pattern[str]] = {
    "pexels": re.compile(r"https://(?:www\.)?pexels\.com/[A-Za-z0-9._~%/-]+"),
    "pixabay": re.compile(r"https://(?:www\.)?pixabay\.com/[A-Za-z0-9._~%/-]+"),
}
# "... on Pixabay" / "... from Pexels", at the end of a credit or before its page URL.
_CREDIT_PROVIDER_RE = re.compile(r"\b(?:on|from) (Pixabay|Pexels)(?=:|$)")
_PROVIDER_BY_NAME: dict[str, StockProvider] = {name: provider for provider, name in PROVIDER_NAMES.items()}
_CACHE_FILE_RE = re.compile(r"[0-9a-f]{64}\.json")
_CACHE_TEMP_RE = re.compile(r"\.[0-9a-f]{16}-[^/]*\.tmp")
# An API key in a query string (Pixabay: ?key=...). Applied to every message this module
# logs or raises, and to urllib3's logs (its debug log shows every request URL).
_KEY_PARAM_RE = re.compile(r"(?i)([?&;]key=)[^&#\s'\"<>]+")
_MIN_SECRET_CHARS = 8  # shorter values are not replaced verbatim (that would garble messages)
REDACTED = "[REDACTED]"

_T = TypeVar("_T")

# Indirections so tests can skip the real waiting and control the clocks.
_sleep: Callable[[float], None] = time.sleep
_monotonic: Callable[[], float] = time.monotonic
_wall_clock: Callable[[], float] = time.time


# --------------------------------------------------------------------------- secrets in logs
class _SecretRedactor(logging.Filter):
    """Logging filter that removes API keys from records (message, traceback, stack)."""

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()

    def add(self, secret: str) -> None:
        """Also replace this exact value (and its URL-encoded forms) wherever it appears."""
        for variant in (secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)):
            if len(variant) >= _MIN_SECRET_CHARS:
                self._secrets.add(variant)

    def redact(self, text: str) -> str:
        text = _KEY_PARAM_RE.sub(lambda match: match.group(1) + REDACTED, text)
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret in text:
                text = text.replace(secret, REDACTED)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string: leave it to logging's own error report
            return True
        clean = self.redact(message)
        if clean != message:
            record.msg, record.args = clean, ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            clean = self.redact(record.exc_text)
            if clean != record.exc_text:
                # Formatters print the cached exc_text; drop the exception itself so that
                # nothing can format the unredacted original again.
                record.exc_text, record.exc_info = clean, None
        if record.stack_info:
            record.stack_info = self.redact(record.stack_info)
        return True


_REDACTOR = _SecretRedactor()
# This module, and the urllib3 loggers that can print request URLs (with -v: every request).
# A logger's filters only see the records of that very logger, not those of its children,
# so every urllib3 module logger is listed; any other urllib3 logger that exists when
# media is fetched gets the filter too.
_REDACTED_LOGGERS = (
    __name__,
    "urllib3",
    "urllib3.connectionpool",
    "urllib3.connection",
    "urllib3.poolmanager",
    "urllib3.response",
    "urllib3.util.retry",
    "urllib3.http2.connection",
    "urllib3.contrib.pyopenssl",
)


def _install_redactor() -> None:
    existing = [
        name for name in list(logging.Logger.manager.loggerDict)
        if name.startswith("urllib3.")
    ]
    for name in dict.fromkeys([*_REDACTED_LOGGERS, *existing]):
        target = logging.getLogger(name)
        if _REDACTOR not in target.filters:
            target.addFilter(_REDACTOR)


_install_redactor()


# --------------------------------------------------------------------------- public API
def fetch_scene_media(
    script: VideoScript,
    narration: Narration,
    fmt: Format,
    cfg: Config,
    workdir: Path,
    *,
    session: requests.Session | None = None,
) -> list[SceneMedia]:
    """Find and download background media for every narrated scene.

    Args:
        script: the video script. ``script.scenes[i].search_terms`` drive the search for
            the narration scene with ``index == i``.
        narration: the voiced narration. Its scene durations decide how much footage
            each scene needs.
        fmt: ``"long"`` (landscape footage) or ``"short"`` (portrait footage). The frame
            size comes from ``cfg.fmt(fmt)``.
        cfg: configuration. ``cfg.media.providers`` lists the stock providers in order
            of preference; only those whose key (``cfg.secrets.pixabay_api_key``,
            ``cfg.secrets.pexels_api_key``) is set are used. Without any, every scene
            gets a generated background. ``cfg.media.cache_dir`` and
            ``cfg.media.cache_ttl_hours`` control the search response cache.
        workdir: run directory. Media files go to ``workdir/media/`` (created if missing).
        session: optional ``requests.Session`` to use, e.g. for tests. A session created
            here is closed before returning. A session passed in is left open.

    Returns:
        One :class:`SceneMedia` per entry of ``narration.scenes``, in the same order and
        with the same ``index``.

    Raises:
        ValueError: ``fmt`` is unknown, the frame size is invalid, or a narration scene
            has no matching script scene. Missing footage and stock API or network
            failures never raise. They produce image or generated scenes instead.
    """
    frame = _Frame.from_config(cfg, fmt)
    plans = _plan_scenes(script, narration)
    if not plans:
        return []

    _install_redactor()
    providers: list[tuple[StockProvider, str]] = []
    missing: list[StockProvider] = []
    for provider in cfg.media.providers:
        key = (cfg.secrets.stock_api_key(provider) or "").strip()
        if key:
            _REDACTOR.add(key)
            providers.append((provider, key))
        else:
            missing.append(provider)
    if not providers:
        if cfg.media.providers:
            logger.warning(
                "No stock footage API key is set (%s); using generated backgrounds for all %d scene(s)",
                " or ".join(STOCK_KEY_ENV[provider] for provider in cfg.media.providers), len(plans),
            )
        else:
            logger.warning(
                "media.providers in the config is empty; using generated backgrounds for all %d scene(s)",
                len(plans),
            )
        return [_generated(plan.index) for plan in plans]
    for provider in missing:
        logger.info("%s is not set; %s is not used", STOCK_KEY_ENV[provider], PROVIDER_NAMES[provider])

    media_dir = Path(workdir) / MEDIA_SUBDIR
    media_dir.mkdir(parents=True, exist_ok=True)
    clip_cap = CLIP_CAP_SECONDS.get(fmt, DEFAULT_CLIP_CAP_SECONDS)
    cache: _ResponseCache | None = None
    if cfg.media.cache_ttl_hours > 0:
        cache = _ResponseCache(Path(cfg.media.cache_dir), cfg.media.cache_ttl_hours * 3600.0)
        cache.prune()
    logger.info(
        "Fetching stock media for %d scene(s) from %s: %s %dx%d, up to %.0fs per clip; search cache: %s",
        len(plans), ", then ".join(PROVIDER_NAMES[provider] for provider, _ in providers),
        frame.orientation, frame.width, frame.height, clip_cap,
        f"{cache.directory} ({cfg.media.cache_ttl_hours:g} h)" if cache is not None else "off",
    )

    own_session = session is None
    http = requests.Session() if session is None else session
    try:
        clients = [_CLIENT_TYPES[provider](http, key, frame, cache) for provider, key in providers]
        fetcher = _SceneFetcher(clients, media_dir, frame, clip_cap)
        results: list[SceneMedia] = []
        for plan in plans:
            try:
                results.append(fetcher.fetch(plan))
            except Exception:  # last line of defence: never fail the run for missing footage
                logger.exception(
                    "Scene %d: unexpected error while fetching stock media; using a generated background",
                    plan.index,
                )
                results.append(_generated(plan.index))
    finally:
        if own_session:
            http.close()

    counts = {kind: sum(1 for m in results if m.kind == kind) for kind in ("video", "image", "generated")}
    logger.info(
        "Stock media ready: %d video scene(s), %d photo scene(s), %d generated -> %s",
        counts["video"], counts["image"], counts["generated"], media_dir,
    )
    return results


def credits_header(providers: Sequence[StockProvider]) -> str:
    """First line of the credits block: a link to every provider whose media is used.

    ``["pixabay", "pexels"]`` gives ``"Stock footage: Pixabay (https://pixabay.com),
    Pexels (https://www.pexels.com)"``. Without providers: :data:`CREDITS_FALLBACK_HEADER`.
    """
    unique = list(dict.fromkeys(providers))
    if not unique:
        return CREDITS_FALLBACK_HEADER
    return "Stock footage: " + ", ".join(f"{PROVIDER_NAMES[p]} ({PROVIDER_URLS[p]})" for p in unique)


# The header of a block whose credits all come from Pexels.
CREDITS_HEADER = credits_header(["pexels"])


def credits_text(media: Iterable[SceneMedia], *, max_chars: int = CREDITS_MAX_CHARS) -> str:
    """Build the stock-media attribution block for a YouTube description.

    The block starts with :func:`credits_header` for the providers named in the credits
    (in order of first use) and lists each distinct credit once per line, in order of
    first use. If the block would be longer than ``max_chars``, the remaining credits
    are summarized as ``"...and N more"`` (``"...and N more on Pexels"`` when all credits
    come from one provider). Returns ``""`` when no scene has a credit (for example when
    every background was generated).

    Raises:
        ValueError: ``max_chars`` is below 100.
    """
    if max_chars < 100:
        raise ValueError(f"max_chars must be at least 100, got {max_chars}")
    credits: list[str] = []
    seen: set[str] = set()
    for item in media:
        if not item.credit:
            continue
        for part in item.credit.split(CREDIT_SEPARATOR.strip()):
            credit = _clean_text(part, MAX_NAME_CHARS + MAX_PAGE_URL_CHARS + 40)
            key = credit.casefold()
            if credit and key not in seen:
                seen.add(key)
                credits.append(credit)
    if not credits:
        return ""

    providers = [provider for provider in map(_credit_provider, credits) if provider is not None]
    header = credits_header(providers)
    unique_providers = set(providers)
    where = PROVIDER_NAMES[providers[0]] if len(unique_providers) == 1 and len(providers) == len(credits) else None
    lines = [header]
    used = len(header)
    for position, credit in enumerate(credits):
        after = len(credits) - position - 1
        reserve = len(_more_credits(after, where)) + 1 if after else 0
        if used + 1 + len(credit) + reserve <= max_chars:
            lines.append(credit)
            used += 1 + len(credit)
            continue
        omitted = len(credits) - position
        # The reserved summary line may be a digit short; drop credits until it fits.
        while len(lines) > 1 and used + 1 + len(_more_credits(omitted, where)) > max_chars:
            used -= 1 + len(lines.pop())
            omitted += 1
        lines.append(_more_credits(omitted, where))
        break
    return "\n".join(lines)


# --------------------------------------------------------------------------- planning
@dataclass(frozen=True)
class _Frame:
    """Output frame size and its orientation."""

    width: int
    height: int
    orientation: Orientation

    @classmethod
    def from_config(cls, cfg: Config, fmt: Format) -> _Frame:
        fmt_cfg = cfg.fmt(fmt)  # raises ValueError for an unknown format
        width, height = int(fmt_cfg.width), int(fmt_cfg.height)
        if width <= 0 or height <= 0:
            raise ValueError(f"invalid frame size {width}x{height} for format {fmt!r}")
        orientation: Orientation
        if width > height:
            orientation = "landscape"
        elif height > width:
            orientation = "portrait"
        else:
            orientation = "square"
        return cls(width, height, orientation)


@dataclass(frozen=True)
class _ScenePlan:
    index: int
    duration: float
    terms: tuple[str, ...]


def _plan_scenes(script: VideoScript, narration: Narration) -> list[_ScenePlan]:
    plans: list[_ScenePlan] = []
    for audio in narration.scenes:
        if not 0 <= audio.index < len(script.scenes):
            raise ValueError(
                f"narration scene index {audio.index} has no matching script scene "
                f"(the script has {len(script.scenes)} scene(s))"
            )
        terms = _clean_terms(script.scenes[audio.index].search_terms)
        if not terms:
            terms = _clean_terms([script.topic])
            if terms:
                logger.warning(
                    "Scene %d has no search terms; searching for the video topic %r instead",
                    audio.index, terms[0],
                )
            else:
                logger.warning("Scene %d has no search terms and the script has no topic", audio.index)
        duration = float(audio.duration)
        if not math.isfinite(duration) or duration <= 0:
            logger.warning(
                "Scene %d has an invalid duration (%r); fetching media for 1 second", audio.index, audio.duration
            )
            duration = 1.0
        plans.append(_ScenePlan(audio.index, duration, tuple(terms)))
    return plans


def _clean_terms(terms: Iterable[Any]) -> list[str]:
    """Whitespace-normalized, length-limited, case-insensitively unique search queries."""
    out: list[str] = []
    seen: set[str] = set()
    for term in terms:
        if not isinstance(term, str):
            continue
        query = " ".join(_CONTROL_CHARS.sub(" ", term).split())
        if len(query) > MAX_QUERY_CHARS:
            cut = query[:MAX_QUERY_CHARS]
            query = (cut.rsplit(" ", 1)[0] if " " in cut else cut).strip()
        key = query.casefold()
        if query and key not in seen:
            seen.add(key)
            out.append(query)
    return out


# --------------------------------------------------------------------------- scene logic
@dataclass(frozen=True)
class _VideoFile:
    url: str
    width: int
    height: int
    fps: float | None


@dataclass(frozen=True)
class _VideoHit:
    id: int
    duration: float  # as reported by the API
    credit: str
    file: _VideoFile


@dataclass(frozen=True)
class _PhotoHit:
    id: int
    credit: str
    url: str


@dataclass(frozen=True)
class _Asset:
    """A downloaded and validated media file."""

    path: Path
    duration: float  # measured clip length; 0.0 for images
    credit: str


class _SceneFetcher:
    """Chooses media for one scene after another, never reusing a stock video or photo."""

    def __init__(self, clients: Sequence[_StockClient], media_dir: Path, frame: _Frame, clip_cap: float) -> None:
        self._clients = list(clients)
        self._dir = media_dir
        self._frame = frame
        self._cap = clip_cap
        self._used_videos: set[tuple[str, int]] = set()  # (provider, id)
        self._used_photos: set[tuple[str, int]] = set()

    def fetch(self, plan: _ScenePlan) -> SceneMedia:
        clips = self._collect_clips(plan)
        covered = _footage_seconds(clips)
        if clips and covered >= plan.duration * MIN_VIDEO_COVERAGE:
            return self._video_media(plan, clips)

        images = self._collect_images(plan)
        if images:
            if clips:
                logger.info(
                    "Scene %d: footage covers only %.1fs of %.1fs; using %d photo(s) instead",
                    plan.index, covered, plan.duration, len(images),
                )
                for clip in clips:
                    _unlink(clip.path)
            else:
                logger.info("Scene %d: no usable footage; using %d photo(s)", plan.index, len(images))
            return SceneMedia(
                index=plan.index,
                paths=[image.path for image in images],
                kind="image",
                credit=_join_credits(image.credit for image in images),
            )
        if clips:
            return self._video_media(plan, clips)

        # A provider that was switched off was already logged as an error; do not repeat it.
        level = logging.WARNING if any(client.api_enabled for client in self._clients) else logging.INFO
        logger.log(
            level,
            "Scene %d: no usable stock media for %s; using a generated background",
            plan.index, ", ".join(repr(t) for t in plan.terms) or "(no search terms)",
        )
        return _generated(plan.index)

    # -- videos
    def _collect_clips(self, plan: _ScenePlan) -> list[_Asset]:
        clips: list[_Asset] = []
        covered = 0.0
        for client in self._clients:
            for term in plan.terms:
                if covered >= plan.duration or len(clips) >= MAX_CLIPS_PER_SCENE:
                    return clips
                if not client.can_download("video"):
                    break
                for hit in client.search_videos(term):
                    if covered >= plan.duration or len(clips) >= MAX_CLIPS_PER_SCENE:
                        return clips
                    if not client.can_download("video"):
                        break
                    used = (client.provider, hit.id)
                    if used in self._used_videos:
                        continue
                    self._used_videos.add(used)  # also after a failure: do not try it again
                    clip = self._download_clip(client, plan.index, len(clips), hit)
                    if clip is not None:
                        clips.append(clip)
                        covered += min(clip.duration, self._cap)
        return clips

    def _download_clip(self, client: _StockClient, scene: int, number: int, hit: _VideoHit) -> _Asset | None:
        dest = self._dir / f"scene_{scene:03d}_{number:02d}_{client.provider}_{hit.id}.mp4"
        what = f"Scene {scene}: {client.name} video {hit.id} ({hit.file.width}x{hit.file.height})"
        if not client.download(hit.file.url, dest, "video", what):
            return None
        try:
            duration = float(probe_duration(dest))
        except Exception as exc:  # ffprobe failure of any kind: the file is unusable
            logger.warning("%s: downloaded file is not a readable video (%s); skipping it", what, exc)
            _unlink(dest)
            return None
        if not math.isfinite(duration) or duration < MIN_PROBED_SECONDS:
            logger.warning("%s: unusable duration %r s; skipping it", what, duration)
            _unlink(dest)
            return None
        logger.debug("%s: %.2fs -> %s", what, duration, dest.name)
        return _Asset(dest, duration, hit.credit)

    def _video_media(self, plan: _ScenePlan, clips: list[_Asset]) -> SceneMedia:
        paths = [clip.path for clip in clips]
        footage = _footage_seconds(clips)
        if footage < plan.duration:
            logger.warning(
                "Scene %d: %d clip(s) have only %.1fs of footage for %.1fs of narration; repeating them",
                plan.index, len(clips), footage, plan.duration,
            )
            covered = footage
            position = 0
            while covered < plan.duration and len(paths) < MAX_PATHS_PER_SCENE:
                clip = clips[position % len(clips)]
                paths.append(clip.path)
                covered += clip.duration
                position += 1
        elif len(clips) * self._cap < plan.duration:
            logger.info(
                "Scene %d: only %d clip(s) found; showing %.1fs of footage in longer shots",
                plan.index, len(clips), plan.duration,
            )
        logger.info(
            "Scene %d: %d clip(s) for %.1fs of narration", plan.index, len(paths), plan.duration
        )
        return SceneMedia(
            index=plan.index,
            paths=paths,
            kind="video",
            credit=_join_credits(clip.credit for clip in clips),
        )

    # -- photos
    def _collect_images(self, plan: _ScenePlan) -> list[_Asset]:
        wanted = max(1, min(MAX_IMAGES_PER_SCENE, math.ceil(plan.duration / self._cap)))
        images: list[_Asset] = []
        for client in self._clients:
            for term in plan.terms:
                if len(images) >= wanted:
                    return images
                if not client.can_download("image"):
                    break
                for hit in client.search_photos(term):
                    if len(images) >= wanted:
                        return images
                    if not client.can_download("image"):
                        break
                    used = (client.provider, hit.id)
                    if used in self._used_photos:
                        continue
                    self._used_photos.add(used)
                    image = self._download_image(client, plan.index, len(images), hit)
                    if image is not None:
                        images.append(image)
        return images

    def _download_image(self, client: _StockClient, scene: int, number: int, hit: _PhotoHit) -> _Asset | None:
        dest = self._dir / f"scene_{scene:03d}_{number:02d}_{client.provider}_photo_{hit.id}.jpg"
        raw = dest.with_name(dest.name + ".download")
        what = f"Scene {scene}: {client.name} photo {hit.id}"
        if not client.download(hit.url, raw, "image", what):
            return None
        try:
            width, height = _normalize_image(raw, dest, self._frame.orientation)
        except Exception as exc:  # Pillow raises many exception types for bad files
            logger.warning("%s: downloaded file is not a usable image (%s); skipping it", what, exc)
            _unlink(dest)
            return None
        finally:
            _unlink(raw)
        logger.debug("%s: %dx%d -> %s", what, width, height, dest.name)
        return _Asset(dest, 0.0, hit.credit)


def _footage_seconds(clips: Iterable[_Asset]) -> float:
    """Total measured length of the clips: how much of a scene they can fill without repeating."""
    return math.fsum(clip.duration for clip in clips)


def _normalize_image(src: Path, dest: Path, orientation: Orientation) -> tuple[int, int]:
    """Decode ``src`` and write it to ``dest`` as an upright RGB JPEG. Returns its size."""
    with Image.open(src, formats=IMAGE_FORMATS) as opened:
        upright = ImageOps.exif_transpose(opened)  # returns a new image unless in_place=True
        image = opened if upright is None else upright
        if image.mode != "RGB":
            image = image.convert("RGB")
        width, height = image.size
        if min(width, height) < MIN_IMAGE_SHORT_SIDE:
            raise ValueError(f"image is too small ({width}x{height})")
        if not _orientation_ok(width, height, orientation):
            raise ValueError(f"{width}x{height} image does not fit a {orientation} frame")
        partial = dest.with_name(dest.name + ".part")
        try:
            image.save(partial, format="JPEG", quality=JPEG_QUALITY)
            partial.replace(dest)
        finally:
            _unlink(partial)
    return width, height


# --------------------------------------------------------------------------- response cache
class _ResponseCache:
    """Search responses on disk, one JSON file per request, valid for ``ttl_seconds``.

    A file holds ``{"fetched_at": <epoch seconds>, "body": <API response>}`` and is named
    after the SHA-256 of the provider, endpoint and parameters (without the API key).
    Unreadable, corrupt and expired files are ignored. Writes go to a temporary file
    that is then renamed, so a reader never sees half a file. Cache problems never stop
    a run: if the directory cannot be written, the run continues without caching.
    """

    def __init__(self, directory: Path, ttl_seconds: float) -> None:
        self.directory = directory
        self._ttl = ttl_seconds
        self._writable = True

    @staticmethod
    def key(provider: str, endpoint: str, params: Mapping[str, str | int]) -> str:
        material = json.dumps(
            {
                "provider": provider,
                "endpoint": endpoint,
                "params": sorted(
                    [str(name), str(value).casefold()] for name, value in params.items()
                    if str(name).lower() != "key"
                ),
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def get(self, key: str, max_age_seconds: float | None = None) -> dict[str, Any] | None:
        """The cached response body, or ``None`` if there is no fresh one.

        ``max_age_seconds`` shortens the cache's lifetime for this lookup (never extends it).
        """
        path = self.directory / f"{key}.json"
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug("Ignoring unreadable cache file %s: %s", path, exc)
            return None
        entry = self._parse(raw)
        if entry is None:
            logger.debug("Ignoring corrupt cache file %s", path)
            return None
        fetched_at, body = entry
        return body if self._fresh(fetched_at, max_age_seconds) else None

    def put(self, key: str, body: Mapping[str, Any]) -> None:
        if not self._writable:
            return
        temp: Path | None = None
        try:
            payload = json.dumps({"fetched_at": _wall_clock(), "body": body}, ensure_ascii=False)
            self.directory.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=self.directory, prefix=f".{key[:16]}-", suffix=".tmp")
            temp = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(temp, self.directory / f"{key}.json")
            temp = None
        except (OSError, TypeError, ValueError) as exc:
            self._writable = False
            logger.warning(
                "Cannot write the stock search cache in %s (%s); continuing without saving responses",
                self.directory, exc,
            )
        finally:
            if temp is not None:
                _unlink(temp)

    def prune(self) -> None:
        """Delete expired and corrupt entries and old leftovers of interrupted writes.

        Only files with the cache's own names are touched, whatever directory is configured.
        """
        try:
            paths = list(self.directory.iterdir())
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning("Cannot read the stock search cache in %s: %s", self.directory, exc)
            return
        removed = 0
        now = _wall_clock()
        for path in paths:
            if _CACHE_TEMP_RE.fullmatch(path.name):
                try:
                    stale = now - path.stat().st_mtime > CACHE_TEMP_MAX_AGE_SECONDS
                except OSError:
                    continue
                if stale:
                    _unlink(path)
                    removed += 1
                continue
            if not _CACHE_FILE_RE.fullmatch(path.name):
                continue
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raw = ""
            entry = self._parse(raw)
            if entry is None or not self._fresh(entry[0]):
                _unlink(path)
                removed += 1
        if removed:
            logger.debug("Removed %d expired or broken file(s) from the stock search cache", removed)

    @staticmethod
    def _parse(raw: str) -> tuple[float, dict[str, Any]] | None:
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        fetched_at, body = data.get("fetched_at"), data.get("body")
        if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)) or not isinstance(body, dict):
            return None
        if not math.isfinite(fetched_at):
            return None
        return float(fetched_at), body

    def _fresh(self, fetched_at: float, max_age_seconds: float | None = None) -> bool:
        ttl = self._ttl if max_age_seconds is None else min(self._ttl, max_age_seconds)
        age = _wall_clock() - fetched_at
        return -CACHE_CLOCK_SKEW_SECONDS <= age < ttl


# --------------------------------------------------------------------------- stock clients
class _StockError(RuntimeError):
    """A search or download failed for good (after any retries)."""


class _HttpStatusError(_StockError):
    def __init__(self, status: int, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail  # start of the response body (redacted), "" if not read


class _RateLimited(_StockError):
    """The provider asked us to wait longer than we are willing to, or kept answering 429."""


class _Retry(Exception):
    """One attempt failed in a way that is worth retrying."""

    def __init__(self, reason: str, *, delay: float | None = None, rate_limited: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.delay = delay
        self.rate_limited = rate_limited


@dataclass(frozen=True)
class _SearchRequest:
    url: str
    params: dict[str, str | int]
    headers: dict[str, str]


class _StockClient(abc.ABC):
    """Searches and downloads of one stock provider, with retries, caching and circuit breakers."""

    provider: StockProvider

    def __init__(self, session: requests.Session, api_key: str, frame: _Frame, cache: _ResponseCache | None) -> None:
        self._session = session
        self._api_key = api_key
        self._frame = frame
        self._cache = cache
        self._api_enabled = True
        self._api_failures = 0
        self._download_failures: dict[MediaKind, int] = {"video": 0, "image": 0}
        self._downloads_enabled: dict[MediaKind, bool] = {"video": True, "image": True}
        self._video_cache: dict[str, list[_VideoHit]] = {}
        self._photo_cache: dict[str, list[_PhotoHit]] = {}

    @property
    def name(self) -> str:
        return PROVIDER_NAMES[self.provider]

    @property
    def api_enabled(self) -> bool:
        return self._api_enabled

    def can_download(self, kind: MediaKind) -> bool:
        return self._downloads_enabled[kind]

    # -- provider specifics
    @abc.abstractmethod
    def _video_request(self, query: str) -> _SearchRequest | None:
        """The video search request for ``query`` (``None``: the query cannot be sent)."""

    @abc.abstractmethod
    def _photo_request(self, query: str) -> _SearchRequest | None:
        """The photo search request for ``query`` (``None``: the query cannot be sent)."""

    @abc.abstractmethod
    def _parse_videos(self, data: Mapping[str, Any], query: str) -> list[_VideoHit]:
        """Usable videos of a search response, best first."""

    @abc.abstractmethod
    def _parse_photos(self, data: Mapping[str, Any], query: str) -> list[_PhotoHit]:
        """Usable photos of a search response, best first."""

    def _key_rejected(self, exc: _HttpStatusError) -> bool:
        """Whether a failed search means the API key is wrong."""
        return exc.status in (401, 403)

    def _cache_max_age(self, request: _SearchRequest) -> float | None:
        """Longest time a cached response to ``request`` stays usable (``None``: the cache's TTL)."""
        return None

    def _before_api_request(self) -> None:
        """Called before every API request (not before downloads)."""

    def _after_api_response(self, status: int, headers: Mapping[str, Any]) -> None:
        """Called with every API response (not with downloads)."""

    def _rate_limit_reset_delay(self, headers: Mapping[str, Any]) -> float | None:
        """Seconds to wait after a 429 without ``Retry-After`` (``None``: use the backoff)."""
        return None

    # -- searches
    def search_videos(self, query: str) -> list[_VideoHit]:
        key = query.casefold()
        cached = self._video_cache.get(key)
        if cached is not None:
            return cached
        what = f"{self.name} video search {query!r}"
        request = self._video_request(query)
        data = None if request is None else self._search(request, what)
        hits = [] if data is None else self._parse_videos(data, query)
        self._video_cache[key] = hits
        return hits

    def search_photos(self, query: str) -> list[_PhotoHit]:
        key = query.casefold()
        cached = self._photo_cache.get(key)
        if cached is not None:
            return cached
        what = f"{self.name} photo search {query!r}"
        request = self._photo_request(query)
        data = None if request is None else self._search(request, what)
        hits = [] if data is None else self._parse_photos(data, query)
        self._photo_cache[key] = hits
        return hits

    def _search(self, request: _SearchRequest, what: str) -> dict[str, Any] | None:
        cache_key: str | None = None
        if self._cache is not None:
            cache_key = self._cache.key(self.provider, request.url, request.params)
            cached = self._cache.get(cache_key, self._cache_max_age(request))
            if cached is not None:
                logger.debug("%s: using the cached response", what)
                return cached
        if not self._api_enabled:
            return None
        try:
            data = self._with_retries(what, lambda: self._get_json(request))
        except _HttpStatusError as exc:
            if self._key_rejected(exc):
                self._disable_api(
                    f"{self.name} refused the API key ({exc}); check the {STOCK_KEY_ENV[self.provider]} secret"
                )
            else:
                self._search_failed(what, exc)
            return None
        except _RateLimited as exc:
            self._disable_api(str(exc))
            return None
        except _StockError as exc:
            self._search_failed(what, exc)
            return None
        self._api_failures = 0
        if self._cache is not None and cache_key is not None:
            self._cache.put(cache_key, data)
        return data

    def _get_json(self, request: _SearchRequest) -> dict[str, Any]:
        response = self._open(request.url, params=request.params, headers=request.headers, api=True)
        try:
            data = response.json()
        except ValueError as exc:  # requests.JSONDecodeError is a ValueError
            raise _Retry(f"response is not valid JSON ({_describe(exc)})") from None
        finally:
            response.close()
        if not isinstance(data, dict):
            raise _StockError(f"unexpected response: a JSON {type(data).__name__} instead of an object")
        return data

    def _search_failed(self, what: str, exc: Exception) -> None:
        self._api_failures += 1
        logger.warning("%s failed: %s", what, exc)
        if self._api_failures >= API_FAILURE_LIMIT:
            self._disable_api(f"{self._api_failures} {self.name} searches in a row failed")

    def _disable_api(self, reason: str) -> None:
        if self._api_enabled:
            self._api_enabled = False
            logger.error(
                "%s; no more %s searches in this run (scenes use other stock providers, "
                "cached results, photos or generated backgrounds instead)", reason, self.name,
            )

    # -- downloads
    def download(self, url: str, dest: Path, kind: MediaKind, what: str) -> bool:
        """Stream ``url`` to ``dest`` (atomically). Returns ``False`` if it failed for good."""
        if not self._downloads_enabled[kind]:
            return False
        partial = dest.with_name(dest.name + ".part")
        try:
            size = self._with_retries(f"{what}: download", lambda: self._download_once(url, partial))
            partial.replace(dest)
        except (_StockError, OSError) as exc:
            _unlink(partial)
            logger.warning("%s: download failed: %s", what, _REDACTOR.redact(str(exc)))
            self._download_failures[kind] += 1
            if self._download_failures[kind] >= DOWNLOAD_FAILURE_LIMIT and self._downloads_enabled[kind]:
                self._downloads_enabled[kind] = False
                logger.error(
                    "%d %s downloads in a row failed; no more %s %s downloads in this run",
                    self._download_failures[kind], kind, self.name, kind,
                )
            return False
        self._download_failures[kind] = 0
        logger.debug("%s: downloaded %.1f MB", what, size / 1e6)
        return True

    def _download_once(self, url: str, partial: Path) -> int:
        response = self._open(url, stream=True)
        received = 0
        headers = response.headers
        expected = _header_int(headers.get("Content-Length"))
        encoding = str(headers.get("Content-Encoding") or "identity").strip().lower()
        content_type = str(headers.get("Content-Type") or "").split(";")[0].strip().lower()
        try:
            if content_type.startswith("text/") or content_type in ("application/json", "application/xml"):
                raise _StockError(f"server sent {content_type!r} instead of a media file")
            if expected is not None and expected > MAX_DOWNLOAD_BYTES:
                raise _StockError(f"file is too large ({expected} bytes, limit {MAX_DOWNLOAD_BYTES})")
            with partial.open("wb") as fh:
                for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > MAX_DOWNLOAD_BYTES:
                        raise _StockError(f"file is larger than the {MAX_DOWNLOAD_BYTES} byte limit")
                    fh.write(chunk)
        except _RETRYABLE_EXCEPTIONS as exc:
            raise _Retry(f"transfer interrupted after {received} bytes ({_describe(exc)})") from None
        except requests.RequestException as exc:
            raise _StockError(_describe(exc)) from None
        finally:
            response.close()
        if expected is not None and encoding == "identity" and received != expected:
            raise _Retry(f"incomplete transfer ({received} of {expected} bytes)")
        if received == 0:
            raise _Retry("server sent an empty file")
        return received

    # -- HTTP plumbing
    def _open(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
        stream: bool = False,
        api: bool = False,
    ) -> requests.Response:
        """One GET. Returns a 2xx response; raises ``_Retry`` or ``_StockError`` otherwise.

        Exceptions from requests carry the full URL (for Pixabay: with the API key), so
        they are only ever turned into redacted messages, never chained.
        """
        if api:
            self._before_api_request()
        try:
            response = self._session.get(
                url,
                params=params,
                headers=headers,
                timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
                stream=stream,
            )
        except _RETRYABLE_EXCEPTIONS as exc:
            raise _Retry(_describe(exc)) from None
        except requests.RequestException as exc:
            raise _StockError(_describe(exc)) from None
        status = int(response.status_code)
        if api:
            self._after_api_response(status, response.headers)
        if 200 <= status < 300:
            return response
        reason = getattr(response, "reason", None)
        message = f"HTTP {status}" + (f" {reason}" if reason else "")
        retry_after = _retry_after_seconds(response.headers)
        reset_delay = self._rate_limit_reset_delay(response.headers) if status == 429 else None
        detail = "" if stream else _error_detail(response)
        response.close()
        if status == 429:
            if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                raise _RateLimited(
                    f"{self.name} rate limit reached (Retry-After {retry_after:.0f}s is longer than "
                    f"the {MAX_RETRY_AFTER_SECONDS:.0f}s we wait)"
                )
            raise _Retry(message, delay=retry_after if retry_after is not None else reset_delay, rate_limited=True)
        if status in _RETRYABLE_STATUS:
            raise _Retry(message, delay=min(retry_after, BACKOFF_MAX_SECONDS) if retry_after is not None else None)
        raise _HttpStatusError(status, f"{message}: {detail}" if detail else message, detail)

    def _with_retries(self, what: str, attempt: Callable[[], _T]) -> _T:
        attempts = MAX_RETRIES + 1
        for number in range(1, attempts + 1):
            try:
                return attempt()
            except _Retry as exc:
                if number >= attempts:
                    if exc.rate_limited:
                        raise _RateLimited(
                            f"{self.name} rate limit still reached after {attempts} attempts ({exc.reason})"
                        ) from None
                    raise _StockError(f"{exc.reason} (gave up after {attempts} attempts)") from None
                delay = exc.delay if exc.delay is not None else _backoff(number, exc.rate_limited)
                logger.warning(
                    "%s: %s; retrying in %.1fs (attempt %d of %d)", what, exc.reason, delay, number + 1, attempts
                )
                _sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover


class _PixabayClient(_StockClient):
    """Pixabay: the key goes in the query string; rate limit 100 requests per 60 seconds."""

    provider: StockProvider = "pixabay"

    def __init__(self, session: requests.Session, api_key: str, frame: _Frame, cache: _ResponseCache | None) -> None:
        super().__init__(session, api_key, frame, cache)
        self._resume_at: float | None = None  # monotonic time before which no request is sent

    def _video_request(self, query: str) -> _SearchRequest | None:
        q = _fit_encoded_query(query, MAX_QUERY_CHARS)
        if not q:
            return None
        params: dict[str, str | int] = {
            "key": self._api_key,
            "q": q,
            "video_type": "all",
            "safesearch": "true",
            "per_page": PIXABAY_PER_PAGE,
        }
        return _SearchRequest(PIXABAY_VIDEO_SEARCH_URL, params, {"Accept": "application/json"})

    def _photo_request(self, query: str) -> _SearchRequest | None:
        q = _fit_encoded_query(query, MAX_QUERY_CHARS)
        if not q:
            return None
        params: dict[str, str | int] = {
            "key": self._api_key,
            "q": q,
            "image_type": "photo",
            "orientation": PIXABAY_PHOTO_ORIENTATION[self._frame.orientation],
            "safesearch": "true",
            "per_page": PIXABAY_PER_PAGE,
        }
        return _SearchRequest(PIXABAY_PHOTO_SEARCH_URL, params, {"Accept": "application/json"})

    def _key_rejected(self, exc: _HttpStatusError) -> bool:
        # An invalid or missing key is answered with HTTP 400 "[ERROR 400] Invalid or missing API key".
        return exc.status in (401, 403) or (exc.status == 400 and "key" in exc.detail.casefold())

    def _cache_max_age(self, request: _SearchRequest) -> float | None:
        # Pixabay's photo links are temporary; its video links (cdn.pixabay.com) are not.
        return PIXABAY_PHOTO_LINK_LIFETIME_SECONDS if request.url == PIXABAY_PHOTO_SEARCH_URL else None

    def _before_api_request(self) -> None:
        if self._resume_at is None:
            return
        wait = self._resume_at - _monotonic()
        self._resume_at = None
        if wait > 0:
            logger.info("Pixabay rate limit reached; waiting %.0fs for the next request window", wait)
            _sleep(wait)

    def _after_api_response(self, status: int, headers: Mapping[str, Any]) -> None:
        if status == 429:
            return  # the retry delay already waits for the window
        remaining = _header_number(headers.get("X-RateLimit-Remaining"))
        if remaining is None or remaining > 0:
            return
        reset = _header_number(headers.get("X-RateLimit-Reset"))
        wait = RATE_LIMIT_WAIT_CAP_SECONDS if reset is None else min(reset, RATE_LIMIT_WAIT_CAP_SECONDS)
        self._resume_at = _monotonic() + wait

    def _rate_limit_reset_delay(self, headers: Mapping[str, Any]) -> float | None:
        reset = _header_number(headers.get("X-RateLimit-Reset"))
        if reset is None:
            return None
        return min(max(reset, 1.0), RATE_LIMIT_WAIT_CAP_SECONDS)

    def _parse_videos(self, data: Mapping[str, Any], query: str) -> list[_VideoHit]:
        items = data.get("hits")
        if not isinstance(items, list):
            logger.warning("Pixabay video search %r: response has no 'hits' list", query)
            return []
        hits: list[_VideoHit] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            video_id = _positive_int(item.get("id"))
            duration = _positive_float(item.get("duration"))
            if video_id is None or duration is None or duration < MIN_CLIP_SECONDS:
                continue
            file = _pick_pixabay_video(item.get("videos"), self._frame)
            if file is None:
                continue
            name = _clean_text(item.get("user"), MAX_NAME_CHARS)
            credit = _credit(self.provider, "Video", name, _page_url(self.provider, item.get("pageURL")))
            hits.append(_VideoHit(video_id, duration, credit, file))
        # Keep Pixabay's order, but try clips of the wrong orientation (landscape clips
        # for Shorts) and very long videos (big downloads) last.
        orientation = self._frame.orientation
        hits.sort(key=lambda hit: (
            not _orientation_ok(hit.file.width, hit.file.height, orientation),
            hit.duration > PREFERRED_MAX_SOURCE_SECONDS,
        ))
        logger.debug("Pixabay video search %r: %d of %d result(s) usable", query, len(hits), len(items))
        return hits

    def _parse_photos(self, data: Mapping[str, Any], query: str) -> list[_PhotoHit]:
        items = data.get("hits")
        if not isinstance(items, list):
            logger.warning("Pixabay photo search %r: response has no 'hits' list", query)
            return []
        hits: list[_PhotoHit] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            photo_id = _positive_int(item.get("id"))
            url = item.get("largeImageURL")  # up to 1280 px; the full-size URLs need special API access
            if photo_id is None or not _is_http_url(url):
                continue
            width, height = _positive_int(item.get("imageWidth")), _positive_int(item.get("imageHeight"))
            if width is not None and height is not None and not _orientation_ok(width, height, self._frame.orientation):
                continue
            name = _clean_text(item.get("user"), MAX_NAME_CHARS)
            credit = _credit(self.provider, "Photo", name, _page_url(self.provider, item.get("pageURL")))
            hits.append(_PhotoHit(photo_id, credit, str(url)))
        logger.debug("Pixabay photo search %r: %d of %d result(s) usable", query, len(hits), len(items))
        return hits


class _PexelsClient(_StockClient):
    """Pexels: the key goes in the ``Authorization`` header; searches filter by orientation."""

    provider: StockProvider = "pexels"

    def _request(self, url: str, query: str) -> _SearchRequest:
        params: dict[str, str | int] = {
            "query": query,
            "orientation": self._frame.orientation,
            "size": PEXELS_SIZE,
            "per_page": PEXELS_PER_PAGE,
        }
        return _SearchRequest(url, params, {"Authorization": self._api_key, "Accept": "application/json"})

    def _video_request(self, query: str) -> _SearchRequest | None:
        return self._request(PEXELS_VIDEO_SEARCH_URL, query)

    def _photo_request(self, query: str) -> _SearchRequest | None:
        return self._request(PEXELS_PHOTO_SEARCH_URL, query)

    def _parse_videos(self, data: Mapping[str, Any], query: str) -> list[_VideoHit]:
        items = data.get("videos")
        if not isinstance(items, list):
            logger.warning("Pexels video search %r: response has no 'videos' list", query)
            return []
        hits: list[_VideoHit] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            video_id = _positive_int(item.get("id"))
            duration = _positive_float(item.get("duration"))
            if video_id is None or duration is None or duration < MIN_CLIP_SECONDS:
                continue
            file = _pick_video_file(item.get("video_files"), self._frame)
            if file is None:
                continue
            user = item.get("user")
            name = _clean_text(user.get("name") if isinstance(user, dict) else None, MAX_NAME_CHARS)
            credit = _credit(self.provider, "Video", name, _page_url(self.provider, item.get("url")))
            hits.append(_VideoHit(video_id, duration, credit, file))
        # Keep Pexels' relevance order, but try very long videos (big downloads) last.
        hits.sort(key=lambda hit: hit.duration > PREFERRED_MAX_SOURCE_SECONDS)
        logger.debug("Pexels video search %r: %d of %d result(s) usable", query, len(hits), len(items))
        return hits

    def _parse_photos(self, data: Mapping[str, Any], query: str) -> list[_PhotoHit]:
        items = data.get("photos")
        if not isinstance(items, list):
            logger.warning("Pexels photo search %r: response has no 'photos' list", query)
            return []
        hits: list[_PhotoHit] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            photo_id = _positive_int(item.get("id"))
            sources = item.get("src")
            if photo_id is None or not isinstance(sources, dict):
                continue
            width, height = _positive_int(item.get("width")), _positive_int(item.get("height"))
            if width is not None and height is not None and not _orientation_ok(width, height, self._frame.orientation):
                continue
            url = next(
                (
                    sources[name]
                    for name in _PEXELS_PHOTO_SOURCES[self._frame.orientation]
                    if _is_http_url(sources.get(name))
                ),
                None,
            )
            if url is None:
                continue
            name = _clean_text(item.get("photographer"), MAX_NAME_CHARS)
            credit = _credit(self.provider, "Photo", name, _page_url(self.provider, item.get("url")))
            hits.append(_PhotoHit(photo_id, credit, url))
        logger.debug("Pexels photo search %r: %d of %d result(s) usable", query, len(hits), len(items))
        return hits


_CLIENT_TYPES: dict[StockProvider, type[_StockClient]] = {"pixabay": _PixabayClient, "pexels": _PexelsClient}


# --------------------------------------------------------------------------- helpers
def _pick_video_file(files: Any, frame: _Frame) -> _VideoFile | None:
    """Choose the Pexels MP4 rendition (``video_files`` entry) that best fits ``frame``.

    See :func:`_best_video_file`. Entries that are not MP4, have no link or no
    dimensions, or have the wrong orientation are ignored.
    """
    if not isinstance(files, list):
        return None
    candidates: list[_VideoFile] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        file_type = item.get("file_type")
        if not isinstance(file_type, str) or file_type.strip().lower() != "video/mp4":
            continue
        link = item.get("link")
        if not _is_http_url(link):
            continue
        width, height = _positive_int(item.get("width")), _positive_int(item.get("height"))
        if width is None or height is None:
            continue
        candidates.append(_VideoFile(str(link), width, height, _positive_float(item.get("fps"))))
    return _best_video_file(candidates, frame, other_orientation_ok=False)


def _pick_pixabay_video(videos: Any, frame: _Frame) -> _VideoFile | None:
    """Choose the rendition of a Pixabay video (its ``videos`` mapping) that best fits ``frame``.

    Renditions with an empty URL, missing dimensions, or a size of 0 or above
    :data:`MAX_DOWNLOAD_BYTES` are ignored (a missing 4K rendition comes as
    ``{"url": "", "width": 0, "height": 0, "size": 0}``). For a portrait frame,
    landscape renditions are accepted too (see :data:`MAX_UPSCALE_CROPPED`).
    """
    if not isinstance(videos, dict):
        return None
    candidates: list[_VideoFile] = []
    for rendition in PIXABAY_VIDEO_RENDITIONS:
        item = videos.get(rendition)
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not _is_http_url(url):
            continue
        size = item.get("size")
        if isinstance(size, (int, float)) and not isinstance(size, bool) and not 0 < size <= MAX_DOWNLOAD_BYTES:
            continue
        width, height = _positive_int(item.get("width")), _positive_int(item.get("height"))
        if width is None or height is None:
            continue
        candidates.append(_VideoFile(str(url), width, height, None))
    return _best_video_file(candidates, frame, other_orientation_ok=frame.orientation == "portrait")


def _best_video_file(files: Iterable[_VideoFile], frame: _Frame, *, other_orientation_ok: bool) -> _VideoFile | None:
    """The rendition that best fits ``frame``.

    Renditions that fill the frame without upscaling win, smallest first (least
    bandwidth: 1920x1080 for a 1920x1080 frame even when 4K exists). If none does, the
    one that needs the least upscaling (at most :data:`MAX_UPSCALE`) is used. Files above
    2160p are ignored, and so are files of the wrong orientation unless
    ``other_orientation_ok`` (then they are centre-cropped and may need upscaling up to
    :data:`MAX_UPSCALE_CROPPED`). Frame rates above ~30 fps only win ties against nothing.
    """
    best: _VideoFile | None = None
    best_key: tuple[int, float, bool] | None = None
    for file in files:
        if min(file.width, file.height) > MAX_SOURCE_SHORT_SIDE:
            continue
        limit = MAX_UPSCALE
        if not _orientation_ok(file.width, file.height, frame.orientation):
            if not other_orientation_ok:
                continue
            limit = MAX_UPSCALE_CROPPED
        scale = max(frame.width / file.width, frame.height / file.height)  # enlargement needed to fill the frame
        if scale > limit:
            continue
        high_fps = file.fps is not None and file.fps > MAX_PREFERRED_FPS
        key = (0, float(file.width * file.height), high_fps) if scale <= 1.0 else (1, scale, high_fps)
        if best_key is None or key < best_key:
            best, best_key = file, key
    return best


def _orientation_ok(width: int, height: int, orientation: Orientation) -> bool:
    if orientation == "landscape":
        return width > height
    if orientation == "portrait":
        return height > width
    return True


def _fit_encoded_query(query: str, limit: int) -> str:
    """``query`` shortened (whole words first) until its URL-encoded form has at most ``limit`` characters."""
    words = query.split()
    while words and len(urllib.parse.quote_plus(" ".join(words))) > limit:
        if len(words) > 1:
            words.pop()
            continue
        word = words[0]
        while word and len(urllib.parse.quote_plus(word)) > limit:
            word = word[:-1]
        words = [word] if word else []
    return " ".join(words)


def _retry_after_seconds(headers: Mapping[str, Any] | None) -> float | None:
    """Seconds to wait according to a ``Retry-After`` header (delta seconds or HTTP date)."""
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _backoff(attempt: int, rate_limited: bool) -> float:
    base = RATE_LIMIT_BACKOFF_BASE_SECONDS if rate_limited else BACKOFF_BASE_SECONDS
    return min(BACKOFF_MAX_SECONDS, base * 2.0 ** (attempt - 1)) * (1 + random.uniform(0, 0.25))


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer() and value > 0:
        return int(value)
    return None


def _positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def _header_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def _header_number(value: Any) -> float | None:
    """A non-negative number from a header value such as ``"37"`` or ``"12.5"``."""
    if value is None:
        return None
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _error_detail(response: requests.Response) -> str:
    """The start of an error response's body, on one line and redacted ("" if unreadable)."""
    try:
        text = response.text
    except Exception:  # undecodable body, broken connection, test doubles without .text
        return ""
    if not isinstance(text, str):
        return ""
    text = " ".join(_CONTROL_CHARS.sub(" ", text[: ERROR_DETAIL_CHARS * 4]).split())
    if len(text) > ERROR_DETAIL_CHARS:
        text = text[:ERROR_DETAIL_CHARS].rstrip() + "..."
    return _REDACTOR.redact(text)


def _is_http_url(value: Any) -> bool:
    return isinstance(value, str) and value.lower().startswith(("https://", "http://"))


def _clean_text(value: Any, limit: int) -> str:
    """Single-line text safe for a YouTube description (no control characters, < or >)."""
    if not isinstance(value, str):
        return ""
    text = _CONTROL_CHARS.sub(" ", value).replace("<", "").replace(">", "")
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _page_url(provider: StockProvider, value: Any) -> str | None:
    """The provider's page URL of a video or photo, if ``value`` is a plausible one."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if len(url) > MAX_PAGE_URL_CHARS or _PAGE_URL_RES[provider].fullmatch(url) is None:
        return None
    return url


def _credit(provider: StockProvider, noun: str, name: str, page_url: str | None = None) -> str:
    """``"Video by Jane Doe on Pixabay: <page URL>"`` (name and URL when known)."""
    site = PROVIDER_NAMES[provider]
    name = name.replace(CREDIT_SEPARATOR.strip(), ",")  # keep the scene separator unambiguous
    credit = f"{noun} by {name} on {site}" if name else f"{noun} from {site}"
    return f"{credit}: {page_url}" if page_url else credit


def _credit_provider(credit: str) -> StockProvider | None:
    """The provider a credit line names (the last "on X"/"from X" before its page URL)."""
    names = _CREDIT_PROVIDER_RE.findall(credit)
    return _PROVIDER_BY_NAME.get(names[-1]) if names else None


def _join_credits(credits: Iterable[str]) -> str | None:
    unique = list(dict.fromkeys(credit for credit in credits if credit))
    return CREDIT_SEPARATOR.join(unique) if unique else None


def _more_credits(count: int, where: str | None) -> str:
    return f"...and {count} more on {where}" if where else f"...and {count} more"


def _generated(index: int) -> SceneMedia:
    return SceneMedia(index=index, paths=[], kind="generated", credit=None)


def _describe(exc: BaseException) -> str:
    """``"Type: message"`` with API keys removed (requests puts the full URL in its messages)."""
    text = _REDACTOR.redact(str(exc).strip())
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Could not delete %s: %s", path, exc)
