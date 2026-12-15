"""YouTube thumbnail: a still from the video's footage with big, bold, outlined text.

* Background: a frame from the first usable video clip (at 40% of its length), else
  the first usable image, else a generated gradient. It is colour-graded, darkened and
  vignetted so the text stands out.
* Text: ``script.thumbnail_text`` in upper case. It is wrapped onto at most
  :data:`MAX_LINES` lines, choosing the line split and font size that make it as large
  as possible inside :data:`TEXT_BOX` (preferring evenly long lines when that costs
  little size). Words get a thick black outline and a soft drop
  shadow, and one key word is highlighted in yellow (the rest are white).
* Output: 1280x720 JPEG below YouTube's 2 MB limit (the quality steps down if needed).

Font: ``cfg.render.font_file`` if set, else DejaVu Sans Bold (common install paths,
then ``fc-match``), else Pillow's built-in font (with a warning).
"""
from __future__ import annotations

import io
import itertools
import logging
import re
import shutil
import subprocess
import tempfile
import unicodedata
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from .config import Config
from .ffmpeg_utils import extract_frame, probe_media
from .models import SceneMedia, VideoScript
from .render import IMAGE_EXTENSIONS, open_rgb_image

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1280, 720
MAX_BYTES = 2_000_000  # YouTube allows 2 MB; staying under 2,000,000 bytes satisfies either reading
JPEG_QUALITIES = (92, 88, 84, 80, 75, 70, 60, 50, 40)
FRAME_POSITION = 0.4  # fraction of a clip's length where the background frame is taken
MAX_BACKGROUND_ATTEMPTS = 6

MAX_LINES = 3
MAX_WORDS = 8
MIN_FONT_SIZE = 24
MAX_FONT_SIZE = 230
SMALL_FONT_WARNING = 60
BALANCE_SIZE_TOLERANCE = 0.9  # a split may trade up to 10% of font size for more even lines
STROKE_RATIO = 0.085  # outline width relative to the font size
LINE_GAP_RATIO = 0.14
SHADOW_OFFSET_RATIO = 0.035
SHADOW_BLUR_RATIO = 0.045
SHADOW_OPACITY = 0.75
# left, top, right, bottom; the larger bottom margin keeps the text clear of the duration badge
TEXT_BOX = (64, 44, WIDTH - 64, HEIGHT - 96)

TEXT_COLOR = (255, 255, 255)
HIGHLIGHT_COLOR = (255, 214, 0)
STROKE_COLOR = (0, 0, 0)

FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # Debian / Ubuntu
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",  # Fedora
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",  # Arch
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/usr/local/share/fonts/DejaVuSans-Bold.ttf",
    "/opt/homebrew/share/fonts/DejaVuSans-Bold.ttf",
    "~/Library/Fonts/DejaVuSans-Bold.ttf",
    "/Library/Fonts/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/DejaVuSans-Bold.ttf",
)
FC_MATCH_PATTERN = "DejaVu Sans:style=Bold"

STOPWORDS = frozenset(
    "A AN AND ARE AS AT BE BUT BY CAN DO FOR FROM HAS HAVE HOW I IF IN INTO IS IT ITS MY NO NOT OF ON "
    "OR OUR SO THAT THE THEIR THEN THERE THIS TO WAS WE WERE WHAT WHEN WHERE WHO WHY WILL WITH YOU YOUR".split()
)
# (dark corner, other corner, glow) colours for the generated background
BACKGROUND_PALETTES: tuple[tuple[tuple[int, int, int], ...], ...] = (
    ((15, 32, 39), (44, 83, 100), (80, 160, 190)),
    ((20, 30, 48), (53, 87, 125), (110, 150, 220)),
    ((32, 1, 34), (111, 0, 0), (220, 70, 60)),
    ((15, 12, 41), (67, 60, 140), (140, 110, 230)),
    ((29, 67, 80), (164, 57, 49), (240, 140, 90)),
    ((0, 4, 40), (0, 78, 146), (60, 160, 255)),
)

Font = ImageFont.FreeTypeFont | ImageFont.ImageFont


class ThumbnailError(RuntimeError):
    """The thumbnail could not be produced."""


@dataclass(frozen=True)
class TextLayout:
    """Where and how the thumbnail text is drawn."""

    lines: tuple[tuple[str, ...], ...]  # words per line
    font: Font
    size: int
    stroke: int
    highlight: int  # index of the highlighted word in the flattened word list
    origins: tuple[tuple[float, float], ...]  # draw origin of each line
    bbox: tuple[float, float, float, float]  # ink extent of the whole block (incl. outline)


# --------------------------------------------------------------------------- public API
def make_thumbnail(script: VideoScript, media: Sequence[SceneMedia], cfg: Config, out_path: Path) -> Path:
    """Create a 1280x720 JPEG thumbnail (< 2 MB) for ``script`` and return its absolute path.

    Args:
        script: provides ``thumbnail_text`` (falls back to the title if empty).
        media: the scene media; the first usable video clip (else image) is the background.
        cfg: configuration (``cfg.render.font_file``).
        out_path: destination file (written atomically; parent directories are created).

    Raises:
        ThumbnailError: the image could not be encoded below the size limit.
        OSError: the file cannot be written.
    """
    out = Path(out_path).absolute()
    out.parent.mkdir(parents=True, exist_ok=True)

    background, source = _background(script, media)
    image = _grade(background)
    words = thumbnail_words(script)
    if words:
        layout = layout_text(words, find_font(cfg))
        draw_text(image, layout)
        text_info = f"{' / '.join(' '.join(line) for line in layout.lines)!r} at {layout.size}px"
    else:
        logger.warning("Script has neither thumbnail text nor a title; the thumbnail has no text")
        text_info = "no text"

    data = _encode_jpeg(image)
    partial = out.with_name(out.name + ".part")
    try:
        partial.write_bytes(data)
        partial.replace(out)
    finally:
        partial.unlink(missing_ok=True)
    logger.info("Thumbnail (%s, %s): %s, %.0f KB", source, text_info, out, len(data) / 1024)
    return out


def thumbnail_words(script: VideoScript) -> list[str]:
    """Upper-case words to print: ``thumbnail_text`` (or, if empty, the title without hashtags).

    Control characters and symbols such as emoji (which the font cannot draw) are removed.
    At most :data:`MAX_WORDS` words are kept.
    """
    text = _clean(script.thumbnail_text)
    if not text:
        text = " ".join(w for w in _clean(script.title).split() if not w.startswith("#"))
    words = text.upper().split()
    if len(words) > MAX_WORDS:
        logger.warning("Thumbnail text has %d words; keeping the first %d", len(words), MAX_WORDS)
        words = words[:MAX_WORDS]
    return words


def key_word_index(words: Sequence[str]) -> int:
    """Index of the word to highlight: a non-stopword, preferring numbers, then the longest
    (the later one on ties)."""
    if not words:
        raise ValueError("no words")

    def score(i: int) -> tuple[bool, bool, int, int]:
        core = re.sub(r"[^\w]", "", words[i].upper())
        return (bool(core) and core not in STOPWORDS, any(c.isdigit() for c in core), len(core), i)

    return max(range(len(words)), key=score)


def find_font(cfg: Config) -> Path | None:
    """The TrueType/OpenType font for the thumbnail text, or ``None`` for Pillow's built-in font."""
    configured = cfg.render.font_file
    if configured is not None:
        path = Path(configured).expanduser()
        if _usable_font(path):
            return path
        logger.warning("render.font_file %s is missing or unreadable; looking for DejaVu Sans Bold", path)
    for candidate in FONT_CANDIDATES:
        path = Path(candidate).expanduser()
        if _usable_font(path):
            return path
    matched = _fc_match(FC_MATCH_PATTERN)
    if matched is not None and _usable_font(matched):
        return matched
    logger.warning("No DejaVu Sans Bold font found; the thumbnail uses Pillow's built-in font")
    return None


def layout_text(words: Sequence[str], font_path: Path | None, box: tuple[int, int, int, int] = TEXT_BOX) -> TextLayout:
    """Choose line breaks and the largest font size that fit ``words`` into ``box``.

    Every split into 1..MAX_LINES lines is sized by binary search. Among the splits within
    :data:`BALANCE_SIZE_TOLERANCE` of the largest size, the one with the most even line
    widths wins (then the larger size, then fewer lines).
    """
    if not words:
        raise ValueError("no words to lay out")
    fonts = _FontCache(font_path)
    box_w, box_h = box[2] - box[0], box[3] - box[1]

    candidates: list[tuple[tuple[tuple[str, ...], ...], int]] = []
    for split in _line_splits(words, MAX_LINES):
        fitting = _largest_fitting_size(split, fonts, box_w, box_h)
        if fitting is not None:
            candidates.append((split, fitting))

    if not candidates:  # too long even at the minimum size: use the narrowest split
        size = MIN_FONT_SIZE
        lines = min(_line_splits(words, MAX_LINES), key=lambda ls: _block(ls, fonts.get(size), size)[3])
        logger.warning("Thumbnail text does not fit even at %dpx; it may be cropped", size)
    else:
        # Among the splits that allow (nearly) the largest text, prefer evenly long lines
        # ("THE OCEAN / IS HIDING" rather than "THE / OCEAN IS HIDING"), then size, then fewer lines.
        largest = max(s for _, s in candidates)
        near_best = [c for c in candidates if c[1] >= largest * BALANCE_SIZE_TOLERANCE]
        lines, size = min(near_best, key=lambda c: (round(_raggedness(c[0], fonts.get(c[1])), 2), -c[1], len(c[0])))
        if size < SMALL_FONT_WARNING:
            logger.warning("Thumbnail text is long; it only fits at %dpx", size)

    font = fonts.get(size)
    stroke = _stroke(font, size)
    offsets, left, top, width, height = _block(lines, font, size)
    # Centre the ink block in the box.
    x0 = box[0] + (box_w - width) / 2 - left
    y0 = box[1] + (box_h - height) / 2 - top
    origins = tuple((x0 + dx, y0 + dy) for dx, dy in offsets)
    bbox = (x0 + left, y0 + top, x0 + left + width, y0 + top + height)
    flat = [w for line in lines for w in line]
    return TextLayout(
        lines=lines, font=font, size=size, stroke=stroke, highlight=key_word_index(flat), origins=origins, bbox=bbox
    )


def draw_text(image: Image.Image, layout: TextLayout) -> None:
    """Draw the laid-out text onto ``image`` (RGB, modified in place): shadow, outline, fill."""
    font, stroke = layout.font, layout.stroke
    texts = [" ".join(line) for line in layout.lines]

    # Soft drop shadow: the outlined text as a blurred mask, offset down-right.
    mask = Image.new("L", image.size, 0)
    mask_draw = ImageDraw.Draw(mask)
    shift = max(1, round(layout.size * SHADOW_OFFSET_RATIO))
    for text, (x, y) in zip(texts, layout.origins, strict=True):
        mask_draw.text((x + shift, y + shift), text, font=font, fill=255, stroke_width=stroke, stroke_fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(max(1.0, layout.size * SHADOW_BLUR_RATIO)))
    mask = mask.point(lambda v: round(v * SHADOW_OPACITY))
    image.paste(STROKE_COLOR, (0, 0), mask)

    draw = ImageDraw.Draw(image)
    word_index = 0
    for line, text, (x, y) in zip(layout.lines, texts, layout.origins, strict=True):
        draw.text((x, y), text, font=font, fill=TEXT_COLOR, stroke_width=stroke, stroke_fill=STROKE_COLOR)
        for k, word in enumerate(line):
            if word_index + k == layout.highlight:
                prefix = " ".join(line[:k]) + " " if k else ""
                draw.text(
                    (x + font.getlength(prefix), y), word, font=font, fill=HIGHLIGHT_COLOR,
                    stroke_width=stroke, stroke_fill=STROKE_COLOR,
                )
        word_index += len(line)


# --------------------------------------------------------------------------- background
def _background(script: VideoScript, media: Sequence[SceneMedia]) -> tuple[Image.Image, str]:
    ordered = sorted(media, key=lambda m: m.index)
    videos = [Path(p) for m in ordered if m.kind == "video" for p in m.paths]
    images = [Path(p) for m in ordered if m.kind == "image" for p in m.paths]
    attempts = 0
    with tempfile.TemporaryDirectory(prefix="ytauto-thumb-") as tmp:
        for path in [*videos, *images]:
            if attempts >= MAX_BACKGROUND_ATTEMPTS:
                break
            attempts += 1
            try:
                if path.suffix.lower() in IMAGE_EXTENSIONS:
                    return open_rgb_image(path, min_size=(WIDTH, HEIGHT)), f"image {path.name}"
                return _video_frame(path, Path(tmp) / f"frame_{attempts}.png"), f"frame of {path.name}"
            except Exception as exc:  # a broken file must not prevent a thumbnail
                logger.warning(
                    "Cannot use %s as the thumbnail background (%s: %s)", path, type(exc).__name__, _first_line(exc)
                )
    return _gradient_background(script.title or script.topic or "ytauto"), "generated gradient"


def _video_frame(path: Path, frame_path: Path) -> Image.Image:
    info = probe_media(path)
    if not info.has_video:
        raise ThumbnailError("no video stream")
    at = info.duration * FRAME_POSITION if info.duration else 0.0
    return open_rgb_image(extract_frame(path, frame_path, at))


def _gradient_background(seed: str) -> Image.Image:
    dark, other, glow = BACKGROUND_PALETTES[zlib.crc32(seed.encode("utf-8")) % len(BACKGROUND_PALETTES)]
    size = (WIDTH, HEIGHT)
    vertical = Image.linear_gradient("L").resize(size, Image.Resampling.BICUBIC)
    horizontal = Image.linear_gradient("L").rotate(90).resize(size, Image.Resampling.BICUBIC)
    diagonal = ImageChops.add(vertical, horizontal, scale=2.0)
    base = Image.composite(Image.new("RGB", size, other), Image.new("RGB", size, dark), diagonal)
    halo = ImageOps.invert(Image.radial_gradient("L").resize(size, Image.Resampling.BICUBIC))
    halo = halo.point(lambda v: round(v * 0.45))
    return Image.composite(Image.new("RGB", size, glow), base, halo)


def _grade(image: Image.Image) -> Image.Image:
    """Cover-fit to 1280x720, boost colour/contrast, darken, and vignette."""
    img = ImageOps.fit(image.convert("RGB"), (WIDTH, HEIGHT), method=Image.Resampling.LANCZOS)
    img = ImageEnhance.Color(img).enhance(1.2)
    img = ImageEnhance.Contrast(img).enhance(1.1)
    img = ImageEnhance.Brightness(img).enhance(0.75)
    vignette = Image.radial_gradient("L").resize((WIDTH, HEIGHT), Image.Resampling.BICUBIC)
    vignette = vignette.point(lambda v: round(max(0, v - 70) * 0.85))  # centre untouched, corners ~60% darker
    return Image.composite(Image.new("RGB", img.size, (0, 0, 0)), img, vignette)


# --------------------------------------------------------------------------- text helpers
def _clean(text: str) -> str:
    """Drop what a text font cannot draw: control/format characters, symbols such as emoji,
    variation selectors, enclosing marks (keycaps), and combining marks whose base
    character was dropped."""
    kept: list[str] = []
    base_dropped = True  # a combining mark needs a kept base character before it
    for ch in text or "":
        category = unicodedata.category(ch)
        if ch.isspace() or category.startswith("Z"):
            kept.append(" ")
            base_dropped = True
        elif category.startswith("M"):
            if category != "Me" and not base_dropped and not _is_variation_selector(ch):
                kept.append(ch)
        elif category.startswith("C") or category in ("So", "Sk"):
            base_dropped = True
        else:
            kept.append(ch)
            base_dropped = False
    return " ".join("".join(kept).split())


def _is_variation_selector(ch: str) -> bool:
    code = ord(ch)
    return 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF


class _FontCache:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._fonts: dict[int, Font] = {}

    def get(self, size: int) -> Font:
        font = self._fonts.get(size)
        if font is None:
            font = ImageFont.truetype(str(self.path), size) if self.path else ImageFont.load_default(size)
            self._fonts[size] = font
        return font


def _stroke(font: Font, size: int) -> int:
    # Bitmap fonts (Pillow without FreeType) cannot be outlined.
    return max(2, round(size * STROKE_RATIO)) if isinstance(font, ImageFont.FreeTypeFont) else 0


def _bbox(font: Font, text: str, stroke: int) -> tuple[float, float, float, float]:
    if isinstance(font, ImageFont.FreeTypeFont):
        return font.getbbox(text, stroke_width=stroke)
    return font.getbbox(text)


def _block(
    lines: Sequence[Sequence[str]], font: Font, size: int
) -> tuple[list[tuple[float, float]], float, float, float, float]:
    """Line origins relative to the block, plus the block's ink box (left, top, width, height).

    Lines are spaced by cap height so that upper-case lines look evenly spaced; each line
    is centred horizontally.
    """
    stroke = _stroke(font, size)
    cap = _bbox(font, "H", 0)
    cap_top, cap_height = cap[1], cap[3] - cap[1]
    pitch = cap_height + 2 * stroke + size * LINE_GAP_RATIO
    boxes = [_bbox(font, " ".join(line), stroke) for line in lines]
    width = max(b[2] - b[0] for b in boxes)
    offsets: list[tuple[float, float]] = []
    tops: list[float] = []
    bottoms: list[float] = []
    for k, b in enumerate(boxes):
        dx = (width - (b[2] - b[0])) / 2 - b[0]  # centre the line's ink in the block width
        dy = k * pitch - cap_top
        offsets.append((dx, dy))
        tops.append(dy + b[1])
        bottoms.append(dy + b[3])
    top, bottom = min(tops), max(bottoms)
    return offsets, 0.0, top, width, bottom - top


def _raggedness(lines: Sequence[Sequence[str]], font: Font) -> float:
    """0 when all lines are equally wide, approaching 1 when one line is much shorter."""
    widths = [font.getlength(" ".join(line)) for line in lines]
    return 1.0 - min(widths) / max(widths) if max(widths) > 0 else 0.0


def _fits(lines: Sequence[Sequence[str]], fonts: _FontCache, size: int, box_w: float, box_h: float) -> bool:
    _, _, _, width, height = _block(lines, fonts.get(size), size)
    return width <= box_w and height <= box_h


def _largest_fitting_size(
    lines: Sequence[Sequence[str]], fonts: _FontCache, box_w: float, box_h: float
) -> int | None:
    if not isinstance(fonts.get(MIN_FONT_SIZE), ImageFont.FreeTypeFont):
        return MIN_FONT_SIZE if _fits(lines, fonts, MIN_FONT_SIZE, box_w, box_h) else None
    if not _fits(lines, fonts, MIN_FONT_SIZE, box_w, box_h):
        return None
    lo, hi = MIN_FONT_SIZE, MAX_FONT_SIZE  # invariant: lo fits
    if _fits(lines, fonts, hi, box_w, box_h):
        return hi
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if _fits(lines, fonts, mid, box_w, box_h):
            lo = mid
        else:
            hi = mid
    return lo


def _line_splits(words: Sequence[str], max_lines: int) -> Iterator[tuple[tuple[str, ...], ...]]:
    """Every way to break ``words`` into 1..max_lines non-empty lines, in order."""
    n = len(words)
    for count in range(1, min(max_lines, n) + 1):
        for cuts in itertools.combinations(range(1, n), count - 1):
            bounds = (0, *cuts, n)
            yield tuple(tuple(words[a:b]) for a, b in itertools.pairwise(bounds))


# --------------------------------------------------------------------------- output
def _encode_jpeg(image: Image.Image) -> bytes:
    for quality in JPEG_QUALITIES:
        buffer = io.BytesIO()
        image.save(
            buffer, "JPEG", quality=quality, optimize=True, progressive=True,
            subsampling=0 if quality >= 80 else 2,  # 4:4:4 keeps coloured text edges crisp
        )
        if buffer.tell() < MAX_BYTES:
            return buffer.getvalue()
        logger.debug("Thumbnail at JPEG quality %d is %d bytes; trying lower quality", quality, buffer.tell())
    raise ThumbnailError(f"cannot encode the thumbnail below {MAX_BYTES} bytes")


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _usable_font(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        ImageFont.truetype(str(path), 20)
    except OSError:
        return False
    return True


def _fc_match(pattern: str) -> Path | None:
    if shutil.which("fc-match") is None:
        return None
    try:
        proc = subprocess.run(
            ["fc-match", "--format=%{file}", pattern],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("fc-match failed: %s", exc)
        return None
    found = proc.stdout.strip()
    return Path(found) if proc.returncode == 0 and found else None
