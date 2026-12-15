"""Tests for ytauto.thumbnail (real Pillow rendering; frames extracted with real ffmpeg)."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageChops

from ytauto import ffmpeg_utils, thumbnail
from ytauto.config import Config
from ytauto.models import Scene, SceneMedia, VideoScript
from ytauto.thumbnail import (
    MAX_BYTES,
    MAX_LINES,
    MAX_WORDS,
    TEXT_BOX,
    ThumbnailError,
    find_font,
    key_word_index,
    layout_text,
    make_thumbnail,
    thumbnail_words,
)

needs_ffmpeg = pytest.mark.skipif(not ffmpeg_utils.ffmpeg_available(), reason="ffmpeg/ffprobe not installed")


def make_script(thumbnail_text: str = "Jupiter's 10-Hour Day", title: str = "Why Jupiter Spins So Fast") -> VideoScript:
    return VideoScript(
        topic="jupiter rotation", title=title, description="About Jupiter.", tags=["space"],
        thumbnail_text=thumbnail_text, scenes=[Scene(narration="Jupiter spins fast.", search_terms=["jupiter"])],
    )


def check_jpeg(path: Path) -> Image.Image:
    assert path.is_file()
    assert path.stat().st_size < MAX_BYTES <= 2 * 1024 * 1024
    with Image.open(path) as im:
        assert im.format == "JPEG"
        assert im.size == (1280, 720)
        assert im.mode == "RGB"
        image = im.copy()
    assert not path.with_name(path.name + ".part").exists()
    return image


def text_pixels(image: Image.Image) -> tuple[int, int]:
    """(white pixels, highlight-yellow pixels) inside the text box.

    The background is darkened (at most ~75 % brightness), so only the text reaches these levels.
    """
    box = image.crop(TEXT_BOX)
    white = box.convert("L").point(lambda v: 255 if v > 235 else 0).histogram()[255]
    r, g, b = box.split()
    yellow = ImageChops.multiply(
        ImageChops.multiply(r.point(lambda v: 255 if v > 235 else 0), g.point(lambda v: 255 if 185 < v < 235 else 0)),
        b.point(lambda v: 255 if v < 80 else 0),
    ).histogram()[255]
    return white, yellow


# ----------------------------------------------------------------------------- make_thumbnail
@needs_ffmpeg
def test_thumbnail_from_first_video_frame(
    cfg: Config, test_video: Path, test_image: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []
    real_extract = thumbnail.extract_frame

    def spy(video: Path, out_path: Path, at: float, **kwargs: Any) -> Path:
        calls.append(at)
        return real_extract(video, out_path, at, **kwargs)

    monkeypatch.setattr(thumbnail, "extract_frame", spy)
    media = [  # the video wins over an image even when the image's scene comes first
        SceneMedia(index=0, paths=[test_image], kind="image"),
        SceneMedia(index=1, paths=[test_video], kind="video"),
    ]

    out = make_thumbnail(make_script(), media, cfg, tmp_path / "thumbs" / "thumb.jpg")

    assert out == (tmp_path / "thumbs" / "thumb.jpg").absolute()
    image = check_jpeg(out)
    assert calls == [pytest.approx(2.0, abs=0.05)]  # 40 % into the 5 s clip
    white, yellow = text_pixels(image)
    assert white > 5000, "white text missing"
    assert yellow > 2000, "highlighted key word missing"


@needs_ffmpeg
def test_thumbnail_from_image_when_no_video(cfg: Config, test_image: Path, tmp_path: Path) -> None:
    media = [SceneMedia(index=0, paths=[test_image], kind="image"), SceneMedia(index=1, paths=[], kind="generated")]
    image = check_jpeg(make_thumbnail(make_script(), media, cfg, tmp_path / "thumb.jpg"))
    assert text_pixels(image)[0] > 5000


def test_thumbnail_generated_background_without_media(cfg: Config, tmp_path: Path) -> None:
    out = make_thumbnail(make_script(), [SceneMedia(index=0, paths=[], kind="generated")], cfg, tmp_path / "t.jpg")
    image = check_jpeg(out)
    white, yellow = text_pixels(image)
    assert white > 5000 and yellow > 2000
    # Deterministic: the same script gives the same picture.
    again = check_jpeg(make_thumbnail(make_script(), [], cfg, tmp_path / "t2.jpg"))
    assert image.tobytes() == again.tobytes()


@needs_ffmpeg
def test_broken_media_falls_back_to_gradient(
    cfg: Config, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video" * 100)
    not_image = tmp_path / "fake.jpg"
    not_image.write_bytes(b"not an image")
    media = [
        SceneMedia(index=0, paths=[broken], kind="video"),
        SceneMedia(index=1, paths=[tmp_path / "missing.mp4"], kind="video"),
        SceneMedia(index=2, paths=[not_image], kind="image"),
    ]
    with caplog.at_level(logging.INFO, logger="ytauto.thumbnail"):
        out = make_thumbnail(make_script(), media, cfg, tmp_path / "thumb.jpg")
    check_jpeg(out)
    assert caplog.text.count("Cannot use") == 3
    assert "Thumbnail (generated gradient" in caplog.text


def test_thumbnail_without_text_still_works(cfg: Config, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="ytauto.thumbnail"):
        out = make_thumbnail(make_script(thumbnail_text="  ", title="🚀"), [], cfg, tmp_path / "t.jpg")
    check_jpeg(out)
    assert "no text" in caplog.text


def test_size_limit_lowers_quality(cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media: list[SceneMedia] = []
    full = make_thumbnail(make_script(), media, cfg, tmp_path / "full.jpg").stat().st_size
    monkeypatch.setattr(thumbnail, "MAX_BYTES", int(full * 0.7))
    smaller = make_thumbnail(make_script(), media, cfg, tmp_path / "small.jpg").stat().st_size
    assert smaller < full * 0.7

    monkeypatch.setattr(thumbnail, "MAX_BYTES", 100)
    with pytest.raises(ThumbnailError):
        make_thumbnail(make_script(), media, cfg, tmp_path / "impossible.jpg")
    assert not (tmp_path / "impossible.jpg").exists()
    assert not (tmp_path / "impossible.jpg.part").exists()


# ----------------------------------------------------------------------------- text
@pytest.mark.parametrize(
    "text",
    ["Wow", "Black Holes", "Jupiter's 10-Hour Day", "The Ocean Is Hiding Something Huge",
     "Supercalifragilisticexpialidocious Antidisestablishmentarianism", "a b c d e f g h"],
)
def test_layout_fits_the_box(cfg: Config, text: str) -> None:
    words = thumbnail_words(make_script(text))
    layout = layout_text(words, find_font(cfg))
    assert 1 <= len(layout.lines) <= MAX_LINES
    assert [w for line in layout.lines for w in line] == words  # nothing lost or reordered
    left, top, right, bottom = layout.bbox
    assert TEXT_BOX[0] - 0.5 <= left and right <= TEXT_BOX[2] + 0.5
    assert TEXT_BOX[1] - 0.5 <= top and bottom <= TEXT_BOX[3] + 0.5
    assert thumbnail.MIN_FONT_SIZE <= layout.size <= thumbnail.MAX_FONT_SIZE
    assert layout.stroke >= 2


def test_short_text_is_bigger_than_long_text(cfg: Config) -> None:
    font = find_font(cfg)
    short = layout_text(["WOW"], font)
    long = layout_text("THE OCEAN IS HIDING SOMETHING HUGE".split(), font)
    assert short.size > long.size


def test_layout_prefers_balanced_lines(cfg: Config) -> None:
    layout = layout_text("THE OCEAN IS HIDING SOMETHING HUGE".split(), find_font(cfg))
    # No line made of a lone stopword ("THE / OCEAN IS HIDING / ...") when a balanced split exists.
    assert all(len(line) > 1 or line[0] not in thumbnail.STOPWORDS for line in layout.lines)


def test_thumbnail_words_cleanup() -> None:
    assert thumbnail_words(make_script("  Black\tholes 🕳️ eat\nstars! ")) == ["BLACK", "HOLES", "EAT", "STARS!"]
    # Keycap emoji keep their digit; a combining accent on a real letter is kept.
    assert thumbnail_words(make_script("1\ufe0f\u20e3 Cafe\u0301 \u200b👍🏽 fact")) == ["1", "CAFE\u0301", "FACT"]
    # Empty thumbnail text: the title is used, without hashtags.
    assert thumbnail_words(make_script("", "Tiny Moons #Shorts #space")) == ["TINY", "MOONS"]
    many = thumbnail_words(make_script(" ".join(f"w{i}" for i in range(20))))
    assert len(many) == MAX_WORDS


def test_key_word_index() -> None:
    assert key_word_index(["THE", "5", "WEIRDEST", "PLANETS"]) == 1  # numbers first
    assert key_word_index(["HOW", "BIG", "IS", "SPACE?"]) == 3  # longest non-stopword
    assert key_word_index(["SUN", "MOON"]) == 1
    assert key_word_index(["OF", "THE"]) == 1  # only stopwords: longest
    with pytest.raises(ValueError):
        key_word_index([])


# ----------------------------------------------------------------------------- fonts
def test_find_font_prefers_configured_file(cfg: Config, tmp_path: Path) -> None:
    default = find_font(cfg)
    if default is None:
        pytest.skip("no TrueType font available")
    copy = tmp_path / "Custom Font.ttf"
    copy.write_bytes(default.read_bytes())
    cfg.render.font_file = copy
    assert find_font(cfg) == copy


def test_find_font_falls_back_with_warnings(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    not_a_font = tmp_path / "broken.ttf"
    not_a_font.write_text("not a font")
    cfg.render.font_file = not_a_font
    monkeypatch.setattr(thumbnail, "FONT_CANDIDATES", ())
    monkeypatch.setattr(thumbnail, "_fc_match", lambda pattern: None)
    with caplog.at_level(logging.WARNING, logger="ytauto.thumbnail"):
        assert find_font(cfg) is None
    assert "broken.ttf" in caplog.text and "built-in font" in caplog.text

    # The thumbnail still renders with Pillow's built-in font.
    out = make_thumbnail(make_script(), [], cfg, tmp_path / "default_font.jpg")
    assert text_pixels(check_jpeg(out))[0] > 2000


def test_find_font_uses_fc_match(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    real = find_font(cfg)
    if real is None:
        pytest.skip("no TrueType font available")
    monkeypatch.setattr(thumbnail, "FONT_CANDIDATES", ("/nonexistent/DejaVuSans-Bold.ttf",))
    monkeypatch.setattr(thumbnail, "_fc_match", lambda pattern: real)
    assert find_font(cfg) == real
