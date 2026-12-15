"""Text-to-speech: turn a :class:`VideoScript` into narration audio plus word timings.

Speech comes from Microsoft Edge's online neural voices through ``edge-tts``. Every
scene is synthesized separately so that its exact position in the final audio is
known, which keeps captions and footage cuts in sync with the voice.

Per scene ``i`` (files in ``workdir``):

* ``scene_{i:03d}.mp3`` - raw edge-tts output (24 kHz mono MP3).
* ``scene_{i:03d}.m4a`` - 48 kHz stereo AAC, padded with ``cfg.tts.scene_pause``
  seconds of silence. This is :attr:`SceneAudio.audio_path`.

and ``narration.m4a`` with all scenes back to back (:attr:`Narration.full_audio_path`).

Timing model: each scene is first decoded to a padded 48 kHz PCM WAV in a temporary
directory. WAV durations are sample exact, so the cumulative scene offsets are exact,
and ``narration.m4a`` is encoded once from the concatenated WAVs. (Concatenating the
per-scene AAC files instead would drift by up to one AAC frame, ~21 ms, per scene
because decoders do not trim AAC end padding.)

Word timings come from edge-tts ``WordBoundary`` events (offsets in 100 ns ticks).
They are mapped back onto the original narration text so caption words keep their
punctuation ("world," rather than "world"). If the service returns no boundaries for a
scene, timings are estimated from the measured speech duration, proportional to word
length.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import math
import random
import re
import tempfile
from collections.abc import Callable, Coroutine, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import edge_tts

from .config import Config
from .ffmpeg_utils import probe_duration, run_ffmpeg
from .models import Format, Narration, SceneAudio, VideoScript, WordTiming

logger = logging.getLogger(__name__)

TICKS_PER_SECOND = 10_000_000  # edge-tts offsets/durations are in 100 ns ticks
RATE_PATTERN = re.compile(r"^[+-]\d+%$")  # same pattern edge-tts validates against

TTS_ATTEMPTS = 3  # attempts per scene (edge-tts also retries dropped connections itself)
BACKOFF_BASE_SECONDS = 2.0  # delay before retry n is BACKOFF_BASE_SECONDS * 2**(n-1) (+ jitter)
ATTEMPT_TIMEOUT_SECONDS = 300.0  # hard limit for one synthesis attempt of one scene

SAMPLE_RATE = 48_000
CHANNELS = 2
AAC_BITRATE = "192k"
EMPTY_SCENE_SECONDS = 1.0  # silence used for a scene whose narration is blank
MAX_RATE_PERCENT = 100  # fastest speaking rate NarrationTooLong will suggest
_RATE_SAFETY = 0.97  # aim slightly below the limit when suggesting a faster rate
_DURATION_MISMATCH_WARN = 0.05  # seconds

_T = TypeVar("_T")


class TTSError(RuntimeError):
    """Speech synthesis or audio post-processing failed."""


class NarrationTooLong(TTSError):
    """The narration exceeds the format's maximum length (``max_seconds``).

    Attributes:
        duration: measured narration length in seconds.
        limit: the configured maximum in seconds.
        rate: the edge-tts rate that was used, e.g. ``"+0%"``.
        suggested_rate: a faster rate (e.g. ``"+12%"``) that should make the narration
            fit, or ``None`` if speeding up alone cannot plausibly fix it.
    """

    def __init__(self, duration: float, limit: float, rate: str, suggested_rate: str | None) -> None:
        self.duration = duration
        self.limit = limit
        self.rate = rate
        self.suggested_rate = suggested_rate
        hint = f"; retry with rate {suggested_rate}" if suggested_rate else "; shorten the script"
        super().__init__(
            f"narration is {duration:.2f}s at rate {rate}, above the {limit:.2f}s limit{hint}"
        )


@dataclass(frozen=True)
class _Timed:
    """A word with times in seconds relative to the start of its scene audio."""

    text: str
    start: float
    end: float


@dataclass(frozen=True)
class _SceneTTS:
    """Raw result of synthesizing one scene."""

    audio: bytes
    boundaries: list[_Timed]


@dataclass(frozen=True)
class _SceneTrack:
    """One scene after decoding/padding, before offsets are applied."""

    index: int
    wav_path: Path
    m4a_path: Path
    duration: float  # incl. trailing pause
    speech: float  # part of `duration` that scales with the speaking rate
    words: list[_Timed]


# --------------------------------------------------------------------------- public API
def synthesize(
    script: VideoScript,
    fmt: Format,
    cfg: Config,
    workdir: Path,
    rate_override: str | None = None,
) -> Narration:
    """Voice every scene of ``script`` and return the narration with word timings.

    Args:
        script: the video script; one audio segment is produced per scene, in order.
        fmt: ``"long"`` or ``"short"``; ``cfg.fmt(fmt).max_seconds`` (if set) is enforced.
        cfg: configuration (``cfg.tts.voice``, ``cfg.tts.rate``, ``cfg.tts.scene_pause``).
        workdir: directory for the audio files (created if missing). Returned paths are
            absolute.
        rate_override: edge-tts rate such as ``"+10%"`` used instead of ``cfg.tts.rate``
            (the pipeline uses this to retry a too-long short faster).

    Returns:
        A :class:`Narration` whose word and scene times are relative to the start of
        ``full_audio_path``.

    Raises:
        ValueError: invalid input or configuration (no scenes, bad rate, negative pause).
        NarrationTooLong: the narration is longer than the format's ``max_seconds``.
        TTSError: synthesis failed after retries, or ffmpeg/ffprobe failed.

    Must be called from synchronous code. It also works when the calling thread is
    already running an event loop: synthesis then runs on a private loop in a worker
    thread (the call still blocks until it is done).
    """
    if not script.scenes:
        raise ValueError("script has no scenes to synthesize")
    rate = rate_override if rate_override is not None else cfg.tts.rate
    if not isinstance(rate, str) or not RATE_PATTERN.fullmatch(rate):
        raise ValueError(f"invalid TTS rate {rate!r}: expected a signed percentage like '+0%' or '-10%'")
    voice = cfg.tts.voice
    if not voice or not voice.strip():
        raise ValueError("tts.voice must not be empty")
    pause = float(cfg.tts.scene_pause)
    if not math.isfinite(pause) or pause < 0:
        raise ValueError(f"tts.scene_pause must be a finite number >= 0, got {cfg.tts.scene_pause!r}")
    limit = cfg.fmt(fmt).max_seconds  # also validates fmt

    # Absolute paths: ffmpeg never mistakes them for options, and later stages can use
    # them from any working directory.
    workdir = Path(workdir).absolute()
    workdir.mkdir(parents=True, exist_ok=True)
    texts = [scene.narration for scene in script.scenes]
    logger.info(
        "Synthesizing %d scene(s) with voice %s at rate %s (%s format)", len(texts), voice, rate, fmt
    )

    raw = _run_coroutine_sync(lambda: _synthesize_all(texts, voice, rate))

    with tempfile.TemporaryDirectory(prefix=".tts-", dir=workdir) as tmp:
        tmpdir = Path(tmp)
        tracks = [
            _prepare_scene(i, text, raw[i], pause, workdir, tmpdir) for i, text in enumerate(texts)
        ]

        expected_total = math.fsum(t.duration for t in tracks)
        if limit is not None and expected_total > limit:
            raise _too_long(expected_total, limit, rate, tracks)

        full_audio_path = workdir / "narration.m4a"
        _concat_wavs([t.wav_path for t in tracks], full_audio_path, tmpdir)

    total = _probe(full_audio_path, "the concatenated narration")
    if abs(total - expected_total) > _DURATION_MISMATCH_WARN:
        logger.warning(
            "narration.m4a is %.3fs but the scenes add up to %.3fs", total, expected_total
        )
    if limit is not None and total > limit:
        raise _too_long(total, limit, rate, tracks)

    scenes: list[SceneAudio] = []
    words: list[WordTiming] = []
    offset = 0.0
    for track in tracks:
        scenes.append(
            SceneAudio(index=track.index, audio_path=track.m4a_path, start=offset, duration=track.duration)
        )
        words.extend(
            WordTiming(word=w.text, start=offset + w.start, end=offset + w.end) for w in track.words
        )
        offset += track.duration

    logger.info(
        "Narration ready: %.2fs, %d scene(s), %d timed word(s) -> %s",
        total, len(scenes), len(words), full_audio_path,
    )
    return Narration(scenes=scenes, words=words, full_audio_path=full_audio_path, total_duration=total)


# --------------------------------------------------------------------------- edge-tts
def _run_coroutine_sync(factory: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """Run a coroutine to completion from synchronous code.

    ``asyncio.run`` refuses to start when the current thread already runs a loop
    (e.g. inside Jupyter or an async caller); in that case use a worker thread.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    logger.debug("An event loop is already running in this thread; running TTS in a worker thread")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ytauto-tts") as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


async def _synthesize_all(texts: Sequence[str], voice: str, rate: str) -> list[_SceneTTS | None]:
    """Synthesize scenes one after another (gentle on the free service). ``None`` = blank scene."""
    results: list[_SceneTTS | None] = []
    for index, text in enumerate(texts):
        if not _has_alnum(text):
            logger.warning(
                "Scene %d has no speakable narration; it will be %.1fs of silence", index, EMPTY_SCENE_SECONDS
            )
            results.append(None)
            continue
        results.append(await _synthesize_scene(index, text, voice, rate))
    return results


async def _synthesize_scene(index: int, text: str, voice: str, rate: str) -> _SceneTTS:
    """Synthesize one scene with retries and exponential backoff."""
    last_error: BaseException | None = None
    for attempt in range(1, TTS_ATTEMPTS + 1):
        try:
            communicate = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
        except (TypeError, ValueError) as exc:  # invalid voice/rate: retrying cannot help
            raise TTSError(f"invalid edge-tts settings (voice={voice!r}, rate={rate!r}): {exc}") from exc
        try:
            result = await asyncio.wait_for(_stream(communicate), timeout=ATTEMPT_TIMEOUT_SECONDS)
        except Exception as exc:  # network/service errors of many kinds; all worth a retry
            last_error = exc
            if attempt < TTS_ATTEMPTS:
                delay = BACKOFF_BASE_SECONDS * 2 ** (attempt - 1) * (1 + random.uniform(0, 0.25))
                logger.warning(
                    "TTS scene %d attempt %d/%d failed (%s: %s); retrying in %.1fs",
                    index, attempt, TTS_ATTEMPTS, type(exc).__name__, exc, delay,
                )
                await asyncio.sleep(delay)
            continue
        logger.debug(
            "TTS scene %d: %d audio bytes, %d word boundaries", index, len(result.audio), len(result.boundaries)
        )
        return result
    raise TTSError(
        f"edge-tts failed for scene {index} after {TTS_ATTEMPTS} attempts: "
        f"{type(last_error).__name__}: {last_error}"
    ) from last_error


async def _stream(communicate: edge_tts.Communicate) -> _SceneTTS:
    """Collect audio bytes and WordBoundary events from one ``Communicate.stream()``."""
    audio = bytearray()
    boundaries: list[_Timed] = []
    # aclosing: if anything fails mid-stream, close the websocket before a retry.
    async with aclosing(communicate.stream()) as chunks:
        async for chunk in chunks:
            kind = chunk.get("type")
            if kind == "audio":
                data = chunk.get("data")
                if data:
                    audio.extend(data)
            elif kind == "WordBoundary":
                word = " ".join(str(chunk.get("text", "")).split())
                offset = float(chunk.get("offset", 0)) / TICKS_PER_SECOND
                duration = float(chunk.get("duration", 0)) / TICKS_PER_SECOND
                if word and math.isfinite(offset) and math.isfinite(duration):
                    start = max(0.0, offset)
                    boundaries.append(_Timed(word, start, max(start, offset + duration)))
    if not audio:
        raise TTSError("edge-tts returned no audio")
    return _SceneTTS(bytes(audio), boundaries)


# --------------------------------------------------------------------------- audio files
def _prepare_scene(
    index: int, text: str, raw: _SceneTTS | None, pause: float, workdir: Path, tmpdir: Path
) -> _SceneTrack:
    """Write the scene MP3, build its padded WAV and M4A, and compute word timings."""
    wav = tmpdir / f"scene_{index:03d}.wav"
    m4a = workdir / f"scene_{index:03d}.m4a"
    pcm = ["-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-c:a", "pcm_s16le"]

    if raw is None:
        _ffmpeg(
            ["-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate={SAMPLE_RATE}",
             "-t", f"{EMPTY_SCENE_SECONDS:.3f}", *pcm, str(wav)],
            f"generating silence for scene {index}",
        )
    else:
        mp3 = workdir / f"scene_{index:03d}.mp3"
        partial = mp3.with_name(mp3.name + ".part")
        partial.write_bytes(raw.audio)
        partial.replace(mp3)
        pad = ["-af", f"apad=pad_dur={pause:.3f}"] if pause > 0 else []
        _ffmpeg(
            ["-i", str(mp3), "-vn", "-map_metadata", "-1", *pad, *pcm, str(wav)],
            f"decoding scene {index} audio",
        )

    duration = _probe(wav, f"scene {index} audio")
    _ffmpeg(
        ["-i", str(wav), "-c:a", "aac", "-b:a", AAC_BITRATE, "-movflags", "+faststart", str(m4a)],
        f"encoding scene {index} to AAC",
    )

    if raw is None:
        return _SceneTrack(index, wav, m4a, duration, speech=0.0, words=[])

    speech = max(0.0, duration - pause)
    if raw.boundaries:
        words = _align_boundaries(text, raw.boundaries)
    else:
        logger.warning("edge-tts sent no word boundaries for scene %d; estimating word timings", index)
        words = _estimate_word_timings(text, speech)
    return _SceneTrack(index, wav, m4a, duration, speech, _clamp(words, duration))


def _concat_wavs(wavs: Sequence[Path], out: Path, tmpdir: Path) -> None:
    """Concatenate PCM WAVs (sample exact) and encode the result once to AAC."""
    listing = tmpdir / "concat.txt"
    lines = ["ffconcat version 1.0"]
    for wav in wavs:
        quoted = str(wav.resolve()).replace("'", "'\\''")
        lines.append(f"file '{quoted}'")
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    partial = out.with_name(out.stem + ".partial" + out.suffix)
    _ffmpeg(
        ["-f", "concat", "-safe", "0", "-i", str(listing), "-vn",
         "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-c:a", "aac", "-b:a", AAC_BITRATE,
         "-movflags", "+faststart", str(partial)],
        "concatenating scene audio",
    )
    partial.replace(out)


def _ffmpeg(args: list[str], what: str) -> None:
    try:
        run_ffmpeg(args)
    except Exception as exc:
        raise TTSError(f"ffmpeg failed while {what}: {exc}") from exc


def _probe(path: Path, what: str) -> float:
    try:
        duration = float(probe_duration(path))
    except Exception as exc:
        raise TTSError(f"could not measure the duration of {what} ({path}): {exc}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise TTSError(f"{what} ({path}) has an invalid duration: {duration!r}")
    return duration


def _too_long(total: float, limit: float, rate: str, tracks: Sequence[_SceneTrack]) -> NarrationTooLong:
    speech = math.fsum(t.speech for t in tracks)
    fixed = max(0.0, total - speech)  # pauses and silent scenes do not speed up
    suggestion = suggest_rate(rate, speech, fixed, limit)
    logger.warning(
        "Narration is %.2fs (limit %.2fs) at rate %s; suggested rate: %s", total, limit, rate, suggestion
    )
    return NarrationTooLong(total, limit, rate, suggestion)


def suggest_rate(rate: str, speech_seconds: float, fixed_seconds: float, limit: float) -> str | None:
    """Return an edge-tts rate that should shrink the narration below ``limit``.

    ``speech_seconds`` scales inversely with the speaking speed; ``fixed_seconds``
    (pauses, silent scenes) does not. Aims ~3% below the limit and is always faster
    than ``rate``. Returns ``None`` if more than ``+100%`` would be needed.
    """
    if not RATE_PATTERN.fullmatch(rate):
        raise ValueError(f"invalid TTS rate {rate!r}")
    current = int(rate[:-1])
    budget = limit * _RATE_SAFETY - fixed_seconds
    if speech_seconds <= 0 or budget <= 0:
        return None
    speed = (1 + current / 100) * speech_seconds / budget
    new = max(math.ceil((speed - 1) * 100), current + 1)
    if new > MAX_RATE_PERCENT:
        return None
    return f"{new:+d}%"


# --------------------------------------------------------------------------- word timings
def _has_alnum(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _align_boundaries(text: str, boundaries: Sequence[_Timed]) -> list[_Timed]:
    """Map TTS word boundaries onto the whitespace-separated words of ``text``.

    Restores punctuation and joins pieces the service reports separately
    (``"state-of-the-art"``, ``"1,000"``) into one caption word. Boundaries that are
    pure punctuation are dropped. If the boundaries cannot be matched to the text
    in order, the boundary texts are used as they are.
    """
    aligned = _align(text, boundaries)
    if aligned is not None:
        return aligned
    logger.debug("Could not align word boundaries to the narration text; using them verbatim")
    return [b for b in boundaries if _has_alnum(b.text)]


def _align(text: str, boundaries: Sequence[_Timed]) -> list[_Timed] | None:
    tokens: list[_Timed] = []
    cursor = 0
    for boundary in boundaries:
        word = boundary.text
        if not _has_alnum(word):
            continue  # stand-alone punctuation: not a caption word
        span = _find_word(text, word, cursor)
        if span is None:
            return None
        pos, end = span
        word = text[pos:end]  # spelling exactly as in the script
        gap = text[cursor:pos]
        cursor = end
        if tokens and not any(ch.isspace() for ch in gap):
            # Same whitespace-separated token as the previous boundary: merge.
            last = tokens[-1]
            tokens[-1] = _Timed(last.text + gap + word, last.start, max(last.end, boundary.end))
            continue
        head = re.match(r"\S*", gap)
        tail = re.search(r"\S*\Z", gap)
        trail = head.group(0) if head and tokens else ""
        lead = tail.group(0) if tail else ""
        middle = gap[len(trail): len(gap) - len(lead)]
        if _has_alnum(middle):
            return None  # a whole word was skipped: boundaries do not follow the text
        if trail:
            last = tokens[-1]
            tokens[-1] = _Timed(last.text + trail, last.start, last.end)
        tokens.append(_Timed(lead + word, boundary.start, boundary.end))
    if not tokens:
        return None
    rest = re.match(r"\S*", text[cursor:])
    if rest and rest.group(0):
        last = tokens[-1]
        tokens[-1] = _Timed(last.text + rest.group(0), last.start, last.end)
    return tokens


def _find_word(text: str, word: str, start: int) -> tuple[int, int] | None:
    """Locate ``word`` in ``text`` at or after ``start``.

    Exact match first; then ignoring case and treating any whitespace run in ``word``
    as matching any whitespace run in ``text``.
    """
    pos = text.find(word, start)
    if pos >= 0:
        return pos, pos + len(word)
    pattern = r"\s+".join(re.escape(part) for part in word.split())
    if not pattern:
        return None
    match = re.compile(pattern, re.IGNORECASE).search(text, start)
    return (match.start(), match.end()) if match else None


def _estimate_word_timings(text: str, speech_seconds: float) -> list[_Timed]:
    """Spread the words of ``text`` over ``speech_seconds``, proportional to their length."""
    words = [w for w in text.split() if _has_alnum(w)]
    if not words or speech_seconds <= 0:
        return []
    weights = [len(w) + 1 for w in words]  # +1: the gap after each word
    total = sum(weights)
    timings: list[_Timed] = []
    acc = 0
    for word, weight in zip(words, weights):
        start = speech_seconds * acc / total
        acc += weight
        timings.append(_Timed(word, start, speech_seconds * acc / total))
    return timings


def _clamp(words: Sequence[_Timed], scene_duration: float) -> list[_Timed]:
    """Keep times inside the scene, non-decreasing, with end >= start."""
    out: list[_Timed] = []
    floor = 0.0
    for w in words:
        text = " ".join(w.text.split())
        if not text:
            continue
        start = min(max(w.start, floor), scene_duration)
        end = min(max(w.end, start), scene_duration)
        out.append(_Timed(text, start, end))
        floor = start
    return out
