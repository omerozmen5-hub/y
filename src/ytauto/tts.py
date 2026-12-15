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
punctuation ("world," rather than "world"). edge-tts (up to at least 7.4.2) can drop
boundaries (only the first one of a batched metadata frame is passed on,
rany2/edge-tts#548), so words without a boundary are interpolated between their timed
neighbours; every narration word still gets a caption. If the service returns no usable
boundaries for a scene, timings are estimated from the measured speech duration,
proportional to word length.

edge-tts must be 7.4.2 or newer (requirements.txt): Microsoft's service rejects older
versions (Sec-MS-GEC v2 tokens, October 2026).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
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
# edge-tts >= 7.4 retries a connection the service closed before sending audio by itself;
# passed only if the installed Communicate accepts these keywords.
EDGE_RETRY_OPTIONS: dict[str, Any] = {"max_retries": 4, "retry_delay": 1.0}
BACKOFF_BASE_SECONDS = 2.0  # delay before retry n is BACKOFF_BASE_SECONDS * 2**(n-1) (+ jitter)
ATTEMPT_TIMEOUT_SECONDS = 300.0  # hard limit for one synthesis attempt of one scene

SAMPLE_RATE = 48_000
CHANNELS = 2
AAC_BITRATE = "192k"
EMPTY_SCENE_SECONDS = 1.0  # silence used for a scene whose narration is blank
MAX_RATE_PERCENT = 100  # fastest speaking rate NarrationTooLong will suggest
_RATE_SAFETY = 0.97  # aim slightly below the limit when suggesting a faster rate
_DURATION_MISMATCH_WARN = 0.05  # seconds
# A word boundary may skip narration words (edge-tts drops some boundaries) only if there was
# at least this much time per skipped word since the previous boundary.
_MIN_SKIPPED_WORD_SECONDS = 0.05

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
            communicate = edge_tts.Communicate(
                text, voice, rate=rate, boundary="WordBoundary", **_communicate_options()
            )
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


def _communicate_options() -> dict[str, Any]:
    """The :data:`EDGE_RETRY_OPTIONS` that the installed ``edge_tts.Communicate`` accepts."""
    try:
        params = inspect.signature(edge_tts.Communicate).parameters
    except (TypeError, ValueError):  # no introspectable signature: send nothing extra
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(EDGE_RETRY_OPTIONS)
    return {name: value for name, value in EDGE_RETRY_OPTIONS.items() if name in params}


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
        timings = _word_timings(text, raw.boundaries, speech)
        if timings.estimated:
            logger.warning(
                "edge-tts word boundaries for scene %d do not match the narration; estimating word timings", index
            )
        elif timings.interpolated:
            logger.info(
                "edge-tts sent no word boundary for %d of %d caption word(s) in scene %d; "
                "their timings were interpolated", timings.interpolated, len(timings.words), index,
            )
        words = timings.words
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


@dataclass
class _Token:
    """A caption word: a whitespace-separated piece of the narration that has letters or digits."""

    text: str  # exactly as in the script, with its punctuation
    norm: str  # its letters and digits, case-folded (what boundaries are matched against)
    start: float | None = None  # seconds, from the boundaries matched to it
    end: float | None = None
    first: int | None = None  # first and last matched character of `norm`
    last: int | None = None


@dataclass(frozen=True)
class _Timings:
    """Word timings of one scene and how they were obtained."""

    words: list[_Timed]
    interpolated: int  # caption words without a boundary of their own (timed from their neighbours)
    estimated: bool  # no boundary matched at all: every word was estimated


def _normalize(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _word_timings(text: str, boundaries: Sequence[_Timed], speech_seconds: float) -> _Timings:
    """Caption words of ``text`` with times, from edge-tts word boundaries.

    The boundaries are matched to the narration in order; words without a boundary
    (edge-tts can drop some, rany2/edge-tts#548) are interpolated between their timed
    neighbours, proportional to their length. Words before the first or after the last
    timed word share the rest of the scene's speech span (``0 .. speech_seconds``). Only
    when no boundary matches at all is every word estimated.
    """
    tokens = [
        _Token(match.group(0), _normalize(match.group(0)))
        for match in re.finditer(r"\S+", text)
        if _has_alnum(match.group(0))
    ]
    tokens = [t for t in tokens if t.norm] or tokens
    groups = _match_boundaries(tokens, boundaries)
    if groups is None:
        return _Timings(_estimate_word_timings(text, speech_seconds), len(tokens), estimated=True)
    units = _merge_groups(tokens, groups)
    missing = sum(1 for unit in units if unit.start is None)
    return _Timings(_fill_gaps(units, speech_seconds), missing, estimated=False)


def _match_boundaries(tokens: list[_Token], boundaries: Sequence[_Timed]) -> list[int] | None:
    """Assign boundaries to tokens in order; returns each token's group id (or ``None``).

    A boundary may continue the token the previous one ended in, start a later token
    (skipping words that have no boundary) or span several tokens ("New York"), which
    then share a group and become one caption word. Skipping words needs time: a match
    that would skip more words than fit between the previous boundary and this one is
    ignored. Boundaries that match nothing are ignored too.
    """
    stream = "".join(t.norm for t in tokens)
    owner: list[int] = [i for i, t in enumerate(tokens) for _ in t.norm]
    offsets: list[int] = []
    position = 0
    for token in tokens:
        offsets.append(position)
        position += len(token.norm)
    starts = set(offsets)
    groups = list(range(len(tokens)))
    cursor = 0
    last_end = 0.0
    matched = False
    for boundary in boundaries:
        key = _normalize(boundary.text)
        if not key:
            continue  # stand-alone punctuation: not a caption word
        found = _find_key(stream, key, cursor, starts, owner)
        if found is None:
            continue
        skipped = sum(1 for offset in offsets if cursor <= offset < found)
        if skipped and boundary.start - last_end < skipped * _MIN_SKIPPED_WORD_SECONDS:
            continue  # cannot be right: no time for the skipped words
        end = found + len(key)
        first_token, last_token = owner[found], owner[end - 1]
        for index in range(first_token, last_token + 1):
            token = tokens[index]
            token.start = boundary.start if token.start is None else min(token.start, boundary.start)
            token.end = boundary.end if token.end is None else max(token.end, boundary.end)
            lo = max(found, offsets[index]) - offsets[index]
            hi = min(end, offsets[index] + len(token.norm)) - 1 - offsets[index]
            token.first = lo if token.first is None else min(token.first, lo)
            token.last = hi if token.last is None else max(token.last, hi)
            groups[index] = groups[first_token]
        cursor = end
        last_end = max(last_end, boundary.end)
        matched = True
    return groups if matched else None


def _find_key(stream: str, key: str, cursor: int, starts: set[int], owner: list[int]) -> int | None:
    """First place at or after ``cursor`` where ``key`` can start.

    Allowed: right at the cursor, at the start of a later token, or later inside the
    token the cursor is in (a hyphenated word whose middle piece had no boundary).
    """
    current = owner[cursor] if cursor < len(owner) and cursor not in starts else None
    position = stream.find(key, cursor)
    while position >= 0:
        if position == cursor or position in starts or owner[position] == current:
            return position
        position = stream.find(key, position + 1)
    return None


def _merge_groups(tokens: list[_Token], groups: list[int]) -> list[_Token]:
    """Join tokens that one boundary spans into a single caption word."""
    units: list[_Token] = []
    previous = -1
    for token, group in zip(tokens, groups):
        if units and group == previous:
            unit = units[-1]
            unit.text = f"{unit.text} {token.text}"
            unit.end = token.end if unit.end is None else max(unit.end, token.end or unit.end)
            # Characters of the merged word: the earlier part counts as fully matched.
            unit.last = len(unit.norm) + (token.last if token.last is not None else -1)
            unit.norm += token.norm
        else:
            units.append(_Token(token.text, token.norm, token.start, token.end, token.first, token.last))
        previous = group
    return units


def _fill_gaps(units: list[_Token], speech_seconds: float) -> list[_Timed]:
    """Times for every unit: interpolate the untimed ones between their timed neighbours.

    A gap's time is shared, proportional to length, by the untimed words in it and by
    the unmatched rest of a partly timed neighbour (whose start or end moves into the
    gap). Leading and trailing gaps run from 0 and to ``speech_seconds``.
    """
    timed = [i for i, unit in enumerate(units) if unit.start is not None]
    starts = [unit.start if unit.start is not None else 0.0 for unit in units]
    ends = [unit.end if unit.end is not None else 0.0 for unit in units]
    speech_end = max([speech_seconds, *(ends[i] for i in timed)])
    edges = [-1, *timed, len(units)]
    for left, right in zip(edges, edges[1:]):
        slots: list[tuple[str, int, float]] = []  # (kind, unit index, weight)
        if left >= 0:
            matched_last = units[left].last
            tail = len(units[left].norm) - 1 - (matched_last if matched_last is not None else -1)
            if tail > 0:
                slots.append(("tail", left, float(tail)))
        slots += [("word", i, len(units[i].text) + 1.0) for i in range(left + 1, right)]
        if right < len(units):
            head = units[right].first or 0
            if head > 0:
                slots.append(("head", right, float(head)))
        if not slots:
            continue
        begin = ends[left] if left >= 0 else 0.0
        finish = starts[right] if right < len(units) else speech_end
        span = max(0.0, finish - begin)
        total = sum(weight for _, _, weight in slots)
        clock = begin
        for kind, index, weight in slots:
            step = span * weight / total
            if kind == "tail":
                ends[index] = clock + step
            elif kind == "head":
                starts[index] = clock
            else:
                starts[index], ends[index] = clock, clock + step
            clock += step
    return [_Timed(unit.text, starts[i], max(starts[i], ends[i])) for i, unit in enumerate(units)]


def _align_boundaries(text: str, boundaries: Sequence[_Timed], speech_seconds: float | None = None) -> list[_Timed]:
    """Caption words of ``text`` timed by ``boundaries`` (see :func:`_word_timings`).

    ``speech_seconds`` defaults to the end of the last boundary.
    """
    if speech_seconds is None:
        speech_seconds = max((b.end for b in boundaries), default=0.0)
    return _word_timings(text, boundaries, speech_seconds).words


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
