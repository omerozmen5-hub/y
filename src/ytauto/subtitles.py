"""Burned-in captions: an ASS subtitle file built from the narration's word timings.

Words are grouped into short caption lines (``cfg.render.caption_words_per_line``
words for long videos, at most 3 for shorts). A line never spans two scenes or a
silence longer than :data:`MAX_WORD_GAP`, and a new line starts after the end of a
sentence. Each line is shown from its first word's start until the next line starts
or :data:`LINGER` seconds after its last word, whichever comes first.

The word being spoken is highlighted karaoke-style. Instead of ``\\k`` tags, every line
is written as one ``Dialogue`` per word activation (same text, a different word
coloured). The events of a line are contiguous and no two events ever overlap, so
libass never pushes one caption out of the way of another.

All times are computed in integer centiseconds (the ASS resolution) so rounding
cannot create overlaps or gaps between consecutive events.
"""
from __future__ import annotations

import bisect
import logging
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .models import Format, Narration, WordTiming

logger = logging.getLogger(__name__)

STYLE_NAME = "Caption"
MAX_WORD_GAP = 0.6  # seconds of silence between two words that always starts a new line
LINGER = 0.3  # seconds a line stays up after its last word (unless the next line starts)
SHORT_MAX_WORDS_PER_LINE = 3
DEFAULT_FONT = "DejaVu Sans"

# Colours as BGR hex (ASS order). Style fields add an alpha byte: &HAABBGGRR, 00 = opaque.
TEXT_BGR = "FFFFFF"  # white
HIGHLIGHT_BGR = "00D7FF"  # gold (#FFD700): the word being spoken
OUTLINE_BGR = "000000"  # black
SHADOW_ALPHA_BGR = "64000000"  # black shadow, ~60% opaque

_SENTENCE_END = re.compile(r"[.!?…][\"'”’)\]]*$")
_BACKSLASH_LOOKALIKE = "⧵"  # REVERSE SOLIDUS OPERATOR, renders like "\"


@dataclass(frozen=True)
class _Layout:
    width: int
    height: int
    font_size: int
    outline: float
    shadow: float
    alignment: int  # numpad layout: 2 = bottom centre
    margin_lr: int
    margin_v: int
    uppercase: bool
    words_per_line: int
    max_chars: int  # rough number of characters that fit on one line


@dataclass(frozen=True)
class _Word:
    text: str  # display text, not yet escaped
    start_cs: int
    end_cs: int
    scene: int


# --------------------------------------------------------------------------- public API
def build_ass(narration: Narration, fmt: Format, cfg: Config, out_path: Path) -> Path:
    """Write the caption track for ``narration`` to ``out_path`` (ASS) and return the path.

    Args:
        narration: word timings and scene layout from :func:`ytauto.tts.synthesize`.
        fmt: ``"long"`` (bottom-centre captions) or ``"short"`` (large, upper-case,
            raised captions); the video resolution comes from ``cfg.fmt(fmt)``.
        cfg: configuration (``cfg.render.font_name``, ``caption_words_per_line``).
        out_path: destination file; parent directories are created.

    Raises:
        ValueError: invalid format or caption configuration.
        OSError: the file cannot be written.
    """
    layout = _layout(fmt, cfg)
    font = _font_name(cfg)
    words = _prepare_words(narration, layout)
    groups = _group_words(words, layout)
    events = _events(groups, narration.total_duration, layout)

    lines = [*_header(layout, font), *events]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    partial = out_path.with_name(out_path.name + ".part")
    with open(partial, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    partial.replace(out_path)
    logger.info(
        "Captions: %d word(s) in %d line(s), %d event(s) -> %s", len(words), len(groups), len(events), out_path
    )
    return out_path


def format_ass_time(seconds: float) -> str:
    """Format seconds as an ASS timestamp ``H:MM:SS.cc`` (rounded to centiseconds, >= 0)."""
    return _timestamp(_cs(seconds))


def escape_ass_text(text: str) -> str:
    """Make arbitrary text safe for the Text field of an ASS ``Dialogue`` line.

    Line breaks and other whitespace runs become single spaces and control characters
    are removed. ``{``/``}`` (override blocks) are escaped as ``\\{``/``\\}``, which
    libass renders literally. A backslash would combine with the next character into an
    escape such as ``\\N``, so it is replaced by the look-alike U+29F5.
    """
    text = " ".join(text.split())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cc")
    text = text.replace("\\", _BACKSLASH_LOOKALIKE)
    return text.replace("{", "\\{").replace("}", "\\}")


# --------------------------------------------------------------------------- layout
def _layout(fmt: Format, cfg: Config) -> _Layout:
    fc = cfg.fmt(fmt)  # raises ValueError for an unknown format
    width, height = int(fc.width), int(fc.height)
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid {fmt} resolution {width}x{height}")
    per_line = cfg.render.caption_words_per_line
    if per_line < 1:
        raise ValueError(f"render.caption_words_per_line must be >= 1, got {per_line}")

    if fmt == "short":
        font_size = max(10, round(height * 0.045))  # 86 px at 1920 high
        outline, shadow = round(font_size * 0.07, 1), round(font_size * 0.03, 1)
        margin_lr, margin_v = round(width * 0.08), round(height * 0.35)  # text sits ~65% down
        uppercase, per_line, char_em = True, min(per_line, SHORT_MAX_WORDS_PER_LINE), 0.66
    else:
        font_size = max(10, round(height * 0.054))  # 58 px at 1080 high
        outline, shadow = round(font_size * 0.06, 1), round(font_size * 0.025, 1)
        margin_lr, margin_v = round(width * 0.06), round(height * 0.06)
        uppercase, char_em = False, 0.62
    max_chars = max(6, int((width - 2 * margin_lr) / (font_size * char_em)))
    return _Layout(
        width=width, height=height, font_size=font_size, outline=outline, shadow=shadow,
        alignment=2, margin_lr=margin_lr, margin_v=margin_v, uppercase=uppercase,
        words_per_line=per_line, max_chars=max_chars,
    )


def _font_name(cfg: Config) -> str:
    name = " ".join(cfg.render.font_name.replace(",", " ").split())  # commas would break the Style line
    if not name:
        logger.warning("render.font_name is empty; using %s for captions", DEFAULT_FONT)
        name = DEFAULT_FONT
    font_file = cfg.render.font_file
    if font_file is not None:
        _check_font_file(Path(font_file), name)
    return name


def _check_font_file(path: Path, name: str) -> None:
    """Warn when render.font_file looks inconsistent with render.font_name.

    libass picks fonts by family name, so font_name must name the family inside
    font_file (which the renderer passes to libass as its fonts directory).
    """
    if not path.is_file():
        logger.warning("render.font_file %s does not exist; captions fall back to system fonts", path)
        return
    try:
        from PIL import ImageFont

        family = ImageFont.truetype(str(path), size=12).getname()[0]
    except Exception as exc:  # unreadable/unsupported font: libass will report it too
        logger.warning("Could not read render.font_file %s: %s", path, exc)
        return
    if family and family.casefold() != name.casefold():
        logger.warning(
            "render.font_name is %r but %s contains the family %r; set render.font_name to %r "
            "or libass may not use this font",
            name, path, family, family,
        )


def _header(layout: _Layout, font: str) -> list[str]:
    style = ",".join(
        str(v)
        for v in (
            STYLE_NAME, font, layout.font_size,
            f"&H00{TEXT_BGR}", f"&H00{HIGHLIGHT_BGR}", f"&H00{OUTLINE_BGR}", f"&H{SHADOW_ALPHA_BGR}",
            -1, 0, 0, 0,  # Bold, Italic, Underline, StrikeOut
            100, 100, 0, 0,  # ScaleX, ScaleY, Spacing, Angle
            1, layout.outline, layout.shadow,  # BorderStyle 1 = outline + drop shadow
            layout.alignment, layout.margin_lr, layout.margin_lr, layout.margin_v,
            1,  # Encoding
        )
    )
    return [
        "[Script Info]",
        "; Generated by ytauto",
        "Title: ytauto captions",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: None",
        f"PlayResX: {layout.width}",
        f"PlayResY: {layout.height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: {style}",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]


# --------------------------------------------------------------------------- words → lines
def _prepare_words(narration: Narration, layout: _Layout) -> list[_Word]:
    """Clean, sort and tag words with their scene; drop words that cannot be shown."""
    scene_starts = sorted(s.start for s in narration.scenes)
    usable: list[WordTiming] = []
    for w in narration.words:
        if not (math.isfinite(w.start) and math.isfinite(w.end)):
            logger.warning("Skipping caption word %r with invalid timing %r-%r", w.word, w.start, w.end)
            continue
        usable.append(w)
    usable.sort(key=lambda w: (w.start, w.end))

    words: list[_Word] = []
    for w in usable:
        text = " ".join(w.word.split())
        if layout.uppercase:
            text = text.upper()
        if not escape_ass_text(text):
            continue
        start = max(0.0, w.start)
        scene = max(0, bisect.bisect_right(scene_starts, start + 1e-6) - 1)
        start_cs = _cs(start)
        words.append(_Word(text, start_cs, max(start_cs, _cs(w.end)), scene))
    return words


def _group_words(words: Sequence[_Word], layout: _Layout) -> list[list[_Word]]:
    max_gap_cs = round(MAX_WORD_GAP * 100)
    groups: list[list[_Word]] = []
    current: list[_Word] = []
    for word in words:
        if current:
            prev = current[-1]
            chars = sum(len(w.text) for w in current) + len(current) + len(word.text)
            if (
                word.scene != prev.scene
                or word.start_cs - prev.end_cs > max_gap_cs
                or len(current) >= layout.words_per_line
                or chars > layout.max_chars
                or _SENTENCE_END.search(prev.text)
            ):
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)
    return groups


def _events(groups: Sequence[Sequence[_Word]], total_duration: float, layout: _Layout) -> list[str]:
    total_cs = _cs(total_duration) if math.isfinite(total_duration) else 0
    linger_cs = round(LINGER * 100)
    events: list[str] = []
    prev_end = 0
    for gi, group in enumerate(groups):
        start = max(group[0].start_cs, prev_end)
        end = group[-1].end_cs + linger_cs
        if gi + 1 < len(groups):
            end = min(end, groups[gi + 1][0].start_cs)
        if total_cs > start:
            end = min(end, total_cs)
        if end <= start:
            continue
        # Word k is highlighted from its own start until the next word starts.
        marks = [start]
        for word in group[1:]:
            marks.append(min(max(word.start_cs, marks[-1]), end))
        marks.append(end)
        prefix = _fit_prefix(group, layout)
        for k in range(len(group)):
            if marks[k + 1] > marks[k]:
                text = prefix + _line_text(group, k)
                events.append(
                    f"Dialogue: 0,{_timestamp(marks[k])},{_timestamp(marks[k + 1])},{STYLE_NAME},,0,0,0,,{text}"
                )
        prev_end = end
    return events


def _line_text(group: Sequence[_Word], highlighted: int) -> str:
    parts = []
    for i, word in enumerate(group):
        text = escape_ass_text(word.text)
        if i == highlighted:
            text = f"{{\\1c&H{HIGHLIGHT_BGR}&}}{text}{{\\1c&H{TEXT_BGR}&}}"
        parts.append(text)
    return " ".join(parts)


def _fit_prefix(group: Sequence[_Word], layout: _Layout) -> str:
    """Shrink the font for a single word too long to fit on one line (libass cannot wrap it)."""
    if len(group) != 1 or len(group[0].text) <= layout.max_chars:
        return ""
    size = max(10, math.floor(layout.font_size * layout.max_chars / len(group[0].text)))
    return f"{{\\fs{size}}}"


# --------------------------------------------------------------------------- time helpers
def _cs(seconds: float) -> int:
    if not math.isfinite(seconds):
        raise ValueError(f"invalid time {seconds!r}")
    return max(0, int(round(seconds * 100)))


def _timestamp(cs: int) -> str:
    hours, rest = divmod(cs, 360_000)
    minutes, rest = divmod(rest, 6_000)
    secs, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"
