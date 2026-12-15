"""Upload finished videos to YouTube with the Data API v3.

:class:`YouTubeUploader` authenticates with the OAuth refresh token from the
environment (``YT_CLIENT_ID``, ``YT_CLIENT_SECRET``, ``YT_REFRESH_TOKEN``; create it once
with ``scripts/get_refresh_token.py``), uploads the MP4 with the resumable protocol and,
for long videos, sets the custom thumbnail.

Metadata is sanitised so the API accepts it: the title is at most 100 characters, the
description at most 5000 bytes, and neither contains ``<`` or ``>``. The description is
the script's description, the channel hashtags (plus ``#Shorts`` for Shorts), the
stock-media credits passed as ``extra_description`` and an AI disclosure line. The video
is always marked ``containsSyntheticMedia`` and not made for kids.

Error model (all subclasses of :class:`UploadError`):

* :class:`AuthError` - credentials missing, expired, revoked or lacking permissions.
* :class:`QuotaExceeded` - the daily API quota or the channel's upload limit is used up.
  Never retried: retrying cannot succeed before the quota resets.
* :class:`UploadError` - anything else that survived the retries.

Transient failures (HTTP 500/502/503/504, 429, rate-limit 403s, dropped connections,
TLS and socket errors) are retried with exponential backoff and jitter, at most
:data:`MAX_RETRIES` times in a row, following Google's resumable-upload sample. A
resumable upload continues where it stopped instead of starting again.
"""
from __future__ import annotations

import http.client
import json
import logging
import random
import re
import ssl
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httplib2
import requests
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from .config import Config
from .models import Format, VideoScript

logger = logging.getLogger(__name__)

__all__ = [
    "AI_DISCLOSURE",
    "SCOPES",
    "AuthError",
    "QuotaExceeded",
    "UploadError",
    "YouTubeUploader",
    "build_description",
    "build_title",
    "build_video_body",
    "clean_tags",
    "video_url",
]

# --- OAuth ---------------------------------------------------------------------------
TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
)
REFRESH_ATTEMPTS = 4  # attempts to get an access token when Google's OAuth server is flaky
REFRESH_TOKEN_HELP = (
    "Renew the YouTube permission by running the setup wizard again on your computer "
    "(KURULUM.bat on Windows, KURULUM.command on macOS, `bash kurulum.sh` on Linux) and "
    "answering 'e' when it asks to renew it; or create a new refresh token by running "
    "`python scripts/get_refresh_token.py` on your computer and store it in the "
    "YT_REFRESH_TOKEN secret."
)

# --- upload --------------------------------------------------------------------------
VIDEO_MIMETYPE = "video/mp4"
CHUNK_SIZE = 8 * 1024 * 1024  # bytes per resumable request; must be a multiple of 256 KiB
MAX_RETRIES = 10  # consecutive retries without progress before giving up (Google's sample)
BACKOFF_MAX_SECONDS = 64.0  # cap of a single backoff delay
THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024  # YouTube's limit for custom thumbnails
THUMBNAIL_RETRIES = 3  # retries of thumbnails().set for 5xx/429/network errors
API_CALL_RETRIES = 3  # retries of small non-upload calls (channels().list)

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"})
QUOTA_REASONS = frozenset({"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"})
# Network-level failures worth retrying: socket/TLS errors (OSError incl. ssl.SSLError,
# ConnectionError, TimeoutError), http.client protocol errors, httplib2 errors and
# google-auth transport errors raised while refreshing the token during the upload.
RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    OSError,
    http.client.HTTPException,
    httplib2.HttpLib2Error,
    TransportError,
)
# Local file-system errors and certificate failures are OSErrors too, but retrying them
# cannot help.
_FATAL_OS_ERRORS: tuple[type[OSError], ...] = (
    FileNotFoundError,
    IsADirectoryError,
    NotADirectoryError,
    PermissionError,
    ssl.SSLCertVerificationError,
)
_AUTH_REASONS = frozenset(
    {
        "youtubeSignupRequired",
        "insufficientPermissions",
        "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
        "authError",
        "accessNotConfigured",
        "SERVICE_DISABLED",
        "forbidden",
    }
)

# --- metadata limits -------------------------------------------------------------------
TITLE_MAX_CHARS = 100  # YouTube: at most 100 characters
DESCRIPTION_MAX_BYTES = 5000  # YouTube: at most 5000 bytes (UTF-8)
TAGS_MAX_CHARS = 500  # YouTube: tags together at most 500 characters (see clean_tags)
MAX_HASHTAGS = 15  # YouTube ignores every hashtag of a video that has more than 15
HASHTAG_MAX_CHARS = 50
SHORTS_HASHTAG = "#Shorts"
AI_DISCLOSURE = (
    "Disclosure: this video was made with AI tools. The script was written with AI "
    "assistance and the narration uses a synthetic (AI-generated) voice."
)

_SHORTS_RE = re.compile(r"(?<!\w)#shorts(?!\w)", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_NON_WORD_RE = re.compile(r"\W+")

# Actionable explanations for HTTP error reasons returned by the YouTube API.
_REASON_HINTS: dict[str, str] = {
    "youtubeSignupRequired": (
        "The Google account behind the refresh token has no YouTube channel. Create one at "
        "https://www.youtube.com/create_channel, then create a new refresh token."
    ),
    "insufficientPermissions": (
        "The refresh token was not granted the YouTube upload permissions. "
        + REFRESH_TOKEN_HELP
        + " Tick every permission on Google's consent screen."
    ),
    "ACCESS_TOKEN_SCOPE_INSUFFICIENT": (
        "The refresh token was not granted the YouTube upload permissions. "
        + REFRESH_TOKEN_HELP
        + " Tick every permission on Google's consent screen."
    ),
    "accessNotConfigured": (
        "The YouTube Data API v3 is not enabled for the Google Cloud project of YT_CLIENT_ID. "
        "Enable it under APIs & Services > Library in the Google Cloud Console."
    ),
    "SERVICE_DISABLED": (
        "The YouTube Data API v3 is not enabled for the Google Cloud project of YT_CLIENT_ID. "
        "Enable it under APIs & Services > Library in the Google Cloud Console."
    ),
    "authError": "Google rejected the access token. " + REFRESH_TOKEN_HELP,
    "invalidCategoryId": "channel.category_id in config.yaml is not a valid YouTube category id.",
    "invalidTitle": "YouTube rejected the title.",
    "invalidDescription": "YouTube rejected the description.",
    "invalidTags": "YouTube rejected the tags.",
    "invalidVideoMetadata": "YouTube rejected the video metadata.",
    "defaultLanguageNotSet": "channel.language in config.yaml must be a valid language code.",
}


# --------------------------------------------------------------------------- errors
class UploadError(RuntimeError):
    """The video could not be uploaded to YouTube."""


class AuthError(UploadError):
    """The YouTube credentials are missing, invalid, expired, revoked or lack permissions."""


class QuotaExceeded(UploadError):
    """The YouTube API quota or the channel's upload limit is exhausted. Not retryable."""

    def __init__(self, message: str, reason: str = "quotaExceeded") -> None:
        super().__init__(message)
        self.reason = reason


# --------------------------------------------------------------------------- metadata
def _no_angle_brackets(text: str) -> str:
    # YouTube rejects '<' and '>' in titles and descriptions; use look-alike quotes.
    return text.replace("<", "‹").replace(">", "›")


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _truncate_words(text: str, limit: int) -> str:
    """Shorten ``text`` to at most ``limit`` characters, cutting between words if possible."""
    if len(text) <= limit:
        return text
    window = text[: limit + 1]  # the extra char tells whether the cut falls between words
    cut = window.rfind(" ")
    shortened = text[:cut] if cut >= limit // 2 else text[:limit]
    return shortened.rstrip(" ,;:-")


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int, *, prefer_lines: bool = False) -> str:
    """Shorten ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting a character.

    Cuts at the last line break (``prefer_lines``) or space, unless that would drop more
    than half of what fits.
    """
    if max_bytes <= 0:
        return ""
    if _utf8_len(text) <= max_bytes:
        return text
    fitted = text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    separators = ("\n", " ") if prefer_lines else (" ", "\n")
    for sep in separators:
        cut = fitted.rfind(sep)
        if cut >= len(fitted) // 2:
            return fitted[:cut].rstrip()
    return fitted.rstrip()


def _clean_block(text: str) -> str:
    """Normalise a multi-line block: no angle brackets or control characters, single
    spaces inside lines, at most one blank line in a row."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub(" ", _no_angle_brackets(text))
    text = "\n".join(_one_line(line) for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def build_title(title: str, fmt: Format) -> str:
    """Return a title YouTube accepts: one line, no ``<``/``>``, at most 100 characters.

    Shorts get ``#Shorts`` appended when it is missing (or would be cut off).

    Raises:
        ValueError: nothing usable is left of ``title``.
    """
    cleaned = _one_line(_CONTROL_RE.sub(" ", _no_angle_brackets(title)))
    core = _one_line(_SHORTS_RE.sub(" ", cleaned))
    if not core:
        raise ValueError(f"the video title is empty after cleaning: {title!r}")
    if fmt == "short":
        if _SHORTS_RE.search(cleaned) and len(cleaned) <= TITLE_MAX_CHARS:
            return cleaned
        room = TITLE_MAX_CHARS - len(SHORTS_HASHTAG) - 1
        return f"{_truncate_words(core, room)} {SHORTS_HASHTAG}"
    return _truncate_words(cleaned, TITLE_MAX_CHARS)


def _hashtags(default_hashtags: Iterable[str], fmt: Format) -> list[str]:
    raw = ([SHORTS_HASHTAG] if fmt == "short" else []) + list(default_hashtags)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        word = _NON_WORD_RE.sub("", item)[:HASHTAG_MAX_CHARS]
        if not word or word.casefold() in seen:
            continue
        seen.add(word.casefold())
        out.append(f"#{word}")
        if len(out) == MAX_HASHTAGS:
            break
    return out


def build_description(
    description: str,
    hashtags: Iterable[str],
    fmt: Format,
    extra_description: str = "",
) -> str:
    """Assemble the YouTube description.

    Sections, separated by blank lines: the script's description, the hashtags (with
    ``#Shorts`` first for Shorts), ``extra_description`` (stock-media credits) and
    :data:`AI_DISCLOSURE`. The result has no ``<``/``>`` and is at most 5000 UTF-8 bytes;
    if it would be longer the credits are shortened first, then the description. The
    hashtags and the AI disclosure are always kept.
    """
    body = _clean_block(description)
    tags_line = " ".join(_hashtags(hashtags, fmt))
    extra = _clean_block(extra_description)

    def join(*parts: str) -> str:
        return "\n\n".join(part for part in parts if part)

    fixed = join(tags_line, AI_DISCLOSURE)
    separator = 2  # "\n\n" between the description and the fixed sections
    body = _truncate_utf8(body, DESCRIPTION_MAX_BYTES - _utf8_len(fixed) - separator)
    extra_room = DESCRIPTION_MAX_BYTES - _utf8_len(join(body, tags_line, AI_DISCLOSURE)) - separator
    extra = _truncate_utf8(extra, extra_room, prefer_lines=True)
    result = join(body, tags_line, extra, AI_DISCLOSURE)
    if _utf8_len(result) > DESCRIPTION_MAX_BYTES:  # defensive: cannot happen with the budget above
        result = _truncate_utf8(result, DESCRIPTION_MAX_BYTES)
    return result


def clean_tags(tags: Iterable[str]) -> list[str]:
    """Dedupe and clean tags and keep them within YouTube's 500-character budget.

    YouTube counts the commas between tags and the quotes it adds around tags that
    contain a space, so ``["a b", "c"]`` costs ``len('"a b",c')`` = 7 characters.
    """
    out: list[str] = []
    seen: set[str] = set()
    total = 0
    for raw in tags:
        tag = raw
        for ch in '#,<>"':
            tag = tag.replace(ch, " ")
        tag = _one_line(_CONTROL_RE.sub(" ", tag))
        key = tag.casefold()
        if not tag or key in seen:
            continue
        cost = len(tag) + (2 if " " in tag else 0) + (1 if out else 0)
        if total + cost > TAGS_MAX_CHARS:
            continue
        seen.add(key)
        out.append(tag)
        total += cost
    return out


def build_video_body(
    script: VideoScript, fmt: Format, cfg: Config, extra_description: str = ""
) -> dict[str, Any]:
    """Build the ``videos.insert`` request body (parts ``snippet`` and ``status``)."""
    _check_format(fmt)
    channel = cfg.channel
    snippet: dict[str, Any] = {
        "title": build_title(script.title, fmt),
        "description": build_description(
            script.description, channel.default_hashtags, fmt, extra_description
        ),
        "categoryId": channel.category_id,
        "defaultLanguage": channel.language,
        "defaultAudioLanguage": channel.language,
    }
    tags = clean_tags(script.tags)
    if tags:
        snippet["tags"] = tags
    return {
        "snippet": snippet,
        "status": {
            "privacyStatus": channel.privacy_status,
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": True,
            "embeddable": True,
        },
    }


def video_url(video_id: str, fmt: Format) -> str:
    """Public URL of an uploaded video."""
    _check_format(fmt)
    if fmt == "short":
        return f"https://youtube.com/shorts/{video_id}"
    return f"https://youtu.be/{video_id}"


def _check_format(fmt: str) -> None:
    if fmt not in ("long", "short"):
        raise ValueError(f"unknown format: {fmt!r} (expected 'long' or 'short')")


# --------------------------------------------------------------------------- HTTP errors
def _error_reasons(exc: HttpError) -> frozenset[str]:
    """Machine-readable reasons of an API error, e.g. ``{"quotaExceeded"}``."""
    reasons: set[str] = set()
    try:
        data = json.loads(exc.content.decode("utf-8"))
    except (AttributeError, UnicodeDecodeError, ValueError):
        return frozenset()
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return frozenset()
    for key in ("errors", "details"):
        items = error.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("reason"), str):
                    reasons.add(item["reason"])
    return frozenset(reasons)


def _status_code(exc: HttpError) -> int:
    try:
        return int(exc.status_code)
    except (AttributeError, TypeError, ValueError):
        return 0


def _describe_http_error(exc: HttpError) -> str:
    reasons = _error_reasons(exc)
    text = f"HTTP {_status_code(exc)}"
    if reasons:
        text += f" ({', '.join(sorted(reasons))})"
    message = getattr(exc, "reason", "") or ""
    if message:
        text += f": {message}"
    return text


def _hints(reasons: Iterable[str]) -> str:
    hints = dict.fromkeys(_REASON_HINTS[r] for r in sorted(reasons) if r in _REASON_HINTS)
    return " ".join(hints)


def _is_retryable_http(status: int, reasons: frozenset[str]) -> bool:
    return status in RETRYABLE_STATUS_CODES or (status == 403 and bool(reasons & RATE_LIMIT_REASONS))


def _quota_error(exc: HttpError, reasons: frozenset[str]) -> QuotaExceeded:
    if "uploadLimitExceeded" in reasons:
        reason = "uploadLimitExceeded"
        message = (
            "YouTube refused the upload: the channel has reached its upload limit "
            "(uploadLimitExceeded). Wait 24 hours before uploading again; verifying the "
            "channel at https://www.youtube.com/verify raises the limit."
        )
    else:
        reason = "quotaExceeded" if "quotaExceeded" in reasons else sorted(reasons & QUOTA_REASONS)[0]
        message = (
            f"The YouTube Data API daily quota is used up ({reason}). It resets at midnight "
            "Pacific Time. For more uploads per day, reduce the number of uploads in the schedule "
            "or apply for more quota with the 'YouTube API Services - Audit and Quota Extension' "
            "form (https://support.google.com/youtube/contact/yt_api_form); the Google Cloud "
            "Console quota page cannot raise the YouTube Data API quota."
        )
    return QuotaExceeded(f"{message} [{_describe_http_error(exc)}]", reason)


def _api_error(exc: HttpError, action: str) -> UploadError:
    """Turn a non-retryable :class:`HttpError` into the matching :class:`UploadError`."""
    reasons = _error_reasons(exc)
    if reasons & QUOTA_REASONS:
        return _quota_error(exc, reasons)
    status = _status_code(exc)
    message = f"{action} failed: {_describe_http_error(exc)}."
    if _is_retryable_http(status, reasons):
        return UploadError(message + " YouTube is unavailable or rate limiting right now; try again later.")
    hints = _hints(reasons)
    is_auth = status in (401, 403) or bool(reasons & _AUTH_REASONS)
    if is_auth and not hints:
        hints = (
            "Google rejected the credentials, or the account may not use this channel. "
            + REFRESH_TOKEN_HELP
        )
    if hints:
        message += " " + hints
    return AuthError(message) if is_auth else UploadError(message)


# --------------------------------------------------------------------------- OAuth errors
def _oauth_error(exc: RefreshError) -> tuple[str, str]:
    """``(error, error_description)`` of a token-endpoint error, e.g. ``("invalid_grant", ...)``."""
    if len(exc.args) > 1 and isinstance(exc.args[1], dict):
        data = exc.args[1]
        return str(data.get("error") or ""), str(data.get("error_description") or "")
    text = str(exc.args[0]) if exc.args else ""
    code, _, description = text.partition(":")
    if code and re.fullmatch(r"[a-z_]+", code.strip()):
        return code.strip(), description.strip()
    return "", text


def _refresh_error_message(exc: RefreshError) -> str:
    code, description = _oauth_error(exc)
    detail = f"{code}: {description}" if code else (description or str(exc))
    if code == "invalid_grant":
        return (
            f"Google rejected the YouTube refresh token ({detail}). The token has expired or "
            "was revoked. Common causes: (1) the OAuth consent screen of your Google Cloud "
            "project is in 'Testing' publishing status, where refresh tokens expire after 7 "
            "days - set it to 'In production' (Google Cloud Console > APIs & Services > OAuth "
            "consent screen > Publish app) and create a new token; (2) access was revoked at "
            "https://myaccount.google.com/permissions or the account password was changed; "
            "(3) the token was created with a different OAuth client than YT_CLIENT_ID. "
            + REFRESH_TOKEN_HELP
        )
    if code == "invalid_client":
        return (
            f"Google rejected the OAuth client ({detail}). YT_CLIENT_ID or YT_CLIENT_SECRET is "
            "wrong, or the OAuth client was deleted. Copy both values again from the client "
            "secret JSON (Google Cloud Console > APIs & Services > Credentials)."
        )
    if code == "unauthorized_client":
        return (
            f"The refresh token does not belong to the OAuth client YT_CLIENT_ID ({detail}). "
            "Use the client id and secret printed by scripts/get_refresh_token.py. "
            + REFRESH_TOKEN_HELP
        )
    if code == "invalid_scope":
        return (
            f"The refresh token was not granted the YouTube scopes {', '.join(SCOPES)} "
            f"({detail}). " + REFRESH_TOKEN_HELP
        )
    return f"Refreshing the YouTube access token failed ({detail}). " + REFRESH_TOKEN_HELP


# --------------------------------------------------------------------------- uploader
class YouTubeUploader:
    """Uploads rendered videos to the channel that owns the configured refresh token.

    The API client is created on first use (one access-token refresh per instance).
    ``sleep`` is the function used to wait between retries (replaceable in tests).
    """

    def __init__(self, cfg: Config, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self.cfg = cfg
        self._sleep = sleep
        self._youtube: Any | None = None

    # ------------------------------------------------------------------ public API
    def upload(
        self,
        video_path: str | Path,
        thumbnail_path: str | Path | None,
        script: VideoScript,
        fmt: Format,
        extra_description: str = "",
    ) -> tuple[str, str]:
        """Upload ``video_path`` and return ``(video_id, url)``.

        The custom thumbnail is set for long videos only; failing to set it is logged as
        a warning and does not fail the upload.

        Raises:
            FileNotFoundError: ``video_path`` does not exist.
            ValueError: unknown ``fmt``, empty video file or unusable title.
            AuthError: credentials missing, invalid, expired or without permission.
            QuotaExceeded: API quota or channel upload limit exhausted.
            UploadError: any other upload failure (after retries).
        """
        _check_format(fmt)
        video = Path(video_path)
        if not video.is_file():
            raise FileNotFoundError(f"video file not found: {video}")
        size = video.stat().st_size
        if size == 0:
            raise ValueError(f"video file is empty: {video}")
        body = build_video_body(script, fmt, self.cfg, extra_description)

        youtube = self._service()
        logger.info(
            "Uploading %s (%.1f MB, %s) as %r, privacy %s",
            video, size / 1_000_000, fmt, body["snippet"]["title"], body["status"]["privacyStatus"],
        )
        media = MediaFileUpload(str(video), mimetype=VIDEO_MIMETYPE, chunksize=CHUNK_SIZE, resumable=True)
        try:
            request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
            response = self._run_resumable(request)
        finally:
            _close_media(media)

        video_id = response.get("id") if isinstance(response, dict) else None
        if not isinstance(video_id, str) or not video_id:
            raise UploadError(f"YouTube finished the upload but returned no video id: {response!r}")
        self._check_upload_status(video_id, response, body["status"]["privacyStatus"])
        url = video_url(video_id, fmt)
        logger.info("Uploaded video %s: %s", video_id, url)

        if fmt == "long" and thumbnail_path is not None:
            self._set_thumbnail(youtube, video_id, Path(thumbnail_path))
        elif thumbnail_path is not None:
            logger.info("Not setting a custom thumbnail: YouTube does not use them for Shorts.")
        return video_id, url

    def check_credentials(self) -> str:
        """Verify the credentials and return the title of the authenticated channel.

        Raises:
            AuthError: credentials missing or rejected, or the account has no channel.
            QuotaExceeded: API quota exhausted.
            UploadError: the API could not be reached.
        """
        youtube = self._service()
        try:
            response = youtube.channels().list(part="snippet", mine=True).execute(num_retries=API_CALL_RETRIES)
        except HttpError as exc:
            raise _api_error(exc, "Looking up the YouTube channel") from exc
        except RefreshError as exc:
            raise AuthError(_refresh_error_message(exc)) from exc
        except RETRYABLE_EXCEPTIONS as exc:
            raise UploadError(f"Could not reach the YouTube API: {type(exc).__name__}: {exc}") from exc
        items = response.get("items") if isinstance(response, dict) else None
        if not items:
            raise AuthError(
                "The Google account behind YT_REFRESH_TOKEN has no YouTube channel. Create one "
                "at https://www.youtube.com/create_channel, then create a new refresh token "
                "with scripts/get_refresh_token.py while signed in as the channel."
            )
        title = str(items[0].get("snippet", {}).get("title") or "")
        logger.info("YouTube credentials OK: channel %r (%s)", title, items[0].get("id", "?"))
        return title

    # ------------------------------------------------------------------ auth
    def _service(self) -> Any:
        if self._youtube is None:
            credentials = self._credentials()
            self._youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
        return self._youtube

    def _credentials(self) -> Credentials:
        secrets = self.cfg.secrets
        values = {
            "YT_CLIENT_ID": secrets.yt_client_id,
            "YT_CLIENT_SECRET": secrets.yt_client_secret,
            "YT_REFRESH_TOKEN": secrets.yt_refresh_token,
        }
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise AuthError(
                f"Missing YouTube credentials: set the environment variable(s) {', '.join(missing)}. "
                "Run `python scripts/get_refresh_token.py` once on your computer to create them "
                "and store them as GitHub repository secrets."
            )
        credentials = Credentials(
            token=None,
            refresh_token=secrets.yt_refresh_token,
            client_id=secrets.yt_client_id,
            client_secret=secrets.yt_client_secret,
            token_uri=TOKEN_URI,
            scopes=list(SCOPES),
        )
        self._refresh(credentials)
        return credentials

    def _refresh(self, credentials: Credentials) -> None:
        """Get an access token, retrying network failures and retryable server errors."""
        last_error: Exception | None = None
        for attempt in range(1, REFRESH_ATTEMPTS + 1):
            session = requests.Session()
            try:
                credentials.refresh(Request(session=session))
                logger.debug("YouTube access token refreshed")
                return
            except RefreshError as exc:
                if not exc.retryable:
                    raise AuthError(_refresh_error_message(exc)) from exc
                last_error = exc
            except TransportError as exc:
                last_error = exc
            finally:
                session.close()
            if attempt < REFRESH_ATTEMPTS:
                delay = _backoff_delay(attempt)
                logger.warning(
                    "Refreshing the YouTube access token failed (%s); retry %d/%d in %.1f s",
                    last_error, attempt, REFRESH_ATTEMPTS - 1, delay,
                )
                self._sleep(delay)
        raise UploadError(
            f"Could not refresh the YouTube access token after {REFRESH_ATTEMPTS} attempts: {last_error}"
        ) from last_error

    # ------------------------------------------------------------------ upload
    def _run_resumable(self, request: Any) -> Any:
        """Send the chunks of a resumable upload until YouTube returns the video resource.

        Retries transient failures with exponential backoff; the retry budget is reset
        whenever a chunk is accepted, so a long upload on a flaky network can finish.
        """
        response: Any = None
        retries = 0  # consecutive failed attempts
        stalled = 0  # consecutive accepted chunks that did not advance the upload
        last_progress = -1
        while response is None:
            try:
                status, response = request.next_chunk()
            except HttpError as exc:
                status_code = _status_code(exc)
                reasons = _error_reasons(exc)
                if reasons & QUOTA_REASONS:
                    raise _quota_error(exc, reasons) from exc
                if not _is_retryable_http(status_code, reasons):
                    raise _api_error(exc, "Uploading the video") from exc
                error = _describe_http_error(exc)
            except RefreshError as exc:
                if not exc.retryable:
                    raise AuthError(_refresh_error_message(exc)) from exc
                error = f"token refresh: {exc}"
            except RETRYABLE_EXCEPTIONS as exc:
                if isinstance(exc, _FATAL_OS_ERRORS):
                    raise UploadError(f"Uploading the video failed: {type(exc).__name__}: {exc}") from exc
                error = f"{type(exc).__name__}: {exc}"
            else:
                if status is not None:
                    progress = int(status.resumable_progress)
                    if progress > last_progress:
                        last_progress = progress
                        retries = stalled = 0
                    else:
                        stalled += 1
                        if stalled > MAX_RETRIES:
                            raise UploadError(
                                f"Uploading the video stalled: YouTube accepted no data in "
                                f"{stalled} consecutive requests (at byte {progress})."
                            )
                    logger.info("Upload progress: %d%%", int(status.progress() * 100))
                continue

            retries += 1
            if retries > MAX_RETRIES:
                raise UploadError(
                    f"Uploading the video failed after {MAX_RETRIES} retries; last error: {error}"
                )
            delay = _backoff_delay(retries)
            logger.warning("Upload interrupted (%s); retry %d/%d in %.1f s", error, retries, MAX_RETRIES, delay)
            self._sleep(delay)
        return response

    @staticmethod
    def _check_upload_status(video_id: str, response: dict[str, Any], requested_privacy: str) -> None:
        status = response.get("status")
        if not isinstance(status, dict):
            return
        upload_status = status.get("uploadStatus")
        if upload_status in ("failed", "rejected"):
            why = status.get("failureReason") or status.get("rejectionReason") or "unknown"
            raise UploadError(
                f"YouTube {upload_status} the uploaded video {video_id} (reason: {why}). "
                "Check it in YouTube Studio."
            )
        privacy = status.get("privacyStatus")
        if privacy and privacy != requested_privacy:
            logger.warning(
                "YouTube set video %s to %r instead of %r. Videos uploaded by unverified API "
                "projects (created after 2020-07-28) are locked to private until the project "
                "passes YouTube's API compliance audit.",
                video_id, privacy, requested_privacy,
            )

    # ------------------------------------------------------------------ thumbnail
    def _set_thumbnail(self, youtube: Any, video_id: str, path: Path) -> bool:
        """Set the custom thumbnail. Never raises: a failure is logged as a warning."""
        if not path.is_file():
            logger.warning("Thumbnail %s not found; keeping YouTube's automatic thumbnail.", path)
            return False
        size = path.stat().st_size
        if size == 0 or size > THUMBNAIL_MAX_BYTES:
            logger.warning(
                "Thumbnail %s is %d bytes (must be 1 byte to %d bytes); keeping YouTube's "
                "automatic thumbnail.", path, size, THUMBNAIL_MAX_BYTES,
            )
            return False
        mimetype = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        media: MediaFileUpload | None = None
        try:
            media = MediaFileUpload(str(path), mimetype=mimetype)
            youtube.thumbnails().set(videoId=video_id, media_body=media).execute(num_retries=THUMBNAIL_RETRIES)
        except HttpError as exc:
            hint = ""
            if _status_code(exc) == 403:
                hint = (
                    " Custom thumbnails need a verified channel: verify it at "
                    "https://www.youtube.com/verify."
                )
            logger.warning(
                "Could not set the thumbnail of video %s: %s.%s The video was uploaded with "
                "YouTube's automatic thumbnail.", video_id, _describe_http_error(exc), hint,
            )
            return False
        except Exception as exc:  # the video is online already; a thumbnail must never fail the run
            logger.warning(
                "Could not set the thumbnail of video %s: %s: %s. The video was uploaded with "
                "YouTube's automatic thumbnail.", video_id, type(exc).__name__, exc,
            )
            return False
        finally:
            if media is not None:
                _close_media(media)
        logger.info("Custom thumbnail set for video %s", video_id)
        return True


# --------------------------------------------------------------------------- helpers
def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter: about 2**attempt seconds, at most 64 s."""
    ceiling = min(BACKOFF_MAX_SECONDS, float(2 ** min(attempt, 16)))
    return ceiling * (0.5 + random.random() / 2)


def _close_media(media: MediaFileUpload) -> None:
    try:
        media.stream().close()
    except Exception:  # closing is best effort; the file object may already be gone
        logger.debug("could not close upload stream", exc_info=True)
