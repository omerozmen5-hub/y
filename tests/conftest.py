"""Shared fixtures: real media generated with ffmpeg's lavfi sources, and a fast render config.

Media fixtures are session-scoped (generated once per test run) and skip the requesting
test when ffmpeg/ffprobe are not installed.
"""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from ytauto.config import Config, LongCfg, RenderCfg, ShortCfg
from ytauto.models import Narration, SceneAudio

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None

TEST_VIDEO_SECONDS = 5.0


def run_test_ffmpeg(*args: str) -> None:
    """Run ffmpeg for a fixture; skip the test if ffmpeg is missing, fail loudly on errors."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg/ffprobe not installed")
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"fixture ffmpeg command failed ({' '.join(args)}):\n{proc.stderr}")


def _make_video(path: Path, width: int, height: int) -> Path:
    """testsrc2 pattern (moving, so frames differ) at 25 fps with a sine audio track."""
    if not path.exists():
        run_test_ffmpeg(
            "-f", "lavfi", "-i", f"testsrc2=s={width}x{height}:r=25:d={TEST_VIDEO_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=48000:duration={TEST_VIDEO_SECONDS}",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest", str(path),
        )
    return path


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Directory for the session-wide generated media."""
    return tmp_path_factory.mktemp("media")


@pytest.fixture(scope="session")
def test_video(media_dir: Path) -> Path:
    """5 s landscape 1280x720 H.264 clip (testsrc2, 25 fps) with an AAC audio track."""
    return _make_video(media_dir / "landscape_1280x720.mp4", 1280, 720)


@pytest.fixture(scope="session")
def test_video_portrait(media_dir: Path) -> Path:
    """5 s portrait 720x1280 H.264 clip (testsrc2, 25 fps) with an AAC audio track."""
    return _make_video(media_dir / "portrait_720x1280.mp4", 720, 1280)


@pytest.fixture(scope="session")
def test_image(media_dir: Path) -> Path:
    """1600x1000 JPEG still of the testsrc2 pattern."""
    path = media_dir / "still_1600x1000.jpg"
    if not path.exists():
        run_test_ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=s=1600x1000:r=1", "-frames:v", "1", "-update", "1",
            "-q:v", "3", str(path),
        )
    return path


@pytest.fixture(scope="session")
def make_sine_audio(media_dir: Path) -> Callable[..., Path]:
    """Factory: ``make_sine_audio(duration, frequency=440)`` -> 48 kHz stereo AAC .m4a path.

    ``frequency=0`` gives digital silence. Files are cached per (duration, frequency).
    """

    def make(duration: float, frequency: int = 440) -> Path:
        path = media_dir / f"sine_{frequency}hz_{duration:.3f}s.m4a"
        if not path.exists():
            if frequency > 0:
                source = f"sine=frequency={frequency}:sample_rate=48000:duration={duration}"
            else:
                source = f"anullsrc=channel_layout=stereo:sample_rate=48000:duration={duration}"
            run_test_ffmpeg(
                "-f", "lavfi", "-i", source, "-ac", "2", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", str(path),
            )
        return path

    return make


@pytest.fixture
def make_narration(make_sine_audio: Callable[..., Path]) -> Callable[..., Narration]:
    """Factory: ``make_narration(durations, frequency=440)`` -> Narration whose full audio is a
    sine (or silence for frequency 0) exactly as long as the scenes together."""

    def make(durations: Sequence[float], frequency: int = 440) -> Narration:
        scenes: list[SceneAudio] = []
        start = 0.0
        for i, duration in enumerate(durations):
            scenes.append(SceneAudio(index=i, audio_path=Path(f"scene_{i:03d}.m4a"), start=start, duration=duration))
            start += duration
        audio = make_sine_audio(round(start, 3), frequency)
        return Narration(scenes=scenes, words=[], full_audio_path=audio, total_duration=round(start, 3))

    return make


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    """Default Config with fast render settings and all paths under ``tmp_path``.

    Resolutions are small (long 640x360, short 360x640) and x264 uses ``ultrafast``;
    the music directory does not exist, so no background music is mixed in.
    """
    return Config(
        long=LongCfg(width=640, height=360),
        short=ShortCfg(width=360, height=640),
        render=RenderCfg(preset="ultrafast", music_dir=tmp_path / "music"),
        history_path=tmp_path / "data" / "history.json",
        output_dir=tmp_path / "output",
    )
