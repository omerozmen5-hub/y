"""Tests for ytauto.tts. The edge-tts service is faked; audio processing uses real ffmpeg."""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import re
import shutil
import subprocess
import sys
import types
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import aiohttp
import edge_tts
import edge_tts.constants
import edge_tts.exceptions
import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)


def _ensure_ffmpeg_utils() -> None:
    """ytauto.ffmpeg_utils belongs to the render stage. If it is not there yet, register a
    stand-in with the documented contract so this module can be tested on its own."""
    try:
        importlib.import_module("ytauto.ffmpeg_utils")
    except ModuleNotFoundError as exc:
        if exc.name != "ytauto.ffmpeg_utils":
            raise
        stub = types.ModuleType("ytauto.ffmpeg_utils")

        def run_ffmpeg(args: list[str]) -> None:
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-y", "-loglevel", "error", *args], check=True, capture_output=True
            )

        def probe_duration(path: Path) -> float:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                check=True, capture_output=True, text=True,
            ).stdout
            return float(out.strip())

        stub.run_ffmpeg = run_ffmpeg  # type: ignore[attr-defined]
        stub.probe_duration = probe_duration  # type: ignore[attr-defined]
        sys.modules["ytauto.ffmpeg_utils"] = stub


_ensure_ffmpeg_utils()

from ytauto import tts  # noqa: E402
from ytauto.config import Config  # noqa: E402
from ytauto.models import Scene, VideoScript  # noqa: E402
from ytauto.tts import NarrationTooLong, TTSError, suggest_rate, synthesize  # noqa: E402

LEAD = 0.1  # fake service: silence before the first word
WORD = 0.3  # fake service: seconds per spoken word
TAIL = 0.2  # fake service: silence after the last word


# ----------------------------------------------------------------------------- fakes & helpers
def spoken_parts(text: str) -> list[str]:
    """What the fake service reports as WordBoundary texts (punctuation stripped, hyphens split)."""
    parts: list[str] = []
    for token in text.split():
        found = re.findall(r"\w+(?:'\w+)*", token)
        parts.extend(found or [token])  # stand-alone punctuation is reported as is
    return parts


def speech_seconds(text: str) -> float:
    return LEAD + len(spoken_parts(text)) * WORD + TAIL


class FakeEdge:
    """Replaces edge_tts.Communicate; records calls and can fail or hang on demand."""

    def __init__(self, make_mp3: Callable[[float], bytes]) -> None:
        self.make_mp3 = make_mp3
        self.boundaries = True
        # Boundary indexes to leave out of the stream (edge-tts#548 drops some boundaries).
        self.drop: Callable[[int, str], bool] | None = None
        self.fail_times = 0
        self.fail_only_for: str | None = None  # restrict failures to this narration text
        self.hang_times = 0
        self.errors: list[Exception] = []
        self.calls: list[dict[str, Any]] = []
        self.streams = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = self

        class FakeCommunicate:
            def __init__(
                self,
                text: str,
                voice: str = "en-US-EmmaMultilingualNeural",
                *,
                rate: str = "+0%",
                volume: str = "+0%",
                pitch: str = "+0Hz",
                boundary: str = "SentenceBoundary",
                **kwargs: Any,
            ) -> None:
                fake.calls.append({"text": text, "voice": voice, "rate": rate, "boundary": boundary, **kwargs})
                self.text = text

            async def stream(self) -> AsyncIterator[dict[str, Any]]:
                fake.streams += 1
                if fake.hang_times > 0:
                    fake.hang_times -= 1
                    await asyncio.sleep(30)
                if fake.fail_times > 0 and fake.fail_only_for in (None, self.text):
                    fake.fail_times -= 1
                    raise fake.errors.pop(0) if fake.errors else edge_tts.exceptions.NoAudioReceived("no audio")
                audio = fake.make_mp3(speech_seconds(self.text))
                half = len(audio) // 2
                yield {"type": "audio", "data": audio[:half]}
                if fake.boundaries:
                    for k, part in enumerate(spoken_parts(self.text)):
                        if fake.drop is not None and fake.drop(k, part):
                            continue
                        yield {
                            "type": "WordBoundary",
                            "offset": round((LEAD + k * WORD) * edge_tts.constants.TICKS_PER_SECOND),
                            "duration": round(WORD * 0.8 * edge_tts.constants.TICKS_PER_SECOND),
                            "text": part,
                        }
                yield {"type": "audio", "data": audio[half:]}

        monkeypatch.setattr(edge_tts, "Communicate", FakeCommunicate)


@pytest.fixture(scope="session")
def make_mp3(tmp_path_factory: pytest.TempPathFactory) -> Callable[[float], bytes]:
    """Real MP3 bytes shaped like edge-tts output (24 kHz mono 48 kbit/s CBR, no Xing header)."""
    root = tmp_path_factory.mktemp("mp3")
    cache: dict[float, bytes] = {}

    def make(seconds: float) -> bytes:
        key = round(seconds, 2)
        if key not in cache:
            out = root / f"tone_{key:.2f}.mp3"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
                 "-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=24000:duration={key}",
                 "-ac", "1", "-c:a", "libmp3lame", "-b:a", "48k", "-write_xing", "0", str(out)],
                check=True, capture_output=True,
            )
            cache[key] = out.read_bytes()
        return cache[key]

    return make


@pytest.fixture
def fake(make_mp3: Callable[[float], bytes], monkeypatch: pytest.MonkeyPatch) -> FakeEdge:
    f = FakeEdge(make_mp3)
    f.install(monkeypatch)
    return f


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tts, "BACKOFF_BASE_SECONDS", 0.0)


def make_script(*narrations: str) -> VideoScript:
    return VideoScript(
        topic="topic", title="Title", description="Description.", tags=["tag"], thumbnail_text="Wow",
        scenes=[Scene(narration=n, search_terms=["ocean"]) for n in narrations],
    )


def ffprobe_audio(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name,sample_rate,channels:format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    data = json.loads(out)
    return {**data["streams"][0], "duration": float(data["format"]["duration"])}


def assert_consistent(narration: Any) -> None:
    offset = 0.0
    for i, scene in enumerate(narration.scenes):
        assert scene.index == i
        assert scene.start == pytest.approx(offset, abs=1e-6)
        assert scene.duration > 0
        offset += scene.duration
    assert narration.total_duration == pytest.approx(offset, abs=0.03)
    prev = 0.0
    for w in narration.words:
        assert w.word == " ".join(w.word.split()) and w.word
        assert prev <= w.start <= w.end <= narration.total_duration + 1e-6
        prev = w.start


# ----------------------------------------------------------------------------- the installed edge-tts
def test_installed_edge_tts_is_new_enough() -> None:
    # Older versions are rejected by Microsoft's service (Sec-MS-GEC v2, October 2026).
    from importlib.metadata import version

    major, minor, patch = (int(part) for part in version("edge-tts").split(".")[:3])
    assert (7, 4, 2) <= (major, minor, patch) < (8, 0, 0)
    root = Path(__file__).resolve().parents[1]
    assert "edge-tts>=7.4.2,<8" in (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert '"edge-tts>=7.4.2,<8",' in (root / "pyproject.toml").read_text(encoding="utf-8")


def test_retry_options_are_passed_only_when_communicate_accepts_them(monkeypatch: pytest.MonkeyPatch) -> None:
    # The installed edge-tts (7.4.2+) has max_retries/retry_delay.
    assert tts._communicate_options() == {"max_retries": 4, "retry_delay": 1.0}
    edge_tts.Communicate("Hello.", Config().tts.voice, **tts._communicate_options())  # no network

    class OldCommunicate:
        def __init__(self, text: str, voice: str, *, rate: str = "+0%", boundary: str = "SentenceBoundary") -> None:
            pass

    class PartialCommunicate:
        def __init__(self, text: str, voice: str, *, rate: str = "+0%", max_retries: int = 2) -> None:
            pass

    monkeypatch.setattr(edge_tts, "Communicate", OldCommunicate)
    assert tts._communicate_options() == {}
    monkeypatch.setattr(edge_tts, "Communicate", PartialCommunicate)
    assert tts._communicate_options() == {"max_retries": 4}


def test_installed_edge_tts_matches_what_tts_uses() -> None:
    params = inspect.signature(edge_tts.Communicate).parameters
    assert list(params)[:2] == ["text", "voice"]
    for name in ("rate", "boundary"):
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.isasyncgenfunction(edge_tts.Communicate.stream)
    assert edge_tts.constants.TICKS_PER_SECOND == tts.TICKS_PER_SECOND
    cfg = Config()
    edge_tts.Communicate("Hello.", cfg.tts.voice, rate=cfg.tts.rate, boundary="WordBoundary")  # no network
    with pytest.raises(ValueError):
        edge_tts.Communicate("Hello.", "not a voice")


# ----------------------------------------------------------------------------- synthesize
def test_synthesize_scenes_words_and_audio(fake: FakeEdge, tmp_path: Path) -> None:
    cfg = Config()
    texts = (
        "Hello, world! This is scene one.",
        "Scene two — with state-of-the-art ideas.",
        '"Third" and final scene?',
    )
    workdir = tmp_path / "work"
    narration = synthesize(make_script(*texts), "long", cfg, workdir)

    assert [c["text"] for c in fake.calls] == list(texts)
    for call in fake.calls:
        assert call["voice"] == cfg.tts.voice
        assert call["rate"] == cfg.tts.rate
        assert call["boundary"] == "WordBoundary"
        assert (call["max_retries"], call["retry_delay"]) == (4, 1.0)  # edge-tts' own retries

    assert_consistent(narration)
    assert len(narration.scenes) == 3
    for i, (scene, text) in enumerate(zip(narration.scenes, texts)):
        assert scene.audio_path == workdir / f"scene_{i:03d}.m4a"
        assert (workdir / f"scene_{i:03d}.mp3").is_file()
        info = ffprobe_audio(scene.audio_path)
        assert (info["codec_name"], info["sample_rate"], info["channels"]) == ("aac", "48000", 2)
        # MP3 codec delay and frame padding add < 0.1 s to the speech; the pause is exact.
        assert scene.duration == pytest.approx(speech_seconds(text) + cfg.tts.scene_pause, abs=0.12)

    assert narration.full_audio_path == workdir / "narration.m4a"
    full = ffprobe_audio(narration.full_audio_path)
    assert (full["codec_name"], full["sample_rate"], full["channels"]) == ("aac", "48000", 2)
    assert full["duration"] == pytest.approx(narration.total_duration, abs=1e-3)

    assert [w.word for w in narration.words] == [
        "Hello,", "world!", "This", "is", "scene", "one.",
        "Scene", "two", "with", "state-of-the-art", "ideas.",
        '"Third"', "and", "final", "scene?",
    ]
    by_word = {w.word: w for w in narration.words}
    assert by_word["Hello,"].start == pytest.approx(LEAD, abs=1e-6)
    s1, s2 = narration.scenes[1], narration.scenes[2]
    assert by_word["Scene"].start == pytest.approx(s1.start + LEAD, abs=1e-6)
    # "—" is its own boundary in slot 2: "with" is slot 3; "state-of-the-art" spans slots 4-7.
    assert by_word["with"].start == pytest.approx(s1.start + LEAD + 3 * WORD, abs=1e-6)
    merged = by_word["state-of-the-art"]
    assert merged.start == pytest.approx(s1.start + LEAD + 4 * WORD, abs=1e-6)
    assert merged.end == pytest.approx(s1.start + LEAD + 7 * WORD + 0.8 * WORD, abs=1e-6)
    assert by_word['"Third"'].start == pytest.approx(s2.start + LEAD, abs=1e-6)
    for w in narration.words:  # every word lies inside its own scene
        scene = max((s for s in narration.scenes if s.start <= w.start + 1e-9), key=lambda s: s.start)
        assert w.end <= scene.start + scene.duration + 1e-6

    leftovers = [p.name for p in workdir.iterdir() if p.name.startswith(".tts-") or p.suffix in {".wav", ".part"}]
    assert leftovers == []


def test_estimates_word_timings_without_boundaries(fake: FakeEdge, tmp_path: Path) -> None:
    fake.boundaries = False
    cfg = Config()
    narration = synthesize(make_script("One two three, four."), "long", cfg, tmp_path)
    assert_consistent(narration)
    words = narration.words
    assert [w.word for w in words] == ["One", "two", "three,", "four."]
    speech = narration.scenes[0].duration - cfg.tts.scene_pause
    assert words[0].start == 0.0
    assert words[-1].end == pytest.approx(speech, abs=1e-6)
    for a, b in zip(words, words[1:]):
        assert a.end == pytest.approx(b.start, abs=1e-9)
    # Proportional to length (+1 for the following gap): "three," is 7/4 as long as "two".
    assert (words[2].end - words[2].start) / (words[1].end - words[1].start) == pytest.approx(7 / 4)


def test_retries_transient_errors(fake: FakeEdge, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    fake.fail_times = 2
    fake.errors = [aiohttp.ClientConnectionError("reset"), edge_tts.exceptions.NoAudioReceived("empty")]
    with caplog.at_level(logging.WARNING, logger="ytauto.tts"):
        narration = synthesize(make_script("Third time lucky."), "long", Config(), tmp_path)
    assert fake.streams == 3
    assert len(narration.words) == 3
    assert caplog.text.count("retrying in") == 2


def test_retries_a_hanging_attempt(fake: FakeEdge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tts, "ATTEMPT_TIMEOUT_SECONDS", 0.2)
    fake.hang_times = 1
    narration = synthesize(make_script("Eventually it answers."), "long", Config(), tmp_path)
    assert fake.streams == 2
    assert [w.word for w in narration.words] == ["Eventually", "it", "answers."]


def test_gives_up_after_all_attempts(fake: FakeEdge, tmp_path: Path) -> None:
    fake.fail_times = 99
    fake.fail_only_for = "Broken."
    with pytest.raises(TTSError, match=r"scene 1 after 3 attempts.*NoAudioReceived"):
        synthesize(make_script("Fine.", "Broken."), "long", Config(), tmp_path)
    assert fake.streams == 1 + tts.TTS_ATTEMPTS


def test_invalid_voice_fails_fast_without_retries(tmp_path: Path) -> None:
    cfg = Config()
    cfg.tts.voice = "definitely not a voice"  # rejected by the real edge_tts.Communicate, offline
    with pytest.raises(TTSError, match="invalid edge-tts settings"):
        synthesize(make_script("Hello."), "long", cfg, tmp_path)


def test_rate_override_is_used(fake: FakeEdge, tmp_path: Path) -> None:
    synthesize(make_script("Quick.", "Quicker."), "short", Config(), tmp_path, rate_override="+15%")
    assert [c["rate"] for c in fake.calls] == ["+15%", "+15%"]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"rate_override": "fast"}, "invalid TTS rate"),
        ({"rate_override": "10%"}, "invalid TTS rate"),
        ({"fmt": "medium"}, "unknown format"),
    ],
)
def test_invalid_arguments(fake: FakeEdge, tmp_path: Path, kwargs: dict[str, Any], message: str) -> None:
    args: dict[str, Any] = {"fmt": "long", **kwargs}
    with pytest.raises(ValueError, match=message):
        synthesize(make_script("Hello."), cfg=Config(), workdir=tmp_path, **args)
    assert fake.calls == []


def test_invalid_config_and_script(fake: FakeEdge, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no scenes"):
        synthesize(make_script(), "long", Config(), tmp_path)
    cfg = Config()
    cfg.tts.scene_pause = -1
    with pytest.raises(ValueError, match="scene_pause"):
        synthesize(make_script("Hello."), "long", cfg, tmp_path)
    assert fake.calls == []


def test_blank_scenes_become_short_silence(fake: FakeEdge, tmp_path: Path) -> None:
    narration = synthesize(make_script("Hello there.", "   ", "...", "Bye now."), "long", Config(), tmp_path)
    assert [c["text"] for c in fake.calls] == ["Hello there.", "Bye now."]
    assert_consistent(narration)
    assert [s.duration for s in narration.scenes[1:3]] == pytest.approx([tts.EMPTY_SCENE_SECONDS] * 2, abs=1e-3)
    assert all(s.audio_path.is_file() for s in narration.scenes)
    assert [w.word for w in narration.words] == ["Hello", "there.", "Bye", "now."]
    assert narration.words[2].start == pytest.approx(narration.scenes[3].start + LEAD, abs=1e-6)


def test_short_over_the_limit_raises_with_suggestion(fake: FakeEdge, tmp_path: Path) -> None:
    cfg = Config()
    texts = ("one two three four", "five six seven eight")
    expected = sum(speech_seconds(t) + cfg.tts.scene_pause for t in texts)  # ~3.7 s
    cfg.short.max_seconds = 3.5
    with pytest.raises(NarrationTooLong) as info:
        synthesize(make_script(*texts), "short", cfg, tmp_path)
    exc = info.value
    assert isinstance(exc, TTSError)
    assert exc.limit == 3.5 and exc.rate == cfg.tts.rate
    assert exc.duration == pytest.approx(expected, abs=0.25)
    assert exc.suggested_rate is not None and tts.RATE_PATTERN.fullmatch(exc.suggested_rate)
    assert 1 <= int(exc.suggested_rate[:-1]) <= 30
    assert not (tmp_path / "narration.m4a").exists()
    assert not any(p.name.startswith(".tts-") for p in tmp_path.iterdir())

    cfg.short.max_seconds = 1.0  # cannot be fixed by speaking faster
    with pytest.raises(NarrationTooLong) as info:
        synthesize(make_script(*texts), "short", cfg, tmp_path)
    assert info.value.suggested_rate is None


def test_works_inside_a_running_event_loop(fake: FakeEdge, tmp_path: Path) -> None:
    async def caller() -> Any:
        return synthesize(make_script("Called from async code."), "short", Config(), tmp_path)

    narration = asyncio.run(caller())
    assert_consistent(narration)
    assert len(narration.words) == 4


# ----------------------------------------------------------------------------- helpers
def test_suggest_rate() -> None:
    # 60 s of speech + 3 s pauses into 58 s (aiming at 97%): 60 / (56.26 - 3) = 1.1265x.
    assert suggest_rate("+0%", 60.0, 3.0, 58.0) == "+13%"
    assert suggest_rate("+10%", 60.0, 3.0, 58.0) == "+24%"  # 1.1 * 1.1265 = 1.239
    assert suggest_rate("-10%", 50.0, 3.0, 58.0) == "-9%"  # always at least 1% faster
    assert suggest_rate("+0%", 200.0, 3.0, 58.0) is None  # would need > +100%
    assert suggest_rate("+0%", 10.0, 60.0, 58.0) is None  # pauses alone exceed the limit
    with pytest.raises(ValueError):
        suggest_rate("fast", 1.0, 0.0, 1.0)


def B(text: str, start: float = 0.0, end: float = 0.0) -> tts._Timed:  # noqa: N802
    return tts._Timed(text, start, end)


def test_align_restores_punctuation_and_merges_pieces() -> None:
    text = '"Quoted" text, 1,000 people—really! (Yes.)'
    boundaries = [
        B("Quoted", 0, 1), B("text", 1, 2), B("1", 2, 3), B(",", 3, 3), B("000", 3, 4),
        B("people", 4, 5), B("really", 5, 6), B("Yes", 6, 7),
    ]
    out = tts._align_boundaries(text, boundaries)
    assert [(w.text, w.start, w.end) for w in out] == [
        ('"Quoted"', 0, 1), ("text,", 1, 2), ("1,000", 2, 4), ("people—really!", 4, 6), ("(Yes.)", 6, 7),
    ]


def test_align_case_and_whitespace_tolerant() -> None:
    out = tts._align_boundaries("NASA  flew\nto New  York.", [B("nasa"), B("flew"), B("to"), B("new york")])
    assert [" ".join(w.text.split()) for w in out] == ["NASA", "flew", "to", "New York."]


def test_align_interpolates_a_word_without_boundary() -> None:
    # Before edge-tts#548 handling, a skipped word made the whole scene use the raw
    # boundary texts ("one", "three"): "two" was missing from the captions.
    out = tts._align_boundaries("one two three", [B("one", 0, 1), B("three", 2, 3), B("!", 3, 3)])
    assert [(w.text, w.start, w.end) for w in out] == [("one", 0, 1), ("two", 1, 2), ("three", 2, 3)]


def test_align_estimates_everything_only_when_nothing_matches() -> None:
    timings = tts._word_timings("abc de", [B("xyz", 0, 1)], 2.0)
    assert timings.estimated and timings.interpolated == 2
    assert timings.words == tts._estimate_word_timings("abc de", 2.0)
    assert tts._align_boundaries("abc", [B("xyz", 0, 1)], 2.0) == [B("abc", 0.0, 2.0)]
    assert tts._align_boundaries("...", [B("...")]) == []


def timed_words(text: str, lead: float = 0.1, word: float = 0.3) -> list[tts._Timed]:
    """What a perfect service would report: one boundary per spoken part."""
    return [B(part, lead + k * word, lead + k * word + 0.8 * word) for k, part in enumerate(spoken_parts(text))]


TEXT = "The ocean holds secrets, and scientists still argue about them. Nobody knows the full answer yet!"


def test_align_fully_aligned_case_is_unchanged() -> None:
    full = timed_words(TEXT)
    timings = tts._word_timings(TEXT, full, 6.0)
    assert not timings.estimated and timings.interpolated == 0
    assert timings.words == [B(token, b.start, b.end) for token, b in zip(TEXT.split(), full)]


@pytest.mark.parametrize("every", [2, 3])
def test_align_with_every_nth_boundary_missing(every: int) -> None:
    full = timed_words(TEXT)
    kept = [b for k, b in enumerate(full) if k % every != 1]
    timings = tts._word_timings(TEXT, kept, 6.0)
    words = timings.words
    assert [w.text for w in words] == TEXT.split()  # every narration word, in order
    assert timings.interpolated == len(full) - len(kept)
    for k, (w, truth) in enumerate(zip(words, full)):
        if k % every != 1:
            assert (w.start, w.end) == (truth.start, truth.end)  # real boundaries keep their times
        else:  # interpolated inside the gap between its neighbours (or the end of speech)
            gap_end = words[k + 1].start if k + 1 < len(words) else 6.0
            assert words[k - 1].end <= w.start <= w.end <= gap_end + 1e-9
    assert all(a.start <= b.start for a, b in zip(words, words[1:]))


def test_align_missing_first_and_last_words_use_the_speech_span() -> None:
    full = timed_words(TEXT)
    words = tts._align_boundaries(TEXT, full[2:-2], 6.0)
    assert [w.text for w in words] == TEXT.split()
    first, second, third = words[:3]
    assert first.start == 0.0 and second.end == pytest.approx(full[2].start)
    assert first.end == pytest.approx(second.start) and third.start == full[2].start
    # "The" (3+1) and "ocean" (5+1) share the leading gap by length.
    assert (first.end - first.start) / (second.end - second.start) == pytest.approx(4 / 6)
    assert words[-1].end == pytest.approx(6.0) and words[-2].start == pytest.approx(full[-3].end)
    assert words[-3] == B("full", full[-3].start, full[-3].end)


def test_align_with_punctuation_only_boundaries_and_gaps() -> None:
    text = "Wait — what? Yes, really: forty-two percent!"
    boundaries = [
        B("Wait", 0.1, 0.4), B("—", 0.4, 0.4), B("?", 0.9, 0.9),  # "what" missing
        B("Yes", 1.0, 1.3), B(",", 1.3, 1.3), B(":", 1.9, 1.9),  # "really" missing
        B("forty", 2.0, 2.3), B("two", 2.3, 2.6), B("!", 3.2, 3.2),  # "percent" missing
    ]
    words = tts._align_boundaries(text, boundaries, 3.5)
    assert [w.text for w in words] == ["Wait", "what?", "Yes,", "really:", "forty-two", "percent!"]
    assert words[1].start == pytest.approx(0.4) and words[1].end == pytest.approx(1.0)
    assert words[3].start == pytest.approx(1.3) and words[3].end == pytest.approx(2.0)
    assert (words[4].start, words[4].end) == (2.0, 2.6)
    assert words[5].start == pytest.approx(2.6) and words[5].end == pytest.approx(3.5)


def test_align_hyphenated_word_with_a_missing_piece() -> None:
    text = "a state-of-the-art idea"
    boundaries = [B("a", 0.1, 0.2), B("state", 0.2, 0.5), B("the", 0.8, 0.9), B("idea", 1.4, 1.8)]
    words = tts._align_boundaries(text, boundaries, 2.0)
    assert [w.text for w in words] == ["a", "state-of-the-art", "idea"]
    assert words[1].start == 0.2
    assert words[1].end == pytest.approx(1.4)  # the unmatched "art" stretches to the next word


def test_align_ignores_a_boundary_that_would_skip_words_without_time() -> None:
    # A stray "the" 0.01 s after "ocean" cannot be the "the" five words later.
    text = "the ocean is deep and the sky is high"
    boundaries = [B("the", 0.0, 0.2), B("ocean", 0.2, 0.5), B("the", 0.51, 0.52), B("is", 0.6, 0.7)]
    words = tts._align_boundaries(text, boundaries, 3.0)
    assert [w.text for w in words] == text.split()
    assert words[2] == B("is", 0.6, 0.7)  # matched right after "ocean", not after the stray "the"


def test_synthesize_captions_every_word_when_boundaries_are_dropped(
    fake: FakeEdge, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake.drop = lambda k, part: k % 2 == 1 or part == "Last"
    texts = ("One small step for a man, one giant leap.", "Last words matter most here.")
    with caplog.at_level(logging.INFO, logger="ytauto.tts"):
        narration = synthesize(make_script(*texts), "long", Config(), tmp_path)
    assert_consistent(narration)
    assert [w.word for w in narration.words] == " ".join(texts).split()
    assert "their timings were interpolated" in caplog.text
    assert "estimating word timings" not in caplog.text
    # Timed words keep the service's times.
    assert narration.words[0].start == pytest.approx(LEAD, abs=1e-6)
    assert narration.words[2].start == pytest.approx(LEAD + 2 * WORD, abs=1e-6)


def test_estimate_and_clamp() -> None:
    est = tts._estimate_word_timings("a bb — ccc", 3.0)
    assert [w.text for w in est] == ["a", "bb", "ccc"]
    assert [round(w.start, 4) for w in est] == [0.0, round(2 / 3, 4), round(5 / 3, 4)]
    assert est[-1].end == pytest.approx(3.0)
    assert tts._estimate_word_timings("", 3.0) == []
    assert tts._estimate_word_timings("word", 0.0) == []

    clamped = tts._clamp([B("a", 0.5, 0.4), B("b", 0.2, 0.3), B(" ", 1, 1), B("c", 4.0, 9.0)], 2.0)
    assert [(w.text, w.start, w.end) for w in clamped] == [("a", 0.5, 0.5), ("b", 0.5, 0.5), ("c", 2.0, 2.0)]
