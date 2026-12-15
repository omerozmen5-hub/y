"""Video rendering: scene footage + narration + optional music + burned-in captions → MP4.

Strategy (robust and memory-safe on a 2-core CI runner, one ffmpeg process at a time):

1. **Segments.** Every scene becomes ``seg_{i:03d}.mp4``: silent H.264 at the target
   resolution and frame rate with an *exact* number of frames. Frame counts come from
   cumulative scene boundaries (:func:`scene_frame_counts`), so every footage cut
   lands within half a frame of the moment its narration starts and rounding never
   accumulates. Sources by :attr:`SceneMedia.kind`:

   * ``video``: each clip is centre-cropped to the frame's aspect ratio and scaled to
     the frame size (the same picture as scale-to-cover + crop, but cheaper). The scene
     is split across its clips (each used at most for its own length). A clip listed
     more than once continues where its previous shot ended (input seek ``-ss``), so
     footage is only replayed once the clip is used up. If all clips together are too
     short, the longest one is looped (``-stream_loop -1``).
   * ``image``: a slow Ken Burns zoom on an image that Pillow has already
     upright-rotated (EXIF) and pre-scaled to :data:`IMAGE_SUPERSAMPLE` x the frame
     size. The ``perspective`` filter samples the visible window at sub-pixel positions
     (bicubic), so the motion is smooth; ``zoompan`` (whole-pixel steps, visible as
     jitter in slow zooms) is only used if this ffmpeg lacks ``perspective``.
   * ``generated`` (or a scene whose media is missing or unusable): an animated
     gradient from ffmpeg's ``gradients`` source, so footage problems never stop a
     render.

   All segments share the same codec settings, colour tags (BT.709, limited range)
   and time base, so the concat demuxer can join them.

2. **Final pass.** The concat demuxer feeds the segments straight into a single
   encode (no extra intermediate file). That pass burns in the ASS captions (libass),
   loudness-normalises the narration, optionally mixes looped background music under
   it, and cuts everything to exactly ``narration.total_duration``. Output: H.264 High
   profile, yuv420p, AAC 192 kbit/s 48 kHz stereo, ``+faststart``.

Intermediate files live in a hidden temporary directory next to ``out_path``. It is
removed on success and kept for inspection on failure.
"""
from __future__ import annotations

import itertools
import logging
import math
import os
import random
import shutil
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from .config import Config
from .ffmpeg_utils import FFmpegError, has_filter, probe_media, run_ffmpeg
from .models import Format, Narration, SceneMedia

logger = logging.getLogger(__name__)

X264_PRESETS = frozenset(
    {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow", "placebo"}
)
AUDIO_SAMPLE_RATE = 48_000
AUDIO_BITRATE = "192k"
KEYFRAME_INTERVAL_SECONDS = 2
# Every segment and the final video are BT.709, limited range ("tv"), and tagged so.
COLOR_ARGS: tuple[str, ...] = (
    "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
)
TO_BT709 = "out_color_matrix=bt709:out_range=tv"

MIN_SHOT_SECONDS = 2.5  # a scene is not cut into shots shorter than this
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"})
# Stills are prepared at this multiple of the frame size: at least 1 + KEN_BURNS_MAX_ZOOM, so
# even the closest zoom never magnifies the photo, plus headroom that keeps the bicubic
# resampling equally sharp in every frame (measured: no visible sharpness flicker).
IMAGE_SUPERSAMPLE = 1.3
IMAGE_JPEG_QUALITY = 95
KEN_BURNS_ZOOM_PER_SECOND = 0.025
KEN_BURNS_MIN_ZOOM = 0.05
KEN_BURNS_MAX_ZOOM = 0.15
# Relative point of the picture that stays fixed while zooming; varied per shot.
KEN_BURNS_FOCUS: tuple[tuple[float, float], ...] = (
    (0.5, 0.5), (0.35, 0.4), (0.65, 0.45), (0.5, 0.3), (0.4, 0.6), (0.6, 0.55),
)
GRADIENT_DOWNSCALE = 4  # gradients are smooth: render small, upscale (much faster)
GRADIENT_SPEED = 0.012
GRADIENT_PALETTES: tuple[tuple[str, str], ...] = (
    ("0f2027", "2c5364"), ("141e30", "35577d"), ("200122", "6f0000"), ("0f0c29", "433c8c"),
    ("1d4350", "a43931"), ("000428", "004e92"), ("232526", "5a5f63"), ("3a1c71", "b0506e"),
    ("16222a", "3a6073"), ("2c3e50", "4ca1af"),
)

# One-pass EBU R128 normalisation of the narration (YouTube plays back at about -14 LUFS).
# Set to None to keep the narration level untouched.
NARRATION_LOUDNORM: str | None = "loudnorm=I=-14:TP=-1.5:LRA=11"
MUSIC_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac"})
MUSIC_FADE_IN_SECONDS = 1.5
MUSIC_FADE_OUT_SECONDS = 3.0

ASS_NAME = "captions.ass"  # subtitles are copied into the work dir under these names, so the
FONTS_DIR_NAME = "fonts"  # filter graph never contains a path that would need escaping

SEGMENT_TIMEOUT_BASE = 300.0  # seconds
SEGMENT_TIMEOUT_PER_SECOND = 30.0  # per second of scene
FINAL_TIMEOUT_BASE = 900.0
FINAL_TIMEOUT_PER_SECOND = 20.0  # per second of video
PROGRESS_LOG_INTERVAL = 30.0  # seconds between progress log lines of the final pass
DURATION_WARN_SECONDS = 0.1
DURATION_FAIL_SECONDS = 0.5


class RenderError(RuntimeError):
    """The video could not be rendered."""


@dataclass(frozen=True)
class _Spec:
    width: int
    height: int
    fps: int
    crf: int
    preset: str


@dataclass(frozen=True)
class _Source:
    """One input of a scene segment: a video clip or a prepared still image."""

    path: Path
    is_image: bool
    capacity: int | None  # frames the clip can provide without looping; None = unlimited (image)


@dataclass(frozen=True)
class _Shot:
    source: _Source
    frames: int
    loop: bool
    start: int = 0  # first frame of the clip that is shown (a repeated clip continues)


# --------------------------------------------------------------------------- public API
def render_video(
    narration: Narration,
    media: Sequence[SceneMedia],
    ass_path: Path | None,
    fmt: Format,
    cfg: Config,
    out_path: Path,
) -> Path:
    """Render the final video and return its absolute path.

    Args:
        narration: scene durations and the full narration audio (from :mod:`ytauto.tts`).
        media: footage per scene, matched to scenes by :attr:`SceneMedia.index`. Scenes
            without media, or with media that cannot be decoded, get a generated
            background.
        ass_path: ASS caption file to burn in (``None`` = no captions).
        fmt: ``"long"`` or ``"short"``; resolution and frame rate come from ``cfg.fmt(fmt)``.
        cfg: configuration (``cfg.render``: crf, preset, music, font file).
        out_path: destination MP4; parent directories are created, an existing file is
            replaced only once the new one is complete.

    Returns:
        The output path. The video lasts ``narration.total_duration`` (to within a frame).

    Raises:
        ValueError: invalid narration or configuration.
        FileNotFoundError: the narration audio or the caption file is missing.
        FFmpegError: ffmpeg failed in the final pass, or even a generated background
            could not be encoded.
        RenderError: the output failed its final checks.
    """
    spec = _spec(fmt, cfg)
    if not narration.scenes:
        raise ValueError("narration has no scenes to render")
    total = float(narration.total_duration)
    if not math.isfinite(total) or total <= 0:
        raise ValueError(f"narration.total_duration must be a positive number, got {narration.total_duration!r}")
    audio = Path(narration.full_audio_path).absolute()
    if not audio.is_file():
        raise FileNotFoundError(f"narration audio not found: {audio}")
    subs = Path(ass_path).absolute() if ass_path is not None else None
    if subs is not None and not subs.is_file():
        raise FileNotFoundError(f"caption file not found: {subs}")
    durations = [float(s.duration) for s in narration.scenes]
    _check_scene_timing(narration, durations, total)
    frames = scene_frame_counts(durations, total, spec.fps)

    out = Path(out_path).absolute()
    out.parent.mkdir(parents=True, exist_ok=True)
    by_index = _index_media(media)
    music = _pick_music(cfg)
    logger.info(
        "Rendering %s video: %d scene(s), %.2fs at %dx%d@%dfps, preset %s crf %d, captions: %s, music: %s",
        fmt, len(durations), total, spec.width, spec.height, spec.fps, spec.preset, spec.crf,
        subs.name if subs else "none", music.name if music else "none",
    )

    started = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix=f".{out.stem}.render-", dir=out.parent))
    succeeded = False
    try:
        segments: list[tuple[Path, int]] = []
        for pos, (scene, n_frames) in enumerate(zip(narration.scenes, frames, strict=True)):
            segment = workdir / f"seg_{pos:03d}.mp4"
            t0 = time.monotonic()
            used = _render_scene(pos, scene.index, by_index.get(scene.index), n_frames, spec, segment, workdir)
            logger.info(
                "Scene %d/%d (%.2fs, %d frames): %s, encoded in %.1fs",
                pos + 1, len(frames), n_frames / spec.fps, n_frames, used, time.monotonic() - t0,
            )
            segments.append((segment, n_frames))

        listing = _write_concat_list(workdir, segments, spec.fps)
        fonts = _stage_captions(subs, cfg, workdir) if subs is not None else False
        partial = workdir / "final.mp4"
        _final_pass_with_fallback(listing, audio, music, subs is not None, fonts, cfg, spec, total, workdir, partial)
        _verify_output(partial, spec, total)
        os.replace(partial, out)
        succeeded = True
    finally:
        if succeeded:
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            logger.error("Rendering failed; intermediate files kept for inspection in %s", workdir)

    logger.info(
        "Rendered %s (%.2fs, %.1f MB) in %.1fs", out, total, out.stat().st_size / 1e6, time.monotonic() - started
    )
    return out


def scene_frame_counts(durations: Sequence[float], total: float, fps: int) -> list[int]:
    """Split ``total`` seconds of video into whole-frame scene lengths.

    Scene boundaries are rounded from the cumulative durations, so every cut is
    within half a frame of its exact time and the error never accumulates. The last
    scene runs up to ``ceil(total * fps)`` frames so the video covers the whole
    narration. Every scene gets at least one frame.

    Raises:
        ValueError: no scenes, a negative/non-finite duration, or invalid total/fps.
    """
    if not durations:
        raise ValueError("at least one scene duration is required")
    if fps <= 0:
        raise ValueError(f"fps must be positive, got {fps}")
    if not math.isfinite(total) or total <= 0:
        raise ValueError(f"total duration must be positive, got {total!r}")
    for i, d in enumerate(durations):
        if not math.isfinite(d) or d < 0:
            raise ValueError(f"scene {i} has an invalid duration {d!r}")
    bounds = [0]
    elapsed = 0.0
    for d in durations[:-1]:
        elapsed += d
        bounds.append(round(elapsed * fps))
    bounds.append(math.ceil(total * fps - 1e-6))
    for i in range(1, len(bounds)):
        bounds[i] = max(bounds[i], bounds[i - 1] + 1)
    return [b - a for a, b in itertools.pairwise(bounds)]


def open_rgb_image(path: Path, min_size: tuple[int, int] | None = None) -> Image.Image:
    """Open an image as upright RGB: EXIF orientation applied, transparency flattened onto black.

    ``min_size`` lets large JPEGs decode at a reduced scale that still covers that size
    in either orientation. Raises whatever Pillow raises for unreadable files (OSError,
    ``PIL.Image.DecompressionBombError``, ...).
    """
    with Image.open(path) as im:
        if min_size is not None:
            side = max(min_size)
            im.draft("RGB", (side, side))
        upright = ImageOps.exif_transpose(im)  # always a new, fully loaded image
    if upright.mode in ("RGBA", "LA", "PA") or (upright.mode == "P" and "transparency" in upright.info):
        rgba = upright.convert("RGBA")
        flat = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
        flat.alpha_composite(rgba)
        return flat.convert("RGB")
    return upright.convert("RGB")


# --------------------------------------------------------------------------- validation
def _spec(fmt: Format, cfg: Config) -> _Spec:
    fc = cfg.fmt(fmt)  # ValueError for an unknown format
    width, height, fps = int(fc.width), int(fc.height), int(fc.fps)
    if width <= 0 or height <= 0 or width % 2 or height % 2:
        raise ValueError(f"{fmt} resolution must be positive and even (H.264 4:2:0), got {width}x{height}")
    if not 1 <= fps <= 120:
        raise ValueError(f"{fmt}.fps must be between 1 and 120, got {fps}")
    crf = int(cfg.render.crf)
    if not 0 <= crf <= 51:
        raise ValueError(f"render.crf must be between 0 and 51, got {crf}")
    preset = str(cfg.render.preset).strip().lower()
    if preset not in X264_PRESETS:
        raise ValueError(f"render.preset must be one of {sorted(X264_PRESETS)}, got {cfg.render.preset!r}")
    return _Spec(width, height, fps, crf, preset)


def _check_scene_timing(narration: Narration, durations: Sequence[float], total: float) -> None:
    summed = math.fsum(d for d in durations if math.isfinite(d))
    if abs(summed - total) > DURATION_WARN_SECONDS:
        logger.warning(
            "Scene durations add up to %.3fs but the narration is %.3fs; the last scene absorbs the difference",
            summed, total,
        )
    elapsed = 0.0
    for scene, d in zip(narration.scenes, durations, strict=True):
        if abs(scene.start - elapsed) > DURATION_WARN_SECONDS:
            logger.warning(
                "Scene %d starts at %.3fs but the durations before it add up to %.3fs; cuts follow the durations",
                scene.index, scene.start, elapsed,
            )
            break
        elapsed += d if math.isfinite(d) else 0.0


def _index_media(media: Sequence[SceneMedia]) -> dict[int, SceneMedia]:
    by_index: dict[int, SceneMedia] = {}
    for item in media:
        if item.index in by_index:
            logger.warning("Duplicate media for scene %d; using the first entry", item.index)
            continue
        by_index[item.index] = item
    return by_index


# --------------------------------------------------------------------------- segments
def _render_scene(
    pos: int, scene_index: int, item: SceneMedia | None, n_frames: int, spec: _Spec, out: Path, workdir: Path
) -> str:
    """Encode one scene segment; fall back to a generated background. Returns a description."""
    if item is None:
        logger.warning("Scene %d has no media; using a generated background", scene_index)
    else:
        try:
            used = _render_media_scene(pos, scene_index, item, n_frames, spec, out, workdir)
        except Exception as exc:  # any broken/odd input must not stop the render
            logger.warning(
                "Scene %d: could not render its %s media (%s: %s); using a generated background",
                scene_index, item.kind, type(exc).__name__, _first_line(exc),
            )
        else:
            if used is not None:
                return used
    _render_generated(pos, n_frames, spec, out)
    return "generated background"


def _render_media_scene(
    pos: int, scene_index: int, item: SceneMedia, n_frames: int, spec: _Spec, out: Path, workdir: Path
) -> str | None:
    """Encode a scene from its media files; ``None`` if none of them is usable."""
    sources: list[_Source] = []
    try:
        return _render_sources(pos, scene_index, item, n_frames, spec, out, workdir, sources)
    finally:  # prepared stills are large (2x the frame size): free the disk space right away
        for source in sources:
            if source.is_image:
                source.path.unlink(missing_ok=True)


def _render_sources(
    pos: int, scene_index: int, item: SceneMedia, n_frames: int, spec: _Spec, out: Path, workdir: Path,
    sources: list[_Source],
) -> str | None:
    """Collect the usable media of ``item`` into ``sources`` and encode the scene from them."""
    for k, raw in enumerate(item.paths):
        path = Path(raw).absolute()
        try:
            if item.kind == "image" or path.suffix.lower() in IMAGE_EXTENSIONS:
                prepared = workdir / f"img_{pos:03d}_{k:02d}.jpg"
                _prepare_image(path, prepared, spec)
                sources.append(_Source(prepared, is_image=True, capacity=None))
            else:
                info = probe_media(path)
                if not info.has_video:
                    raise RenderError("no video stream")
                if not info.duration:
                    raise RenderError("unknown duration")
                capacity = max(1, math.floor(info.duration * spec.fps) - 1)  # 1 frame of slack
                sources.append(_Source(path, is_image=False, capacity=capacity))
        except Exception as exc:  # skip this file, try the others
            logger.warning(
                "Scene %d: skipping unusable media file %s (%s: %s)",
                scene_index, path, type(exc).__name__, _first_line(exc),
            )
    if not sources:
        if item.paths:
            logger.warning(
                "Scene %d: none of its %d media file(s) is usable; using a generated background",
                scene_index, len(item.paths),
            )
        return None

    shots = _plan_shots(sources, n_frames, spec.fps)
    _encode_shots(pos, shots, n_frames, spec, out)
    clips = sum(1 for s in shots if not s.source.is_image)
    images = len(shots) - clips
    looped = sum(1 for s in shots if s.loop)
    parts = [f"{clips} clip(s)"] if clips else []
    if images:
        parts.append(f"{images} image(s)")
    if looped:
        parts.append("looped")
    return f"{item.kind} media: " + ", ".join(parts)


def _plan_shots(sources: Sequence[_Source], n_frames: int, fps: int) -> list[_Shot]:
    """Split ``n_frames`` across the sources, in order.

    Uses about one source per :data:`MIN_SHOT_SECONDS` (more if the chosen clips are
    too short) and shares frames equally, capping each clip at its own length. If all
    clips together are still too short, the longest clip is looped. A clip that appears
    more than once starts each further shot where its previous shot ended (see
    :func:`_clip_start`).
    """
    wanted = max(1, min(len(sources), n_frames, math.floor(n_frames / (MIN_SHOT_SECONDS * fps))))
    chosen = list(sources[:wanted])
    for extra in sources[wanted:]:
        if _capacity(chosen) >= n_frames:
            break
        chosen.append(extra)

    alloc = [0] * len(chosen)
    remaining = n_frames
    open_slots = list(range(len(chosen)))
    while remaining > 0 and open_slots:  # water-filling: equal shares, capped by clip length
        share = max(1, remaining // len(open_slots))
        for i in list(open_slots):
            cap = chosen[i].capacity
            room = remaining if cap is None else cap - alloc[i]
            give = min(share, room, remaining)
            alloc[i] += give
            remaining -= give
            if cap is not None and alloc[i] >= cap:
                open_slots.remove(i)
            if remaining == 0:
                break
    if remaining > 0:  # every clip is used to its end: loop the longest one
        longest = max(range(len(chosen)), key=lambda i: chosen[i].capacity or 0)
        alloc[longest] += remaining

    shots: list[_Shot] = []
    position: dict[Path, int] = {}  # per clip file: where its next shot continues
    for src, frames in zip(chosen, alloc, strict=True):
        if frames <= 0:
            continue
        cap = src.capacity
        if cap is None:  # still image
            shots.append(_Shot(src, frames, loop=False))
        elif frames > cap:  # looped from the start; the clip is used up
            shots.append(_Shot(src, frames, loop=True))
            position[src.path] = 0
        else:
            start = _clip_start(position.get(src.path, 0), frames, cap)
            shots.append(_Shot(src, frames, loop=False, start=start))
            end = start + frames
            position[src.path] = 0 if end >= cap else end
    return shots


def _clip_start(position: int, frames: int, capacity: int) -> int:
    """First frame of a ``frames``-long shot of a clip whose earlier shots ended at ``position``.

    The shot continues at ``position`` when the rest of the clip is long enough. Otherwise
    it ends with the clip's last frame, so the footage not shown yet is still included
    (some of it is then shown again).
    """
    if position + frames <= capacity:
        return position
    return max(0, capacity - frames)


def _capacity(sources: Sequence[_Source]) -> float:
    return math.inf if any(s.capacity is None for s in sources) else sum(s.capacity or 0 for s in sources)


def _encode_shots(pos: int, shots: Sequence[_Shot], n_frames: int, spec: _Spec, out: Path) -> None:
    inputs: list[str] = []
    chains: list[str] = []
    for j, shot in enumerate(shots):
        if shot.source.is_image:
            inputs += ["-i", str(shot.source.path)]  # one frame; _ken_burns repeats it
            chains.append(f"[{j}:v:0]{_ken_burns(pos + j, shot.frames, spec)},{_shot_tail(shot.frames, spec)}[s{j}]")
        else:
            if shot.loop:
                inputs += ["-stream_loop", "-1"]
            elif shot.start > 0:  # never combined with -stream_loop: later loops would not restart at 0
                inputs += ["-ss", _seek_seconds(shot.start, spec.fps)]
            # Limit how much is decoded; the filter graph cuts the exact frame count.
            inputs += ["-t", f"{shot.frames / spec.fps + 1.0:.3f}", "-i", str(shot.source.path)]
            # Cover + centre crop. Cropping to the frame's aspect ratio *before* scaling gives the
            # same picture as scale(increase)+crop but never upscales pixels that are then
            # thrown away (a 4K landscape clip for a 1080x1920 short is ~4x faster this way).
            w, h = spec.width, spec.height
            cover = (
                f"crop=w='min(iw,ih*{w}/{h})':h='min(ih,iw*{h}/{w})',"
                f"scale={w}:{h}:{TO_BT709},format=yuv420p,setsar=1"
            )
            chains.append(f"[{j}:v:0]{cover},{_shot_tail(shot.frames, spec)}[s{j}]")
    if len(shots) == 1:
        chains.append("[s0]format=yuv420p[out]")
    else:
        joined = "".join(f"[s{j}]" for j in range(len(shots)))
        chains.append(f"{joined}concat=n={len(shots)}:v=1:a=0,format=yuv420p[out]")
    _encode_segment([*inputs, "-filter_complex", ";".join(chains)], n_frames, spec, out)


def _seek_seconds(frame: int, fps: int) -> str:
    """``-ss`` value for output frame ``frame``, rounded down to the microsecond.

    Rounding down keeps the seek at or before the frame's timestamp, so ffmpeg's accurate
    input seek starts exactly at that frame instead of one frame later.
    """
    return f"{math.floor(frame * 1_000_000 / fps) / 1_000_000:.6f}"


def _shot_tail(frames: int, spec: _Spec) -> str:
    """Constant frame rate, then exactly ``frames`` frames (the last frame is repeated if
    the source ends early), with timestamps starting at zero."""
    return f"fps={spec.fps},tpad=stop_mode=clone:stop=-1,trim=end_frame={frames},setpts=PTS-STARTPTS"


def _ken_burns(variant: int, frames: int, spec: _Spec) -> str:
    """Filter chain turning one prepared still (:func:`_prepare_image`) into ``frames`` frames
    of a slow zoom at the frame size: in for even ``variant`` values, out for odd ones,
    around the point ``KEN_BURNS_FOCUS[variant]`` of the picture.

    The ``perspective`` filter maps the visible window (a sub-pixel rectangle that shrinks
    or grows a little every frame) onto the frame with bicubic interpolation, so the picture
    moves smoothly. ``zoompan`` can only place its crop window on whole pixels, which shows
    as jitter in a slow zoom; it is the fallback for an ffmpeg without ``perspective``
    (a filter of GPL builds, like the libx264 encoder this module needs anyway).
    """
    seconds = frames / spec.fps
    zoom = min(KEN_BURNS_MAX_ZOOM, max(KEN_BURNS_MIN_ZOOM, KEN_BURNS_ZOOM_PER_SECOND * seconds))
    last = max(frames - 1, 1)
    zoom_in = variant % 2 == 0
    fx, fy = KEN_BURNS_FOCUS[variant % len(KEN_BURNS_FOCUS)]
    if not has_filter("perspective"):
        z = f"1+{zoom:.6f}*on/{last}" if zoom_in else f"{1 + zoom:.6f}-{zoom:.6f}*on/{last}"
        # yuv444p: zoompan then moves in 1-pixel (not 2-pixel) steps.
        return (
            f"scale={TO_BT709},format=yuv444p,"
            f"zoompan=z='{z}':x='(iw-iw/zoom)*{fx:.3f}':y='(ih-ih/zoom)*{fy:.3f}'"
            f":d={frames}:s={spec.width}x{spec.height}:fps={spec.fps},setsar=1,format=yuv420p"
        )
    # perspective counts its input frames from 1 ("in"); W and H are the still's size.
    z = f"(1+{zoom:.6f}*(in-1)/{last})" if zoom_in else f"({1 + zoom:.6f}-{zoom:.6f}*(in-1)/{last})"
    # The visible window is W/z x H/z source pixels, placed so the focus point stays where
    # it is. perspective sends these source coordinates to the output's corner pixels, so
    # 0.5*(1/z-1) shifts the window from pixel edges to pixel centres (no drift).
    left = f"((W-W/{z})*{fx:.6f}+0.5*(1/{z}-1))"
    top = f"((H-H/{z})*{fy:.6f}+0.5*(1/{z}-1))"
    right = f"({left}+W/{z})"
    bottom = f"({top}+H/{z})"
    window = (
        f"perspective=x0='{left}':y0='{top}':x1='{right}':y1='{top}'"
        f":x2='{left}':y2='{bottom}':x3='{right}':y3='{bottom}'"
        ":interpolation=cubic:sense=source:eval=frame"
    )
    # The still is converted once, then repeated (loop) as a constant-rate frame sequence.
    return (
        f"scale={TO_BT709},format=yuv420p,loop=loop={frames - 1}:size=1:start=0,"
        f"settb=1/{spec.fps},setpts=N,{window},"
        f"scale={spec.width}:{spec.height}:flags=bicubic,setsar=1,format=yuv420p"
    )


def _image_size(spec: _Spec) -> tuple[int, int]:
    """Size of a prepared still: :data:`IMAGE_SUPERSAMPLE` x the frame size, rounded to even."""
    return (
        2 * max(1, round(spec.width * IMAGE_SUPERSAMPLE / 2)),
        2 * max(1, round(spec.height * IMAGE_SUPERSAMPLE / 2)),
    )


def _prepare_image(src: Path, dst: Path, spec: _Spec) -> None:
    """Upright RGB, cover-scaled and centre-cropped to :func:`_image_size`, as JPEG."""
    size = _image_size(spec)
    image = open_rgb_image(src, min_size=size)
    fitted = ImageOps.fit(image, size, method=Image.Resampling.LANCZOS)
    fitted.save(dst, "JPEG", quality=IMAGE_JPEG_QUALITY, subsampling=0)


def _render_generated(pos: int, n_frames: int, spec: _Spec, out: Path) -> None:
    """Animated gradient background (never depends on downloaded media)."""
    c0, c1 = GRADIENT_PALETTES[pos % len(GRADIENT_PALETTES)]
    gw = max(16, spec.width // GRADIENT_DOWNSCALE // 2 * 2)
    gh = max(16, spec.height // GRADIENT_DOWNSCALE // 2 * 2)
    if has_filter("gradients"):
        source = (
            f"gradients=s={gw}x{gh}:r={spec.fps}:c0=0x{c0}:c1=0x{c1}:nb_colors=2"
            f":speed={GRADIENT_SPEED}:seed={1000 + pos}"
        )
    else:  # very old ffmpeg: a slowly hue-shifting solid colour
        source = f"color=c=0x{c1}:s={gw}x{gh}:r={spec.fps},hue=h=40*sin(2*PI*t/12)"
    chain = (
        f"[0:v:0]scale={spec.width}:{spec.height}:flags=bicubic:{TO_BT709},format=yuv420p,"
        f"vignette=angle=PI/5,setsar=1,{_shot_tail(n_frames, spec)},format=yuv420p[out]"
    )
    seconds = n_frames / spec.fps + 1.0
    _encode_segment(
        ["-f", "lavfi", "-t", f"{seconds:.3f}", "-i", source, "-filter_complex", chain], n_frames, spec, out
    )


def _encode_segment(input_args: list[str], n_frames: int, spec: _Spec, out: Path) -> None:
    out.unlink(missing_ok=True)
    seconds = n_frames / spec.fps
    run_ffmpeg(
        [
            *input_args,
            "-map", "[out]", "-an", "-sn", "-dn", "-map_metadata", "-1",
            "-c:v", "libx264", "-preset", spec.preset, "-crf", str(spec.crf), "-profile:v", "high",
            "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-r", str(spec.fps), "-frames:v", str(n_frames),
            "-f", "mp4", str(out),
        ],
        timeout=SEGMENT_TIMEOUT_BASE + SEGMENT_TIMEOUT_PER_SECOND * seconds,
    )
    if not out.is_file() or out.stat().st_size == 0:
        raise RenderError(f"ffmpeg produced no segment file {out.name}")


def _write_concat_list(workdir: Path, segments: Sequence[tuple[Path, int]], fps: int) -> Path:
    lines = ["ffconcat version 1.0"]
    for segment, n_frames in segments:
        lines.append(f"file '{segment.name}'")  # plain names (seg_NNN.mp4): no quoting needed
        lines.append(f"duration {n_frames / fps:.6f}")
    listing = workdir / "segments.ffconcat"
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return listing


# --------------------------------------------------------------------------- final pass
def _pick_music(cfg: Config) -> Path | None:
    """A random usable audio file from ``cfg.render.music_dir``, or ``None``."""
    volume = float(cfg.render.music_volume)
    if not math.isfinite(volume) or volume <= 0:
        logger.debug("Background music disabled (render.music_volume=%r)", cfg.render.music_volume)
        return None
    music_dir = Path(cfg.render.music_dir).expanduser()
    if not music_dir.is_dir():
        logger.info("No background music: %s is not a directory", music_dir)
        return None
    try:
        files = sorted(
            p for p in music_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in MUSIC_EXTENSIONS
        )
    except OSError as exc:
        logger.warning("Cannot list music directory %s: %s", music_dir, exc)
        return None
    if not files:
        logger.info("No background music: no audio files in %s", music_dir)
        return None
    for candidate in random.sample(files, len(files)):
        try:
            info = probe_media(candidate)
        except (OSError, FFmpegError) as exc:
            logger.warning("Skipping unreadable music file %s: %s", candidate, _first_line(exc))
            continue
        if info.has_audio and info.duration and info.duration >= 1.0:
            return candidate.absolute()
        logger.warning("Skipping music file %s: no audio or shorter than 1s", candidate)
    logger.warning("No usable background music in %s", music_dir)
    return None


def _stage_captions(subs: Path, cfg: Config, workdir: Path) -> bool:
    """Copy the captions (and the configured font) into the work dir; True if fonts were staged."""
    shutil.copyfile(subs, workdir / ASS_NAME)
    font_file = cfg.render.font_file
    if font_file is None:
        return False
    font = Path(font_file).expanduser().absolute()
    if not font.is_file():
        logger.warning("render.font_file %s not found; captions use system fonts", font)
        return False
    fonts_dir = workdir / FONTS_DIR_NAME
    fonts_dir.mkdir(exist_ok=True)
    shutil.copyfile(font, fonts_dir / font.name)
    return True


def _final_pass_with_fallback(
    listing: Path, audio: Path, music: Path | None, captions: bool, fonts: bool,
    cfg: Config, spec: _Spec, total: float, workdir: Path, out: Path,
) -> None:
    try:
        _final_pass(listing, audio, music, captions, fonts, cfg, spec, total, workdir, out)
    except FFmpegError as exc:
        if music is None or exc.timed_out:
            raise
        logger.warning(
            "Final pass with background music %s failed (%s); retrying without music", music.name, _first_line(exc)
        )
        _final_pass(listing, audio, None, captions, fonts, cfg, spec, total, workdir, out)


def _final_pass(
    listing: Path, audio: Path, music: Path | None, captions: bool, fonts: bool,
    cfg: Config, spec: _Spec, total: float, workdir: Path, out: Path,
) -> None:
    video = "[0:v:0]"
    if captions:
        video += f"ass=filename={ASS_NAME}" + (f":fontsdir={FONTS_DIR_NAME}" if fonts else "") + ","
    video += "format=yuv420p[v]"

    stereo = f"aresample={AUDIO_SAMPLE_RATE},aformat=sample_rates={AUDIO_SAMPLE_RATE}:channel_layouts=stereo"
    # Narration: fill any timestamp gap in the source with silence (starting at 0), normalise,
    # then renumber timestamps by sample count. The renumbering is required: one-pass loudnorm
    # in ffmpeg 6.1 emits a ~0.1 s timestamp jump when its 3 s look-ahead fills, which would
    # otherwise put all later speech out of sync. Finally pad so it is never shorter than the video.
    narration = f"[1:a:0]aresample={AUDIO_SAMPLE_RATE}:async=1:first_pts=0,"
    narration += f"{NARRATION_LOUDNORM}," if NARRATION_LOUDNORM else ""
    narration += f"{stereo},asetpts=N/SR/TB,apad=whole_dur={total:.6f}"

    inputs = ["-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(audio)]
    if music is None:
        graph = [video, narration + "[a]"]
    else:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        fade_in = min(MUSIC_FADE_IN_SECONDS, total / 4)
        fade_out = min(MUSIC_FADE_OUT_SECONDS, total / 4)
        bed = (
            f"[2:a:0]{stereo},volume={float(cfg.render.music_volume):.4f},"
            f"afade=t=in:d={fade_in:.3f},afade=t=out:st={total - fade_out:.3f}:d={fade_out:.3f}[music]"
        )
        mix = "[voice][music]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]"
        graph = [video, narration + "[voice]", bed, mix]

    out.unlink(missing_ok=True)
    reporter = _ProgressLog(total)
    logger.info("Final pass: captions, audio mix and encode of %.1fs of video", total)
    t0 = time.monotonic()
    run_ffmpeg(
        [
            *inputs,
            "-filter_complex", ";".join(graph),
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", spec.preset, "-crf", str(spec.crf), "-profile:v", "high",
            "-pix_fmt", "yuv420p", *COLOR_ARGS,
            "-r", str(spec.fps), "-g", str(spec.fps * KEYFRAME_INTERVAL_SECONDS),
            "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_SAMPLE_RATE), "-ac", "2",
            "-t", f"{total:.6f}",
            "-map_metadata", "-1", "-map_chapters", "-1", "-max_muxing_queue_size", "1024",
            "-movflags", "+faststart", "-f", "mp4", str(out),
        ],
        timeout=FINAL_TIMEOUT_BASE + FINAL_TIMEOUT_PER_SECOND * total,
        cwd=workdir,  # the ass filter gets bare file names: no filter-graph escaping needed
        progress=reporter,
    )
    logger.info("Final pass done in %.1fs", time.monotonic() - t0)


class _ProgressLog:
    """Log final-pass progress at most every PROGRESS_LOG_INTERVAL seconds."""

    def __init__(self, total: float) -> None:
        self.total = total
        self.last = time.monotonic()

    def __call__(self, seconds: float) -> None:
        now = time.monotonic()
        if now - self.last >= PROGRESS_LOG_INTERVAL:
            self.last = now
            pct = min(100.0, 100.0 * seconds / self.total) if self.total > 0 else 0.0
            logger.info("Final pass: %.0f%% (%.1fs of %.1fs)", pct, seconds, self.total)


def _verify_output(path: Path, spec: _Spec, total: float) -> None:
    try:
        info = probe_media(path)
    except (OSError, FFmpegError) as exc:
        raise RenderError(f"the rendered file cannot be read: {exc}") from exc
    if not info.has_video or not info.has_audio:
        raise RenderError(f"the rendered file lacks a {'video' if not info.has_video else 'audio'} stream")
    if (info.width, info.height) != (spec.width, spec.height):
        raise RenderError(f"rendered at {info.width}x{info.height}, expected {spec.width}x{spec.height}")
    if info.duration is None:
        raise RenderError("the rendered file has no duration")
    diff = abs(info.duration - total)
    if diff > DURATION_FAIL_SECONDS:
        raise RenderError(f"rendered video is {info.duration:.3f}s but the narration is {total:.3f}s")
    if diff > DURATION_WARN_SECONDS:
        logger.warning("Rendered video is %.3fs, narration is %.3fs", info.duration, total)


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__
