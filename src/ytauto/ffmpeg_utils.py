"""Thin, safe wrappers around the ``ffmpeg`` and ``ffprobe`` command-line tools.

Every command is run as an argument list (never through a shell), with stdin closed,
and failures are raised as :class:`FFmpegError` carrying the tail of ffmpeg's stderr so
the log shows *why* a command failed. ffmpeg runs locally, so there is nothing to retry:
a failing command fails deterministically.

Media paths given to ffprobe are made absolute first. That way a file name can never be
mistaken for a command-line option (``-x.mp4``) or a protocol prefix (``a:b.mp4``).
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import os
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
# -nostdin: never read the terminal (ffmpeg would otherwise listen for "q" on stdin).
FFMPEG_BASE_ARGS: tuple[str, ...] = ("-hide_banner", "-nostdin", "-y", "-loglevel", "error")
PROBE_TIMEOUT_SECONDS = 60.0
STDERR_TAIL_LINES = 25
STDERR_TAIL_CHARS = 4000

StrPath = str | os.PathLike[str]


class FFmpegError(RuntimeError):
    """An ffmpeg/ffprobe command failed, timed out or could not be started.

    Attributes:
        cmd: the full command line that was run.
        returncode: the exit status, or ``None`` if the process did not exit normally.
        stderr: everything the process wrote to stderr.
        timed_out: ``True`` if the command was killed because it exceeded its timeout.
    """

    def __init__(
        self,
        message: str,
        *,
        cmd: Sequence[str] = (),
        returncode: int | None = None,
        stderr: str = "",
        timed_out: bool = False,
    ) -> None:
        self.cmd = list(cmd)
        self.returncode = returncode
        self.stderr = stderr
        self.timed_out = timed_out
        tail = stderr_tail(stderr)
        super().__init__(f"{message}\n{tail}" if tail else message)


@dataclass(frozen=True)
class MediaInfo:
    """What ffprobe reports about a media file."""

    duration: float | None  # seconds; None if unknown
    has_video: bool  # a real video stream (cover art / attached pictures are ignored)
    has_audio: bool
    width: int | None  # of the first real video stream
    height: int | None


# --------------------------------------------------------------------------- availability
def ffmpeg_available() -> bool:
    """Return ``True`` if both ``ffmpeg`` and ``ffprobe`` are on ``PATH``."""
    return shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None


@functools.lru_cache(maxsize=1)
def _filter_names() -> frozenset[str]:
    try:
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostdin", "-filters"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not list ffmpeg filters: %s", exc)
        return frozenset()
    names = set()
    for line in proc.stdout.splitlines():
        # Lines look like: " TSC gblur             V->V       Apply Gaussian Blur filter."
        parts = line.split()
        if len(parts) >= 3 and "->" in parts[2]:
            names.add(parts[1])
    return frozenset(names)


def has_filter(name: str) -> bool:
    """Return ``True`` if the installed ffmpeg provides the filter ``name`` (cached)."""
    return name in _filter_names()


# --------------------------------------------------------------------------- running
def stderr_tail(stderr: str, max_lines: int = STDERR_TAIL_LINES, max_chars: int = STDERR_TAIL_CHARS) -> str:
    """Return the last non-empty lines of ``stderr`` (bounded in lines and characters)."""
    lines = [line.rstrip() for line in (stderr or "").splitlines() if line.strip()]
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = "..." + tail[-max_chars:]
    return tail


def run_ffmpeg(
    args: Sequence[StrPath],
    timeout: float | None = None,
    *,
    cwd: StrPath | None = None,
    progress: Callable[[float], None] | None = None,
) -> None:
    """Run ``ffmpeg -hide_banner -nostdin -y -loglevel error <args>`` and wait for it.

    Args:
        args: ffmpeg arguments (inputs, filters, outputs). Path objects are accepted.
        timeout: kill ffmpeg and fail after this many seconds (``None`` = no limit).
        cwd: working directory for ffmpeg (relative paths in ``args`` resolve against it).
        progress: optional callback, called with the number of seconds of output written
            so far each time ffmpeg reports progress (about twice a second).

    Raises:
        FFmpegError: ffmpeg is missing, exited with a non-zero status, or timed out.
    """
    cmd = [FFMPEG, *FFMPEG_BASE_ARGS]
    if progress is not None:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += [os.fspath(a) for a in args]
    logger.debug("Running: %s", shlex.join(cmd))
    if progress is None:
        _run(cmd, timeout, cwd)
    else:
        _run_with_progress(cmd, timeout, cwd, progress)


def run_ffprobe(args: Sequence[StrPath], timeout: float | None = PROBE_TIMEOUT_SECONDS) -> str:
    """Run ``ffprobe -v error <args>`` and return its stdout.

    Raises:
        FFmpegError: ffprobe is missing, exited with a non-zero status, or timed out.
    """
    cmd = [FFPROBE, "-v", "error", *(os.fspath(a) for a in args)]
    logger.debug("Running: %s", shlex.join(cmd))
    return _run(cmd, timeout, None)


def _run(cmd: list[str], timeout: float | None, cwd: StrPath | None) -> str:
    tool = cmd[0]
    try:
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=timeout, cwd=cwd, check=True,
        )
    except FileNotFoundError as exc:
        missing = cwd is not None and not Path(cwd).is_dir()
        what = f"working directory {cwd} does not exist" if missing else f"{tool} is not installed or not on PATH"
        raise FFmpegError(f"cannot run {tool}: {what}", cmd=cmd) from exc
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(
            f"{tool} timed out after {timeout:g}s", cmd=cmd, stderr=_text(exc.stderr), timed_out=True
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise FFmpegError(
            f"{tool} failed with exit status {exc.returncode}", cmd=cmd, returncode=exc.returncode,
            stderr=_text(exc.stderr),
        ) from exc
    except OSError as exc:
        raise FFmpegError(f"cannot run {tool}: {exc}", cmd=cmd) from exc
    return proc.stdout


def _run_with_progress(
    cmd: list[str], timeout: float | None, cwd: StrPath | None, progress: Callable[[float], None]
) -> None:
    """Like :func:`_run`, but parse ``-progress pipe:1`` output and report it."""
    tool = cmd[0]
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", cwd=cwd,
        )
    except FileNotFoundError as exc:
        missing = cwd is not None and not Path(cwd).is_dir()
        what = f"working directory {cwd} does not exist" if missing else f"{tool} is not installed or not on PATH"
        raise FFmpegError(f"cannot run {tool}: {what}", cmd=cmd) from exc
    except OSError as exc:
        raise FFmpegError(f"cannot run {tool}: {exc}", cmd=cmd) from exc

    # stderr is drained on a thread so a chatty ffmpeg can never block on a full pipe
    # while this thread is reading stdout.
    stderr_parts: list[str] = []
    assert proc.stdout is not None and proc.stderr is not None
    reader = threading.Thread(target=lambda: stderr_parts.append(proc.stderr.read()), daemon=True)  # type: ignore[union-attr]
    reader.start()
    timed_out = threading.Event()

    def kill_on_timeout() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, kill_on_timeout) if timeout is not None else None
    if timer is not None:
        timer.daemon = True
        timer.start()
    try:
        out_seconds: float | None = None
        for line in proc.stdout:
            key, sep, value = line.strip().partition("=")
            if not sep:
                continue
            if key in ("out_time_us", "out_time_ms"):  # both are microseconds
                with contextlib.suppress(ValueError):  # "N/A" before the first frame is written
                    out_seconds = max(0.0, int(value) / 1_000_000)
            elif key == "progress" and out_seconds is not None:
                progress(out_seconds)
        returncode = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        if timer is not None:
            timer.cancel()
        reader.join(timeout=10)
        proc.stdout.close()
        proc.stderr.close()

    stderr = "".join(stderr_parts)
    if timed_out.is_set():
        raise FFmpegError(f"{tool} timed out after {timeout:g}s", cmd=cmd, stderr=stderr, timed_out=True)
    if returncode != 0:
        raise FFmpegError(
            f"{tool} failed with exit status {returncode}", cmd=cmd, returncode=returncode, stderr=stderr
        )


def _text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


# --------------------------------------------------------------------------- probing
def _existing_file(path: StrPath) -> Path:
    p = Path(path).absolute()
    if not p.is_file():
        raise FileNotFoundError(f"media file not found: {p}")
    return p


def probe_media(path: StrPath) -> MediaInfo:
    """Describe a media file with ffprobe.

    Raises:
        FileNotFoundError: ``path`` is not an existing file.
        FFmpegError: ffprobe failed (e.g. the file is not a media file) or returned
            unreadable output.
    """
    p = _existing_file(path)
    out = run_ffprobe([
        "-show_entries",
        "format=duration:stream=codec_type,width,height,duration:stream_disposition=attached_pic",
        "-of", "json", str(p),
    ])
    try:
        data = json.loads(out or "{}")
    except json.JSONDecodeError as exc:
        raise FFmpegError(f"ffprobe returned invalid JSON for {p}: {exc}") from exc

    streams = [s for s in data.get("streams") or [] if isinstance(s, dict)]
    videos = [
        s for s in streams
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = _seconds((data.get("format") or {}).get("duration"))
    if duration is None:  # some containers only report per-stream durations
        stream_durations = [d for d in (_seconds(s.get("duration")) for s in streams) if d is not None]
        duration = max(stream_durations) if stream_durations else None
    width = _positive_int(videos[0].get("width")) if videos else None
    height = _positive_int(videos[0].get("height")) if videos else None
    return MediaInfo(duration=duration, has_video=bool(videos), has_audio=has_audio, width=width, height=height)


def probe_duration(path: StrPath) -> float:
    """Return the duration of a media file in seconds.

    Raises:
        FileNotFoundError: ``path`` is not an existing file.
        FFmpegError: ffprobe failed or the file has no known duration.
    """
    info = probe_media(path)
    if info.duration is None:
        raise FFmpegError(f"ffprobe reports no duration for {Path(path).absolute()}")
    return info.duration


def has_audio_stream(path: StrPath) -> bool:
    """Return ``True`` if the file contains at least one audio stream.

    Raises:
        FileNotFoundError: ``path`` is not an existing file.
        FFmpegError: ffprobe failed.
    """
    return probe_media(path).has_audio


def has_video_stream(path: StrPath) -> bool:
    """Return ``True`` if the file contains a real video stream (cover art does not count).

    Raises:
        FileNotFoundError: ``path`` is not an existing file.
        FFmpegError: ffprobe failed.
    """
    return probe_media(path).has_video


def extract_frame(video: StrPath, out_path: StrPath, at: float, timeout: float | None = 120.0) -> Path:
    """Write the video frame shown at ``at`` seconds to ``out_path`` (format from its suffix).

    Raises:
        FileNotFoundError: ``video`` does not exist.
        FFmpegError: ffmpeg failed or produced no image (e.g. ``at`` is past the end).
    """
    src = _existing_file(video)
    out = Path(out_path).absolute()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    at = at if math.isfinite(at) and at > 0 else 0.0
    run_ffmpeg(
        ["-ss", f"{at:.3f}", "-i", str(src), "-map", "0:v:0", "-frames:v", "1", "-update", "1", str(out)],
        timeout=timeout,
    )
    if not out.is_file() or out.stat().st_size == 0:
        raise FFmpegError(f"ffmpeg wrote no frame for {src} at {at:.3f}s")
    return out


def _seconds(value: Any) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):  # missing or "N/A"
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None
