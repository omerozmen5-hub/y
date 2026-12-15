"""Offline tests for ytauto.media. Pixabay and Pexels (search + CDN) and ffprobe are always faked."""
from __future__ import annotations

import importlib
import io
import json
import logging
import os
import sys
import types
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest
import requests
from PIL import Image
from requests.structures import CaseInsensitiveDict

import ytauto
from ytauto.config import Config, Secrets
from ytauto.models import Narration, Scene, SceneAudio, SceneMedia, VideoScript


def _import_media() -> types.ModuleType:
    """Import ytauto.media even if ytauto.ffmpeg_utils (owned by the render stage) does not
    exist yet. Every test replaces ``media.probe_duration`` with a fake anyway."""
    try:
        importlib.import_module("ytauto.ffmpeg_utils")
    except ModuleNotFoundError as exc:
        if exc.name != "ytauto.ffmpeg_utils":
            raise
    else:
        return importlib.import_module("ytauto.media")

    stub = types.ModuleType("ytauto.ffmpeg_utils")

    def probe_duration(path: Path) -> float:
        raise RuntimeError("ffmpeg_utils stand-in: tests must patch media.probe_duration")

    stub.probe_duration = probe_duration  # type: ignore[attr-defined]
    sys.modules["ytauto.ffmpeg_utils"] = stub
    try:
        return importlib.import_module("ytauto.media")
    finally:  # do not leak the stand-in into other test modules
        if sys.modules.get("ytauto.ffmpeg_utils") is stub:
            del sys.modules["ytauto.ffmpeg_utils"]
        if getattr(ytauto, "ffmpeg_utils", None) is stub:
            delattr(ytauto, "ffmpeg_utils")


media = _import_media()

API_KEY = "test-pexels-key"
VIDEO_CDN = "https://videos.pexels.test"
IMAGE_CDN = "https://images.pexels.test"
PIXABAY_KEY = "48213977-9f1c2b3a4d5e6f708192a3b4c"
PIXABAY_CDN = "https://cdn.pixabay.test"
PIXABAY_IMAGE_CDN = "https://pixabay.test/get"
API_URLS = (
    media.PEXELS_VIDEO_SEARCH_URL, media.PEXELS_PHOTO_SEARCH_URL,
    media.PIXABAY_VIDEO_SEARCH_URL, media.PIXABAY_PHOTO_SEARCH_URL,
)


# --------------------------------------------------------------------------- fakes
class FakeResponse:
    """The subset of ``requests.Response`` that ytauto.media uses."""

    def __init__(
        self,
        status: int = 200,
        *,
        json_data: Any = None,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        reason: str = "OK",
        break_after: int | None = None,
    ) -> None:
        self.status_code = status
        self.reason = reason
        self.headers = CaseInsensitiveDict(headers or {})
        self._json = json_data
        self._body = body
        self._break_after = break_after  # raise ChunkedEncodingError after this many bytes
        self.closed = False

    def json(self) -> Any:
        if self._json is None:
            raise requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)
        return self._json

    @property
    def text(self) -> str:
        if self._json is not None:
            return json.dumps(self._json)
        return self._body.decode("utf-8", "replace")

    def iter_content(self, chunk_size: int | None = 1) -> Any:
        size = chunk_size or len(self._body) or 1
        limit = len(self._body) if self._break_after is None else self._break_after
        for start in range(0, limit, size):
            yield self._body[start:min(start + size, limit)]
        if self._break_after is not None:
            raise requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead")

    def close(self) -> None:
        self.closed = True


@dataclass
class Call:
    url: str
    params: dict[str, Any]
    headers: dict[str, str]
    timeout: Any
    stream: bool


@dataclass
class FakeStock:
    """Fake ``requests.Session`` serving the Pexels and Pixabay APIs and CDNs from in-memory data."""

    videos: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # Pexels, by query
    photos: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pixabay_videos: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # Pixabay, by q
    pixabay_photos: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Extra response headers of normal Pixabay search responses, by q.
    pixabay_headers: dict[str, dict[str, str]] = field(default_factory=dict)
    pixabay_valid_key: str = PIXABAY_KEY
    files: dict[str, bytes] = field(default_factory=dict)
    # Responses/exceptions served (in order) before the normal behaviour, keyed by
    # download URL or by ("video" | "photo" | "pixabay-video" | "pixabay-photo", query).
    scripted: dict[Any, list[Any]] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    closed: bool = False

    # -- requests.Session interface
    def get(self, url: str, params: Any = None, **kwargs: Any) -> FakeResponse:
        params = dict(params or {})
        self.calls.append(
            Call(url, params, dict(kwargs.get("headers") or {}), kwargs.get("timeout"), bool(kwargs.get("stream")))
        )
        if url == media.PEXELS_VIDEO_SEARCH_URL:
            key: Any = ("video", params.get("query"))
        elif url == media.PEXELS_PHOTO_SEARCH_URL:
            key = ("photo", params.get("query"))
        elif url == media.PIXABAY_VIDEO_SEARCH_URL:
            key = ("pixabay-video", params.get("q"))
        elif url == media.PIXABAY_PHOTO_SEARCH_URL:
            key = ("pixabay-photo", params.get("q"))
        else:
            key = url
        queue = self.scripted.get(key)
        if queue:
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if url == media.PEXELS_VIDEO_SEARCH_URL:
            items = self.videos.get(params["query"], [])
            return FakeResponse(json_data={"page": 1, "per_page": 15, "total_results": len(items), "videos": items})
        if url == media.PEXELS_PHOTO_SEARCH_URL:
            items = self.photos.get(params["query"], [])
            return FakeResponse(json_data={"page": 1, "per_page": 15, "total_results": len(items), "photos": items})
        if url in (media.PIXABAY_VIDEO_SEARCH_URL, media.PIXABAY_PHOTO_SEARCH_URL):
            if params.get("key") != self.pixabay_valid_key:
                return FakeResponse(
                    400, reason="Bad Request", body=b"[ERROR 400] Invalid or missing API key (https://pixabay.com/api/docs/).",
                    headers={"Content-Type": "text/html; charset=utf-8"},
                )
            store = self.pixabay_videos if url == media.PIXABAY_VIDEO_SEARCH_URL else self.pixabay_photos
            items = store.get(params["q"], [])
            headers = {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "99", "X-RateLimit-Reset": "60",
                       **self.pixabay_headers.get(params["q"], {})}
            return FakeResponse(json_data={"total": len(items), "totalHits": len(items), "hits": items}, headers=headers)
        if url in self.files:
            body = self.files[url]
            ctype = "video/mp4" if url.endswith(".mp4") else "image/jpeg"
            return FakeResponse(body=body, headers={"Content-Type": ctype, "Content-Length": str(len(body))})
        return FakeResponse(404, reason="Not Found", headers={"Content-Type": "text/html"})

    def close(self) -> None:
        self.closed = True

    # -- test helpers
    def add_video(
        self,
        query: str,
        video_id: int,
        *,
        duration: int = 15,
        user: str = "Jane Doe",
        portrait: bool = False,
        probed: float | None = None,
        body: bytes | None = None,
    ) -> dict[str, Any]:
        sizes = [(3840, 2160, "uhd"), (1920, 1080, "hd"), (1280, 720, "hd"), (640, 360, "sd")]
        if portrait:
            sizes = [(h, w, q) for w, h, q in sizes]
        files = []
        for number, (w, h, quality) in enumerate(sizes):
            link = f"{VIDEO_CDN}/{video_id}/{w}x{h}.mp4"
            files.append(
                {"id": video_id * 10 + number, "quality": quality, "file_type": "video/mp4",
                 "width": w, "height": h, "fps": 25, "link": link}
            )
            self.files[link] = body if body is not None else f"VIDEO:{probed or duration}".encode()
        files.append(  # HLS entry without dimensions, as Pexels sometimes returns
            {"id": video_id * 10 + 9, "quality": None, "file_type": "video/m3u8", "width": None,
             "height": None, "link": f"{VIDEO_CDN}/{video_id}/playlist.m3u8"}
        )
        item = {
            "id": video_id,
            "width": sizes[0][0],
            "height": sizes[0][1],
            "url": f"https://www.pexels.com/video/{video_id}/",
            "image": f"{IMAGE_CDN}/videos/{video_id}/preview.jpg",
            "duration": duration,
            "user": {"id": 7, "name": user, "url": "https://www.pexels.com/@someone"},
            "video_files": files,
            "video_pictures": [],
        }
        self.videos.setdefault(query, []).append(item)
        return item

    def add_photo(
        self, query: str, photo_id: int, *, photographer: str = "Pat Photo", portrait: bool = False
    ) -> dict[str, Any]:
        size = (866, 1300) if portrait else (1880, 1253)
        src = {name: f"{IMAGE_CDN}/photos/{photo_id}/{name}.jpeg" for name in
               ("original", "large2x", "large", "medium", "small", "portrait", "landscape", "tiny")}
        self.files[src["large2x"]] = jpeg_bytes(*size)
        item = {
            "id": photo_id,
            "width": size[0] * 3,
            "height": size[1] * 3,
            "url": f"https://www.pexels.com/photo/{photo_id}/",
            "photographer": photographer,
            "photographer_url": "https://www.pexels.com/@pat",
            "photographer_id": 9,
            "avg_color": "#336699",
            "src": src,
            "liked": False,
            "alt": "a photo",
        }
        self.photos.setdefault(query, []).append(item)
        return item

    def add_pixabay_video(
        self,
        q: str,
        video_id: int,
        *,
        duration: int = 15,
        user: str = "Pix Author",
        portrait: bool = False,
        large: bool = True,
        old: bool = False,
        probed: float | None = None,
    ) -> dict[str, Any]:
        """A Pixabay video hit. ``large=False``: no 4K rendition (empty URL, size 0), as is common.
        ``old=True``: an old video whose biggest rendition is 1280x720."""
        sizes = {"large": (3840, 2160), "medium": (1920, 1080), "small": (1280, 720), "tiny": (960, 540)}
        if old:
            sizes = {"large": (1280, 720), "medium": (1280, 720), "small": (960, 540), "tiny": (640, 360)}
        if portrait:
            sizes = {name: (h, w) for name, (w, h) in sizes.items()}
        renditions: dict[str, Any] = {}
        for name, (w, h) in sizes.items():
            if name == "large" and (not large or old):
                renditions[name] = {"url": "", "width": 0, "height": 0, "size": 0, "thumbnail": ""}
                continue
            url = f"{PIXABAY_CDN}/video/{video_id}_{name}.mp4"
            renditions[name] = {"url": url, "width": w, "height": h, "size": 5_000_000, "thumbnail": f"{url}.jpg"}
            self.files[url] = f"VIDEO:{probed or duration}".encode()
        item = {
            "id": video_id,
            "pageURL": f"https://pixabay.com/videos/clip-{video_id}/",
            "type": "film",
            "tags": "nature, water",
            "duration": duration,
            "videos": renditions,
            "views": 10, "downloads": 5, "likes": 1, "comments": 0,
            "user_id": 77, "user": user, "userImageURL": "",
        }
        self.pixabay_videos.setdefault(q, []).append(item)
        return item

    def add_pixabay_photo(self, q: str, photo_id: int, *, user: str = "Pix Photographer", portrait: bool = False) -> dict[str, Any]:
        size = (853, 1280) if portrait else (1280, 853)
        url = f"{PIXABAY_IMAGE_CDN}/{photo_id}_1280.jpg"
        self.files[url] = jpeg_bytes(*size)
        item = {
            "id": photo_id,
            "pageURL": f"https://pixabay.com/photos/photo-{photo_id}/",
            "type": "photo",
            "tags": "a, b",
            "previewURL": f"{PIXABAY_IMAGE_CDN}/{photo_id}_150.jpg",
            "webformatURL": f"{PIXABAY_IMAGE_CDN}/{photo_id}_640.jpg",
            "largeImageURL": url,
            "imageWidth": size[0] * 4, "imageHeight": size[1] * 4, "imageSize": 3_000_000,
            "views": 1, "downloads": 1, "likes": 1, "comments": 0,
            "user_id": 78, "user": user, "userImageURL": "",
        }
        self.pixabay_photos.setdefault(q, []).append(item)
        return item

    def api_calls(self) -> list[Call]:
        return [c for c in self.calls if c.url in API_URLS]

    def downloads(self) -> list[Call]:
        return [c for c in self.calls if c.url not in API_URLS]


def jpeg_bytes(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 120, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def fake_probe(path: Path) -> float:
    data = Path(path).read_bytes()
    if not data.startswith(b"VIDEO:"):
        raise RuntimeError(f"ffprobe: {path.name}: Invalid data found when processing input")
    return float(data[len(b"VIDEO:"):])


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(media, "_sleep", sleeps.append)
    monkeypatch.setattr(media, "probe_duration", fake_probe)
    return sleeps


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    """Pexels key only (as before Pixabay was added); the search cache lives under tmp_path."""
    config = Config()
    config.secrets = Secrets(pexels_api_key=API_KEY)
    config.media.cache_dir = tmp_path / "stock-cache"
    return config


@pytest.fixture
def pix_cfg(tmp_path: Path) -> Config:
    """Pixabay key only: what a new user has now that Pexels issues no new keys."""
    config = Config()
    config.secrets = Secrets(pixabay_api_key=PIXABAY_KEY)
    config.media.cache_dir = tmp_path / "stock-cache"
    return config


@pytest.fixture
def both_cfg(tmp_path: Path) -> Config:
    config = Config()
    config.secrets = Secrets(pixabay_api_key=PIXABAY_KEY, pexels_api_key=API_KEY)
    config.media.cache_dir = tmp_path / "stock-cache"
    return config


@pytest.fixture
def fake() -> FakeStock:
    return FakeStock()


def make_inputs(tmp_path: Path, scenes: list[tuple[list[str], float]]) -> tuple[VideoScript, Narration]:
    script = VideoScript(
        topic="deep sea creatures",
        title="Strange Life in the Deep Sea",
        description="The deep sea is strange.",
        tags=["ocean"],
        thumbnail_text="Deep Sea",
        scenes=[Scene(narration=f"Scene {i} words.", search_terms=terms) for i, (terms, _) in enumerate(scenes)],
    )
    audio: list[SceneAudio] = []
    start = 0.0
    for i, (_, duration) in enumerate(scenes):
        audio.append(SceneAudio(index=i, audio_path=tmp_path / f"scene_{i:03d}.m4a", start=start, duration=duration))
        start += duration
    narration = Narration(scenes=audio, words=[], full_audio_path=tmp_path / "narration.m4a", total_duration=start)
    return script, narration


def run(
    tmp_path: Path, cfg: Config, fake: FakeStock, scenes: list[tuple[list[str], float]], fmt: str = "long"
) -> list[SceneMedia]:
    script, narration = make_inputs(tmp_path, scenes)
    return media.fetch_scene_media(script, narration, fmt, cfg, tmp_path, session=fake)  # type: ignore[arg-type]


def ids_in(paths: list[Path]) -> list[int]:
    return [int(p.stem.rsplit("_", 1)[1]) for p in paths]


# --------------------------------------------------------------------------- happy paths
def test_long_video_happy_path(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("ocean waves", 101, duration=12, user="Alice")
    fake.add_video("ocean waves", 102, duration=9, user="Bob")
    fake.add_video("coral reef", 201, duration=20, user="Carol")

    result = run(tmp_path, cfg, fake, [(["ocean waves", "coral reef"], 10.0), (["coral reef"], 6.5)])

    assert [m.index for m in result] == [0, 1]
    assert [m.kind for m in result] == ["video", "video"]
    # Scene 0: 7 s (cap) from 101 + 7 s from 102 >= 10 s. Scene 1: 7 s >= 6.5 s.
    assert ids_in(result[0].paths) == [101, 102]
    assert ids_in(result[1].paths) == [201]
    assert result[0].credit == (
        "Video by Alice on Pexels: https://www.pexels.com/video/101/; "
        "Video by Bob on Pexels: https://www.pexels.com/video/102/"
    )
    assert result[1].credit == "Video by Carol on Pexels: https://www.pexels.com/video/201/"
    media_dir = tmp_path / "media"
    for item in result:
        for path in item.paths:
            assert path.parent == media_dir and path.is_file() and path.suffix == ".mp4"
    assert result[0].paths[0].name == "scene_000_00_pexels_101.mp4"
    assert not list(media_dir.glob("*.part"))

    # The 1920x1080 rendition is downloaded: not 4K (bandwidth), not 720p (quality).
    assert [c.url for c in fake.downloads()] == [
        f"{VIDEO_CDN}/101/1920x1080.mp4", f"{VIDEO_CDN}/102/1920x1080.mp4", f"{VIDEO_CDN}/201/1920x1080.mp4"
    ]
    first = fake.api_calls()[0]
    assert first.url == "https://api.pexels.com/videos/search"
    assert first.params == {"query": "ocean waves", "orientation": "landscape", "size": "medium", "per_page": 15}
    assert first.headers["Authorization"] == API_KEY
    assert first.timeout == (10.0, 60.0)
    # Scene 0 was covered by its first term, so "coral reef" was searched only for scene 1.
    assert [c.params["query"] for c in fake.api_calls()] == ["ocean waves", "coral reef"]
    for download in fake.downloads():
        assert download.stream is True
        assert "Authorization" not in download.headers  # the key never goes to the CDN
        assert download.timeout == (10.0, 60.0)
    assert fake.closed is False  # a session passed in is left open


def test_short_uses_portrait_footage_and_shorter_cap(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("city night", 1, duration=30, portrait=True)
    fake.add_video("city night", 2, duration=30, portrait=True)

    result = run(tmp_path, cfg, fake, [(["city night"], 10.0)], fmt="short")

    # Shorts count at most 6 s per clip: 6 < 10, so a second clip is needed.
    assert result[0].kind == "video"
    assert ids_in(result[0].paths) == [1, 2]
    assert fake.api_calls()[0].params["orientation"] == "portrait"
    assert [c.url for c in fake.downloads()] == [f"{VIDEO_CDN}/1/1080x1920.mp4", f"{VIDEO_CDN}/2/1080x1920.mp4"]


def test_creates_and_closes_its_own_session(
    tmp_path: Path, cfg: Config, fake: FakeStock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.add_video("forest", 5, duration=10)
    monkeypatch.setattr(media.requests, "Session", lambda: fake)
    script, narration = make_inputs(tmp_path, [(["forest"], 5.0)])

    result = media.fetch_scene_media(script, narration, "long", cfg, tmp_path)

    assert result[0].kind == "video"
    assert fake.closed is True


# --------------------------------------------------------------------------- no key
def test_no_api_key_gives_generated_backgrounds_without_network(
    tmp_path: Path, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = Config()  # secrets default to None
    caplog.set_level(logging.WARNING, logger="ytauto.media")

    result = run(tmp_path, cfg, fake, [(["a"], 5.0), (["b"], 5.0), (["c"], 5.0)])

    assert [(m.index, m.kind, m.paths, m.credit) for m in result] == [
        (0, "generated", [], None), (1, "generated", [], None), (2, "generated", [], None)
    ]
    assert fake.calls == []
    warnings = [r for r in caplog.records if "PEXELS_API_KEY" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING


def test_empty_narration_returns_empty_list(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    assert run(tmp_path, cfg, fake, []) == []
    assert fake.calls == []


# --------------------------------------------------------------------------- fallbacks
def test_no_videos_falls_back_to_photos(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_photo("ancient ruins", 11, photographer="Ann")
    fake.add_photo("ancient ruins", 12, photographer="Ben")
    fake.add_photo("ancient ruins", 13, photographer="Cid")

    result = run(tmp_path, cfg, fake, [(["ancient ruins"], 10.0)])

    item = result[0]
    assert item.kind == "image"
    assert len(item.paths) == 2  # ceil(10 s / 7 s per image)
    assert item.credit == (
        "Photo by Ann on Pexels: https://www.pexels.com/photo/11/; "
        "Photo by Ben on Pexels: https://www.pexels.com/photo/12/"
    )
    for path in item.paths:
        assert path.suffix == ".jpg"
        with Image.open(path) as image:
            assert image.format == "JPEG" and image.mode == "RGB" and image.size == (1880, 1253)
    assert not list((tmp_path / "media").glob("*.download"))
    photo_call = [c for c in fake.api_calls() if c.url == media.PEXELS_PHOTO_SEARCH_URL][0]
    assert photo_call.params == {"query": "ancient ruins", "orientation": "landscape", "size": "medium", "per_page": 15}
    assert photo_call.headers["Authorization"] == API_KEY
    assert [c.url for c in fake.downloads()] == [
        f"{IMAGE_CDN}/photos/11/large2x.jpeg", f"{IMAGE_CDN}/photos/12/large2x.jpeg"
    ]


def test_nothing_found_falls_back_to_generated(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    result = run(tmp_path, cfg, fake, [(["zzz", "qqq"], 8.0)])

    assert result == [SceneMedia(index=0, paths=[], kind="generated", credit=None)]
    searched = [(c.url, c.params["query"]) for c in fake.api_calls()]
    assert searched == [
        (media.PEXELS_VIDEO_SEARCH_URL, "zzz"), (media.PEXELS_VIDEO_SEARCH_URL, "qqq"),
        (media.PEXELS_PHOTO_SEARCH_URL, "zzz"), (media.PEXELS_PHOTO_SEARCH_URL, "qqq"),
    ]


def test_partial_footage_is_repeated_to_cover_the_scene(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("volcano", 7, duration=5)

    result = run(tmp_path, cfg, fake, [(["volcano"], 12.0)])

    # 5 s of footage covers 42 % (>= 50 % would be needed to skip photos). No photos exist,
    # so the clip is repeated until 3 x 5 s >= 12 s.
    assert result[0].kind == "video"
    assert len(result[0].paths) == 3 and len(set(result[0].paths)) == 1
    assert result[0].credit == "Video by Jane Doe on Pexels: https://www.pexels.com/video/7/"
    assert len(fake.downloads()) == 1


def test_one_long_clip_is_not_repeated(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    # A single 30 s clip for a 15 s scene: it counts as 7 s for pacing, but its real length
    # covers the scene, so it is used once (the renderer shows 15 s of it) instead of being
    # replaced by photos or repeated from its first frame.
    fake.add_video("canyon", 3, duration=30)
    fake.add_photo("canyon", 31)

    result = run(tmp_path, cfg, fake, [(["canyon"], 15.0)])

    assert result[0].kind == "video"
    assert ids_in(result[0].paths) == [3]
    assert not any(call.url.startswith(IMAGE_CDN) for call in fake.downloads())  # no photo downloaded


def test_long_clips_are_listed_once_each(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("canyon", 3, duration=20)
    fake.add_video("canyon", 4, duration=20)

    result = run(tmp_path, cfg, fake, [(["canyon"], 30.0)])

    assert ids_in(result[0].paths) == [3, 4]  # 40 s of footage for 30 s: no repeats


def test_little_footage_loses_to_photos(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("glacier", 8, duration=5)
    fake.add_photo("glacier", 81)
    fake.add_photo("glacier", 82)

    result = run(tmp_path, cfg, fake, [(["glacier"], 20.0)])

    assert result[0].kind == "image"
    assert len(result[0].paths) == 2
    assert not (tmp_path / "media" / "scene_000_00_pexels_8.mp4").exists()  # discarded clip deleted


def test_scene_without_terms_searches_the_topic(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("deep sea creatures", 3, duration=10)

    result = run(tmp_path, cfg, fake, [([], 4.0)])

    assert result[0].kind == "video"
    assert fake.api_calls()[0].params["query"] == "deep sea creatures"


# --------------------------------------------------------------------------- dedupe & cache
def test_video_ids_are_never_reused_and_searches_are_cached(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    for video_id in (1, 2, 3, 4, 5):
        fake.add_video("city night", video_id, duration=8)

    result = run(tmp_path, cfg, fake, [(["city night"], 10.0), (["City  Night"], 10.0), (["city night"], 5.0)])

    assert [ids_in(m.paths) for m in result] == [[1, 2], [3, 4], [5]]
    all_paths = [p for m in result for p in m.paths]
    assert len(all_paths) == len(set(all_paths))
    # One search request for all three scenes (queries are cached case-insensitively).
    assert len(fake.api_calls()) == 1
    downloaded = [c.url.split("/")[3] for c in fake.downloads()]
    assert downloaded == ["1", "2", "3", "4", "5"]


def test_used_ids_exhaust_then_fall_back(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("rain", 1, duration=10)
    fake.add_photo("rain", 50)

    result = run(tmp_path, cfg, fake, [(["rain"], 5.0), (["rain"], 5.0)])

    assert result[0].kind == "video"
    assert result[1].kind == "image"  # video 1 is already used by scene 0


# --------------------------------------------------------------------------- rate limits & retries
def test_429_is_retried_after_retry_after(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_video("desert", 1, duration=10)
    fake.scripted[("video", "desert")] = [
        FakeResponse(429, reason="Too Many Requests", headers={"Retry-After": "3"}, json_data={"error": "slow down"})
    ]

    result = run(tmp_path, cfg, fake, [(["desert"], 5.0)])

    assert result[0].kind == "video"
    assert no_waiting == [3.0]
    assert [c.params["query"] for c in fake.api_calls()] == ["desert", "desert"]


def test_429_without_retry_after_uses_backoff(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_video("desert", 1, duration=10)
    fake.scripted[("video", "desert")] = [FakeResponse(429), FakeResponse(429)]

    result = run(tmp_path, cfg, fake, [(["desert"], 5.0)])

    assert result[0].kind == "video"
    assert len(no_waiting) == 2
    assert 5.0 <= no_waiting[0] <= 5.0 * 1.25 and 10.0 <= no_waiting[1] <= 10.0 * 1.25


def test_long_retry_after_switches_pexels_off(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    fake.add_video("b", 2, duration=10)
    fake.scripted[("video", "a")] = [FakeResponse(429, headers={"Retry-After": "3600"})]

    result = run(tmp_path, cfg, fake, [(["a"], 5.0), (["b"], 5.0)])

    assert [m.kind for m in result] == ["generated", "generated"]
    assert len(fake.calls) == 1  # nothing else was requested after the rate limit
    assert no_waiting == []
    assert any("rate limit" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


def test_persistent_429_switches_pexels_off(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.scripted[("video", "a")] = [FakeResponse(429, headers={"Retry-After": "1"}) for _ in range(4)]

    result = run(tmp_path, cfg, fake, [(["a"], 5.0), (["b"], 5.0)])

    assert [m.kind for m in result] == ["generated", "generated"]
    assert no_waiting == [1.0, 1.0, 1.0]  # 3 retries
    assert len(fake.calls) == 4


def test_rejected_api_key_switches_pexels_off(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("b", 2, duration=10)
    fake.scripted[("video", "a")] = [FakeResponse(401, reason="Unauthorized", json_data={"error": "bad key"})]

    result = run(tmp_path, cfg, fake, [(["a"], 5.0), (["b"], 5.0)])

    assert [m.kind for m in result] == ["generated", "generated"]
    assert len(fake.calls) == 1


def test_server_errors_back_off_then_circuit_breaker(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    for kind in ("video", "photo"):
        for query in ("a", "b", "c"):
            fake.scripted[(kind, query)] = [FakeResponse(503, reason="Service Unavailable") for _ in range(10)]

    result = run(tmp_path, cfg, fake, [(["a"], 5.0), (["b"], 5.0), (["c"], 5.0)])

    assert [m.kind for m in result] == ["generated"] * 3
    # video "a", photo "a", video "b" fail (4 attempts each); then Pexels is switched off.
    assert len(fake.calls) == 12
    assert len(no_waiting) == 9
    first = no_waiting[:3]
    assert 1.0 <= first[0] <= 1.25 and 2.0 <= first[1] <= 2.5 and 4.0 <= first[2] <= 5.0


def test_invalid_json_is_retried(tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]) -> None:
    fake.add_video("snow", 1, duration=10)
    fake.scripted[("video", "snow")] = [FakeResponse(200, body=b"<html>oops</html>")]

    result = run(tmp_path, cfg, fake, [(["snow"], 5.0)])

    assert result[0].kind == "video"
    assert len(no_waiting) == 1


def test_connection_error_on_search_is_retried(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_video("snow", 1, duration=10)
    fake.scripted[("video", "snow")] = [requests.ConnectTimeout("connect timed out")]

    result = run(tmp_path, cfg, fake, [(["snow"], 5.0)])

    assert result[0].kind == "video"
    assert len(no_waiting) == 1


# --------------------------------------------------------------------------- downloads
def test_download_connection_error_is_retried(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_video("river", 1, duration=10)
    fake.scripted[f"{VIDEO_CDN}/1/1920x1080.mp4"] = [requests.ConnectionError("connection reset")]

    result = run(tmp_path, cfg, fake, [(["river"], 5.0)])

    assert ids_in(result[0].paths) == [1]
    assert result[0].paths[0].read_bytes() == b"VIDEO:10"
    assert len(no_waiting) == 1


def test_interrupted_and_incomplete_transfers_are_retried(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_video("river", 1, duration=10)
    url = f"{VIDEO_CDN}/1/1920x1080.mp4"
    body = fake.files[url]
    fake.scripted[url] = [
        FakeResponse(body=body, headers={"Content-Type": "video/mp4"}, break_after=3),
        FakeResponse(body=body[:4], headers={"Content-Type": "video/mp4", "Content-Length": str(len(body))}),
    ]

    result = run(tmp_path, cfg, fake, [(["river"], 5.0)])

    assert result[0].kind == "video"
    assert result[0].paths[0].read_bytes() == body
    assert len(no_waiting) == 2
    assert not list((tmp_path / "media").glob("*.part"))


def test_failed_download_moves_on_to_next_video(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_video("river", 1, duration=10)
    fake.add_video("river", 2, duration=10)
    del fake.files[f"{VIDEO_CDN}/1/1920x1080.mp4"]  # CDN answers 404

    result = run(tmp_path, cfg, fake, [(["river"], 5.0)])

    assert ids_in(result[0].paths) == [2]
    assert no_waiting == []  # 404 is not retried


def test_html_instead_of_video_is_rejected(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("river", 1, duration=10)
    fake.add_video("river", 2, duration=10)
    fake.scripted[f"{VIDEO_CDN}/1/1920x1080.mp4"] = [
        FakeResponse(body=b"<html>login</html>", headers={"Content-Type": "text/html; charset=utf-8"})
    ]

    result = run(tmp_path, cfg, fake, [(["river"], 5.0)])

    assert ids_in(result[0].paths) == [2]


def test_unreadable_video_is_deleted_and_skipped(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("storm", 1, duration=10, body=b"\x00garbage")
    fake.add_video("storm", 2, duration=10)

    result = run(tmp_path, cfg, fake, [(["storm"], 5.0)])

    assert ids_in(result[0].paths) == [2]
    assert not (tmp_path / "media" / "scene_000_00_pexels_1.mp4").exists()


def test_too_short_probed_clip_is_skipped(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("storm", 1, duration=10, probed=0.5)  # Pexels says 10 s, the file is 0.5 s
    fake.add_video("storm", 2, duration=10)

    result = run(tmp_path, cfg, fake, [(["storm"], 5.0)])

    assert ids_in(result[0].paths) == [2]


def test_real_probed_duration_drives_coverage(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("storm", 1, duration=30, probed=3.0)  # much shorter than reported
    fake.add_video("storm", 2, duration=30)

    result = run(tmp_path, cfg, fake, [(["storm"], 6.0)])

    assert ids_in(result[0].paths) == [1, 2]  # 3 s of real footage is not enough on its own


def test_repeated_download_failures_stop_downloads(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    for video_id in range(1, 9):
        fake.add_video("sky", video_id, duration=10)
        del fake.files[f"{VIDEO_CDN}/{video_id}/1920x1080.mp4"]

    result = run(tmp_path, cfg, fake, [(["sky"], 5.0)])

    assert result[0].kind == "generated"
    assert len(fake.downloads()) == media.DOWNLOAD_FAILURE_LIMIT


def test_unexpected_error_in_one_scene_does_not_fail_the_run(
    tmp_path: Path, cfg: Config, fake: FakeStock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.add_video("ok", 1, duration=10)
    original = media._SceneFetcher.fetch

    def flaky(self: Any, plan: Any) -> SceneMedia:
        if plan.index == 0:
            raise KeyError("boom")
        return original(self, plan)

    monkeypatch.setattr(media._SceneFetcher, "fetch", flaky)

    result = run(tmp_path, cfg, fake, [(["x"], 5.0), (["ok"], 5.0)])

    assert [m.kind for m in result] == ["generated", "video"]


# --------------------------------------------------------------------------- validation
def test_scene_index_without_script_scene_raises(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    script, narration = make_inputs(tmp_path, [(["a"], 5.0)])
    narration.scenes[0].index = 3
    with pytest.raises(ValueError, match="no matching script scene"):
        media.fetch_scene_media(script, narration, "long", cfg, tmp_path, session=fake)  # type: ignore[arg-type]


def test_unknown_format_raises(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    script, narration = make_inputs(tmp_path, [(["a"], 5.0)])
    with pytest.raises(ValueError, match="unknown format"):
        media.fetch_scene_media(script, narration, "medium", cfg, tmp_path, session=fake)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- file choice
FRAME_LONG = media._Frame(1920, 1080, "landscape")
FRAME_SHORT = media._Frame(1080, 1920, "portrait")


def vfile(w: int | None, h: int | None, *, fps: float | None = 25, file_type: str = "video/mp4") -> dict[str, Any]:
    return {"file_type": file_type, "width": w, "height": h, "fps": fps, "link": f"https://cdn.test/{w}x{h}-{fps}.mp4"}


def test_pick_prefers_smallest_file_that_fills_the_frame() -> None:
    files = [vfile(3840, 2160), vfile(1280, 720), vfile(2560, 1440), vfile(1920, 1080), vfile(640, 360)]
    chosen = media._pick_video_file(files, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (1920, 1080)


def test_pick_skips_above_2160p_and_falls_back_to_least_upscale() -> None:
    files = [vfile(5120, 2880), vfile(1280, 720), vfile(960, 540)]
    chosen = media._pick_video_file(files, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (1280, 720)


def test_pick_allows_4k_when_nothing_smaller_fills_the_frame() -> None:
    files = [vfile(4096, 2160), vfile(3840, 2160)]
    chosen = media._pick_video_file(files, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (3840, 2160)


def test_pick_rejects_tiny_wrong_orientation_and_non_mp4() -> None:
    assert media._pick_video_file([vfile(640, 360)], FRAME_LONG) is None  # would need 3x upscaling
    assert media._pick_video_file([vfile(1080, 1920)], FRAME_LONG) is None  # portrait file, landscape frame
    assert media._pick_video_file([vfile(1920, 1080, file_type="video/m3u8")], FRAME_LONG) is None
    assert media._pick_video_file([vfile(None, None)], FRAME_LONG) is None
    assert media._pick_video_file(None, FRAME_LONG) is None
    assert media._pick_video_file([{"file_type": "video/mp4", "width": 1920, "height": 1080}], FRAME_LONG) is None


def test_pick_prefers_normal_frame_rate_on_ties() -> None:
    files = [vfile(1920, 1080, fps=59.94), vfile(1920, 1080, fps=29.97)]
    chosen = media._pick_video_file(files, FRAME_LONG)
    assert chosen is not None and chosen.fps == 29.97


def test_pick_portrait_for_shorts() -> None:
    files = [vfile(2160, 3840), vfile(1080, 1920), vfile(1920, 1080)]
    chosen = media._pick_video_file(files, FRAME_SHORT)
    assert chosen is not None and (chosen.width, chosen.height) == (1080, 1920)


def test_videos_shorter_than_four_seconds_are_ignored(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("bees", 1, duration=3)
    fake.add_video("bees", 2, duration=10)

    result = run(tmp_path, cfg, fake, [(["bees"], 5.0)])

    assert ids_in(result[0].paths) == [2]


def test_very_long_videos_are_tried_last(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("bees", 1, duration=300)
    fake.add_video("bees", 2, duration=20)

    result = run(tmp_path, cfg, fake, [(["bees"], 5.0)])

    assert ids_in(result[0].paths) == [2]


# --------------------------------------------------------------------------- Retry-After
def test_retry_after_parsing() -> None:
    parse = media._retry_after_seconds
    assert parse(CaseInsensitiveDict({"retry-after": "5"})) == 5.0
    assert parse(CaseInsensitiveDict({"Retry-After": "-3"})) == 0.0
    assert parse(CaseInsensitiveDict({"Retry-After": "soon"})) is None
    assert parse(CaseInsensitiveDict({"Retry-After": "nan"})) is None
    assert parse(CaseInsensitiveDict({})) is None
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
    seconds = parse(CaseInsensitiveDict({"Retry-After": future}))
    assert seconds is not None and 25.0 <= seconds <= 30.0


# --------------------------------------------------------------------------- credits
def test_credits_text_dedupes_and_skips_generated() -> None:
    items = [
        SceneMedia(index=0, paths=[Path("a.mp4")], kind="video", credit="Video by Alice on Pexels; Video by Bob on Pexels"),
        SceneMedia(index=1, paths=[], kind="generated"),
        SceneMedia(index=2, paths=[Path("c.mp4")], kind="video", credit="Video by Bob on Pexels"),
        SceneMedia(index=3, paths=[Path("d.jpg")], kind="image", credit="Photo by Cleo on Pexels"),
    ]
    assert media.credits_text(items) == (
        "Stock footage: Pexels (https://www.pexels.com)\n"
        "Video by Alice on Pexels\nVideo by Bob on Pexels\nPhoto by Cleo on Pexels"
    )


def test_credits_text_empty_without_credits() -> None:
    assert media.credits_text([SceneMedia(index=0, paths=[], kind="generated")]) == ""
    assert media.credits_text([]) == ""


def test_credits_text_is_limited() -> None:
    items = [
        SceneMedia(index=i, paths=[Path(f"{i}.mp4")], kind="video", credit=f"Video by Creator Number {i:03d} on Pexels")
        for i in range(200)
    ]
    text = media.credits_text(items)
    assert len(text) <= media.CREDITS_MAX_CHARS
    lines = text.split("\n")
    assert lines[0] == media.CREDITS_HEADER
    assert lines[-1].startswith("...and ") and lines[-1].endswith(" more on Pexels")
    listed = len(lines) - 2
    assert int(lines[-1].split()[1]) == 200 - listed
    for limit in range(100, 400, 7):
        assert len(media.credits_text(items, max_chars=limit)) <= limit
    with pytest.raises(ValueError):
        media.credits_text(items, max_chars=50)


def test_credit_names_are_sanitized(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    fake.add_video("moon", 1, duration=10, user="  <b>Evil</b>;\nName  ")
    fake.add_video("moon", 2, duration=10, user="")

    result = run(tmp_path, cfg, fake, [(["moon"], 10.0)])

    assert result[0].credit == (
        "Video by bEvil/b, Name on Pexels: https://www.pexels.com/video/1/; "
        "Video from Pexels: https://www.pexels.com/video/2/"
    )
    text = media.credits_text(result)
    assert "<" not in text and ">" not in text
    assert text.split("\n") == [
        "Stock footage: Pexels (https://www.pexels.com)",
        "Video by bEvil/b, Name on Pexels: https://www.pexels.com/video/1/",
        "Video from Pexels: https://www.pexels.com/video/2/",
    ]


@pytest.mark.parametrize(
    "url",
    [
        None, 42, "", "http://www.pexels.com/video/1/", "https://evil.example/video/1/",
        "https://www.pexels.com.evil.example/video/1/", "javascript:alert(1)",
        "https://www.pexels.com/video/a;b/", "https://www.pexels.com/video/<b>/",
        "https://www.pexels.com/video/a b/", "https://www.pexels.com/" + "x" * 300,
    ],
)
def test_credit_page_urls_are_validated(tmp_path: Path, cfg: Config, fake: FakeStock, url: Any) -> None:
    item = fake.add_video("moon", 1, duration=10, user="Ann")
    item["url"] = url
    result = run(tmp_path, cfg, fake, [(["moon"], 6.0)])
    assert result[0].credit == "Video by Ann on Pexels"


def test_credit_page_url_with_slug_is_kept(tmp_path: Path, cfg: Config, fake: FakeStock) -> None:
    item = fake.add_photo("moon", 5, photographer="Ann")
    item["url"] = "https://www.pexels.com/photo/full-moon-over-the-sea-1234567/"
    result = run(tmp_path, cfg, fake, [(["moon"], 5.0)])
    assert result[0].kind == "image"
    assert result[0].credit == "Photo by Ann on Pexels: https://www.pexels.com/photo/full-moon-over-the-sea-1234567/"
    assert media.credits_text(result).split("\n")[1] == result[0].credit


def test_photo_with_exif_rotation_is_made_upright(tmp_path: Path) -> None:
    src = tmp_path / "rotated.download"
    image = Image.new("RGB", (1200, 800), (10, 20, 30))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 degrees clockwise to display
    image.save(src, format="JPEG", exif=exif.tobytes())
    dest = tmp_path / "upright.jpg"

    size = media._normalize_image(src, dest, "portrait")

    assert size == (800, 1200)
    with Image.open(dest) as out:
        assert out.size == (800, 1200) and out.format == "JPEG"
    with pytest.raises(ValueError, match="does not fit"):
        media._normalize_image(src, tmp_path / "x.jpg", "landscape")


# =========================================================================== Pixabay
def no_key_anywhere(caplog: pytest.LogCaptureFixture, *secrets: str) -> None:
    """No captured log record (message, traceback or stack) contains any of ``secrets``."""
    for record in caplog.records:
        texts = [record.getMessage(), record.exc_text or "", record.stack_info or ""]
        if record.exc_info:
            texts.append(logging.Formatter().formatException(record.exc_info))
        for text in texts:
            for secret in secrets:
                assert secret not in text, f"secret leaked in log record {record.name}: {text!r}"


def test_pixabay_long_video_happy_path(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_video("ocean waves", 101, duration=12, user="Alice")
    fake.add_pixabay_video("ocean waves", 102, duration=9, user="Bob", large=False)

    result = run(tmp_path, pix_cfg, fake, [(["ocean waves"], 10.0)])

    assert result[0].kind == "video"
    assert ids_in(result[0].paths) == [101, 102]
    assert result[0].paths[0].name == "scene_000_00_pixabay_101.mp4"
    assert result[0].credit == (
        "Video by Alice on Pixabay: https://pixabay.com/videos/clip-101/; "
        "Video by Bob on Pixabay: https://pixabay.com/videos/clip-102/"
    )
    # medium (1920x1080) fills the frame exactly: neither the 4K file nor a smaller one.
    assert [c.url for c in fake.downloads()] == [f"{PIXABAY_CDN}/video/101_medium.mp4", f"{PIXABAY_CDN}/video/102_medium.mp4"]
    search = fake.api_calls()
    assert len(search) == 1 and search[0].url == "https://pixabay.com/api/videos/"
    assert search[0].params == {"key": PIXABAY_KEY, "q": "ocean waves", "video_type": "all", "safesearch": "true", "per_page": 20}
    assert "Authorization" not in search[0].headers
    assert search[0].timeout == (10.0, 60.0)
    for download in fake.downloads():
        assert download.params == {} and download.stream is True  # the key never goes to the CDN
        assert PIXABAY_KEY not in download.url
    assert media.credits_text(result).split("\n") == [
        "Stock footage: Pixabay (https://pixabay.com)",
        "Video by Alice on Pixabay: https://pixabay.com/videos/clip-101/",
        "Video by Bob on Pixabay: https://pixabay.com/videos/clip-102/",
    ]


def test_pixabay_short_prefers_portrait_but_accepts_landscape(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_video("city", 1, duration=20)                  # landscape with 4K
    fake.add_pixabay_video("city", 2, duration=20, portrait=True)   # the only portrait clip
    fake.add_pixabay_video("city", 3, duration=20, large=False)     # landscape, Full HD at most
    fake.add_pixabay_video("city", 4, duration=20, old=True)        # landscape, 720p: too small for Shorts

    result = run(tmp_path, pix_cfg, fake, [(["city"], 15.0)], fmt="short")

    # 3 clips of at most 6 s for 15 s; the portrait clip first, then Pixabay's order.
    assert ids_in(result[0].paths) == [2, 1, 3]
    assert [c.url for c in fake.downloads()] == [
        f"{PIXABAY_CDN}/video/2_medium.mp4",  # 1080x1920 fills the portrait frame exactly
        f"{PIXABAY_CDN}/video/1_large.mp4",   # 3840x2160: its centre crop still fills 1080x1920
        f"{PIXABAY_CDN}/video/3_medium.mp4",  # 1920x1080: cropped and enlarged 1.78x
    ]
    assert "orientation" not in fake.api_calls()[0].params  # Pixabay videos have no such filter


def test_pixabay_old_720p_video_is_fine_for_long_videos(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_video("old film", 9, duration=10, old=True)

    result = run(tmp_path, pix_cfg, fake, [(["old film"], 5.0)])

    assert ids_in(result[0].paths) == [9]
    assert [c.url for c in fake.downloads()] == [f"{PIXABAY_CDN}/video/9_medium.mp4"]  # 1280x720: 1.5x


FRAME_SQUARE = media._Frame(1080, 1080, "square")


def rendition(w: int, h: int, *, url: str | None = None, size: Any = 1000) -> dict[str, Any]:
    return {"url": url if url is not None else f"https://cdn.test/{w}x{h}.mp4", "width": w, "height": h,
            "size": size, "thumbnail": ""}


def test_pick_pixabay_video_skips_missing_and_oversized_renditions() -> None:
    pick = media._pick_pixabay_video
    empty_4k = {"url": "", "width": 0, "height": 0, "size": 0, "thumbnail": ""}
    chosen = pick({"large": empty_4k, "medium": rendition(1920, 1080), "small": rendition(1280, 720)}, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (1920, 1080)
    # Only a 4K file fills the frame without upscaling... but it is listed with size 0: missing.
    chosen = pick({"large": rendition(3840, 2160, size=0), "medium": rendition(1280, 720)}, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (1280, 720)
    too_big = media.MAX_DOWNLOAD_BYTES + 1
    chosen = pick({"large": rendition(3840, 2160, size=too_big), "medium": rendition(1920, 1080)}, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (1920, 1080)
    # Above 2160p is never used; an unknown size is accepted.
    chosen = pick({"large": rendition(5120, 2880), "medium": rendition(2560, 1440, size=None)}, FRAME_LONG)
    assert chosen is not None and (chosen.width, chosen.height) == (2560, 1440)
    # Only the 4K rendition exists: used when nothing smaller fills the frame.
    chosen = pick({"large": rendition(3840, 2160), "medium": rendition(1280, 720, url="")}, FRAME_LONG)
    assert chosen is not None and chosen.width == 3840
    assert pick({"large": empty_4k, "medium": rendition(960, 540)}, FRAME_LONG) is None  # 2x upscaling
    assert pick({"medium": rendition(1080, 1920)}, FRAME_LONG) is None  # portrait clip, landscape frame
    assert pick({"medium": rendition(1920, 1080)}, FRAME_SHORT) is not None  # landscape clip, Shorts: cropped
    assert pick({"medium": rendition(1280, 720)}, FRAME_SHORT) is None  # 2.67x after cropping
    assert pick({"medium": rendition(1080, 1080)}, FRAME_SQUARE) is not None
    assert pick({"medium": rendition(1920, 1080, size=True)}, FRAME_LONG) is not None  # a bool is no size: ignored
    broken_inputs: list[Any] = [
        None, [], "x", {"medium": None}, {"medium": {"url": None}}, {"medium": rendition(0, 0)},
        {"medium": {"url": "ftp://x", "width": 1920, "height": 1080}},
        {"medium": {"url": "https://x/y.mp4", "width": "1920", "height": 1080}},
    ]
    for broken in broken_inputs:
        assert pick(broken, FRAME_LONG) is None, broken


def test_pixabay_hits_with_missing_fields_are_skipped(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    good = fake.add_pixabay_video("bees", 5, duration=10, user="")
    good["pageURL"] = None
    hits: list[Any] = [
        None, "x", {}, {"id": None, "duration": 10, "videos": good["videos"]},
        {"id": 1, "duration": None, "videos": good["videos"]},
        {"id": 2, "duration": 3, "videos": good["videos"]},          # shorter than 4 s
        {"id": 3, "duration": "10", "videos": good["videos"]},       # not a number
        {"id": 4, "duration": 10, "videos": None},
        {"id": 6, "duration": 10},
        good,
    ]
    fake.pixabay_videos["bees"] = hits

    result = run(tmp_path, pix_cfg, fake, [(["bees"], 5.0)])

    assert ids_in(result[0].paths) == [5]
    assert result[0].credit == "Video from Pixabay"  # no user name, no valid page URL


def test_pixabay_response_without_hits_is_a_miss(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    fake.scripted[("pixabay-video", "moon")] = [FakeResponse(json_data={"total": 0})]
    fake.scripted[("pixabay-photo", "moon")] = [FakeResponse(json_data={"hits": None})]

    result = run(tmp_path, pix_cfg, fake, [(["moon"], 5.0)])

    assert result[0].kind == "generated"
    assert any("no 'hits' list" in r.getMessage() for r in caplog.records)


def test_pixabay_photo_fallback(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_photo("ruins", 31, user="Ann")
    fake.add_pixabay_photo("ruins", 32, user="Ben")

    result = run(tmp_path, pix_cfg, fake, [(["ruins"], 10.0)])

    assert result[0].kind == "image"
    assert [p.name for p in result[0].paths] == ["scene_000_00_pixabay_photo_31.jpg", "scene_000_01_pixabay_photo_32.jpg"]
    assert result[0].credit == (
        "Photo by Ann on Pixabay: https://pixabay.com/photos/photo-31/; "
        "Photo by Ben on Pixabay: https://pixabay.com/photos/photo-32/"
    )
    with Image.open(result[0].paths[0]) as image:
        assert image.format == "JPEG" and image.size == (1280, 853)
    photo_call = next(c for c in fake.api_calls() if c.url == media.PIXABAY_PHOTO_SEARCH_URL)
    assert photo_call.params == {
        "key": PIXABAY_KEY, "q": "ruins", "image_type": "photo", "orientation": "horizontal",
        "safesearch": "true", "per_page": 20,
    }
    assert [c.url for c in fake.downloads()] == [f"{PIXABAY_IMAGE_CDN}/31_1280.jpg", f"{PIXABAY_IMAGE_CDN}/32_1280.jpg"]


def test_pixabay_photos_for_shorts_are_vertical(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_photo("tower", 41, portrait=True)
    wrong = fake.add_pixabay_photo("tower", 42)  # landscape, despite the filter: skipped

    result = run(tmp_path, pix_cfg, fake, [(["tower"], 10.0)], fmt="short")

    assert wrong["imageWidth"] > wrong["imageHeight"]
    assert result[0].kind == "image" and len(result[0].paths) == 1
    photo_call = next(c for c in fake.api_calls() if c.url == media.PIXABAY_PHOTO_SEARCH_URL)
    assert photo_call.params["orientation"] == "vertical"


@pytest.mark.parametrize(
    "url",
    [None, 7, "", "https://www.pexels.com/video/1/", "http://pixabay.com/videos/x-1/", "https://pixabay.com.evil.test/x/",
     "https://pixabay.com/videos/a b/", "https://pixabay.com/" + "x" * 300, "javascript:alert(1)"],
)
def test_pixabay_page_urls_are_validated(tmp_path: Path, pix_cfg: Config, fake: FakeStock, url: Any) -> None:
    item = fake.add_pixabay_video("moon", 1, duration=10, user="Ann")
    item["pageURL"] = url
    result = run(tmp_path, pix_cfg, fake, [(["moon"], 5.0)])
    assert result[0].credit == "Video by Ann on Pixabay"


# --------------------------------------------------------------------------- invalid key, secrets
def test_invalid_pixabay_key_falls_through_to_pexels_and_is_never_logged(
    tmp_path: Path, both_cfg: Config, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    wrong_key = "0000000-wrong-pixabay-key-77"
    both_cfg.secrets.pixabay_api_key = wrong_key
    fake.add_pixabay_video("sea", 1, duration=10)
    fake.add_video("sea", 2, duration=10, user="Pat")
    fake.add_video("sky", 3, duration=10, user="Pat")

    result = run(tmp_path, both_cfg, fake, [(["sea"], 5.0), (["sky"], 5.0)])

    assert [ids_in(m.paths) for m in result] == [[2], [3]]
    assert all("on Pexels" in (m.credit or "") for m in result)
    pixabay_calls = [c for c in fake.api_calls() if c.url.startswith("https://pixabay.com/")]
    assert len(pixabay_calls) == 1  # rejected once, then Pixabay is switched off for the run
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("Pixabay refused the API key" in m and "PIXABAY_API_KEY" in m and "Invalid or missing API key" in m
               for m in errors), errors
    no_key_anywhere(caplog, wrong_key, PIXABAY_KEY, API_KEY)


def test_pixabay_400_without_key_message_is_an_ordinary_failure(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock
) -> None:
    fake.add_pixabay_video("b", 2, duration=10)
    fake.scripted[("pixabay-video", "a")] = [
        FakeResponse(400, reason="Bad Request", body=b'[ERROR 400] "page" is out of valid range.')
    ]

    result = run(tmp_path, pix_cfg, fake, [(["a"], 5.0), (["b"], 5.0)])

    assert [m.kind for m in result] == ["generated", "video"]  # Pixabay stays on


def test_urls_in_errors_and_urllib3_logs_are_redacted(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # The CLI sets urllib3's loggers to WARNING unless -v is given; this is the -v case.
    caplog.set_level(logging.DEBUG, logger="urllib3")
    caplog.set_level(logging.DEBUG, logger="urllib3.connectionpool")
    leak = f"/api/videos/?key={PIXABAY_KEY}&q=storm"
    fake.scripted[("pixabay-video", "storm")] = [
        requests.ConnectionError(
            f"HTTPSConnectionPool(host='pixabay.com', port=443): Max retries exceeded with url: {leak} "
            "(Caused by NewConnectionError('Failed to establish a new connection'))"
        )
        for _ in range(4)
    ]
    fake.scripted[("pixabay-photo", "storm")] = [
        requests.exceptions.InvalidURL(f"Invalid URL 'https://pixabay.com/api/?q=storm&key={PIXABAY_KEY}'")
    ]

    result = run(tmp_path, pix_cfg, fake, [(["storm"], 5.0)])

    assert result[0].kind == "generated"
    messages = [r.getMessage() for r in caplog.records]
    assert any("key=[REDACTED]&q=storm" in m for m in messages), messages
    # urllib3 logs every request URL at DEBUG level (``-v``): the key is removed there too.
    logging.getLogger("urllib3.connectionpool").debug(
        '%s://%s:%s "%s %s %s" %s %s', "https", "pixabay.com", 443, "GET", leak, "HTTP/1.1", 200, 1234
    )
    try:
        raise requests.ConnectionError(f"connection to {leak} failed")
    except requests.ConnectionError:
        media.logger.exception("unexpected failure")
    media.logger.warning("the key itself: %s", PIXABAY_KEY)
    assert caplog.records[-3].getMessage().endswith('"GET /api/videos/?key=[REDACTED]&q=storm HTTP/1.1" 200 1234')
    assert "[REDACTED]" in (caplog.records[-2].exc_text or "")
    assert caplog.records[-1].getMessage() == "the key itself: [REDACTED]"
    no_key_anywhere(caplog, PIXABAY_KEY)
    # Every urllib3 logger that can print a request URL has the filter (a logger's filters
    # do not apply to the records of its child loggers).
    for name in ("urllib3", "urllib3.connectionpool", "urllib3.poolmanager", "urllib3.util.retry",
                 "urllib3.response", "urllib3.connection", "ytauto.media"):
        assert media._REDACTOR in logging.getLogger(name).filters, name


def test_pixabay_error_body_echoing_the_key_is_redacted(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.add_pixabay_video("b", 2, duration=10)
    fake.scripted[("pixabay-video", "a")] = [
        FakeResponse(500, reason="Internal Server Error",
                     body=f"error for https://pixabay.com/api/videos/?key={PIXABAY_KEY}&q=a".encode())
        for _ in range(4)
    ]
    fake.scripted[("pixabay-photo", "a")] = [
        FakeResponse(400, reason="Bad Request", body=f"[ERROR 400] bad request {PIXABAY_KEY}".encode())
    ]

    result = run(tmp_path, pix_cfg, fake, [(["a"], 5.0), (["b"], 5.0)])

    assert [m.kind for m in result] == ["generated", "video"]
    assert any("[ERROR 400] bad request [REDACTED]" in r.getMessage() for r in caplog.records)
    no_key_anywhere(caplog, PIXABAY_KEY)


def test_redactor_handles_query_strings_and_encoded_keys() -> None:
    redactor = media._SecretRedactor()
    redactor.add("abc def+ghi/jkl")
    assert redactor.redact("GET /api/?key=abc123&q=x") == "GET /api/?key=[REDACTED]&q=x"
    assert redactor.redact("https://pixabay.com/api/?q=x&KEY=abc123 end") == "https://pixabay.com/api/?q=x&KEY=[REDACTED] end"
    assert redactor.redact("value abc def+ghi/jkl and abc+def%2Bghi%2Fjkl") == "value [REDACTED] and [REDACTED]"
    assert redactor.redact("monkey=1 hotkey=2 ?api_key=3") == "monkey=1 hotkey=2 ?api_key=3"
    short = media._SecretRedactor()
    short.add("x")  # too short to replace verbatim
    assert short.redact("x marks the spot") == "x marks the spot"


# --------------------------------------------------------------------------- rate limits
def test_pixabay_429_waits_for_the_rate_limit_reset(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_pixabay_video("desert", 1, duration=10)
    fake.scripted[("pixabay-video", "desert")] = [
        FakeResponse(429, reason="Too Many Requests", body=b"[ERROR 429] Too many requests",
                     headers={"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "7"}),
    ]

    result = run(tmp_path, pix_cfg, fake, [(["desert"], 5.0)])

    assert result[0].kind == "video"
    assert no_waiting == [7.0]
    assert [c.params["q"] for c in fake.api_calls()] == ["desert", "desert"]


def test_pixabay_429_reset_is_capped(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    fake.add_pixabay_video("desert", 1, duration=10)
    fake.scripted[("pixabay-video", "desert")] = [
        FakeResponse(429, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "900"}),
        FakeResponse(429, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "0"}),
    ]

    result = run(tmp_path, pix_cfg, fake, [(["desert"], 5.0)])

    assert result[0].kind == "video"
    assert no_waiting == [media.RATE_LIMIT_WAIT_CAP_SECONDS, 1.0]


def test_pixabay_exhausted_window_delays_the_next_request(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, no_waiting: list[float], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="ytauto.media")
    monkeypatch.setattr(media, "_monotonic", lambda: 1000.0)
    fake.add_pixabay_video("a", 1, duration=10)
    fake.add_pixabay_video("b", 2, duration=10)
    fake.add_pixabay_video("c", 3, duration=10)
    fake.pixabay_headers["a"] = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "12"}
    fake.pixabay_headers["b"] = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "3600"}

    result = run(tmp_path, pix_cfg, fake, [(["a"], 5.0), (["b"], 5.0), (["c"], 5.0)])

    assert [ids_in(m.paths) for m in result] == [[1], [2], [3]]
    # Downloads go to the CDN and never wait; the next search waits for the window (capped).
    assert no_waiting == [12.0, media.RATE_LIMIT_WAIT_CAP_SECONDS]
    assert any("Pixabay rate limit reached; waiting 12s" in r.getMessage() for r in caplog.records)


def test_pexels_rate_limit_headers_are_not_pixabay_windows(
    tmp_path: Path, cfg: Config, fake: FakeStock, no_waiting: list[float]
) -> None:
    # Pexels' X-Ratelimit-Reset is the UNIX time of its monthly reset: never a wait in seconds.
    fake.add_video("a", 1, duration=10)
    fake.add_video("b", 2, duration=10)
    fake.scripted[("video", "a")] = [FakeResponse(json_data={"videos": fake.videos["a"]},
                                                  headers={"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "1767225600"})]

    result = run(tmp_path, cfg, fake, [(["a"], 5.0), (["b"], 5.0)])

    assert [m.kind for m in result] == ["video", "video"]
    assert no_waiting == []


# --------------------------------------------------------------------------- response cache
def cache_files(config: Config) -> list[Path]:
    return sorted(Path(config.media.cache_dir).glob("*.json"))


def test_cached_search_avoids_a_second_request(tmp_path: Path, pix_cfg: Config) -> None:
    first = FakeStock()
    first.add_pixabay_video("forest", 5, duration=10)
    run(tmp_path / "run1", pix_cfg, first, [(["forest"], 5.0)])
    assert len(first.api_calls()) == 1

    files = cache_files(pix_cfg)
    assert len(files) == 1 and len(files[0].stem) == 64
    stored = json.loads(files[0].read_text(encoding="utf-8"))
    assert set(stored) == {"fetched_at", "body"} and stored["body"]["hits"][0]["id"] == 5
    assert PIXABAY_KEY not in files[0].read_text(encoding="utf-8")

    second = FakeStock()  # serves no search results: everything must come from the cache
    second.files.update(first.files)
    result = run(tmp_path / "run2", pix_cfg, second, [(["Forest"], 5.0)])

    assert ids_in(result[0].paths) == [5]
    assert second.api_calls() == []
    assert [c.url for c in second.downloads()] == [f"{PIXABAY_CDN}/video/5_medium.mp4"]


def test_expired_cache_entry_is_fetched_again(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.add_pixabay_video("forest", 5, duration=10)
    run(tmp_path / "run1", pix_cfg, fake, [(["forest"], 5.0)])
    before = json.loads(cache_files(pix_cfg)[0].read_text(encoding="utf-8"))["fetched_at"]

    later = before + 24 * 3600 + 1
    monkeypatch.setattr(media, "_wall_clock", lambda: later)
    run(tmp_path / "run2", pix_cfg, fake, [(["forest"], 5.0)])

    assert len(fake.api_calls()) == 2
    files = cache_files(pix_cfg)
    assert len(files) == 1 and json.loads(files[0].read_text(encoding="utf-8"))["fetched_at"] == later


def test_cached_pixabay_photo_searches_expire_before_their_links(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.add_pixabay_photo("ruins", 31)
    run(tmp_path / "run1", pix_cfg, fake, [(["ruins"], 5.0)])  # caches a video and a photo search
    assert [c.url for c in fake.api_calls()] == [media.PIXABAY_VIDEO_SEARCH_URL, media.PIXABAY_PHOTO_SEARCH_URL]
    fetched_at = json.loads(cache_files(pix_cfg)[0].read_text(encoding="utf-8"))["fetched_at"]

    # 23.5 hours later: the video search is still within the 24-hour cache, but the photo
    # links may expire any moment, so the photo search is made again.
    monkeypatch.setattr(media, "_wall_clock", lambda: fetched_at + 23.5 * 3600)
    result = run(tmp_path / "run2", pix_cfg, fake, [(["ruins"], 5.0)])

    assert result[0].kind == "image"
    assert [c.url for c in fake.api_calls()][2:] == [media.PIXABAY_PHOTO_SEARCH_URL]
    assert media.PIXABAY_PHOTO_LINK_LIFETIME_SECONDS == 23 * 3600


def test_corrupt_and_foreign_cache_files(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_video("forest", 5, duration=10)
    run(tmp_path / "run1", pix_cfg, fake, [(["forest"], 5.0)])
    (entry,) = cache_files(pix_cfg)
    cache_dir = Path(pix_cfg.media.cache_dir)
    for broken in ('{"fetched_at": "yesterday", "body": {}}', "{not json", '{"fetched_at": 1e999, "body": {}}'):
        entry.write_text(broken, encoding="utf-8")
        (cache_dir / "notes.txt").write_text("mine", encoding="utf-8")
        (cache_dir / ("ab" * 32 + ".txt")).write_text("mine too", encoding="utf-8")

        run(tmp_path / "again", pix_cfg, fake, [(["forest"], 5.0)])

        assert json.loads(entry.read_text(encoding="utf-8"))["body"]["hits"][0]["id"] == 5  # rewritten
        assert (cache_dir / "notes.txt").read_text(encoding="utf-8") == "mine"  # not ours: never deleted
        assert (cache_dir / ("ab" * 32 + ".txt")).exists()
    assert len(fake.api_calls()) == 4
    assert not list(cache_dir.glob(".*.tmp"))


def test_stale_temporary_cache_files_are_removed(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = Path(pix_cfg.media.cache_dir)
    cache_dir.mkdir(parents=True)
    leftover = cache_dir / ".0123456789abcdef-x1y2z3.tmp"
    leftover.write_text("{", encoding="utf-8")
    fresh = cache_dir / ".fedcba9876543210-a1b2c3.tmp"
    fresh.write_text("{", encoding="utf-8")
    os.utime(leftover, (leftover.stat().st_mtime - 7200, leftover.stat().st_mtime - 7200))

    run(tmp_path, pix_cfg, fake, [(["nothing"], 5.0)])

    assert not leftover.exists() and fresh.exists()


def test_cache_key_ignores_the_api_key_and_letter_case() -> None:
    key = media._ResponseCache.key
    url = media.PIXABAY_VIDEO_SEARCH_URL
    assert key("pixabay", url, {"key": "A", "q": "Ocean", "per_page": 20}) == key("pixabay", url, {"q": "ocean", "per_page": 20, "key": "B"})
    assert key("pixabay", url, {"q": "ocean"}) != key("pixabay", url, {"q": "sea"})
    assert key("pixabay", url, {"q": "ocean"}) != key("pexels", url, {"q": "ocean"})
    assert key("pixabay", url, {"q": "ocean"}) != key("pixabay", media.PIXABAY_PHOTO_SEARCH_URL, {"q": "ocean"})


def test_cache_can_be_switched_off(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    pix_cfg.media.cache_ttl_hours = 0
    fake.add_pixabay_video("forest", 5, duration=10)
    run(tmp_path / "run1", pix_cfg, fake, [(["forest"], 5.0)])
    run(tmp_path / "run2", pix_cfg, fake, [(["forest"], 5.0)])
    assert len(fake.api_calls()) == 2
    assert not Path(pix_cfg.media.cache_dir).exists()


def test_unusable_cache_directory_does_not_stop_the_run(
    tmp_path: Path, pix_cfg: Config, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("not a directory", encoding="utf-8")
    pix_cfg.media.cache_dir = blocker
    fake.add_pixabay_video("forest", 5, duration=10)
    fake.add_pixabay_video("lake", 6, duration=10)

    result = run(tmp_path, pix_cfg, fake, [(["forest"], 5.0), (["lake"], 5.0)])

    assert [m.kind for m in result] == ["video", "video"]
    warnings = [r.getMessage() for r in caplog.records if "Cannot write the stock search cache" in r.getMessage()]
    assert len(warnings) == 1  # said once, then the run continues without saving


def test_cached_results_still_work_when_the_provider_is_switched_off(tmp_path: Path, pix_cfg: Config) -> None:
    good = FakeStock()
    good.add_pixabay_video("forest", 5, duration=10)
    run(tmp_path / "run1", pix_cfg, good, [(["forest"], 5.0)])

    broken = FakeStock(pixabay_valid_key="another-key-entirely")
    broken.files.update(good.files)
    broken.add_pixabay_video("lake", 6, duration=10)
    result = run(tmp_path / "run2", pix_cfg, broken, [(["lake"], 5.0), (["forest"], 5.0)])

    assert [m.kind for m in result] == ["generated", "video"]  # "forest" comes from the cache


# --------------------------------------------------------------------------- provider order
def test_provider_order_videos_then_photos(tmp_path: Path, both_cfg: Config, fake: FakeStock) -> None:
    fake.add_pixabay_video("waves", 1, duration=5, user="Pia")  # 5 s: not enough for a 10 s scene
    fake.add_video("waves", 1, duration=10, user="Pat")         # same id, other provider: not a duplicate

    result = run(tmp_path, both_cfg, fake, [(["waves"], 10.0)])

    assert [p.name for p in result[0].paths] == ["scene_000_00_pixabay_1.mp4", "scene_000_01_pexels_1.mp4"]
    assert [c.url for c in fake.api_calls()] == [media.PIXABAY_VIDEO_SEARCH_URL, media.PEXELS_VIDEO_SEARCH_URL]
    assert media.credits_text(result).split("\n") == [
        "Stock footage: Pixabay (https://pixabay.com), Pexels (https://www.pexels.com)",
        "Video by Pia on Pixabay: https://pixabay.com/videos/clip-1/",
        "Video by Pat on Pexels: https://www.pexels.com/video/1/",
    ]


def test_every_term_of_the_first_provider_before_the_next(tmp_path: Path, both_cfg: Config, fake: FakeStock) -> None:
    fake.add_video("one", 10, duration=10)
    fake.add_pixabay_video("two", 20, duration=10)

    result = run(tmp_path, both_cfg, fake, [(["one", "two"], 5.0)])

    assert [p.name for p in result[0].paths] == ["scene_000_00_pixabay_20.mp4"]
    assert [(c.url, c.params.get("q")) for c in fake.api_calls()] == [
        (media.PIXABAY_VIDEO_SEARCH_URL, "one"), (media.PIXABAY_VIDEO_SEARCH_URL, "two"),
    ]


def test_photos_are_tried_per_provider_after_all_videos(tmp_path: Path, both_cfg: Config, fake: FakeStock) -> None:
    fake.add_photo("ruins", 11, photographer="Pexie")
    fake.add_pixabay_photo("ruins", 12, user="Pixie")

    result = run(tmp_path, both_cfg, fake, [(["ruins"], 5.0)])

    assert result[0].kind == "image" and result[0].credit is not None and "on Pixabay" in result[0].credit
    assert [c.url for c in fake.api_calls()] == [
        media.PIXABAY_VIDEO_SEARCH_URL, media.PEXELS_VIDEO_SEARCH_URL, media.PIXABAY_PHOTO_SEARCH_URL,
    ]


def test_configured_order_is_respected(tmp_path: Path, both_cfg: Config, fake: FakeStock) -> None:
    both_cfg.media.providers = ["pexels", "pixabay"]
    fake.add_video("waves", 1, duration=10)
    fake.add_pixabay_video("waves", 2, duration=10)

    result = run(tmp_path, both_cfg, fake, [(["waves"], 5.0)])

    assert [p.name for p in result[0].paths] == ["scene_000_00_pexels_1.mp4"]
    assert [c.url for c in fake.api_calls()] == [media.PEXELS_VIDEO_SEARCH_URL]


def test_provider_left_out_of_the_list_is_not_used(tmp_path: Path, both_cfg: Config, fake: FakeStock) -> None:
    both_cfg.media.providers = ["pexels"]
    fake.add_pixabay_video("waves", 2, duration=10)

    result = run(tmp_path, both_cfg, fake, [(["waves"], 5.0)])

    assert result[0].kind == "generated"
    assert all(c.url.startswith("https://api.pexels.com/") for c in fake.api_calls())


def test_pexels_only_still_works_and_skips_pixabay_quietly(
    tmp_path: Path, cfg: Config, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="ytauto.media")
    fake.add_video("forest", 5, duration=10)

    result = run(tmp_path, cfg, fake, [(["forest"], 5.0)])

    assert result[0].kind == "video" and result[0].credit == "Video by Jane Doe on Pexels: https://www.pexels.com/video/5/"
    assert all(c.url.startswith("https://api.pexels.com/") for c in fake.api_calls())
    skipped = [r for r in caplog.records if "PIXABAY_API_KEY is not set" in r.getMessage()]
    assert len(skipped) == 1 and skipped[0].levelno == logging.INFO


def test_no_key_warning_names_both_secrets(
    tmp_path: Path, fake: FakeStock, caplog: pytest.LogCaptureFixture
) -> None:
    config = Config()
    config.media.cache_dir = tmp_path / "cache"
    result = run(tmp_path, config, fake, [(["a"], 5.0)])
    assert result[0].kind == "generated" and fake.calls == []
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "PIXABAY_API_KEY or PEXELS_API_KEY" in warning.getMessage()
    assert not (tmp_path / "cache").exists()

    caplog.clear()
    config.secrets = Secrets(pixabay_api_key=PIXABAY_KEY)
    config.media.providers = []
    run(tmp_path, config, fake, [(["a"], 5.0)])
    assert fake.calls == []
    assert any("media.providers" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


# --------------------------------------------------------------------------- credits & queries
def test_credits_text_with_two_providers_and_a_summary() -> None:
    items = [
        SceneMedia(index=i, paths=[Path(f"{i}.mp4")], kind="video",
                   credit=f"Video by Creator {i:03d} on {'Pixabay' if i % 2 else 'Pexels'}")
        for i in range(300)
    ]
    text = media.credits_text(items, max_chars=500)
    lines = text.split("\n")
    assert len(text) <= 500
    assert lines[0] == "Stock footage: Pexels (https://www.pexels.com), Pixabay (https://pixabay.com)"
    assert lines[-1].startswith("...and ") and lines[-1].endswith(" more")  # mixed: no single site named
    assert int(lines[-1].split()[1]) == 300 - (len(lines) - 2)
    for limit in range(100, 300, 3):
        assert len(media.credits_text(items, max_chars=limit)) <= limit


def test_credits_text_detects_the_provider_of_each_credit() -> None:
    items = [
        SceneMedia(index=0, paths=[Path("a.jpg")], kind="image", credit="Photo from Pixabay: https://pixabay.com/photos/x-1/"),
        SceneMedia(index=1, paths=[Path("b.mp4")], kind="video", credit="Video by Mon Pexels on Pixabay"),
        SceneMedia(index=2, paths=[Path("c.mp4")], kind="video", credit="Something else entirely"),
    ]
    assert media.credits_text(items[:2]).split("\n")[0] == "Stock footage: Pixabay (https://pixabay.com)"
    assert media.credits_text(items[2:]).split("\n")[0] == media.CREDITS_FALLBACK_HEADER
    assert media.credits_header([]) == media.CREDITS_FALLBACK_HEADER
    assert media.CREDITS_HEADER == "Stock footage: Pexels (https://www.pexels.com)"


def test_pixabay_queries_fit_the_encoded_length_limit(tmp_path: Path, pix_cfg: Config, fake: FakeStock) -> None:
    long_query = " ".join(["çağlayan"] * 11)  # 98 characters, but much longer once URL-encoded
    run(tmp_path, pix_cfg, fake, [([long_query], 5.0)])
    sent = fake.api_calls()[0].params["q"]
    assert len(urllib.parse.quote_plus(sent)) <= 100 and long_query.startswith(sent) and sent
    assert media._fit_encoded_query("a" * 150, 100) == "a" * 100
    assert media._fit_encoded_query("ş" * 60, 100) == "ş" * 16  # 6 encoded characters each
