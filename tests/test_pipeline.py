"""End-to-end tests for ytauto.pipeline, fully offline.

The script writer (``ScriptWriter.write``), the edge-tts service (``edge_tts.Communicate``) and YouTube
(``YouTubeUploader``) are faked. TTS post-processing, captions, rendering and the
thumbnail run for real with ffmpeg at a small resolution. Without a stock footage key
(Pixabay or Pexels) the media stage uses generated backgrounds, as in production. With a
Pixabay key, the real media stage runs against an in-memory Pixabay API and CDN (a fake
``requests.Session``) and downloads real video files.
"""
from __future__ import annotations

import io
import json
import logging
import re
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any, ClassVar

import edge_tts
import pytest
import requests
from PIL import Image
from requests.structures import CaseInsensitiveDict

from ytauto import llm, media, pipeline, render, tts, uploader
from ytauto.config import Config, Secrets
from ytauto.history import History
from ytauto.models import Format, RunResult, Scene, SceneMedia, VideoScript

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)

LEAD, WORD, TAIL = 0.1, 0.25, 0.2  # fake TTS timing: silence before, per word, silence after


# --------------------------------------------------------------------------- fakes
def make_script(fmt: Format = "long", scenes: int = 3, words_per_scene: int = 6, topic: str = "deep sea vents") -> VideoScript:
    narrations = [
        " ".join(["Hydrothermal", "vents", "feed", "strange", "life", "below.", "Truly", "amazing", "creatures."][
            : max(1, words_per_scene)
        ])
        for _ in range(scenes)
    ]
    title = "Life Without Sunlight" + (" #Shorts" if fmt == "short" else "")
    return VideoScript(
        topic=topic,
        title=title,
        description="Deep below the waves, whole ecosystems run on chemistry.\n\nHere is how.",
        tags=["deep sea", "ocean", "science"],
        thumbnail_text="No Sun Needed",
        scenes=[Scene(narration=n, search_terms=["deep sea", "ocean floor"]) for n in narrations],
    )


@pytest.fixture(scope="session")
def mp3_bytes(tmp_path_factory: pytest.TempPathFactory) -> Callable[[float], bytes]:
    """Real MP3 bytes like edge-tts output (24 kHz mono), cached per duration."""
    root = tmp_path_factory.mktemp("fake-tts")
    cache: dict[float, bytes] = {}

    def make(seconds: float) -> bytes:
        key = round(seconds, 2)
        if key not in cache:
            out = root / f"tone_{key:.2f}.mp3"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
                 "-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=24000:duration={key}",
                 "-ac", "1", "-c:a", "libmp3lame", "-b:a", "48k", str(out)],
                check=True, capture_output=True,
            )
            cache[key] = out.read_bytes()
        return cache[key]

    return make


@pytest.fixture
def tts_calls(mp3_bytes: Callable[[float], bytes], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace edge_tts.Communicate with an offline fake; returns the recorded calls."""
    calls: list[dict[str, Any]] = []

    class FakeCommunicate:
        def __init__(
            self, text: str, voice: str = "en-US-EmmaMultilingualNeural", *, rate: str = "+0%",
            boundary: str = "SentenceBoundary", **kwargs: Any,
        ) -> None:
            calls.append({"text": text, "voice": voice, "rate": rate, "boundary": boundary})
            self.words = text.split()

        async def stream(self) -> AsyncIterator[dict[str, Any]]:
            yield {"type": "audio", "data": mp3_bytes(LEAD + len(self.words) * WORD + TAIL)}
            for k, word in enumerate(self.words):
                yield {
                    "type": "WordBoundary",
                    "offset": round((LEAD + k * WORD) * 10_000_000),
                    "duration": round(WORD * 0.8 * 10_000_000),
                    "text": word.strip(".,!?"),
                }

    monkeypatch.setattr(edge_tts, "Communicate", FakeCommunicate)
    return calls


GEMINI_ANSWER = llm.ScriptAnswer(provider="Gemini", model="gemini-4-hydrogen", paid=False)
CLAUDE_ANSWER = llm.ScriptAnswer(provider="Claude", model="claude-opus-5-5", paid=True)


class WriterLog:
    """Replaces ScriptWriter.write; returns the queued scripts in order.

    Each write records one answer in ``ScriptWriter.answers`` (``answers`` in order; Gemini
    by default), as the real writer does.
    """

    def __init__(self, scripts: list[VideoScript], answers: list[llm.ScriptAnswer] | None = None) -> None:
        self.scripts = list(scripts)
        self.answers = list(answers) if answers is not None else [GEMINI_ANSWER] * len(self.scripts)
        self.calls: list[dict[str, Any]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> WriterLog:
        log = self

        def write(self: llm.ScriptWriter, fmt: Format, avoid: Any = (), *, notes: Any = ()) -> VideoScript:
            log.calls.append({"fmt": fmt, "avoid": list(avoid), "notes": list(notes)})
            if not log.scripts:
                raise AssertionError("more scripts requested than expected")
            self.answers.append(log.answers.pop(0))
            return log.scripts.pop(0)

        monkeypatch.setattr(llm.ScriptWriter, "write", write)
        return self


class FakeUploader:
    """Stands in for uploader.YouTubeUploader and records what the pipeline sends."""

    instances: ClassVar[list[FakeUploader]] = []
    fail_upload: Exception | None = None
    fail_check: Exception | None = None

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.events: list[str] = []
        self.uploads: list[dict[str, Any]] = []
        FakeUploader.instances.append(self)

    def check_credentials(self) -> str:
        self.events.append("check")
        if FakeUploader.fail_check is not None:
            raise FakeUploader.fail_check
        return "Test Channel"

    def upload(
        self, video_path: Path, thumbnail_path: Path | None, script: VideoScript, fmt: Format,
        extra_description: str = "",
    ) -> tuple[str, str]:
        self.events.append("upload")
        self.uploads.append(
            {
                "video": Path(video_path), "video_exists": Path(video_path).is_file(),
                "thumbnail": thumbnail_path,
                "thumbnail_exists": thumbnail_path is not None and Path(thumbnail_path).is_file(),
                "script": script, "fmt": fmt, "extra_description": extra_description,
            }
        )
        if FakeUploader.fail_upload is not None:
            raise FakeUploader.fail_upload
        return "vid123", uploader.video_url("vid123", fmt)


@pytest.fixture
def fake_uploader(monkeypatch: pytest.MonkeyPatch) -> type[FakeUploader]:
    FakeUploader.instances = []
    FakeUploader.fail_upload = None
    FakeUploader.fail_check = None
    monkeypatch.setattr(uploader, "YouTubeUploader", FakeUploader)
    return FakeUploader


@pytest.fixture
def no_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    class Forbidden:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("a dry run must not create an uploader")

    monkeypatch.setattr(uploader, "YouTubeUploader", Forbidden)


def with_secrets(cfg: Config, *, youtube: bool, pixabay: str | None = None) -> Config:
    cfg.secrets = Secrets(
        gemini_api_key="AQ.test-gemini-key",
        pixabay_api_key=pixabay,
        yt_client_id="client-id" if youtube else None,
        yt_client_secret="client-secret" if youtube else None,
        yt_refresh_token="refresh-token" if youtube else None,
    )
    return cfg


def seed_history(cfg: Config) -> bytes:
    path = Path(cfg.history_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"run_id": "old", "format": "long", "topic": "old topic", "title": "Old Title",
             "video_id": "old1", "url": "https://youtu.be/old1", "created_at": "2026-01-01T00:00:00+00:00"}
    path.write_text(json.dumps({"version": 1, "entries": [entry]}, indent=2) + "\n", encoding="utf-8")
    return path.read_bytes()


def probe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    data = json.loads(out)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    return {
        "duration": float(data["format"]["duration"]),
        "width": video["width"], "height": video["height"],
        "audio": any(s["codec_type"] == "audio" for s in data["streams"]),
    }


def run_dirs(cfg: Config) -> list[Path]:
    root = Path(cfg.output_dir)
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []


# --------------------------------------------------------------------------- end to end
def test_dry_run_long_end_to_end(cfg: Config, tts_calls: list[dict[str, Any]], no_upload: None,
                                 monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="ytauto")  # as the CLI does; run.log gets these records too
    with_secrets(cfg, youtube=False)  # no stock footage key, no YouTube credentials
    history_before = seed_history(cfg)
    writer = WriterLog([make_script("long")]).install(monkeypatch)

    result = pipeline.run("long", cfg, dry_run=True)

    # The script request avoided the topics in the history.
    assert writer.calls == [{"fmt": "long", "avoid": ["old topic", "Old Title"], "notes": []}]
    assert all(call["rate"] == cfg.tts.rate and call["boundary"] == "WordBoundary" for call in tts_calls)
    assert len(tts_calls) == 3

    workdir = Path(cfg.output_dir) / result.run_id
    assert re.fullmatch(r"\d{8}-\d{6}-long", result.run_id)
    assert result.dry_run is True and result.video_id is None and result.url is None
    assert result.format == "long" and result.topic == "deep sea vents" and result.title == "Life Without Sunlight"
    assert result.script_writer == "Gemini (gemini-4-hydrogen), free" and result.script_paid is False

    # Real video: right size, audio, and as long as the narration (3 scenes + pauses).
    assert result.video_path == workdir / "video.mp4" and result.video_path.is_file()
    info = probe(result.video_path)
    expected = 3 * (LEAD + 6 * WORD + TAIL + cfg.tts.scene_pause)
    assert (info["width"], info["height"]) == (640, 360) and info["audio"]
    assert info["duration"] == pytest.approx(expected, abs=0.15)
    assert result.duration == pytest.approx(info["duration"], abs=0.01)

    assert result.thumbnail_path == workdir / "thumbnail.jpg"
    with Image.open(result.thumbnail_path) as thumb:
        assert thumb.format == "JPEG" and thumb.size == (1280, 720)

    # Saved files: result, script, metadata (what would be sent to YouTube), captions, log.
    assert RunResult.model_validate_json((workdir / "result.json").read_text(encoding="utf-8")) == result
    assert VideoScript.model_validate_json((workdir / "script.json").read_text(encoding="utf-8")) == make_script("long")
    metadata = json.loads((workdir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["snippet"]["title"] == "Life Without Sunlight"
    assert metadata["snippet"]["description"].startswith("Deep below the waves")
    assert uploader.AI_DISCLOSURE in metadata["snippet"]["description"]
    assert "Stock footage" not in metadata["snippet"]["description"]  # generated backgrounds: nothing to credit
    assert metadata["status"]["containsSyntheticMedia"] is True
    assert "Dialogue:" in (workdir / "captions.ass").read_text(encoding="utf-8")
    log_text = (workdir / "run.log").read_text(encoding="utf-8")
    assert "DRY RUN" in log_text and "Stage 'render' done" in log_text

    # Large intermediates are gone; nothing else is left behind.
    assert sorted(p.name for p in workdir.iterdir()) == [
        "captions.ass", "metadata.json", "result.json", "run.log", "script.json", "thumbnail.jpg", "video.mp4",
    ]
    # Dry runs never touch the history.
    assert Path(cfg.history_path).read_bytes() == history_before


PIXABAY_KEY = "48151623-0123456789abcdef01234"
PIXABAY_CDN = "https://cdn.pixabay.com/video/2026/03/14"
LANDSCAPE_IDS = (101, 102, 103)
PORTRAIT_IDS = (201, 202, 203)


def http_response(status: int, body: bytes, content_type: str, headers: Mapping[str, str] | None = None,
                  url: str = "") -> requests.Response:
    """A real ``requests.Response`` with an in-memory body."""
    response = requests.Response()
    response.status_code = status
    response.reason = {200: "OK", 400: "Bad Request", 404: "Not Found"}.get(status, "")
    response.headers = CaseInsensitiveDict({"Content-Type": content_type, "Content-Length": str(len(body)),
                                            **(headers or {})})
    response.raw = io.BytesIO(body)
    response.url = url
    return response


class FakePixabay:
    """Fake ``requests.Session`` serving Pixabay's video search API and its video CDN.

    Like the real API, a search returns landscape and portrait videos together (there is
    no orientation filter for videos) and a missing rendition comes with an empty URL.
    """

    def __init__(self, key: str, files: Mapping[int, bytes]) -> None:
        self.key = key
        self.files = dict(files)  # video id -> the bytes of every rendition of that video
        self.searches: list[dict[str, Any]] = []
        self.downloads: list[str] = []
        self.fail_searches: list[BaseException] = []  # raised by the next searches, in order
        self.closed = 0

    def get(self, url: str, params: Mapping[str, Any] | None = None, **kwargs: Any) -> requests.Response:
        if url == media.PIXABAY_VIDEO_SEARCH_URL:
            query = dict(params or {})
            self.searches.append(query)
            if self.fail_searches:
                raise self.fail_searches.pop(0)
            if query.get("key") != self.key:
                return http_response(400, b"[ERROR 400] Invalid or missing API key", "text/html; charset=utf-8")
            hits = [self._hit(video_id) for video_id in self.files]
            body = json.dumps({"total": len(hits), "totalHits": len(hits), "hits": hits}).encode()
            return http_response(200, body, "application/json",
                                 {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "99",
                                  "X-RateLimit-Reset": "60"}, url)
        if url.startswith(PIXABAY_CDN + "/"):
            assert kwargs.get("stream") is True and not params  # the key is never sent to the CDN
            self.downloads.append(url)
            video_id = int(url.rsplit("/", 1)[1].split("-", 1)[0])
            return http_response(200, self.files[video_id], "video/mp4", url=url)
        raise AssertionError(f"unexpected request: {url}")

    def close(self) -> None:
        self.closed += 1

    def _hit(self, video_id: int) -> dict[str, Any]:
        portrait = video_id in PORTRAIT_IDS
        size = len(self.files[video_id])

        def rendition(name: str, width: int, height: int) -> dict[str, Any]:
            w, h = (height, width) if portrait else (width, height)
            return {"url": f"{PIXABAY_CDN}/{video_id}-{name}.mp4", "width": w, "height": h, "size": size,
                    "thumbnail": f"{PIXABAY_CDN}/{video_id}-{name}.jpg"}

        return {
            "id": video_id, "pageURL": f"https://pixabay.com/videos/clip-{video_id}/", "type": "film",
            "tags": "deep sea, ocean", "duration": 5,
            "videos": {"large": {"url": "", "width": 0, "height": 0, "size": 0, "thumbnail": ""},
                       "medium": rendition("medium", 1280, 720), "small": rendition("small", 960, 540),
                       "tiny": rendition("tiny", 640, 360)},
            "views": 10, "downloads": 5, "likes": 1, "comments": 0, "user_id": 42, "user": "Pix Author",
            "userImageURL": "",
        }


def test_dry_runs_with_pixabay_key_use_real_stock_footage(
    cfg: Config, tts_calls: list[dict[str, Any]], no_upload: None, test_video: Path, test_video_portrait: Path,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path,
) -> None:
    """The production setup: only a Pixabay key. A long video and a Short, end to end."""
    caplog.set_level(logging.DEBUG, logger="ytauto")
    with_secrets(cfg, youtube=False, pixabay=PIXABAY_KEY)
    cfg.media.cache_dir = tmp_path / "stock-cache"
    files = {video_id: test_video.read_bytes() for video_id in LANDSCAPE_IDS}
    files.update({video_id: test_video_portrait.read_bytes() for video_id in PORTRAIT_IDS})
    # Pixabay's own order mixes portrait and landscape videos.
    pixabay = FakePixabay(PIXABAY_KEY, {i: files[i] for i in (201, 101, 202, 102, 203, 103)})
    # The first search fails like a dropped connection; requests puts the whole URL (with the key) in it.
    pixabay.fail_searches.append(requests.ConnectionError(
        f"HTTPSConnectionPool(host='pixabay.com', port=443): Max retries exceeded with url: "
        f"/api/videos/?key={PIXABAY_KEY}&q=deep+sea (Caused by NewConnectionError('Connection refused'))"))
    monkeypatch.setattr(media.requests, "Session", lambda: pixabay)
    sleeps: list[float] = []
    monkeypatch.setattr(media, "_sleep", sleeps.append)
    fetched: list[list[SceneMedia]] = []
    real_fetch = media.fetch_scene_media

    def spy(*args: Any, **kwargs: Any) -> list[SceneMedia]:
        result = real_fetch(*args, **kwargs)
        fetched.append(result)
        return result

    monkeypatch.setattr(media, "fetch_scene_media", spy)
    WriterLog([make_script("long"), make_script("short")]).install(monkeypatch)

    long_result = pipeline.run("long", cfg, dry_run=True)

    # One search (retried once after the connection error); the key went only to the API.
    assert len(sleeps) == 1 and len(pixabay.searches) == 2
    for search in pixabay.searches:
        assert search["key"] == PIXABAY_KEY and search["q"] == "deep sea" and search["safesearch"] == "true"
        assert "orientation" not in search  # Pixabay has no orientation filter for videos
    assert pixabay.downloads == [f"{PIXABAY_CDN}/{i}-tiny.mp4" for i in LANDSCAPE_IDS]  # 640x360 fits the frame
    (long_media,) = fetched
    assert [m.kind for m in long_media] == ["video"] * 3
    assert [m.credit for m in long_media] == [
        f"Video by Pix Author on Pixabay: https://pixabay.com/videos/clip-{i}/" for i in LANDSCAPE_IDS]

    short_result = pipeline.run("short", cfg, dry_run=True)

    # The Short reused the cached search response (no API request) and took the portrait clips.
    assert len(pixabay.searches) == 2
    assert pixabay.downloads[3:] == [f"{PIXABAY_CDN}/{i}-tiny.mp4" for i in PORTRAIT_IDS]
    assert [m.kind for m in fetched[1]] == ["video"] * 3
    assert pixabay.closed == 2  # the session media.py made is closed after each run

    for result, size, ids in ((long_result, (640, 360), LANDSCAPE_IDS), (short_result, (360, 640), PORTRAIT_IDS)):
        workdir = Path(cfg.output_dir) / result.run_id
        assert result.video_path is not None
        info = probe(result.video_path)
        assert (info["width"], info["height"]) == size and info["audio"]
        description = json.loads((workdir / "metadata.json").read_text(encoding="utf-8"))["snippet"]["description"]
        assert "Stock footage: Pixabay (https://pixabay.com)" in description
        for video_id in ids:
            assert f"Video by Pix Author on Pixabay: https://pixabay.com/videos/clip-{video_id}/" in description
        assert "Pexels" not in description
        assert not (workdir / media.MEDIA_SUBDIR).exists()  # downloaded clips removed after rendering
        log_text = (workdir / "run.log").read_text(encoding="utf-8")
        assert "3 video scene(s)" in log_text
        assert PIXABAY_KEY not in log_text

    long_log = (Path(cfg.output_dir) / long_result.run_id / "run.log").read_text(encoding="utf-8")
    assert "retrying" in long_log and "key=[REDACTED]" in long_log
    assert "using the cached response" in (Path(cfg.output_dir) / short_result.run_id / "run.log").read_text(
        encoding="utf-8")
    assert PIXABAY_KEY not in caplog.text
    cache_files = list(Path(cfg.media.cache_dir).iterdir())
    assert cache_files
    for path in cache_files:
        assert PIXABAY_KEY not in path.name and PIXABAY_KEY not in path.read_text(encoding="utf-8")


def test_upload_run_records_history_and_credits(
    cfg: Config, tts_calls: list[dict[str, Any]], fake_uploader: type[FakeUploader], test_video: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_secrets(cfg, youtube=True)
    writer = WriterLog([make_script("long")]).install(monkeypatch)

    def fake_fetch(script: VideoScript, narration: Any, fmt: Format, cfg: Config, workdir: Path,
                   **kwargs: Any) -> list[SceneMedia]:
        media_dir = Path(workdir) / media.MEDIA_SUBDIR
        media_dir.mkdir(parents=True, exist_ok=True)
        clip = media_dir / "scene_000_00_pexels_1.mp4"
        shutil.copyfile(test_video, clip)
        return [SceneMedia(index=s.index, paths=[clip], kind="video", credit="Video by Jane Doe on Pexels")
                for s in narration.scenes]

    monkeypatch.setattr(media, "fetch_scene_media", fake_fetch)

    result = pipeline.run("long", cfg)

    assert len(fake_uploader.instances) == 1
    yt = fake_uploader.instances[0]
    assert yt.events == ["check", "upload"]  # credentials verified before anything was spent
    sent = yt.uploads[0]
    assert sent["video_exists"] and sent["thumbnail_exists"] and sent["fmt"] == "long"
    assert sent["extra_description"] == f"{media.CREDITS_HEADER}\nVideo by Jane Doe on Pexels"
    assert len(writer.calls) == 1

    assert result.video_id == "vid123" and result.url == "https://youtu.be/vid123" and not result.dry_run
    workdir = Path(cfg.output_dir) / result.run_id
    assert RunResult.model_validate_json((workdir / "result.json").read_text(encoding="utf-8")) == result
    assert "Video by Jane Doe on Pexels" in json.loads((workdir / "metadata.json").read_text())["snippet"]["description"]
    assert not (workdir / media.MEDIA_SUBDIR).exists()  # downloaded clips removed after rendering
    assert result.video_path is not None and result.video_path.is_file()

    entries = History.load(cfg.history_path).entries
    assert len(entries) == 1
    assert entries[0]["video_id"] == "vid123" and entries[0]["run_id"] == result.run_id
    assert entries[0]["topic"] == "deep sea vents" and entries[0]["format"] == "long"


def test_short_too_long_is_revoiced_faster(cfg: Config, tts_calls: list[dict[str, Any]], no_upload: None,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=False)
    WriterLog([make_script("short", scenes=4)]).install(monkeypatch)
    real = tts.synthesize
    rates: list[str | None] = []

    def first_too_long(script: VideoScript, fmt: Format, cfg: Config, workdir: Path,
                       rate_override: str | None = None) -> Any:
        rates.append(rate_override)
        if rate_override is None:
            raise tts.NarrationTooLong(61.0, 58.0, "+0%", "+9%")
        return real(script, fmt, cfg, workdir, rate_override=rate_override)

    monkeypatch.setattr(tts, "synthesize", first_too_long)

    result = pipeline.run("short", cfg, dry_run=True)

    assert rates == [None, "+10%"]
    assert {call["rate"] for call in tts_calls} == {"+10%"}
    assert result.thumbnail_path is None  # Shorts get no custom thumbnail
    assert result.title.endswith("#Shorts")
    assert result.video_path is not None
    info = probe(result.video_path)
    assert (info["width"], info["height"]) == (360, 640)
    workdir = Path(cfg.output_dir) / result.run_id
    assert not (workdir / "thumbnail.jpg").exists()


# --------------------------------------------------------------------------- narration retries
def fake_render(narration: Any, scene_media: Any, ass_path: Any, fmt: Format, cfg: Config, out_path: Path) -> Path:
    out = Path(out_path)
    out.write_bytes(b"not really a video")
    return out


def test_shorter_script_requested_after_rate_ladder(cfg: Config, tts_calls: list[dict[str, Any]], no_upload: None,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=False)
    long_script = make_script("short", scenes=4, words_per_scene=9, topic="first topic")
    short_script = make_script("short", scenes=4, words_per_scene=4, topic="second topic")
    # The first script came from the paid fallback: the run must say so even though the
    # final (shorter) script was written by Gemini.
    writer = WriterLog([long_script, short_script], [CLAUDE_ANSWER, GEMINI_ANSWER]).install(monkeypatch)
    monkeypatch.setattr(render, "render_video", fake_render)
    real = tts.synthesize
    attempts: list[tuple[str, str | None]] = []

    def too_long_for_first_script(script: VideoScript, fmt: Format, cfg: Config, workdir: Path,
                                  rate_override: str | None = None) -> Any:
        attempts.append((script.topic, rate_override))
        if script.topic == "first topic":
            rate = rate_override or "+0%"
            raise tts.NarrationTooLong(70.0, 58.0, rate, "+30%")
        return real(script, fmt, cfg, workdir, rate_override=rate_override)

    monkeypatch.setattr(tts, "synthesize", too_long_for_first_script)

    result = pipeline.run("short", cfg, dry_run=True)

    assert attempts == [("first topic", None), ("first topic", "+10%"), ("first topic", "+20%"), ("second topic", None)]
    assert len(writer.calls) == 2
    assert writer.calls[0]["notes"] == []
    note = writer.calls[1]["notes"][0]
    # 36 words took 70 s against a 58 s limit: aim for 36 * 58 * 0.85 / 70 = 25 -> raised to the 30-word floor.
    assert "70 seconds" in note and "58-second limit" in note and "at most 30 words" in note
    assert writer.calls[1]["avoid"] == writer.calls[0]["avoid"]
    assert result.topic == "second topic"
    assert result.script_writer == "Gemini (gemini-4-hydrogen), free" and result.script_paid is True
    workdir = Path(cfg.output_dir) / result.run_id
    assert VideoScript.model_validate_json((workdir / "script.json").read_text()).topic == "second topic"
    # The fake render wrote no real video: the reported duration falls back to the narration's.
    assert result.duration == pytest.approx(4 * (LEAD + 4 * WORD + TAIL + cfg.tts.scene_pause), abs=0.05)


def test_no_rate_retry_when_speeding_up_cannot_help(cfg: Config, no_upload: None,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=False)
    writer = WriterLog([make_script("short", topic="a"), make_script("short", topic="b")]).install(monkeypatch)
    rates: list[str | None] = []

    def always_too_long(script: VideoScript, fmt: Format, cfg: Config, workdir: Path,
                        rate_override: str | None = None) -> Any:
        rates.append(rate_override)
        raise tts.NarrationTooLong(200.0, 58.0, rate_override or "+0%", None)

    monkeypatch.setattr(tts, "synthesize", always_too_long)

    with pytest.raises(pipeline.PipelineError, match="still too long") as info:
        pipeline.run("short", cfg, dry_run=True)

    assert rates == [None, None]  # one attempt per script, no faster rates
    assert len(writer.calls) == 2
    assert any("stage: narration" in note for note in getattr(info.value, "__notes__", []))
    (workdir,) = run_dirs(cfg)
    assert not (workdir / "result.json").exists()
    assert "failed" in (workdir / "run.log").read_text(encoding="utf-8")
    assert not Path(cfg.history_path).exists()


@pytest.mark.parametrize(
    ("failed_rate", "suggested", "expected"),
    [("+0%", "+5%", "+10%"), ("+10%", "+15%", "+20%"), ("+15%", "+18%", "+20%"), ("+20%", "+25%", None),
     ("-10%", "+0%", "+10%"), ("+0%", None, None)],
)
def test_next_rate(failed_rate: str, suggested: str | None, expected: str | None) -> None:
    exc = tts.NarrationTooLong(60.0, 58.0, failed_rate, suggested)
    assert pipeline._next_rate(exc) == expected


# --------------------------------------------------------------------------- failures & guards
def test_upload_failure_leaves_history_untouched(cfg: Config, tts_calls: list[dict[str, Any]],
                                                 fake_uploader: type[FakeUploader],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=True)
    history_before = seed_history(cfg)
    WriterLog([make_script("long")]).install(monkeypatch)
    monkeypatch.setattr(render, "render_video", fake_render)
    fake_uploader.fail_upload = uploader.QuotaExceeded("quota used up", "quotaExceeded")

    with pytest.raises(uploader.QuotaExceeded) as info:
        pipeline.run("long", cfg)

    assert "ytauto pipeline stage: upload" in getattr(info.value, "__notes__", [])
    assert Path(cfg.history_path).read_bytes() == history_before
    (workdir,) = run_dirs(cfg)
    assert not (workdir / "result.json").exists()
    assert (workdir / "video.mp4").exists() and (workdir / "metadata.json").exists()


def test_missing_youtube_secrets_fail_before_the_script(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=False)
    writer = WriterLog([]).install(monkeypatch)
    with pytest.raises(uploader.AuthError, match="YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN"):
        pipeline.run("long", cfg)
    assert writer.calls == []


def test_rejected_youtube_credentials_fail_before_the_script(cfg: Config, fake_uploader: type[FakeUploader],
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=True)
    writer = WriterLog([]).install(monkeypatch)
    fake_uploader.fail_check = uploader.AuthError("refresh token revoked")
    with pytest.raises(uploader.AuthError, match="revoked"):
        pipeline.run("short", cfg)
    assert writer.calls == []
    assert fake_uploader.instances[0].events == ["check"]


def test_unreachable_youtube_at_start_does_not_stop_the_run(cfg: Config, tts_calls: list[dict[str, Any]],
                                                            fake_uploader: type[FakeUploader],
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=True)
    WriterLog([make_script("short", scenes=4)]).install(monkeypatch)
    monkeypatch.setattr(render, "render_video", fake_render)
    fake_uploader.fail_check = uploader.UploadError("Could not reach the YouTube API")
    result = pipeline.run("short", cfg)
    assert fake_uploader.instances[0].events == ["check", "upload"]
    assert result.url == "https://youtube.com/shorts/vid123"
    assert History.load(cfg.history_path).entries[0]["url"] == result.url


def test_history_save_failure_does_not_fail_a_published_run(
    cfg: Config, tts_calls: list[dict[str, Any]], fake_uploader: type[FakeUploader],
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    with_secrets(cfg, youtube=True)
    WriterLog([make_script("short", scenes=4)]).install(monkeypatch)
    monkeypatch.setattr(render, "render_video", fake_render)

    def broken_save(self: History) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(History, "save", broken_save)
    result = pipeline.run("short", cfg)
    assert result.video_id == "vid123"
    assert "could not be updated" in caplog.text
    assert (Path(cfg.output_dir) / result.run_id / "result.json").is_file()


def test_thumbnail_failure_is_not_fatal(cfg: Config, tts_calls: list[dict[str, Any]], no_upload: None,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    with_secrets(cfg, youtube=False)
    WriterLog([make_script("long")]).install(monkeypatch)
    monkeypatch.setattr(render, "render_video", fake_render)

    def broken(*args: Any, **kwargs: Any) -> Path:
        raise RuntimeError("font exploded")

    monkeypatch.setattr(pipeline.thumbnail, "make_thumbnail", broken)
    result = pipeline.run("long", cfg, dry_run=True)
    assert result.thumbnail_path is None


def test_unknown_format_rejected(cfg: Config) -> None:
    with pytest.raises(ValueError, match="unknown format"):
        pipeline.run("medium", cfg, dry_run=True)  # type: ignore[arg-type]
    assert run_dirs(cfg) == []


def test_run_ids_are_unique(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    now = datetime(2026, 12, 14, 6, 7, 3, tzinfo=timezone.utc)
    first = pipeline._create_run_dir(tmp_path, "short", now)
    second = pipeline._create_run_dir(tmp_path, "short", now)
    assert first == ("20261214-060703-short", tmp_path / "20261214-060703-short")
    assert second[0] == "20261214-060703-short-2" and second[1].is_dir()
