"""The whole pipeline: one call produces (and, unless it is a dry run, uploads) one video.

Stages, in order (see SPEC.md):

1. Load the history and collect recent topics/titles to avoid.
2. Write the script with the configured LLM (:class:`ytauto.llm.ScriptWriter`): Google
   Gemini on its free tier by default, Claude (paid) only if its key is set.
3. Voice it (:func:`ytauto.tts.synthesize`). If the narration is longer than the
   format allows (:class:`ytauto.tts.NarrationTooLong`, Shorts), it is re-voiced at a
   faster rate (:data:`RATE_LADDER`); if that is not enough, a shorter script is
   requested once and voiced the same way.
4. Fetch stock footage (:func:`ytauto.media.fetch_scene_media`).
5. Build the burned-in captions (:func:`ytauto.subtitles.build_ass`).
6. Render the MP4 (:func:`ytauto.render.render_video`).
7. Make the thumbnail (long videos only; a failure only costs the custom thumbnail).
8. Upload (:class:`ytauto.uploader.YouTubeUploader`), skipped on a dry run. The
   description is the script's description plus the stock-footage credits.
9. Record the upload in the history and write ``result.json``.

Everything for one run lives in ``<output_dir>/<run_id>/``. Once the video and the
thumbnail are made, the large intermediates (downloaded footage, per-scene audio) are
deleted; what stays is::

    video.mp4        the rendered video
    thumbnail.jpg    custom thumbnail (long videos)
    script.json      the script the LLM wrote
    captions.ass     the burned-in captions
    metadata.json    the exact title/description/tags/status sent (or, on a dry run,
                     that would be sent) to YouTube
    result.json      the RunResult
    run.log          this run's log

The history is written only after a successful upload: dry runs never touch it. When
something fails, the intermediates are kept for inspection and the exception
propagates (with a note naming the failed stage).
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import re
import shutil
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import llm, media, render, subtitles, thumbnail, tts, uploader
from .config import Config
from .ffmpeg_utils import probe_duration
from .history import History
from .models import Format, Narration, RunResult, SceneMedia, VideoScript

logger = logging.getLogger(__name__)

AVOID_RECENT = 60  # history entries whose topics/titles the next script must not repeat
# Faster edge-tts rates tried, in order, when the narration is too long. A rate is only
# tried when it is faster than the one that just failed.
RATE_LADDER: tuple[str, ...] = ("+10%", "+20%")
SHORTER_SCRIPT_RETRIES = 1  # new, shorter scripts requested when the faster rates are not enough
SHORTER_SCRIPT_MARGIN = 0.85  # aim this far below the time limit when sizing the shorter script
MIN_SHORTER_SCRIPT_WORDS = 30

AUDIO_DIR = "audio"
SCRIPT_NAME = "script.json"
CAPTIONS_NAME = "captions.ass"
VIDEO_NAME = "video.mp4"
THUMBNAIL_NAME = "thumbnail.jpg"
METADATA_NAME = "metadata.json"
RESULT_NAME = "result.json"
RUN_LOG_NAME = "run.log"
MAX_RUN_DIR_ATTEMPTS = 100

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%dT%H:%M:%SZ"  # asctime is rendered in UTC (see utc_formatter)

_RATE_RE = re.compile(r"^([+-]\d+)%$")


class PipelineError(RuntimeError):
    """The pipeline could not produce a usable video (beyond a single stage's own errors)."""


# --------------------------------------------------------------------------- public API
def run(
    fmt: Format,
    cfg: Config,
    dry_run: bool = False,
    workdir_root: Path | None = None,
) -> RunResult:
    """Produce one video of format ``fmt`` and upload it (unless ``dry_run``).

    Args:
        fmt: ``"long"`` or ``"short"``.
        cfg: configuration, with secrets (``Config.load``).
        dry_run: make everything but do not upload and do not touch the history.
        workdir_root: where the run directory is created (default ``cfg.output_dir``).

    Returns:
        The :class:`RunResult`, also saved as ``result.json`` in the run directory.

    Raises:
        ValueError: unknown ``fmt``.
        ytauto.uploader.AuthError: (not on dry runs) YouTube credentials are missing or
            rejected; checked before the script is written (no LLM quota is used).
        PipelineError: the narration stayed too long even after the retries.
        Exception: whatever the failing stage raised (``ScriptError``, ``TTSError``,
            ``FFmpegError``, ``RenderError``, ``UploadError``...), with a note naming the
            stage.
    """
    if fmt not in ("long", "short"):
        raise ValueError(f"unknown format: {fmt!r} (expected 'long' or 'short')")
    root = Path(workdir_root) if workdir_root is not None else Path(cfg.output_dir)
    run_id, workdir = _create_run_dir(root, fmt)
    started = time.monotonic()
    with _run_log(workdir / RUN_LOG_NAME):
        logger.info(
            "Run %s: %s video%s; files in %s", run_id, fmt, " (DRY RUN: no upload)" if dry_run else "", workdir
        )
        try:
            result = _run(run_id, workdir, fmt, cfg, dry_run)
        except Exception as exc:
            # Errors whose message says everything (e.g. the free Gemini quota is used up
            # for today) are logged without a traceback.
            logger.error(
                "Run %s failed after %.0fs: %s: %s. Intermediate files are kept in %s",
                run_id, time.monotonic() - started, type(exc).__name__, exc, workdir,
                exc_info=not getattr(exc, "user_facing", False),
            )
            raise
        logger.info(
            "Run %s finished in %.0fs: %s", run_id, time.monotonic() - started,
            result.url or f"dry run, video at {result.video_path}",
        )
    return result


def utc_formatter() -> logging.Formatter:
    """Log formatter with ISO-8601 UTC timestamps (shared with the CLI)."""
    formatter = logging.Formatter(LOG_FORMAT, LOG_DATEFMT)
    formatter.converter = time.gmtime
    return formatter


# --------------------------------------------------------------------------- stages
def _run(run_id: str, workdir: Path, fmt: Format, cfg: Config, dry_run: bool) -> RunResult:
    youtube: uploader.YouTubeUploader | None = None
    if not dry_run:
        # Fail before writing a script (LLM quota or money) when the upload cannot work anyway.
        with _stage("YouTube credentials"):
            youtube = _preflight_youtube(cfg)

    history = History.load(cfg.history_path)
    avoid = history.recent_topics(AVOID_RECENT)
    logger.info("History: %d published video(s); avoiding %d recent topic(s)/title(s)", len(history), len(avoid))

    with _stage("script"):
        writer = llm.ScriptWriter(cfg)
        script = writer.write(fmt, avoid=avoid)
        _write_json(workdir / SCRIPT_NAME, script.model_dump(mode="json"))

    with _stage("narration"):
        script, narration = _narrate(writer, script, fmt, cfg, workdir, avoid)

    with _stage("stock media"):
        scene_media = media.fetch_scene_media(script, narration, fmt, cfg, workdir)
    credits = media.credits_text(scene_media)

    with _stage("captions"):
        ass_path = subtitles.build_ass(narration, fmt, cfg, workdir / CAPTIONS_NAME)

    with _stage("render"):
        video_path = render.render_video(narration, scene_media, ass_path, fmt, cfg, workdir / VIDEO_NAME)

    thumbnail_path: Path | None = None
    if fmt == "long":
        with _stage("thumbnail"):
            thumbnail_path = _make_thumbnail(script, scene_media, cfg, workdir / THUMBNAIL_NAME)

    _remove_intermediates(workdir)

    body = uploader.build_video_body(script, fmt, cfg, credits)
    _write_json(workdir / METADATA_NAME, body)
    result = RunResult(
        run_id=run_id,
        format=fmt,
        title=str(body["snippet"]["title"]),
        topic=script.topic,
        video_path=video_path,
        thumbnail_path=thumbnail_path,
        duration=round(_video_duration(video_path, narration.total_duration), 3),
        dry_run=dry_run,
        script_writer=writer.answers[-1].describe() if writer.answers else None,
        script_paid=writer.paid_answers > 0,
    )

    if youtube is None:
        logger.info("Dry run: not uploading. Review %s and %s", video_path, workdir / METADATA_NAME)
    else:
        with _stage("upload"):
            video_id, url = youtube.upload(video_path, thumbnail_path, script, fmt, extra_description=credits)
        result = result.model_copy(update={"video_id": video_id, "url": url})
        _record_history(cfg, result)

    _write_json(workdir / RESULT_NAME, result.model_dump(mode="json"))
    return result


def _preflight_youtube(cfg: Config) -> uploader.YouTubeUploader:
    """Check the YouTube credentials (1 quota unit) and return the uploader to use later.

    Missing or rejected credentials and an exhausted quota abort the run. A transient
    failure (YouTube unreachable) is only logged: the upload retries on its own later.
    """
    secrets = cfg.secrets
    missing = [
        name for name, value in (
            ("YT_CLIENT_ID", secrets.yt_client_id),
            ("YT_CLIENT_SECRET", secrets.yt_client_secret),
            ("YT_REFRESH_TOKEN", secrets.yt_refresh_token),
        ) if not value
    ]
    if missing:
        raise uploader.AuthError(
            f"Missing YouTube credentials: {', '.join(missing)}. Add them as environment variables "
            "(GitHub: repository secrets; the setup wizard - KURULUM.bat, KURULUM.command or bash "
            "kurulum.sh - stores them, or create them with scripts/get_refresh_token.py), or use "
            "a dry run to make a video without uploading it."
        )
    youtube = uploader.YouTubeUploader(cfg)
    try:
        channel = youtube.check_credentials()
    except (uploader.AuthError, uploader.QuotaExceeded):
        raise
    except uploader.UploadError as exc:
        logger.warning("Could not verify the YouTube credentials now (%s); continuing, the upload will retry", exc)
    else:
        logger.info("Uploading to YouTube channel %r", channel)
    return youtube


def _narrate(
    writer: llm.ScriptWriter,
    script: VideoScript,
    fmt: Format,
    cfg: Config,
    workdir: Path,
    avoid: list[str],
) -> tuple[VideoScript, Narration]:
    """Voice ``script``; faster rates, then one shorter script, if it runs too long.

    Returns the script actually voiced (it may be the shorter replacement) and its
    narration. Raises :class:`PipelineError` if nothing fits.
    """
    audio_dir = workdir / AUDIO_DIR
    last: tts.NarrationTooLong | None = None
    for script_attempt in range(SHORTER_SCRIPT_RETRIES + 1):
        failures: list[tts.NarrationTooLong] = []
        rate: str | None = None  # None: cfg.tts.rate
        while True:
            # A fresh directory per attempt, so no files of an earlier script linger.
            shutil.rmtree(audio_dir, ignore_errors=True)
            try:
                narration = tts.synthesize(script, fmt, cfg, audio_dir, rate_override=rate)
            except tts.NarrationTooLong as exc:
                failures.append(exc)
                last = exc
                rate = _next_rate(exc)
                if rate is None:
                    break
                logger.warning(
                    "Narration is %.1fs, over the %.1fs limit, at rate %s; trying the faster rate %s",
                    exc.duration, exc.limit, exc.rate, rate,
                )
                continue
            if failures:
                logger.info("Narration fits at rate %s: %.1fs", rate, narration.total_duration)
            return script, narration

        if script_attempt == SHORTER_SCRIPT_RETRIES:
            break
        note = _shorter_script_note(script, failures[0])
        logger.warning("Narration is still too long at the fastest allowed rate; requesting a shorter script")
        script = writer.write(fmt, avoid=avoid, notes=[note])
        _write_json(workdir / SCRIPT_NAME, script.model_dump(mode="json"))

    assert last is not None  # the loop only ends here after a NarrationTooLong
    raise PipelineError(
        f"The {fmt} narration is still too long: {last.duration:.1f}s at rate {last.rate}, limit "
        f"{last.limit:.1f}s, even after faster speech ({', '.join(RATE_LADDER)}) and a shorter script. "
        f"Lower {fmt}.target_words or raise tts.rate in config.yaml."
    ) from last


def _rate_percent(rate: str) -> int:
    match = _RATE_RE.fullmatch(rate.strip())
    if match is None:
        raise ValueError(f"invalid TTS rate {rate!r}: expected a signed percentage like '+10%'")
    return int(match.group(1))


def _next_rate(exc: tts.NarrationTooLong) -> str | None:
    """The next rate of :data:`RATE_LADDER` to try after ``exc``, or ``None``.

    ``None`` when no ladder rate is faster than the one that failed, or when TTS reports
    that no plausible speed-up would fit (``suggested_rate is None``).
    """
    if exc.suggested_rate is None:
        return None
    current = _rate_percent(exc.rate)
    for candidate in RATE_LADDER:
        if _rate_percent(candidate) > current:
            return candidate
    return None


def _shorter_script_note(script: VideoScript, first: tts.NarrationTooLong) -> str:
    """Instruction for the replacement script, sized from the first (normal-rate) attempt."""
    words = sum(llm.count_words(scene.narration) for scene in script.scenes)
    target = math.floor(words * first.limit * SHORTER_SCRIPT_MARGIN / max(first.duration, 1e-6))
    target = max(MIN_SHORTER_SCRIPT_WORDS, min(target, words - 1))
    return (
        f"The previous script ({words} words, topic: {script.topic}) took {first.duration:.0f} seconds "
        f"to speak, over the {first.limit:.0f}-second limit. Write a shorter script with at most "
        f"{target} words of narration in total. You may keep the same topic."
    )


def _make_thumbnail(script: VideoScript, scene_media: list[SceneMedia], cfg: Config, out: Path) -> Path | None:
    """The thumbnail, or ``None`` if it failed (YouTube then picks a frame itself)."""
    try:
        return thumbnail.make_thumbnail(script, scene_media, cfg, out)
    except Exception as exc:  # a missing custom thumbnail must not cost the whole video
        logger.warning(
            "Could not make the thumbnail (%s: %s); YouTube's automatic thumbnail will be used",
            type(exc).__name__, exc, exc_info=True,
        )
        return None


def _record_history(cfg: Config, result: RunResult) -> None:
    """Add the uploaded video to the history. Never raises: the video is already public."""
    try:
        # Re-read the file so that nothing written since the start of the run is lost.
        history = History.load(cfg.history_path)
        history.add(result)
        history.save()
    except Exception as exc:
        logger.error(
            "Video %s was uploaded but the history file %s could not be updated (%s: %s); "
            "the next run may not know about this topic",
            result.video_id, cfg.history_path, type(exc).__name__, exc, exc_info=True,
        )


# --------------------------------------------------------------------------- files
def _create_run_dir(root: Path, fmt: Format, now: datetime | None = None) -> tuple[str, Path]:
    """Create ``root/<run_id>`` with ``run_id = <UTC timestamp>-<fmt>`` (suffixed if taken)."""
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{fmt}"
    root = Path(root).expanduser().absolute()
    root.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, MAX_RUN_DIR_ATTEMPTS + 1):
        run_id = base if attempt == 1 else f"{base}-{attempt}"
        path = root / run_id
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return run_id, path
    raise PipelineError(f"could not create a new run directory for {base} in {root}")


def _write_json(path: Path, data: Any) -> None:
    """Write JSON atomically (temp file + rename)."""
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def _remove_intermediates(workdir: Path) -> None:
    """Delete downloaded footage and per-scene audio (large, no longer needed)."""
    freed = 0
    for name in (media.MEDIA_SUBDIR, AUDIO_DIR):
        path = workdir / name
        if not path.exists():
            continue
        freed += sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            logger.warning("Could not completely remove %s", path)
    logger.info("Removed intermediate files (%.1f MB)", freed / 1e6)


def _video_duration(video: Path, fallback: float) -> float:
    try:
        return float(probe_duration(video))
    except Exception as exc:  # informational only
        logger.warning("Could not measure %s (%s); reporting the narration length", video, exc)
        return float(fallback)


# --------------------------------------------------------------------------- logging
@contextlib.contextmanager
def _stage(name: str) -> Iterator[None]:
    """Log a stage's start and duration; annotate an exception with the stage name."""
    logger.info("--- %s ---", name)
    started = time.monotonic()
    try:
        yield
    except Exception as exc:
        exc.add_note(f"ytauto pipeline stage: {name}")
        logger.error("Stage '%s' failed after %.1fs", name, time.monotonic() - started)
        raise
    logger.info("Stage '%s' done in %.1fs", name, time.monotonic() - started)


@contextlib.contextmanager
def _run_log(path: Path) -> Iterator[None]:
    """Copy the ``ytauto`` log records of this run into ``path``.

    Only records that the logging configuration lets through are written (the CLI
    enables INFO).
    """
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(utc_formatter())
    package_logger = logging.getLogger(__package__ or "ytauto")
    package_logger.addHandler(handler)
    try:
        yield
    finally:
        package_logger.removeHandler(handler)
        handler.close()
