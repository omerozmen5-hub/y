"""Tests for ytauto.subtitles (ASS caption generation), validated with real ffmpeg/libass."""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from ytauto import subtitles
from ytauto.config import Config
from ytauto.models import Narration, SceneAudio, WordTiming
from ytauto.subtitles import build_ass, escape_ass_text, format_ass_time

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

DIALOGUE_RE = re.compile(
    r"^Dialogue: 0,(\d+):(\d\d):(\d\d)\.(\d\d),(\d+):(\d\d):(\d\d)\.(\d\d),Caption,,0,0,0,,(.*)$"
)
HIGHLIGHT_ON = f"{{\\1c&H{subtitles.HIGHLIGHT_BGR}&}}"
HIGHLIGHT_OFF = f"{{\\1c&H{subtitles.TEXT_BGR}&}}"


# ----------------------------------------------------------------------------- helpers
def make_narration(scenes: list[list[tuple[str, float, float]]], durations: list[float]) -> Narration:
    """Build a Narration from per-scene (word, local_start, local_end) lists."""
    scene_audio: list[SceneAudio] = []
    words: list[WordTiming] = []
    offset = 0.0
    for i, (scene_words, duration) in enumerate(zip(scenes, durations, strict=True)):
        scene_audio.append(SceneAudio(index=i, audio_path=Path(f"scene_{i:03d}.m4a"), start=offset, duration=duration))
        words.extend(WordTiming(word=w, start=offset + s, end=offset + e) for w, s, e in scene_words)
        offset += duration
    return Narration(scenes=scene_audio, words=words, full_audio_path=Path("narration.m4a"), total_duration=offset)


def even_words(text: str, start: float = 0.1, step: float = 0.3) -> list[tuple[str, float, float]]:
    return [(w, start + i * step, start + i * step + step * 0.8) for i, w in enumerate(text.split())]


def to_cs(h: str, m: str, s: str, c: str) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 100 + int(c)


def parse_events(path: Path) -> list[tuple[int, int, str]]:
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Dialogue:"):
            m = DIALOGUE_RE.match(line)
            assert m, f"malformed Dialogue line: {line!r}"
            g = m.groups()
            events.append((to_cs(*g[0:4]), to_cs(*g[4:8]), g[8]))
    return events


def plain(text: str) -> str:
    """Event text without override blocks and escapes, as libass would display it."""
    text = re.sub(r"(?<!\\)\{[^}]*\}", "", text)
    return text.replace("\\{", "{").replace("\\}", "}")


def highlighted_word(text: str) -> str:
    assert text.count(HIGHLIGHT_ON) == 1 and text.count(HIGHLIGHT_OFF) == 1, text
    start = text.index(HIGHLIGHT_ON) + len(HIGHLIGHT_ON)
    return text[start:text.index(HIGHLIGHT_OFF, start)]


def lines_of(events: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Merge consecutive per-word events of the same caption line: (start, end, plain text)."""
    merged: list[tuple[int, int, str]] = []
    for start, end, text in events:
        p = plain(text)
        if merged and merged[-1][2] == p and merged[-1][1] == start:
            merged[-1] = (merged[-1][0], end, p)
        else:
            merged.append((start, end, p))
    return merged


def header_value(path: Path, key: str) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"{key} missing")


def style_fields(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8").splitlines()
    fmt = next(line for line in text if line.startswith("Format: Name,"))
    style = next(line for line in text if line.startswith("Style: "))
    names = [n.strip() for n in fmt.split(":", 1)[1].split(",")]
    values = [v.strip() for v in style.split(":", 1)[1].split(",")]
    assert len(names) == len(values) == 23
    return dict(zip(names, values))


def assert_well_formed(events: list[tuple[int, int, str]]) -> None:
    prev_end = 0
    for start, end, _ in events:
        assert end > start, "zero/negative length event"
        assert start >= prev_end, "events overlap or are out of order"
        prev_end = end


def run_ffmpeg_with_ass(ass: Path, width: int, height: int, extra: list[str]) -> subprocess.CompletedProcess[str]:
    # Run inside the file's directory so the filter argument needs no path escaping.
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r=30:d=2",
        *extra,
    ]
    return subprocess.run(cmd, cwd=ass.parent, capture_output=True, text=True, timeout=120)


def render_null(ass: Path, width: int, height: int) -> None:
    proc = run_ffmpeg_with_ass(ass, width, height, ["-vf", f"ass={ass.name}", "-f", "null", "-"])
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.strip() == "", proc.stderr


def render_frame(ass: Path, width: int, height: int, at: float) -> Image.Image:
    png = ass.with_suffix(f".{int(at * 1000)}.png")
    proc = run_ffmpeg_with_ass(
        ass, width, height,
        ["-vf", f"ass={ass.name},trim=start={at},setpts=PTS-STARTPTS", "-frames:v", "1", png.name],
    )
    assert proc.returncode == 0, proc.stderr
    return Image.open(png).convert("RGB")


def count_pixels(img: Image.Image) -> tuple[int, int, int]:
    """Return (white pixels, gold pixels, topmost row containing white text)."""
    data = img.convert("RGB").tobytes()
    width = img.width
    white = gold = 0
    top = img.height
    for i in range(0, len(data), 3):
        r, g, b = data[i], data[i + 1], data[i + 2]
        if r > 220 and g > 220 and b > 220:
            white += 1
            top = min(top, (i // 3) // width)
        elif r > 200 and 150 < g < 235 and b < 90:
            gold += 1
    return white, gold, top


# ----------------------------------------------------------------------------- unit tests
@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0:00:00.00"),
        (1.234, "0:00:01.23"),
        (1.236, "0:00:01.24"),
        (59.999, "0:01:00.00"),
        (61.5, "0:01:01.50"),
        (3661.07, "1:01:01.07"),
        (-0.5, "0:00:00.00"),
    ],
)
def test_format_ass_time(seconds: float, expected: str) -> None:
    assert format_ass_time(seconds) == expected


def test_format_ass_time_rejects_nan() -> None:
    with pytest.raises(ValueError):
        format_ass_time(float("nan"))


def test_escape_ass_text() -> None:
    assert escape_ass_text("a{b}c") == "a\\{b\\}c"
    assert escape_ass_text("{\\an8}hack") == "\\{\u29f5an8\\}hack"
    assert escape_ass_text("C:\\New\\folder") == "C:\u29f5New\u29f5folder"
    assert escape_ass_text("line1\nline2\r\n\tend") == "line1 line2 end"
    assert escape_ass_text("\x00bell\x07") == "bell"
    assert escape_ass_text("   ") == ""
    assert "\\N" not in escape_ass_text("\\N")


# ----------------------------------------------------------------------------- build_ass
def test_long_header_style_and_grouping(tmp_path: Path) -> None:
    cfg = Config()
    narration = make_narration(
        [
            even_words("The ocean covers most of our planet and hides"),
            even_words("deep trenches. Nobody has mapped them all"),
        ],
        [3.5, 3.0],
    )
    out = build_ass(narration, "long", cfg, tmp_path / "sub" / "long.ass")
    assert out == tmp_path / "sub" / "long.ass" and out.is_file()

    assert header_value(out, "PlayResX") == "1920"
    assert header_value(out, "PlayResY") == "1080"
    assert header_value(out, "ScriptType") == "v4.00+"
    style = style_fields(out)
    assert style["Fontname"] == cfg.render.font_name
    assert 54 <= int(style["Fontsize"]) <= 62
    assert style["Bold"] == "-1"
    assert style["Alignment"] == "2"
    assert style["PrimaryColour"] == "&H00FFFFFF"
    assert style["OutlineColour"] == "&H00000000"
    assert float(style["Outline"]) >= 2

    events = parse_events(out)
    assert_well_formed(events)
    # One event per spoken word, highlighting the words in spoken order.
    assert [highlighted_word(t) for _, _, t in events] == [w.word for w in narration.words]

    lines = lines_of(events)
    scene_two_start = round(narration.scenes[1].start * 100)
    for start, end, text in lines:
        assert 1 <= len(text.split()) <= cfg.render.caption_words_per_line
        # A caption line never spans the scene cut.
        assert end <= scene_two_start or start >= scene_two_start
    assert [t for _, _, t in lines] == [
        "The ocean covers most",
        "of our planet and",
        "hides",
        "deep trenches.",  # sentence end closes the line early
        "Nobody has mapped them",
        "all",
    ]


def test_event_timing_rules(tmp_path: Path) -> None:
    cfg = Config()
    cfg.render.caption_words_per_line = 2
    words = [
        ("Alpha", 0.00, 0.40),
        ("beta", 0.50, 0.90),
        ("gamma", 1.00, 1.40),
        ("delta", 1.50, 1.90),
        ("epsilon", 3.00, 3.40),  # 1.1 s silence before this word: new line
    ]
    narration = make_narration([words], [5.0])
    events = parse_events(build_ass(narration, "long", cfg, tmp_path / "t.ass"))
    assert [(s, e, highlighted_word(t)) for s, e, t in events] == [
        (0, 50, "Alpha"),
        (50, 100, "beta"),  # line ends when the next line starts (1.00 < 0.90 + 0.3)
        (100, 150, "gamma"),
        (150, 220, "delta"),  # 1.90 + 0.3 linger, next line starts later
        (300, 370, "epsilon"),  # last word + 0.3
    ]
    assert [t for _, _, t in lines_of(events)] == ["Alpha beta", "gamma delta", "epsilon"]


def test_gap_splits_line_even_below_word_limit(tmp_path: Path) -> None:
    cfg = Config()  # 4 words per line
    words = [("one", 0.0, 0.3), ("two", 0.35, 0.6), ("three", 1.3, 1.6), ("four", 1.65, 1.9)]
    events = parse_events(build_ass(make_narration([words], [3.0]), "long", cfg, tmp_path / "g.ass"))
    assert [t for _, _, t in lines_of(events)] == ["one two", "three four"]


def test_linger_clamped_to_total_duration(tmp_path: Path) -> None:
    narration = make_narration([[("end", 0.5, 0.95)]], [1.0])
    events = parse_events(build_ass(narration, "long", Config(), tmp_path / "c.ass"))
    assert events[0][:2] == (50, 100)


def test_short_layout_uppercase_and_three_words(tmp_path: Path) -> None:
    cfg = Config()
    cfg.render.caption_words_per_line = 5  # shorts still use at most 3
    narration = make_narration(
        [even_words("tiny ants can lift fifty times their body weight"), even_words("wow ok")],
        [3.2, 1.0],
    )
    out = build_ass(narration, "short", cfg, tmp_path / "short.ass")
    assert header_value(out, "PlayResX") == "1080"
    assert header_value(out, "PlayResY") == "1920"
    style = style_fields(out)
    assert 80 <= int(style["Fontsize"]) <= 92
    assert style["Alignment"] in {"2", "5"}
    assert 0.30 * 1920 <= int(style["MarginV"]) <= 0.40 * 1920

    events = parse_events(out)
    assert_well_formed(events)
    lines = lines_of(events)
    for _, _, text in lines:
        assert text == text.upper()
        assert 1 <= len(text.split()) <= 3
    assert " ".join(t for _, _, t in lines) == "TINY ANTS CAN LIFT FIFTY TIMES THEIR BODY WEIGHT WOW OK"


def test_long_single_word_is_shrunk_to_fit(tmp_path: Path) -> None:
    narration = make_narration([[("Pneumonoultramicroscopicsilicovolcanoconiosis", 0.1, 1.5)]], [2.0])
    text = parse_events(build_ass(narration, "short", Config(), tmp_path / "w.ass"))[0][2]
    m = re.match(r"^\{\\fs(\d+)\}", text)
    assert m, text
    assert 10 <= int(m.group(1)) < 86


def test_unsorted_overlapping_and_invalid_words(tmp_path: Path) -> None:
    narration = make_narration([[]], [4.0])
    narration.words = [
        WordTiming(word="third", start=1.0, end=1.2),
        WordTiming(word="first", start=0.0, end=0.6),
        WordTiming(word="second", start=0.5, end=1.5),  # overlaps both neighbours
        WordTiming(word="  ", start=1.1, end=1.3),  # blank: dropped
        WordTiming(word="nan", start=float("nan"), end=1.0),  # invalid: dropped
        WordTiming(word="same", start=1.0, end=1.0),  # same start as "third", zero length
    ]
    events = parse_events(build_ass(narration, "long", Config(), tmp_path / "u.ass"))
    assert_well_formed(events)
    assert [highlighted_word(t) for _, _, t in events][:2] == ["first", "second"]
    assert all("nan" not in plain(t).split() for _, _, t in events)


def test_empty_words_gives_valid_file(tmp_path: Path) -> None:
    narration = make_narration([[]], [2.0])
    out = build_ass(narration, "long", Config(), tmp_path / "empty.ass")
    content = out.read_text(encoding="utf-8")
    assert "[Events]" in content and "Format: Layer, Start, End" in content
    assert parse_events(out) == []


def test_special_characters_are_escaped(tmp_path: Path) -> None:
    words = [("{\\an8}hack", 0.1, 0.5), ("C:\\temp\\new", 0.6, 1.0), ("a}b{c", 1.1, 1.4), ("50%,", 1.5, 1.8)]
    out = build_ass(make_narration([words], [2.5]), "long", Config(), tmp_path / "s.ass")
    events = parse_events(out)
    assert_well_formed(events)
    for _, _, text in events:
        # Only our own two colour tags (and no other override blocks) may appear.
        unescaped_blocks = re.findall(r"(?<!\\)\{[^}]*\}", text)
        assert sorted(unescaped_blocks) == sorted([HIGHLIGHT_ON, HIGHLIGHT_OFF])
        assert "\\N" not in text and "\\n" not in text and "\\h" not in text
    assert plain(events[0][2]) == "{\u29f5an8}hack C:\u29f5temp\u29f5new a}b{c 50%,"
    assert "\\{" in events[0][2] and "\\}" in events[0][2]


def test_invalid_config_and_format(tmp_path: Path) -> None:
    narration = make_narration([[("x", 0.0, 0.5)]], [1.0])
    with pytest.raises(ValueError):
        build_ass(narration, "medium", Config(), tmp_path / "x.ass")  # type: ignore[arg-type]
    cfg = Config()
    cfg.render.caption_words_per_line = 0
    with pytest.raises(ValueError):
        build_ass(narration, "long", cfg, tmp_path / "x.ass")


def test_font_name_with_comma_is_sanitized(tmp_path: Path) -> None:
    cfg = Config()
    cfg.render.font_name = "Bad,Font"
    out = build_ass(make_narration([[("x", 0.0, 0.5)]], [1.0]), "long", cfg, tmp_path / "f.ass")
    assert style_fields(out)["Fontname"] == "Bad Font"


def test_font_file_mismatch_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    narration = make_narration([[("x", 0.0, 0.5)]], [1.0])
    cfg = Config()
    cfg.render.font_file = tmp_path / "missing.ttf"
    with caplog.at_level(logging.WARNING, logger="ytauto.subtitles"):
        build_ass(narration, "long", cfg, tmp_path / "a.ass")
    assert "does not exist" in caplog.text

    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    if not font.is_file():
        pytest.skip("DejaVu Sans Bold not installed")
    caplog.clear()
    cfg.render.font_file = font
    cfg.render.font_name = "DejaVu Sans"
    with caplog.at_level(logging.WARNING, logger="ytauto.subtitles"):
        build_ass(narration, "long", cfg, tmp_path / "b.ass")
    assert caplog.text == ""
    cfg.render.font_name = "Comic Sans MS"
    with caplog.at_level(logging.WARNING, logger="ytauto.subtitles"):
        build_ass(narration, "long", cfg, tmp_path / "c.ass")
    assert "DejaVu Sans" in caplog.text


# ----------------------------------------------------------------------------- real libass rendering
@needs_ffmpeg
@pytest.mark.parametrize(("fmt", "width", "height"), [("long", 1920, 1080), ("short", 1080, 1920)])
def test_renders_with_ffmpeg_ass_filter(tmp_path: Path, fmt: str, width: int, height: int) -> None:
    narration = make_narration(
        [even_words("Light from the Sun takes eight minutes", start=0.0, step=0.15), even_words("to reach us.")],
        [1.2, 1.5],
    )
    out = build_ass(narration, fmt, Config(), tmp_path / f"{fmt}.ass")  # type: ignore[arg-type]
    render_null(out, width, height)

    white, gold, top = count_pixels(render_frame(out, width, height, at=0.5))
    assert white > 500, "caption text not rendered"
    assert gold > 200, "highlighted word not rendered"
    if fmt == "long":
        assert top > height * 0.75, "long-form captions belong at the bottom"
    else:
        assert height * 0.45 < top < height * 0.70, "shorts captions belong a bit below the centre"


@needs_ffmpeg
def test_special_characters_and_empty_file_render(tmp_path: Path) -> None:
    words = [("{\\an8}", 0.0, 0.4), ("C:\\x\\N", 0.4, 0.8), ("}{", 0.8, 1.2), ("Ünïcödé—ok…", 1.2, 1.9)]
    special = build_ass(make_narration([words], [2.0]), "long", Config(), tmp_path / "special.ass")
    render_null(special, 1920, 1080)
    white, gold, top = count_pixels(render_frame(special, 1920, 1080, at=0.2))
    assert white > 500 and gold > 50
    assert top > 1080 * 0.75  # "{\an8}" was shown as text, not obeyed as "move to top"

    empty = build_ass(make_narration([[]], [2.0]), "short", Config(), tmp_path / "empty.ass")
    render_null(empty, 1080, 1920)
