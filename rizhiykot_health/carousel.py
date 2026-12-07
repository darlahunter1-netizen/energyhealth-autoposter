"""Russian health posts become English carousels.

A carousel is the format that has to be *read*, so the layout is built around
one rule: no text is ever cut to make it fit. A slide that shrinks its font
until it is unreadable is worse than a post split into more slides.

Slides are 1080x1350 - the tallest image Instagram will show in a feed without
cropping - and follow a fixed pattern:

    cover      big number or promise, one line of setup
    content    1-2 short lines per slide, one idea each
    closing    what to do now, plus the handle

Russian and English live in a translation cache outside this module; by the
time a slide is drawn it holds plain English strings.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1080, 1350
MARGIN = 84

INK = (28, 34, 38)            # near-black, softer than #000 on a phone
CREAM = (247, 244, 238)
ACCENT = (34, 120, 96)        # deep green: health without the pharmacy look
ACCENT_LIGHT = (150, 205, 180)
SOFT = (140, 152, 148)


class CarouselError(RuntimeError):
    """A slide could not be drawn or the text does not fit."""


@dataclass
class Slide:
    kicker: str = ""
    title: str = ""
    lines: list[str] = None
    number: int = 0
    total: int = 0
    handle: str = ""
    kind: str = "content"      # cover | content | closing

    def __post_init__(self):
        self.lines = self.lines or []


def find_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """A real font, because PIL's bitmap default is unreadable at this size."""
    import glob

    candidates: list[str] = []
    if bold:
        candidates += glob.glob("/usr/share/fonts/**/DejaVuSans-Bold.ttf", recursive=True)
        candidates += glob.glob("/usr/share/fonts/**/*Bold*.ttf", recursive=True)
    candidates += glob.glob("/usr/share/fonts/**/DejaVuSans.ttf", recursive=True)
    candidates += glob.glob("/usr/share/fonts/**/*.ttf", recursive=True)
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise CarouselError("no TrueType font on this machine")


def wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    """Greedy wrap, but never split a word that does not fit on its own."""
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if font.getlength(candidate) <= width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def fit_text(text: str, width: int, height: int, max_size: int = 76,
             min_size: int = 34, bold: bool = True, line_gap: float = 1.18):
    """Largest size at which the whole text fits in the box.

    Returns (lines, font, line_height). Raises when even `min_size` overflows,
    because silently shrinking past that is how carousels end up with six-point
    text that nobody can read.
    """
    size = max_size
    while size >= min_size:
        font = find_font(size, bold)
        lines = wrap(text, font, width)
        line_height = int(size * line_gap)
        if len(lines) * line_height <= height:
            return lines, font, line_height
        size -= 3
    raise CarouselError(f"text does not fit at {min_size}px: {text[:60]!r}")


def _background(draw: ImageDraw.ImageDraw, kind: str) -> None:
    draw.rectangle([0, 0, WIDTH, HEIGHT], fill=CREAM)
    # a quiet accent band, so a slide is recognisable in the feed thumbnail
    if kind == "cover":
        draw.rectangle([0, 0, WIDTH, 18], fill=ACCENT)
        draw.rectangle([0, HEIGHT - 260, WIDTH, HEIGHT], fill=(238, 234, 226))
    elif kind == "closing":
        draw.rectangle([0, 0, WIDTH, HEIGHT], fill=ACCENT)
    else:
        draw.rectangle([0, HEIGHT - 12, WIDTH, HEIGHT], fill=ACCENT_LIGHT)


def _block_height(parts: list[tuple[list[str], int]]) -> int:
    """Total height of a stack of (lines, line_height) blocks."""
    return sum(len(lines) * lh for lines, lh in parts)


def draw_slide(slide: Slide, out: Path) -> Path:
    """One slide, with its text block centred in the space it has.

    The first version of this file anchored everything to the top, which left
    two thirds of every content slide empty - it read as a template that had
    failed to load. A slide has one idea on it, so the idea sits in the middle
    where the eye already is.
    """
    image = Image.new("RGB", (WIDTH, HEIGHT), CREAM)
    draw = ImageDraw.Draw(image)
    _background(draw, slide.kind)

    dark = slide.kind == "closing"
    body_colour = CREAM if dark else INK
    muted = (206, 226, 216) if dark else SOFT
    top = MARGIN + 40
    bottom = HEIGHT - 190
    usable_w = WIDTH - 2 * MARGIN

    # measure first, so the block can be centred instead of stacking from the top
    parts: list[tuple[list[str], int, ImageFont.FreeTypeFont, tuple]] = []
    if slide.kicker:
        f = find_font(34, bold=True)
        lines = wrap(slide.kicker.upper(), f, usable_w)[:2]
        parts.append((lines, 46, f, (ACCENT_LIGHT if dark else ACCENT)))
    if slide.title:
        lines, f, lh = fit_text(
            slide.title, usable_w,
            max(520, HEIGHT - top - bottom - (180 if slide.lines else 0)),
            max_size=92 if slide.kind == "cover" else 64)
        parts.append((lines, lh, f, body_colour))
    if slide.lines:
        lines, f, lh = fit_text("\n".join(slide.lines), usable_w, 520,
                                max_size=44, min_size=30, bold=False, line_gap=1.34)
        parts.append((lines, lh, f, body_colour))

    gaps = [0] + [34] * (len(parts) - 1)
    block = _block_height([(lines, lh) for lines, lh, _f, _c in parts]) + sum(gaps)
    y = top + max(0, (bottom - top - block) // 2)

    if slide.kind == "content" and slide.number:
        # the slide's number is the one large graphic element; it gives the
        # series a rhythm when someone swipes through
        num_font = find_font(120, bold=True)
        draw.text((MARGIN, y - 150), f"{slide.number - 1:02d}", font=num_font,
                  fill=ACCENT_LIGHT)

    for (lines, lh, font, colour), gap in zip(parts, gaps):
        y += gap
        for line in lines:
            draw.text((MARGIN, y), line, font=font, fill=colour)
            y += lh

    footer_font = find_font(30, bold=True)
    footer_colour = (206, 226, 216) if dark else SOFT
    if slide.kind != "closing":
        if slide.number:
            draw.text((MARGIN, HEIGHT - 118), f"{slide.number:02d} / {slide.total:02d}",
                      font=footer_font, fill=ACCENT)
        if slide.handle:
            w = footer_font.getlength(slide.handle)
            draw.text((WIDTH - MARGIN - w, HEIGHT - 118), slide.handle,
                      font=footer_font, fill=footer_colour)
    elif slide.handle:
        w = footer_font.getlength(slide.handle)
        draw.text(((WIDTH - w) / 2, HEIGHT - 150), slide.handle,
                  font=footer_font, fill=(206, 226, 216))

    out.parent.mkdir(parents=True, exist_ok=True)
    image.save(out, quality=92, optimize=True)
    return out


def build(post: dict, out_dir: Path, handle: str = "") -> list[Path]:
    """Draw a whole carousel from a planned post.

    `post` is the shape `planner.py` produces:
        {"kicker": str, "title": str, "slides": [{"title", "lines"}], "closing": str}
    """
    slides: list[Slide] = []
    total = len(post.get("slides") or []) + 2
    slides.append(Slide(kicker=post.get("kicker", ""), title=post.get("title", ""),
                        number=1, total=total, handle=handle, kind="cover"))
    for index, item in enumerate(post.get("slides") or [], start=2):
        slides.append(Slide(title=item.get("title", ""), lines=item.get("lines") or [],
                            number=index, total=total, handle=handle))
    slides.append(Slide(title=post.get("closing", ""), lines=post.get("closing_lines") or [],
                        kind="closing", handle=handle))

    paths: list[Path] = []
    for index, slide in enumerate(slides, start=1):
        paths.append(draw_slide(slide, out_dir / f"slide-{index:02d}.jpg"))
    return paths
