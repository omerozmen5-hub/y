"""Offline tests for ytauto.uploader and scripts/get_refresh_token.py.

Google is never contacted: the API client is replaced by fakes, or (for the protocol
test) the real client built from the bundled discovery document talks to an
``HttpMockSequence``. Token refreshes go to fake transports.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import logging
import pickle
import ssl
import threading
import time
import types
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import google.auth.transport.requests
import google_auth_oauthlib.flow
import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from googleapiclient import discovery
from googleapiclient.errors import HttpError, ResumableUploadError
from googleapiclient.http import HttpMockSequence, MediaFileUpload, MediaUploadProgress

from ytauto import uploader
from ytauto.config import Config, Secrets
from ytauto.models import Scene, VideoScript
from ytauto.uploader import (
    AI_DISCLOSURE,
    SCOPES,
    AuthError,
    QuotaExceeded,
    UploadError,
    YouTubeUploader,
)

ROOT = Path(__file__).resolve().parents[1]
MB = 1024 * 1024


# --------------------------------------------------------------------------- helpers
def make_cfg(**channel: Any) -> Config:
    cfg = Config()
    for key, value in channel.items():
        setattr(cfg.channel, key, value)
    cfg.secrets = Secrets(
        yt_client_id="client-id.apps.googleusercontent.com",
        yt_client_secret="client-secret",
        yt_refresh_token="refresh-token",
    )
    return cfg


def make_script(**overrides: Any) -> VideoScript:
    data: dict[str, Any] = {
        "topic": "octopus brains",
        "title": "Why Octopuses Have Nine Brains",
        "description": "Octopuses think with their arms.\n\nHere is how that works.",
        "tags": ["octopus", "marine biology", "animal facts"],
        "thumbnail_text": "NINE BRAINS",
        "scenes": [Scene(narration="Octopuses are strange.", search_terms=["octopus"])],
    }
    data.update(overrides)
    return VideoScript(**data)


def http_error(
    status: int, *reasons: str, message: str = "error", cls: type[HttpError] = HttpError
) -> HttpError:
    content = json.dumps(
        {
            "error": {
                "code": status,
                "message": message,
                "errors": [{"reason": r, "domain": "youtube", "message": message} for r in reasons],
            }
        }
    ).encode()
    return cls(httplib2.Response({"status": status}), content, uri="https://youtube.test/upload")


def progress(sent: int, total: int = 20 * MB) -> tuple[MediaUploadProgress, None]:
    return MediaUploadProgress(sent, total), None


def done(video_id: str = "vid123", privacy: str = "public", upload_status: str = "uploaded") -> tuple[None, dict]:
    return None, {"id": video_id, "status": {"uploadStatus": upload_status, "privacyStatus": privacy}}


# --------------------------------------------------------------------------- fakes
class FakeCredentials:
    """Stands in for google.oauth2.credentials.Credentials."""

    instances: list["FakeCredentials"] = []
    refresh_errors: list[BaseException] = []

    def __init__(self, token: Any = None, **kwargs: Any) -> None:
        self.token = token
        self.kwargs = kwargs
        self.refresh_requests: list[Any] = []
        FakeCredentials.instances.append(self)

    def refresh(self, request: Any) -> None:
        self.refresh_requests.append(request)
        if FakeCredentials.refresh_errors:
            raise FakeCredentials.refresh_errors.pop(0)
        self.token = "access-token"


class FakeInsertRequest:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def next_chunk(self) -> Any:
        self.calls += 1
        if not self.outcomes:
            raise AssertionError("next_chunk called more often than scripted")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeExecutable:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.num_retries: int | None = None

    def execute(self, num_retries: int = 0) -> Any:
        self.num_retries = num_retries
        if self.error is not None:
            raise self.error
        return self.result


@dataclass
class FakeYouTube:
    outcomes: list[Any] = field(default_factory=list)
    thumbnail_error: BaseException | None = None
    channels_result: Any = None
    channels_error: BaseException | None = None
    inserts: list[dict[str, Any]] = field(default_factory=list)
    insert_requests: list[FakeInsertRequest] = field(default_factory=list)
    thumbnail_calls: list[dict[str, Any]] = field(default_factory=list)
    thumbnail_execs: list[FakeExecutable] = field(default_factory=list)
    channel_calls: list[dict[str, Any]] = field(default_factory=list)
    channel_execs: list[FakeExecutable] = field(default_factory=list)

    # videos()
    def videos(self) -> "FakeYouTube":
        return self

    def insert(self, **kwargs: Any) -> FakeInsertRequest:
        self.inserts.append(kwargs)
        request = FakeInsertRequest(self.outcomes)
        self.insert_requests.append(request)
        return request

    # thumbnails()
    def thumbnails(self) -> types.SimpleNamespace:
        def set_(**kwargs: Any) -> FakeExecutable:
            self.thumbnail_calls.append(kwargs)
            ex = FakeExecutable({"items": []}, self.thumbnail_error)
            self.thumbnail_execs.append(ex)
            return ex

        return types.SimpleNamespace(set=set_)

    # channels()
    def channels(self) -> types.SimpleNamespace:
        def list_(**kwargs: Any) -> FakeExecutable:
            self.channel_calls.append(kwargs)
            ex = FakeExecutable(self.channels_result, self.channels_error)
            self.channel_execs.append(ex)
            return ex

        return types.SimpleNamespace(list=list_)


@dataclass
class Harness:
    uploader: YouTubeUploader
    youtube: FakeYouTube
    sleeps: list[float]
    build_calls: list[tuple[tuple[Any, ...], dict[str, Any]]]
    video: Path
    thumb: Path


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Harness:
    FakeCredentials.instances = []
    FakeCredentials.refresh_errors = []
    youtube = FakeYouTube()
    build_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_build(*args: Any, **kwargs: Any) -> FakeYouTube:
        build_calls.append((args, kwargs))
        return youtube

    monkeypatch.setattr(uploader, "build", fake_build)
    monkeypatch.setattr(uploader, "Credentials", FakeCredentials)
    video = tmp_path / "video.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 512)
    sleeps: list[float] = []
    return Harness(YouTubeUploader(make_cfg(), sleep=sleeps.append), youtube, sleeps, build_calls, video, thumb)


# --------------------------------------------------------------------------- success path
def test_upload_success_with_resumable_chunks(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [progress(8 * MB), progress(16 * MB), done("abc123")]

    result = h.uploader.upload(h.video, h.thumb, make_script(), "long", extra_description="Video by Jane on Pexels")

    assert result == ("abc123", "https://youtu.be/abc123")
    assert h.sleeps == []
    assert h.youtube.insert_requests[0].calls == 3

    # credentials: refresh token flow, refreshed explicitly with a google-auth Request
    (creds,) = FakeCredentials.instances
    assert creds.token is not None  # refreshed
    assert creds.kwargs == {
        "refresh_token": "refresh-token",
        "client_id": "client-id.apps.googleusercontent.com",
        "client_secret": "client-secret",
        "token_uri": "https://oauth2.googleapis.com/token",
        "scopes": [
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube",
        ],
    }
    assert len(creds.refresh_requests) == 1
    assert isinstance(creds.refresh_requests[0], google.auth.transport.requests.Request)

    # client
    assert h.build_calls == [(("youtube", "v3"), {"credentials": creds, "cache_discovery": False})]

    # insert call and media
    (insert,) = h.youtube.inserts
    assert insert["part"] == "snippet,status"
    media = insert["media_body"]
    assert isinstance(media, MediaFileUpload)
    assert media.mimetype() == "video/mp4"
    assert media.chunksize() == 8 * MB
    assert media.resumable() is True
    assert media.size() == h.video.stat().st_size
    assert media.stream().closed  # file handle released after the upload

    body = insert["body"]
    assert set(body) == {"snippet", "status"}
    assert body["snippet"]["title"] == "Why Octopuses Have Nine Brains"
    assert "Video by Jane on Pexels" in body["snippet"]["description"]

    # thumbnail
    (thumb_call,) = h.youtube.thumbnail_calls
    assert thumb_call["videoId"] == "abc123"
    assert isinstance(thumb_call["media_body"], MediaFileUpload)
    assert thumb_call["media_body"].mimetype() == "image/jpeg"
    assert thumb_call["media_body"].stream().closed
    assert h.youtube.thumbnail_execs[0].num_retries == uploader.THUMBNAIL_RETRIES


def test_short_returns_shorts_url_and_skips_thumbnail(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [done("s1")]

    result = h.uploader.upload(h.video, h.thumb, make_script(), "short")

    assert result == ("s1", "https://youtube.com/shorts/s1")
    assert h.youtube.thumbnail_calls == []
    snippet = h.youtube.inserts[0]["body"]["snippet"]
    assert snippet["title"] == "Why Octopuses Have Nine Brains #Shorts"
    assert "#Shorts" in snippet["description"]


def test_no_thumbnail_given(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [done()]
    assert h.uploader.upload(h.video, None, make_script(), "long") == ("vid123", "https://youtu.be/vid123")
    assert h.youtube.thumbnail_calls == []


def test_client_is_built_once_per_uploader(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [done("a"), done("b")]
    h.uploader.upload(h.video, None, make_script(), "long")
    h.uploader.upload(h.video, None, make_script(), "long")
    assert len(h.build_calls) == 1
    assert len(FakeCredentials.instances) == 1


# --------------------------------------------------------------------------- retries
def test_retry_on_503_then_success(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    h = harness
    h.youtube.outcomes = [progress(8 * MB), http_error(503, "backendError"), progress(16 * MB), done("r1")]

    with caplog.at_level(logging.WARNING, logger="ytauto.uploader"):
        assert h.uploader.upload(h.video, None, make_script(), "long") == ("r1", "https://youtu.be/r1")

    assert len(h.sleeps) == 1
    assert 1.0 <= h.sleeps[0] <= 2.0  # first backoff: 2 s with jitter in [50 %, 100 %]
    assert "503" in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        http_error(500, "backendError"),
        http_error(502),
        http_error(504),
        http_error(429, "rateLimitExceeded"),
        http_error(403, "userRateLimitExceeded"),
        ConnectionResetError("connection reset by peer"),
        TimeoutError("timed out"),
        ssl.SSLError("bad record mac"),
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("garbage"),
        httplib2.ServerNotFoundError("dns"),
        TransportError("token endpoint unreachable"),
        RefreshError("server_error", retryable=True),
    ],
    ids=lambda e: type(e).__name__ + (f"-{e.status_code}" if isinstance(e, HttpError) else ""),
)
def test_transient_errors_are_retried(harness: Harness, error: BaseException) -> None:
    h = harness
    h.youtube.outcomes = [error, done("t1")]
    assert h.uploader.upload(h.video, None, make_script(), "long")[0] == "t1"
    assert len(h.sleeps) == 1


def test_gives_up_after_max_retries(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [http_error(503)] * (uploader.MAX_RETRIES + 1)

    with pytest.raises(UploadError, match="after 10 retries") as info:
        h.uploader.upload(h.video, h.thumb, make_script(), "long")

    assert not isinstance(info.value, QuotaExceeded)
    assert h.youtube.insert_requests[0].calls == uploader.MAX_RETRIES + 1
    assert len(h.sleeps) == uploader.MAX_RETRIES
    assert all(0 < s <= uploader.BACKOFF_MAX_SECONDS for s in h.sleeps)
    assert h.sleeps[-1] >= uploader.BACKOFF_MAX_SECONDS / 2  # grew exponentially up to the cap
    assert h.youtube.thumbnail_calls == []


def test_retry_budget_resets_when_upload_makes_progress(harness: Harness) -> None:
    h = harness
    errors = [ConnectionResetError("reset")] * uploader.MAX_RETRIES
    h.youtube.outcomes = [*errors, progress(8 * MB), *errors, done("p1")]
    assert h.uploader.upload(h.video, None, make_script(), "long")[0] == "p1"
    assert len(h.sleeps) == 2 * uploader.MAX_RETRIES


def test_stalled_upload_fails(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [progress(8 * MB)] * (uploader.MAX_RETRIES + 2)
    with pytest.raises(UploadError, match="stalled"):
        h.uploader.upload(h.video, None, make_script(), "long")


@pytest.mark.parametrize(
    "error",
    [PermissionError("denied"), ssl.SSLCertVerificationError("certificate verify failed")],
    ids=["PermissionError", "SSLCertVerificationError"],
)
def test_fatal_os_errors_are_not_retried(harness: Harness, error: BaseException) -> None:
    h = harness
    h.youtube.outcomes = [error]
    with pytest.raises(UploadError):
        h.uploader.upload(h.video, None, make_script(), "long")
    assert h.sleeps == []


# --------------------------------------------------------------------------- API errors
def test_quota_exceeded_is_not_retried(harness: Harness) -> None:
    h = harness
    # The quota error arrives on the request that opens the resumable session.
    h.youtube.outcomes = [
        http_error(403, "quotaExceeded", message="The request cannot be completed because you have exceeded your quota.",
                   cls=ResumableUploadError)
    ]

    with pytest.raises(QuotaExceeded, match="quota") as info:
        h.uploader.upload(h.video, h.thumb, make_script(), "long")

    assert info.value.reason == "quotaExceeded"
    assert isinstance(info.value, UploadError)
    assert "midnight Pacific" in str(info.value)
    assert "Audit and Quota Extension" in str(info.value) and "yt_api_form" in str(info.value)
    assert "IAM & Admin" not in str(info.value)
    assert h.sleeps == []
    assert h.youtube.insert_requests[0].calls == 1
    assert h.youtube.thumbnail_calls == []


def test_upload_limit_exceeded_is_quota_error(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [progress(8 * MB), http_error(400, "uploadLimitExceeded")]
    with pytest.raises(QuotaExceeded, match="upload limit") as info:
        h.uploader.upload(h.video, None, make_script(), "long")
    assert info.value.reason == "uploadLimitExceeded"
    assert h.sleeps == []


def test_quota_exceeded_survives_pickling() -> None:
    err = pickle.loads(pickle.dumps(QuotaExceeded("quota gone", "dailyLimitExceeded")))
    assert isinstance(err, QuotaExceeded) and str(err) == "quota gone"


def test_bad_request_is_not_retried(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [http_error(400, "invalidCategoryId", message="Invalid category")]
    with pytest.raises(UploadError, match="invalidCategoryId") as info:
        h.uploader.upload(h.video, None, make_script(), "long")
    assert type(info.value) is UploadError
    assert "category_id" in str(info.value)
    assert h.sleeps == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(401, "authError", message="Invalid Credentials"), "get_refresh_token.py"),
        (http_error(401, "youtubeSignupRequired"), "create_channel"),
        (http_error(403, "forbidden"), "get_refresh_token.py"),
        (http_error(403, "insufficientPermissions"), "permission"),
    ],
)
def test_auth_errors_during_upload(harness: Harness, error: HttpError, expected: str) -> None:
    h = harness
    h.youtube.outcomes = [error]
    with pytest.raises(AuthError, match=expected):
        h.uploader.upload(h.video, None, make_script(), "long")
    assert h.sleeps == []


def test_non_retryable_refresh_error_during_upload(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [RefreshError("invalid_grant: Token has been expired or revoked.")]
    with pytest.raises(AuthError, match="invalid_grant"):
        h.uploader.upload(h.video, None, make_script(), "long")


def test_rejected_upload_raises(harness: Harness) -> None:
    h = harness
    _, response = done("rej1", upload_status="rejected")
    response["status"]["rejectionReason"] = "duplicate"
    h.youtube.outcomes = [(None, response)]
    with pytest.raises(UploadError, match="rejected.*rej1.*duplicate"):
        h.uploader.upload(h.video, h.thumb, make_script(), "long")


def test_missing_video_id_raises(harness: Harness) -> None:
    h = harness
    h.youtube.outcomes = [(None, {"kind": "youtube#video"})]
    with pytest.raises(UploadError, match="no video id"):
        h.uploader.upload(h.video, None, make_script(), "long")


def test_privacy_downgrade_is_logged(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    h = harness
    h.youtube.outcomes = [done("priv1", privacy="private")]
    with caplog.at_level(logging.WARNING, logger="ytauto.uploader"):
        h.uploader.upload(h.video, None, make_script(), "long")
    assert "audit" in caplog.text


# --------------------------------------------------------------------------- thumbnail
def test_thumbnail_failure_is_only_a_warning(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    h = harness
    h.youtube.outcomes = [done("th1")]
    h.youtube.thumbnail_error = http_error(
        403, "forbidden", message="The authenticated user doesnt have permissions to upload and set custom video thumbnails."
    )

    with caplog.at_level(logging.WARNING, logger="ytauto.uploader"):
        result = h.uploader.upload(h.video, h.thumb, make_script(), "long")

    assert result == ("th1", "https://youtu.be/th1")
    assert len(h.youtube.thumbnail_calls) == 1
    assert "youtube.com/verify" in caplog.text
    assert h.youtube.thumbnail_calls[0]["media_body"].stream().closed


def test_unexpected_thumbnail_error_is_only_a_warning(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    h = harness
    h.youtube.outcomes = [done("th2")]
    h.youtube.thumbnail_error = ConnectionResetError("reset")
    with caplog.at_level(logging.WARNING, logger="ytauto.uploader"):
        assert h.uploader.upload(h.video, h.thumb, make_script(), "long")[0] == "th2"
    assert "ConnectionResetError" in caplog.text


def test_missing_or_oversized_thumbnail_is_skipped(harness: Harness, caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    h = harness
    big = tmp_path / "big.jpg"
    big.write_bytes(b"\xff" * (uploader.THUMBNAIL_MAX_BYTES + 1))
    h.youtube.outcomes = [done("m1"), done("m2")]
    with caplog.at_level(logging.WARNING, logger="ytauto.uploader"):
        h.uploader.upload(h.video, tmp_path / "missing.jpg", make_script(), "long")
        h.uploader.upload(h.video, big, make_script(), "long")
    assert h.youtube.thumbnail_calls == []
    assert "not found" in caplog.text
    assert str(uploader.THUMBNAIL_MAX_BYTES) in caplog.text


def test_png_thumbnail_mimetype(harness: Harness, tmp_path: Path) -> None:
    h = harness
    png = tmp_path / "thumb.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    h.youtube.outcomes = [done()]
    h.uploader.upload(h.video, png, make_script(), "long")
    assert h.youtube.thumbnail_calls[0]["media_body"].mimetype() == "image/png"


# --------------------------------------------------------------------------- body validation
def test_body_status_and_snippet_fields(harness: Harness) -> None:
    cfg = make_cfg(privacy_status="unlisted", category_id="28", language="en-GB")
    body = uploader.build_video_body(make_script(), "long", cfg, "Stock footage: Pexels")
    assert body["status"] == {
        "privacyStatus": "unlisted",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": True,
        "embeddable": True,
    }
    snippet = body["snippet"]
    assert snippet["categoryId"] == "28"
    assert snippet["defaultLanguage"] == "en-GB"
    assert snippet["defaultAudioLanguage"] == "en-GB"
    assert snippet["tags"] == ["octopus", "marine biology", "animal facts"]
    assert snippet["description"] == (
        "Octopuses think with their arms.\n\nHere is how that works.\n\n"
        "#facts #education\n\nStock footage: Pexels\n\n" + AI_DISCLOSURE
    )


def test_title_is_limited_and_cleaned() -> None:
    cfg = make_cfg()
    long_title = "The <Incredible> Story " + "of a very long title " * 10
    title = uploader.build_video_body(make_script(title=long_title), "long", cfg)["snippet"]["title"]
    assert len(title) <= 100
    assert "<" not in title and ">" not in title
    assert title.startswith("The ‹Incredible› Story of")
    assert not title.endswith(" ")

    short_title = uploader.build_video_body(make_script(title=long_title), "short", cfg)["snippet"]["title"]
    assert len(short_title) <= 100
    assert short_title.endswith(" #Shorts")

    kept = uploader.build_title("Tiny facts #shorts", "short")
    assert kept == "Tiny facts #shorts"  # already tagged, not duplicated

    with pytest.raises(ValueError, match="empty"):
        uploader.build_title("  #Shorts  ", "short")


def test_description_is_limited_to_5000_bytes_and_keeps_hashtags_and_disclosure() -> None:
    cfg = make_cfg(default_hashtags=["#facts", "science", "#Facts", "bad tag!"])
    description = ("Ünïcödé <words> ünd more éàü. " * 300).strip()  # far over 5000 bytes
    credits = "\n".join(f"Video by Creator {i} on Pexels" for i in range(400))
    snippet = uploader.build_video_body(make_script(description=description), "short", cfg, credits)["snippet"]
    text = snippet["description"]

    assert len(text.encode("utf-8")) <= 5000
    assert "<" not in text and ">" not in text
    assert text.endswith(AI_DISCLOSURE)
    assert "#Shorts #facts #science #badtag" in text
    assert text.startswith("Ünïcödé ‹words›")
    text.encode("utf-8").decode("utf-8")  # no split multibyte characters


def test_credits_are_trimmed_before_the_description() -> None:
    cfg = make_cfg()
    description = "word " * 700  # 3500 bytes: fits on its own
    credits = "\n".join(f"Video by Creator {i} on Pexels" for i in range(200))
    text = uploader.build_video_body(make_script(description=description), "long", cfg, credits)["snippet"]["description"]
    assert len(text.encode()) <= 5000
    assert text.startswith(description.strip())  # description kept whole
    assert "Video by Creator 0 on Pexels" in text
    assert "Video by Creator 199 on Pexels" not in text
    assert "\nVideo by Creator" in text and not text.split("\n\n")[-2].endswith("Pex")  # cut on a line


def test_tags_are_deduped_and_within_500_characters() -> None:
    tags = ["Octopus", "octopus", "#brains", "a<b>c", 'quote"d'] + [f"long tag number {i}" for i in range(60)]
    cleaned = uploader.clean_tags(tags)
    assert cleaned[:4] == ["Octopus", "brains", "a b c", "quote d"]
    cost = sum(len(t) + (2 if " " in t else 0) for t in cleaned) + len(cleaned) - 1
    assert cost <= 500
    assert not any(c in t for t in cleaned for c in '<>",#')


def test_video_url_and_format_validation() -> None:
    assert uploader.video_url("X1", "long") == "https://youtu.be/X1"
    assert uploader.video_url("X1", "short") == "https://youtube.com/shorts/X1"
    with pytest.raises(ValueError, match="unknown format"):
        uploader.video_url("X1", "reel")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- input validation
def test_missing_video_fails_before_authenticating(harness: Harness, tmp_path: Path) -> None:
    h = harness
    with pytest.raises(FileNotFoundError):
        h.uploader.upload(tmp_path / "nope.mp4", None, make_script(), "long")
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        h.uploader.upload(empty, None, make_script(), "long")
    with pytest.raises(ValueError, match="unknown format"):
        h.uploader.upload(h.video, None, make_script(), "reel")  # type: ignore[arg-type]
    assert FakeCredentials.instances == [] and h.build_calls == []


# --------------------------------------------------------------------------- credentials
def test_missing_secrets(harness: Harness) -> None:
    h = harness
    h.uploader.cfg.secrets = Secrets(yt_client_id="id")
    with pytest.raises(AuthError, match="YT_CLIENT_SECRET, YT_REFRESH_TOKEN"):
        h.uploader.upload(h.video, None, make_script(), "long")
    assert h.build_calls == []


def test_refresh_transport_error_is_retried(harness: Harness) -> None:
    h = harness
    FakeCredentials.refresh_errors = [TransportError("connection reset")]
    h.youtube.outcomes = [done()]
    assert h.uploader.upload(h.video, None, make_script(), "long")[0] == "vid123"
    assert len(h.sleeps) == 1
    assert len(FakeCredentials.instances[0].refresh_requests) == 2


def test_refresh_keeps_failing_on_network(harness: Harness) -> None:
    h = harness
    FakeCredentials.refresh_errors = [TransportError("down")] * uploader.REFRESH_ATTEMPTS
    with pytest.raises(UploadError, match="Could not refresh") as info:
        h.uploader.upload(h.video, None, make_script(), "long")
    assert not isinstance(info.value, AuthError)
    assert len(h.sleeps) == uploader.REFRESH_ATTEMPTS - 1


@dataclass
class FakeTokenResponse:
    status: int
    data: bytes
    headers: dict[str, str] = field(default_factory=dict)


def _token_endpoint(status: int, payload: dict[str, Any], seen: list[dict[str, Any]]) -> Any:
    def request(url: str, method: str = "GET", body: Any = None, headers: Any = None, **kwargs: Any) -> FakeTokenResponse:
        seen.append({"url": url, "method": method, "body": urllib.parse.parse_qs(body.decode())})
        return FakeTokenResponse(status, json.dumps(payload).encode())

    return request


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("invalid_grant", r"7 days.*In production"),
        ("invalid_client", "YT_CLIENT_ID or YT_CLIENT_SECRET is wrong"),
        ("unauthorized_client", "does not belong"),
        ("invalid_scope", "youtube.upload"),
    ],
)
def test_refresh_errors_from_real_credentials_are_actionable(
    monkeypatch: pytest.MonkeyPatch, error: str, expected: str
) -> None:
    """Runs the real google-auth refresh code against a fake token endpoint."""
    seen: list[dict[str, Any]] = []
    payload = {"error": error, "error_description": "Token has been expired or revoked."}
    monkeypatch.setattr(uploader, "Request", lambda session=None: _token_endpoint(400, payload, seen))
    monkeypatch.setattr(uploader, "build", lambda *a, **k: pytest.fail("must not build a client"))
    sleeps: list[float] = []

    with pytest.raises(AuthError, match=expected) as info:
        YouTubeUploader(make_cfg(), sleep=sleeps.append).check_credentials()

    assert error in str(info.value)
    assert "get_refresh_token.py" in str(info.value) or error == "invalid_client"
    assert sleeps == []  # client errors are not retried
    assert len(seen) == 1
    assert seen[0]["url"] == "https://oauth2.googleapis.com/token"
    assert seen[0]["body"]["grant_type"] == ["refresh_token"]
    assert seen[0]["body"]["refresh_token"] == ["refresh-token"]
    assert seen[0]["body"]["scope"] == [" ".join(SCOPES)]


def test_real_credentials_refresh_and_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Credentials + real discovery client; only the token endpoint is faked."""
    seen: list[dict[str, Any]] = []
    payload = {"access_token": "ya29.token", "expires_in": 3599, "token_type": "Bearer", "scope": " ".join(SCOPES)}
    monkeypatch.setattr(uploader, "Request", lambda session=None: _token_endpoint(200, payload, seen))
    up = YouTubeUploader(make_cfg(), sleep=lambda s: None)
    service = up._service()
    assert len(seen) == 1
    creds = service._http.credentials
    assert isinstance(creds, Credentials)
    assert creds.token == "ya29.token" and creds.valid
    request = service.channels().list(part="snippet", mine=True)
    assert request.uri.startswith("https://youtube.googleapis.com/youtube/v3/channels?part=snippet&mine=true")


# --------------------------------------------------------------------------- check_credentials
def test_check_credentials_returns_channel_title(harness: Harness) -> None:
    h = harness
    h.youtube.channels_result = {"items": [{"id": "UC123", "snippet": {"title": "Curious Facts"}}]}
    assert h.uploader.check_credentials() == "Curious Facts"
    assert h.youtube.channel_calls == [{"part": "snippet", "mine": True}]
    assert h.youtube.channel_execs[0].num_retries == uploader.API_CALL_RETRIES


def test_check_credentials_without_channel(harness: Harness) -> None:
    h = harness
    h.youtube.channels_result = {"pageInfo": {"totalResults": 0}}
    with pytest.raises(AuthError, match="no YouTube channel"):
        h.uploader.check_credentials()


@pytest.mark.parametrize(
    ("error", "expected_type"),
    [
        (http_error(401, "authError"), AuthError),
        (http_error(403, "accessNotConfigured"), AuthError),
        (http_error(403, "quotaExceeded"), QuotaExceeded),
        (http_error(503), UploadError),
        (ConnectionResetError("reset"), UploadError),
    ],
)
def test_check_credentials_errors(harness: Harness, error: BaseException, expected_type: type) -> None:
    h = harness
    h.youtube.channels_error = error
    with pytest.raises(expected_type) as info:
        h.uploader.check_credentials()
    assert type(info.value) is expected_type


# --------------------------------------------------------------------------- real client protocol
class RecordingHttp(HttpMockSequence):
    """HttpMockSequence that keeps the bytes of every request body."""

    def __init__(self, responses: list[tuple[dict[str, str], str]]) -> None:
        super().__init__(responses)
        self.log: list[tuple[str, str, dict[str, str], Any]] = []

    def request(self, uri: str, method: str = "GET", body: Any = None, headers: Any = None, **kwargs: Any) -> Any:
        data = body.read() if hasattr(body, "read") else body
        self.log.append((method, uri, dict(headers or {}), data))
        return super().request(uri, method=method, body=data, headers=headers, **kwargs)


def test_resumable_protocol_with_real_api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The real googleapiclient (bundled youtube v3 discovery doc) drives the resumable
    protocol: open session, 2 chunks, a 503, resume from the server's range, last chunk,
    then the thumbnail upload."""
    chunk = 256 * 1024
    monkeypatch.setattr(uploader, "CHUNK_SIZE", chunk)
    monkeypatch.setattr(uploader, "Credentials", FakeCredentials)
    FakeCredentials.instances, FakeCredentials.refresh_errors = [], []
    video = tmp_path / "v.mp4"
    video.write_bytes(bytes(range(256)) * 2400)  # 614400 bytes = 2 full chunks + 90112
    thumb = tmp_path / "t.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0jpeg")
    backend_error = json.dumps({"error": {"code": 503, "message": "Backend Error", "errors": [{"reason": "backendError"}]}})
    http_mock = RecordingHttp(
        [
            ({"status": "200", "location": "https://upload.test/session"}, ""),
            ({"status": "308", "range": "bytes=0-262143"}, ""),
            ({"status": "503"}, backend_error),
            ({"status": "308", "range": "bytes=0-524287"}, ""),  # server did get chunk 2
            ({"status": "200"}, json.dumps({"id": "REAL1", "status": {"uploadStatus": "uploaded", "privacyStatus": "public"}})),
            ({"status": "200"}, json.dumps({"kind": "youtube#thumbnailSetResponse", "items": []})),
        ]
    )
    real_build = discovery.build

    def build_with_mock_http(service: str, version: str, *, credentials: Any, cache_discovery: bool) -> Any:
        assert isinstance(credentials, FakeCredentials) and cache_discovery is False
        return real_build(service, version, http=http_mock, cache_discovery=False, static_discovery=True)

    monkeypatch.setattr(uploader, "build", build_with_mock_http)
    sleeps: list[float] = []
    cfg = make_cfg()

    result = YouTubeUploader(cfg, sleep=sleeps.append).upload(video, thumb, make_script(), "long", "Stock footage: Pexels")

    assert result == ("REAL1", "https://youtu.be/REAL1")
    assert len(sleeps) == 1
    assert http_mock._iterable == []  # every scripted response consumed
    (m0, u0, h0, b0), put1, put2, query, put3, (m5, u5, h5, b5) = http_mock.log

    assert m0 == "POST"
    assert u0.startswith("https://youtube.googleapis.com/upload/youtube/v3/videos?")
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(u0).query) == {
        "part": ["snippet,status"], "alt": ["json"], "uploadType": ["resumable"],
    }
    assert h0["X-Upload-Content-Type"] == "video/mp4"
    assert h0["X-Upload-Content-Length"] == "614400"
    assert json.loads(b0) == uploader.build_video_body(make_script(), "long", cfg, "Stock footage: Pexels")

    data = video.read_bytes()
    assert put1[:2] == ("PUT", "https://upload.test/session")
    assert put1[2]["Content-Range"] == "bytes 0-262143/614400" and put1[3] == data[:chunk]
    assert put2[2]["Content-Range"] == "bytes 262144-524287/614400" and put2[3] == data[chunk : 2 * chunk]
    assert query[2]["Content-Range"] == "bytes */614400"  # status query after the 503
    assert put3[2]["Content-Range"] == "bytes 524288-614399/614400" and put3[3] == data[2 * chunk :]

    assert m5 == "POST"
    assert u5.startswith("https://youtube.googleapis.com/upload/youtube/v3/thumbnails/set?")
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(u5).query)["videoId"] == ["REAL1"]
    assert h5["content-type"] == "image/jpeg"
    assert b5 == thumb.read_bytes()


def test_quota_error_with_real_api_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(uploader, "Credentials", FakeCredentials)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"\x00" * 1024)
    quota = json.dumps(
        {"error": {"code": 403, "message": "quota", "errors": [{"reason": "quotaExceeded", "domain": "youtube.quota"}]}}
    )
    http_mock = RecordingHttp([({"status": "403"}, quota)])
    real_build = discovery.build
    monkeypatch.setattr(
        uploader, "build",
        lambda service, version, **kw: real_build(service, version, http=http_mock, cache_discovery=False, static_discovery=True),
    )
    sleeps: list[float] = []
    with pytest.raises(QuotaExceeded):
        YouTubeUploader(make_cfg(), sleep=sleeps.append).upload(video, None, make_script(), "long")
    assert sleeps == [] and len(http_mock.log) == 1


# --------------------------------------------------------------------------- get_refresh_token.py
def _load_token_script() -> types.ModuleType:
    path = ROOT / "scripts" / "get_refresh_token.py"
    spec = importlib.util.spec_from_file_location("get_refresh_token", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _client_secret(tmp_path: Path, kind: str = "installed") -> Path:
    path = tmp_path / "client_secret.json"
    path.write_text(
        json.dumps(
            {
                kind: {
                    "client_id": "123-abc.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-secret",
                    "project_id": "demo",
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": ["http://localhost"],
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def test_token_script_scopes_match_uploader() -> None:
    assert _load_token_script().SCOPES == list(SCOPES)


def test_token_script_end_to_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Real InstalledAppFlow.run_local_server on a local port; the browser is replaced by
    an HTTP GET of the redirect URL and only the code-for-token exchange is faked."""
    script = _load_token_script()
    secret = _client_secret(tmp_path)
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    Flow = google_auth_oauthlib.flow.Flow
    real_authorization_url = Flow.authorization_url
    seen: dict[str, Any] = {}

    def spy_authorization_url(self: Any, **kwargs: Any) -> tuple[str, str]:
        seen["kwargs"] = dict(kwargs)
        url, state = real_authorization_url(self, **kwargs)
        seen["url"] = url
        redirect = f"{self.redirect_uri}?state={state}&code=4%2Ftest-code&scope=" + urllib.parse.quote(" ".join(SCOPES))

        def browser() -> None:  # what Google does after consent: redirect to the local server
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(100):
                try:
                    opener.open(redirect, timeout=5).read()
                    return
                except OSError:
                    time.sleep(0.05)

        threading.Thread(target=browser, daemon=True).start()
        return url, state

    def fake_fetch_token(self: Any, **kwargs: Any) -> dict[str, Any]:
        seen["fetch"] = kwargs
        self.oauth2session.token = {
            "access_token": "ya29.access",
            "refresh_token": "1//refresh-token-value",
            "token_type": "Bearer",
            "expires_in": 3599,
            "expires_at": time.time() + 3599,
            "scope": list(SCOPES),
        }
        return self.oauth2session.token

    monkeypatch.setattr(Flow, "authorization_url", spy_authorization_url)
    monkeypatch.setattr(Flow, "fetch_token", fake_fetch_token)

    rc = script.main([str(secret), "--no-browser"])

    out, err = capsys.readouterr()
    assert rc == 0, err
    assert seen["kwargs"] == {"access_type": "offline", "prompt": "consent"}
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen["url"]).query)
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["client_id"] == ["123-abc.apps.googleusercontent.com"]
    assert set(query["scope"][0].split()) == set(SCOPES)
    assert query["redirect_uri"][0].startswith("http://localhost:")
    assert "code=4%2Ftest-code" in seen["fetch"]["authorization_response"]
    assert "YT_CLIENT_ID      123-abc.apps.googleusercontent.com" in out
    assert "YT_CLIENT_SECRET  GOCSPX-secret" in out
    assert "YT_REFRESH_TOKEN  1//refresh-token-value" in out
    assert "In production" in out and "7 days" in out


def test_token_script_rejects_missing_or_web_client(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = _load_token_script()
    assert script.main([str(tmp_path / "missing.json")]) == 2
    assert "not found" in capsys.readouterr().err
    assert script.main([str(_client_secret(tmp_path, kind="web"))]) == 2
    assert "Desktop app" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("refresh_token", "granted", "message"),
    [
        (None, list(SCOPES), "no refresh token"),
        ("1//rt", [SCOPES[0]], "not granted"),
    ],
)
def test_token_script_reports_incomplete_grants(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    refresh_token: str | None, granted: list[str], message: str,
) -> None:
    script = _load_token_script()
    monkeypatch.setenv("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    calls: dict[str, Any] = {}

    class FakeFlow:
        @classmethod
        def from_client_secrets_file(cls, path: str, scopes: list[str]) -> "FakeFlow":
            calls["from"] = (path, scopes)
            return cls()

        def run_local_server(self, **kwargs: Any) -> Any:
            calls["run"] = kwargs
            return types.SimpleNamespace(
                refresh_token=refresh_token, granted_scopes=granted, client_id="cid", client_secret="cs"
            )

    monkeypatch.setattr(script, "InstalledAppFlow", FakeFlow)
    assert script.main([str(_client_secret(tmp_path)), "--port", "8765"]) == 1
    assert message in capsys.readouterr().err
    assert calls["run"]["port"] == 8765 and calls["run"]["open_browser"] is True
    assert calls["run"]["access_type"] == "offline" and calls["run"]["prompt"] == "consent"
    assert calls["from"][1] == list(SCOPES)
