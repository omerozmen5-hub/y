"""Tests for ytauto.render and ytauto.ffmpeg_utils, rendering for real with ffmpeg/libass."""
from __future__ import annotations

import array
import itertools
import json
import logging
import math
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageStat

from ytauto import ffmpeg_utils, render
from ytauto.config import Config
from ytauto.ffmpeg_utils import (
    FFmpegError,
    has_audio_stream,
    has_filter,
    has_video_stream,
    probe_duration,
    probe_media,
    run_ffmpeg,
)
from ytauto.models import Narration, SceneAudio, SceneMedia
from ytauto.render import render_video, scene_frame_counts

needs_ffmpeg = pytest.mark.skipif(not ffmpeg_utils.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
DEJAVU_BOLD = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


# ----------------------------------------------------------------------------- helpers
def ffprobe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate,sample_rate,channels,color_space"
         ":format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    data = json.loads(out)
    streams = {s["codec_type"]: s for s in data["streams"]}
    return {"video": streams.get("video"), "audio": streams.get("audio"), "duration": float(data["format"]["duration"])}


def frame_at(video: Path, seconds: float) -> Image.Image:
    png = video.with_name(f"{video.stem}_{int(seconds * 1000)}ms.png")
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{seconds:.3f}",
         "-i", str(video), "-frames:v", "1", "-update", "1", str(png)],
        check=True, capture_output=True,
    )
    with Image.open(png) as im:
        return im.convert("RGB")


def mean_rgb(image: Image.Image) -> tuple[float, float, float]:
    r, g, b = ImageStat.Stat(image).mean
    return r, g, b


def audio_rms(video: Path, start: float = 0.0, end: float | None = None) -> float:
    """RMS (0..1) of the mono-mixed audio between ``start`` and ``end`` seconds."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-ss", f"{start:.3f}"]
    if end is not None:
        cmd += ["-t", f"{end - start:.3f}"]
    cmd += ["-i", str(video), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-c:a", "pcm_s16le", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0


def write_ass(path: Path, width: int, height: int, events: list[str]) -> Path:
    """A minimal ASS file: style "Box" (opaque white, no outline) and "Text" (white, outlined)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "YCbCr Matrix: None",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
        "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        "Style: Box,DejaVu Sans,20,&H00FFFFFF,&H00FFFFFF,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
        f"Style: Text,DejaVu Sans,{height // 6},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
        "-1,0,0,0,100,100,0,0,1,2,0,5,10,10,10,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    path.write_text("\n".join(header + events) + "\n", encoding="utf-8")
    return path


def full_frame_box(width: int, height: int, start: str, end: str) -> str:
    return (
        f"Dialogue: 0,{start},{end},Box,,0,0,0,,"
        f"{{\\an7\\pos(0,0)\\p1}}m 0 0 l {width} 0 {width} {height} 0 {height}{{\\p0}}"
    )


def make_clip(path: Path, seconds: float, size: str = "320x240", rate: int = 25) -> Path:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc2=s={size}:r={rate}:d={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", str(path)],
        check=True, capture_output=True,
    )
    return path


def dummy_narration(tmp_path: Path, durations: list[float], total: float | None = None) -> Narration:
    """Narration for argument validation tests (the audio file exists but is not real audio)."""
    audio = tmp_path / "narration.m4a"
    audio.write_bytes(b"not audio")
    scenes, start = [], 0.0
    for i, d in enumerate(durations):
        scenes.append(SceneAudio(index=i, audio_path=audio, start=start, duration=d))
        start += d
    return Narration(scenes=scenes, words=[], full_audio_path=audio, total_duration=start if total is None else total)


# ----------------------------------------------------------------------------- scene_frame_counts
def test_scene_frame_counts_cuts_within_half_a_frame() -> None:
    fps = 30
    durations = [1 / 3, 0.51, 2.71, 0.04, 1.0, 7.123]
    total = math.fsum(durations)
    counts = scene_frame_counts(durations, total, fps)
    assert len(counts) == len(durations)
    assert all(c >= 1 for c in counts)
    assert sum(counts) == math.ceil(total * fps - 1e-6)
    cuts = list(itertools.accumulate(counts))[:-1]
    exact = list(itertools.accumulate(durations))[:-1]
    for cut, t in zip(cuts, exact, strict=True):
        assert abs(cut / fps - t) <= 0.5 / fps + 1e-9


def test_scene_frame_counts_gives_every_scene_a_frame() -> None:
    assert scene_frame_counts([0.001, 1.0], 1.001, 30) == [1, 30]
    assert scene_frame_counts([2.0], 2.0, 30) == [60]
    # The total wins over the scene durations for the end of the video.
    assert sum(scene_frame_counts([1.0, 1.0], 2.5, 30)) == 75


@pytest.mark.parametrize(
    ("durations", "total", "fps"),
    [([], 1.0, 30), ([1.0, -0.1], 1.0, 30), ([float("nan")], 1.0, 30), ([1.0], 0.0, 30), ([1.0], 1.0, 0)],
)
def test_scene_frame_counts_rejects_invalid_input(durations: list[float], total: float, fps: int) -> None:
    with pytest.raises(ValueError):
        scene_frame_counts(durations, total, fps)


# ----------------------------------------------------------------------------- shot planning
def clip(capacity: int) -> render._Source:
    return render._Source(Path(f"/clip_{capacity}.mp4"), is_image=False, capacity=capacity)


def test_plan_shots_shares_frames_and_respects_clip_length() -> None:
    # 2 shots wanted (150 frames / 75), but those clips are too short together: a third is added.
    # Equal shares of 50, capped by length; the 30 frames the 20-frame clip cannot take go to the first.
    shots = render._plan_shots([clip(100), clip(20), clip(50)], 150, 30)
    assert [s.frames for s in shots] == [80, 20, 50]
    assert not any(s.loop for s in shots)


def test_plan_shots_loops_longest_clip_when_all_are_too_short() -> None:
    shots = render._plan_shots([clip(10), clip(30)], 100, 30)
    assert [(s.frames, s.loop) for s in shots] == [(10, False), (90, True)]


def test_plan_shots_images_absorb_the_rest_and_short_scenes_use_one_source() -> None:
    image = render._Source(Path("/still.jpg"), is_image=True, capacity=None)
    shots = render._plan_shots([image, clip(10)], 200, 30)
    assert [s.frames for s in shots] == [190, 10]
    assert [s.frames for s in render._plan_shots([clip(100), clip(100), clip(100)], 40, 30)] == [40]


def test_plan_shots_continues_a_repeated_clip_where_it_left_off() -> None:
    long_clip = render._Source(Path("/long.mp4"), is_image=False, capacity=899)
    shots = render._plan_shots([long_clip, long_clip, long_clip], 450, 30)
    assert [(s.frames, s.start, s.loop) for s in shots] == [(150, 0, False), (150, 150, False), (150, 300, False)]


def test_plan_shots_repeated_short_clip_shows_its_unseen_end() -> None:
    a = render._Source(Path("/a.mp4"), is_image=False, capacity=299)
    b = render._Source(Path("/b.mp4"), is_image=False, capacity=89)
    shots = render._plan_shots([a, b, a], 600, 30)
    assert [(s.source.path.name, s.frames, s.start) for s in shots] == [
        ("a.mp4", 256, 0), ("b.mp4", 89, 0), ("a.mp4", 255, 44)  # 44 + 255 = 299: ends with the clip's end
    ]
    assert all(s.start + s.frames <= s.source.capacity for s in shots if s.source.capacity)


def test_seek_seconds_never_rounds_past_the_frame() -> None:
    assert render._seek_seconds(2, 3) == "0.666666"
    assert render._seek_seconds(100, 30) == "3.333333"
    assert render._seek_seconds(150, 30) == "5.000000"


def frame_lumas(video: Path) -> list[float]:
    """Mean Y (luma code value) of every frame, scaled to 8x8 yuv420p (64 Y + 16 U + 16 V bytes)."""
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(video),
         "-vf", "scale=8:8", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"],
        check=True, capture_output=True,
    ).stdout
    return [sum(raw[i : i + 64]) / 64 for i in range(0, len(raw) - 95, 96)]


@needs_ffmpeg
def test_repeated_clip_is_continued_not_restarted(
    cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path
) -> None:
    # A 10 s clip whose brightness grows with its frame number, listed 3 times for a 7.5 s scene
    # (as media.py does when footage is scarce): the 3 shots must show 0-2.5 s, 2.5-5 s and
    # 5-7.5 s of it, so the brightness keeps rising instead of jumping back at each cut.
    clip_path = tmp_path / "ramp.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=c=black:s=320x180:r=30:d=10,format=gray,geq=lum='16+floor(N*0.7)'",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
         *render.COLOR_ARGS, str(clip_path)],
        check=True, capture_output=True,
    )
    narration = make_narration([7.5])
    out = render_video(
        narration, [SceneMedia(index=0, paths=[clip_path] * 3, kind="video")], None, "long", cfg,
        tmp_path / "continued.mp4",
    )
    lumas = frame_lumas(out)
    assert len(lumas) == 225
    steps = [b - a for a, b in itertools.pairwise(lumas)]
    assert min(steps) > -3  # never jumps back (a restart would drop by about 50)
    # Frame for frame the same picture as the first 7.5 s of the clip.
    source = frame_lumas(clip_path)[:225]
    assert max(abs(a - b) for a, b in zip(lumas, source, strict=True)) <= 3


def spot_image(path: Path, size: tuple[int, int], spot: tuple[float, float], sigma: float = 4.0) -> Path:
    """Black RGB image with a Gaussian spot centred on ``spot`` (relative continuous coordinates)."""
    width, height = size
    image = Image.new("RGB", size)
    cx, cy = spot[0] * width, spot[1] * height
    reach = int(5 * sigma) + 1
    for y in range(max(0, int(cy) - reach), min(height, int(cy) + reach + 1)):
        for x in range(max(0, int(cx) - reach), min(width, int(cx) + reach + 1)):
            level = 235 * math.exp(-((x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2) / (2 * sigma**2))
            image.putpixel((x, y), (round(level),) * 3)
    image.save(path)
    return path


def spot_centres(video: Path, width: int, height: int, near: tuple[float, float], reach: int) -> list[tuple[float, float]]:
    """Per frame: luma-weighted centre (continuous pixel coordinates) of the bright spot near ``near``."""
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(video),
         "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"],
        check=True, capture_output=True,
    ).stdout
    frame_bytes = width * height * 3 // 2  # Y plane first
    x0, x1 = max(0, round(near[0]) - reach), min(width, round(near[0]) + reach)
    y0, y1 = max(0, round(near[1]) - reach), min(height, round(near[1]) + reach)
    centres = []
    for start in range(0, len(raw) - frame_bytes + 1, frame_bytes):
        total = sx = sy = 0.0
        for y in range(y0, y1):
            row = start + y * width
            for x in range(x0, x1):
                weight = max(0, raw[row + x] - 16)  # 16 = black in limited range
                total += weight
                sx += weight * (x + 0.5)
                sy += weight * (y + 0.5)
        centres.append((sx / total, sy / total))
    return centres


@needs_ffmpeg
@pytest.mark.parametrize("variant", [0, 3])  # zoom in around the centre; zoom out around (0.65, 0.45)
def test_ken_burns_moves_smoothly(variant: int, tmp_path: Path) -> None:
    # A slow zoom moves a spot near the edge by well under a pixel per frame. It must follow
    # the exact zoom path at sub-pixel accuracy: zoompan only moves its window in whole
    # pixels of the still, which makes such a spot stand still and then jump (jitter).
    spec = render._Spec(320, 180, 30, 1, "ultrafast")
    frames, spot = 60, (0.8, 0.5)
    prepared = tmp_path / "prepared.jpg"
    render._prepare_image(spot_image(tmp_path / "spot.png", (640, 360), spot), prepared, spec)
    out = tmp_path / "ken_burns.mp4"
    shot = render._Shot(render._Source(prepared, is_image=True, capacity=None), frames, loop=False)
    render._encode_shots(variant, [shot], frames, spec, out)

    zoom = max(render.KEN_BURNS_MIN_ZOOM, render.KEN_BURNS_ZOOM_PER_SECOND * frames / spec.fps)
    fx, fy = render.KEN_BURNS_FOCUS[variant]
    expected = []
    for n in range(frames):
        z = 1 + zoom * n / (frames - 1) if variant % 2 == 0 else 1 + zoom - zoom * n / (frames - 1)
        # The focus point stays put; everything else moves away from it in proportion to z.
        expected.append((spec.width * (fx + (spot[0] - fx) * z), spec.height * (fy + (spot[1] - fy) * z)))
    middle = expected[frames // 2]
    measured = spot_centres(out, spec.width, spec.height, middle, reach=14)
    assert len(measured) == frames

    for axis in (0, 1):
        errors = [m[axis] - e[axis] for m, e in zip(measured, expected, strict=True)]
        bias = sum(errors) / frames
        assert abs(bias) < 0.3  # the picture is framed where it should be
        assert max(abs(err - bias) for err in errors) < 0.12  # and follows the zoom without jitter


@needs_ffmpeg
def test_ken_burns_without_perspective_filter_uses_zoompan(
    cfg: Config, make_narration: Callable[..., Narration], test_image: Path, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_has_filter = render.has_filter
    monkeypatch.setattr(render, "has_filter", lambda name: name != "perspective" and real_has_filter(name))
    assert "zoompan=" in render._ken_burns(0, 30, render._spec("long", cfg))
    out = render_video(
        make_narration([1.5]), [SceneMedia(index=0, paths=[test_image], kind="image")], None, "long", cfg,
        tmp_path / "zoompan.mp4",
    )
    assert ffprobe(out)["duration"] == pytest.approx(1.5, abs=0.15)
    assert frame_at(out, 0.1).tobytes() != frame_at(out, 1.3).tobytes()  # still zooming


# ----------------------------------------------------------------------------- ffmpeg_utils
@needs_ffmpeg
def test_probe_helpers(
    test_video: Path, test_image: Path, make_sine_audio: Callable[..., Path], tmp_path: Path
) -> None:
    info = probe_media(test_video)
    assert info.has_video and info.has_audio
    assert (info.width, info.height) == (1280, 720)
    assert info.duration == pytest.approx(5.0, abs=0.1)
    assert probe_duration(test_video) == pytest.approx(5.0, abs=0.1)
    assert has_audio_stream(test_video) and not has_audio_stream(test_image)
    audio = make_sine_audio(1.0)
    assert has_audio_stream(audio) and not has_video_stream(audio)
    assert probe_duration(audio) == pytest.approx(1.0, abs=0.05)
    assert has_filter("ass") and has_filter("perspective") and not has_filter("no-such-filter")

    with pytest.raises(FileNotFoundError):
        probe_media(tmp_path / "missing.mp4")
    garbage = tmp_path / "garbage.mp4"
    garbage.write_bytes(b"\x00not a video" * 64)
    with pytest.raises(FFmpegError):
        probe_duration(garbage)


@needs_ffmpeg
def test_run_ffmpeg_failure_carries_stderr(tmp_path: Path) -> None:
    missing = tmp_path / "missing_input.mp4"
    with pytest.raises(FFmpegError) as err:
        run_ffmpeg(["-i", str(missing), str(tmp_path / "out.mp4")])
    assert "missing_input.mp4" in str(err.value)
    assert err.value.returncode not in (0, None) and not err.value.timed_out
    assert err.value.cmd[:6] == ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]


@needs_ffmpeg
@pytest.mark.parametrize("with_progress", [False, True])
def test_run_ffmpeg_timeout(with_progress: bool) -> None:
    started = time.monotonic()
    with pytest.raises(FFmpegError) as err:
        run_ffmpeg(
            ["-re", "-f", "lavfi", "-i", "testsrc2=s=64x64:d=30", "-f", "null", "-"],
            timeout=0.5, progress=(lambda s: None) if with_progress else None,
        )
    assert err.value.timed_out and "timed out" in str(err.value)
    assert time.monotonic() - started < 10


@needs_ffmpeg
def test_run_ffmpeg_reports_progress(tmp_path: Path) -> None:
    seen: list[float] = []
    run_ffmpeg(
        ["-f", "lavfi", "-i", "testsrc2=s=64x64:r=25:d=2", "-c:v", "libx264", "-preset", "ultrafast",
         str(tmp_path / "p.mp4")],
        progress=seen.append,
    )
    assert seen and seen[-1] == pytest.approx(2.0, abs=0.2)
    assert seen == sorted(seen)


@pytest.mark.parametrize("with_progress", [False, True])
def test_run_ffmpeg_missing_binary(monkeypatch: pytest.MonkeyPatch, with_progress: bool) -> None:
    monkeypatch.setattr(ffmpeg_utils, "FFMPEG", "ffmpeg-binary-that-does-not-exist")
    with pytest.raises(FFmpegError, match="not installed"):
        run_ffmpeg(["-version"], progress=(lambda s: None) if with_progress else None)


# ----------------------------------------------------------------------------- render_video
@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["long", "short"])
def test_render_video_end_to_end(
    fmt: str,
    cfg: Config,
    make_narration: Callable[..., Narration],
    test_video: Path,
    test_video_portrait: Path,
    test_image: Path,
    tmp_path: Path,
) -> None:
    width, height = cfg.fmt(fmt).width, cfg.fmt(fmt).height
    narration = make_narration([2.0, 1.7, 1.3])
    # Footage of the other orientation, so the cover-crop is exercised.
    footage = test_video_portrait if fmt == "long" else test_video
    media = [
        SceneMedia(index=0, paths=[footage], kind="video", credit="Video by Test on Pexels"),
        SceneMedia(index=1, paths=[test_image], kind="image"),
        SceneMedia(index=2, paths=[], kind="generated"),
    ]
    ass = write_ass(
        tmp_path / "captions.ass", width, height,
        [full_frame_box(width, height, "0:00:00.30", "0:00:00.70"),
         "Dialogue: 0,0:00:01.00,0:00:04.50,Text,,0,0,0,,Hello captions"],
    )
    out_dir = tmp_path / "out"

    out = render_video(narration, media, ass, fmt, cfg, out_dir / "video.mp4")  # type: ignore[arg-type]

    assert out == (out_dir / "video.mp4").absolute() and out.is_file()
    assert [p.name for p in out_dir.iterdir()] == ["video.mp4"]  # intermediates cleaned up
    probe = ffprobe(out)
    assert probe["duration"] == pytest.approx(narration.total_duration, abs=0.15)
    video, audio = probe["video"], probe["audio"]
    assert video is not None and audio is not None
    assert video["codec_name"] == "h264" and video["pix_fmt"] == "yuv420p"
    assert (video["width"], video["height"]) == (width, height)
    assert video["r_frame_rate"] == "30/1"
    assert video["color_space"] == "bt709"
    assert audio["codec_name"] == "aac" and audio["sample_rate"] == "48000" and audio["channels"] == 2
    data = out.read_bytes()
    assert 0 < data.find(b"moov") < data.find(b"mdat"), "moov atom must precede mdat (+faststart)"

    # Captions are burned in: the full-frame white box shows between 0.3 s and 0.7 s only.
    assert min(mean_rgb(frame_at(out, 0.5))) > 235
    assert min(mean_rgb(frame_at(out, 0.9))) < 200
    # The narration is audible all the way to the end.
    assert audio_rms(out, 0.2, 1.0) > 0.03
    assert audio_rms(out, narration.total_duration - 0.6, narration.total_duration - 0.1) > 0.03


@needs_ffmpeg
def test_scene_cuts_follow_narration_timing(
    cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path
) -> None:
    colours = [(220, 30, 30), (30, 200, 30), (30, 30, 220)]
    media = []
    for i, colour in enumerate(colours):
        path = tmp_path / f"solid_{i}.png"
        Image.new("RGB", (800, 450), colour).save(path)
        media.append(SceneMedia(index=i, paths=[path], kind="image"))
    narration = make_narration([1.0, 1.5, 1.0])  # cuts at frames 30 and 75

    out = render_video(narration, media, None, "long", cfg, tmp_path / "cuts.mp4")

    for seconds, scene in [(0.05, 0), (0.93, 0), (1.07, 1), (2.43, 1), (2.57, 2), (3.45, 2)]:
        rgb = mean_rgb(frame_at(out, seconds))
        assert max(range(3), key=lambda c: rgb[c]) == scene, f"wrong scene at {seconds}s: {rgb}"
        assert max(rgb) > 170


@needs_ffmpeg
@pytest.mark.parametrize(("fmt", "clip_size"), [("long", (1920, 360)), ("short", (360, 1920))])
def test_clips_are_centre_cropped_to_cover_the_frame(
    fmt: str, clip_size: tuple[int, int], cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path
) -> None:
    # Three equal stripes (red | green | blue) along the long side: covering the frame
    # must keep exactly the green middle.
    w, h = clip_size
    still = Image.new("RGB", clip_size, (0, 0, 255))
    stripe = (w // 3, h) if w > h else (w, h // 3)
    still.paste((220, 30, 30), (0, 0, *stripe))
    still.paste((30, 200, 30), (stripe[0], 0, 2 * stripe[0], h) if w > h else (0, stripe[1], w, 2 * stripe[1]))
    png = tmp_path / "stripes.png"
    still.save(png)
    clip_path = tmp_path / "stripes.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-loop", "1", "-framerate", "25",
         "-i", str(png), "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(clip_path)],
        check=True, capture_output=True,
    )
    out = render_video(
        make_narration([1.0]), [SceneMedia(index=0, paths=[clip_path], kind="video")], None, fmt, cfg,  # type: ignore[arg-type]
        tmp_path / "cover.mp4",
    )
    frame = frame_at(out, 0.5)
    assert frame.size == (cfg.fmt(fmt).width, cfg.fmt(fmt).height)
    r, g, b = mean_rgb(frame)
    assert g > 180 and r < 50 and b < 50, (r, g, b)


def test_open_rgb_image_applies_exif_rotation_and_flattens_alpha(tmp_path: Path) -> None:
    rotated = tmp_path / "rotated.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90 degrees clockwise to display
    Image.new("RGB", (400, 200), (200, 50, 50)).save(rotated, exif=exif)
    upright = render.open_rgb_image(rotated)
    assert upright.size == (200, 400) and upright.mode == "RGB"
    # min_size lets the JPEG decoder downscale, but never below the requested size.
    reduced = render.open_rgb_image(rotated, min_size=(100, 100))
    assert reduced.size == (100, 200)
    assert render.open_rgb_image(rotated, min_size=(300, 150)).size == (200, 400)

    transparent = tmp_path / "alpha.png"
    Image.new("RGBA", (50, 50), (255, 255, 255, 0)).save(transparent)
    flat = render.open_rgb_image(transparent)
    assert flat.mode == "RGB" and flat.getpixel((10, 10)) == (0, 0, 0)

    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not an image")
    with pytest.raises(OSError):
        render.open_rgb_image(broken)


@needs_ffmpeg
def test_short_clips_are_combined_and_looped(
    cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clip_a = make_clip(tmp_path / "a.mp4", 1.0)
    clip_b = make_clip(tmp_path / "b.mp4", 1.5, size="240x320", rate=24)
    narration = make_narration([6.0])

    with caplog.at_level(logging.INFO, logger="ytauto.render"):
        out = render_video(
            narration, [SceneMedia(index=0, paths=[clip_a, clip_b], kind="video")], None, "short", cfg,
            tmp_path / "looped.mp4",
        )

    assert "2 clip(s), looped" in caplog.text
    assert ffprobe(out)["duration"] == pytest.approx(6.0, abs=0.15)
    # The looped clip keeps moving until the end instead of freezing on its last frame.
    assert frame_at(out, 5.0).tobytes() != frame_at(out, 5.6).tobytes()


@needs_ffmpeg
def test_unusable_media_falls_back_to_generated_backgrounds(
    cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"definitely not a video" * 50)
    media = [
        SceneMedia(index=0, paths=[broken], kind="video"),
        SceneMedia(index=1, paths=[tmp_path / "missing.jpg"], kind="image"),
        # scene 2 has no media at all
        SceneMedia(index=9, paths=[broken], kind="video"),  # matches no scene: ignored
    ]
    narration = make_narration([1.0, 1.0, 1.0])

    with caplog.at_level(logging.WARNING, logger="ytauto.render"):
        out = render_video(narration, media, None, "short", cfg, tmp_path / "fallback.mp4")

    assert ffprobe(out)["duration"] == pytest.approx(3.0, abs=0.15)
    assert caplog.text.count("using a generated background") == 3
    assert "broken.mp4" in caplog.text and "missing.jpg" in caplog.text


@needs_ffmpeg
def test_generated_fallback_without_gradients_filter(
    cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(render, "has_filter", lambda name: False)
    out = render_video(make_narration([1.2]), [], None, "long", cfg, tmp_path / "plain.mp4")
    assert ffprobe(out)["duration"] == pytest.approx(1.2, abs=0.15)


@needs_ffmpeg
@pytest.mark.parametrize("volume", [0.5, 0.0])
def test_background_music_is_looped_and_mixed(
    volume: float,
    cfg: Config,
    make_narration: Callable[..., Narration],
    make_sine_audio: Callable[..., Path],
    tmp_path: Path,
) -> None:
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    shutil.copyfile(make_sine_audio(1.5, 220), music_dir / "bed.m4a")  # shorter than the video
    (music_dir / ".gitkeep").write_text("")
    (music_dir / "readme.txt").write_text("not music")
    cfg.render.music_dir = music_dir
    cfg.render.music_volume = volume
    narration = make_narration([2.0, 2.0], frequency=0)  # silent narration: only music is audible

    out = render_video(narration, [], None, "long", cfg, tmp_path / "music.mp4")

    assert ffprobe(out)["duration"] == pytest.approx(4.0, abs=0.15)
    late = audio_rms(out, 2.0, 2.6)  # after the 1.5 s music file has ended once
    if volume > 0:
        assert late > 0.02
    else:
        assert late < 0.002


def beep_onsets(video: Path, threshold: float = 0.05) -> list[float]:
    """Start times (s) of the loud passages in the audio, plus the decoded audio length."""
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(video), "-vn", "-ac", "1",
         "-ar", "48000", "-f", "s16le", "-c:a", "pcm_s16le", "-"],
        check=True, capture_output=True,
    ).stdout
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    level = threshold * 32768
    onsets: list[float] = []
    quiet_since = 0
    for i, value in enumerate(samples):
        if abs(value) > level:
            if i - quiet_since > 4800:  # a new passage after >= 0.1 s of quiet
                onsets.append(i / 48000)
            quiet_since = i
    return [*onsets, len(samples) / 48000]


@needs_ffmpeg
@pytest.mark.parametrize("with_music", [False, True])
def test_narration_stays_in_sync_after_loudness_normalisation(
    with_music: bool, cfg: Config, make_sine_audio: Callable[..., Path], tmp_path: Path
) -> None:
    # Regression: one-pass loudnorm emits a timestamp jump once its 3 s look-ahead is full,
    # which delayed all later speech by ~0.1 s. Beeps at 1.0 s and 4.0 s must stay put.
    narration_audio = tmp_path / "beeps.m4a"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
         "aevalsrc='if(between(t,1,1.5)+between(t,4,4.5),0.3*sin(2*PI*440*t),0)':s=48000:d=6",
         "-ac", "2", "-c:a", "aac", "-b:a", "192k", str(narration_audio)],
        check=True, capture_output=True,
    )
    if with_music:
        music_dir = tmp_path / "music"
        music_dir.mkdir()
        shutil.copyfile(make_sine_audio(2.5, 220), music_dir / "bed.m4a")
        cfg.render.music_dir = music_dir
        cfg.render.music_volume = 0.05
    narration = Narration(
        scenes=[SceneAudio(index=0, audio_path=narration_audio, start=0.0, duration=3.0),
                SceneAudio(index=1, audio_path=narration_audio, start=3.0, duration=3.0)],
        words=[], full_audio_path=narration_audio, total_duration=6.0,
    )

    out = render_video(narration, [], None, "long", cfg, tmp_path / "sync.mp4")

    *onsets, decoded = beep_onsets(out)
    assert onsets == [pytest.approx(1.0, abs=0.01), pytest.approx(4.0, abs=0.01)]
    assert decoded == pytest.approx(6.0, abs=0.03)
    listing = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
         str(out)],
        check=True, capture_output=True, text=True,
    ).stdout
    pts = [float(line.split(",")[0]) for line in listing.splitlines() if line.split(",")[0].strip()]
    steps = [b - a for a, b in itertools.pairwise(pts)]
    assert max(steps) < 0.0215, "gap in the audio timestamps"


@needs_ffmpeg
def test_music_failure_retries_without_music(
    cfg: Config,
    make_narration: Callable[..., Narration],
    make_sine_audio: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    shutil.copyfile(make_sine_audio(2.0, 220), music_dir / "bed.m4a")
    cfg.render.music_dir = music_dir
    original = render._final_pass
    used_music: list[Path | None] = []

    def flaky(listing: Path, audio: Path, music: Path | None, *args: Any) -> None:
        used_music.append(music)
        if music is not None:
            raise FFmpegError("simulated failure while decoding the music")
        original(listing, audio, music, *args)

    monkeypatch.setattr(render, "_final_pass", flaky)
    with caplog.at_level(logging.WARNING, logger="ytauto.render"):
        out = render_video(make_narration([1.0]), [], None, "long", cfg, tmp_path / "v.mp4")

    assert out.is_file()
    assert used_music[0] is not None and used_music[1:] == [None]
    assert "retrying without music" in caplog.text


@needs_ffmpeg
def test_failure_keeps_intermediates_and_writes_no_output(
    cfg: Config,
    make_narration: Callable[..., Narration],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*args: Any) -> None:
        raise FFmpegError("simulated final pass failure")

    monkeypatch.setattr(render, "_final_pass", boom)
    out_dir = tmp_path / "out"
    with caplog.at_level(logging.ERROR, logger="ytauto.render"), pytest.raises(FFmpegError, match="simulated"):
        render_video(make_narration([1.0]), [], None, "long", cfg, out_dir / "v.mp4")

    assert not (out_dir / "v.mp4").exists()
    workdirs = [p for p in out_dir.iterdir() if p.is_dir()]
    assert len(workdirs) == 1 and (workdirs[0] / "seg_000.mp4").is_file()
    assert "intermediate files kept" in caplog.text


@needs_ffmpeg
def test_captions_from_awkward_paths_with_configured_font(
    cfg: Config, make_narration: Callable[..., Narration], tmp_path: Path
) -> None:
    if not DEJAVU_BOLD.is_file():
        pytest.skip("DejaVu Sans Bold not installed")
    odd_dir = tmp_path / "it's [odd], dir: 50%;"  # characters that break unescaped filter graphs
    font = odd_dir / "fonts" / "Déjà Vu's Bold.ttf"
    font.parent.mkdir(parents=True)
    shutil.copyfile(DEJAVU_BOLD, font)
    cfg.render.font_file = font
    width, height = cfg.long.width, cfg.long.height
    ass = write_ass(odd_dir / "caps, v1.ass", width, height, ["Dialogue: 0,0:00:00.00,0:00:02.00,Text,,0,0,0,,WWWW"])
    narration = make_narration([2.0])

    out = render_video(narration, [], ass, "long", cfg, odd_dir / "out [final].mp4")

    white = frame_at(out, 1.0).convert("L").point(lambda v: 255 if v > 230 else 0).histogram()[255]
    assert white > 2000, "caption text was not burned in"


@needs_ffmpeg
def test_inconsistent_scene_durations_still_match_narration(
    cfg: Config, make_sine_audio: Callable[..., Path], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    audio = make_sine_audio(2.0)
    narration = Narration(
        scenes=[SceneAudio(index=0, audio_path=audio, start=0.0, duration=1.0),
                SceneAudio(index=1, audio_path=audio, start=1.0, duration=0.5)],
        words=[], full_audio_path=audio, total_duration=2.0,
    )
    with caplog.at_level(logging.WARNING, logger="ytauto.render"):
        out = render_video(narration, [], None, "long", cfg, tmp_path / "v.mp4")
    assert "add up to 1.500s" in caplog.text
    assert ffprobe(out)["duration"] == pytest.approx(2.0, abs=0.15)


def test_invalid_arguments_fail_before_rendering(cfg: Config, tmp_path: Path) -> None:
    good = dummy_narration(tmp_path, [1.0])
    out_dir = tmp_path / "out"
    out = out_dir / "v.mp4"
    with pytest.raises(ValueError, match="unknown format"):
        render_video(good, [], None, "medium", cfg, out)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="no scenes"):
        render_video(good.model_copy(update={"scenes": []}), [], None, "long", cfg, out)
    with pytest.raises(ValueError, match="total_duration"):
        render_video(dummy_narration(tmp_path, [1.0], total=0.0), [], None, "long", cfg, out)
    with pytest.raises(ValueError, match="invalid duration"):
        render_video(dummy_narration(tmp_path, [1.0, -1.0], total=1.0), [], None, "long", cfg, out)
    with pytest.raises(FileNotFoundError, match="narration audio"):
        render_video(good.model_copy(update={"full_audio_path": tmp_path / "nope.m4a"}), [], None, "long", cfg, out)
    with pytest.raises(FileNotFoundError, match="caption file"):
        render_video(good, [], tmp_path / "nope.ass", "long", cfg, out)

    bad = cfg.model_copy(deep=True)
    bad.long.width = 641
    with pytest.raises(ValueError, match="even"):
        render_video(good, [], None, "long", bad, out)
    bad = cfg.model_copy(deep=True)
    bad.render.preset = "turbo"
    with pytest.raises(ValueError, match="preset"):
        render_video(good, [], None, "long", bad, out)
    bad = cfg.model_copy(deep=True)
    bad.render.crf = 60
    with pytest.raises(ValueError, match="crf"):
        render_video(good, [], None, "long", bad, out)
    assert not out_dir.exists()
