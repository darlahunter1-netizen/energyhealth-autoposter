"""The .ass subtitle track.

libass is used rather than ffmpeg's `drawtext` for one reason: `drawtext`
renders one line, does not wrap, and will happily run the text off the frame.
libass wraps, supports the styles below, and is what every player that has ever
shown a subtitle already uses.

The style is deliberately dull: white text, a black outline and a soft shadow.
Anything fancier - coloured boxes, karaoke sweeps - fights the face in the video
and, on a testimonial, reads as advertising rather than as a person talking.
"""
from __future__ import annotations

from pathlib import Path

WIDTH, HEIGHT = 1080, 1920
FONT = "Montserrat"
FONT_SIZE = 52
STROKE = 4
MARGIN_V = 340          # above the Instagram caption and action buttons

# Many testimonials arrive with a *Russian* subtitle track burned into the
# picture, low in the frame. English laid over it at the usual margin reads as
# one illegible pile of two languages. When a source carries that track, the
# English is lifted above it and the Russian is covered instead of competed
# with: a viewer who cannot read it must not see it half-hidden behind ours.
BURNED_IN_TOP = 0.83     # where the source's own subtitles start, as a share of height
COVER_BAND = 340         # that strip, cut off and filled flat
INSIDE_BAND_MARGIN_V = 150   # the English then sits inside the filled strip
# After the lift the English sits where it would on an ordinary frame: the old
# margin counts from the bottom of the *shifted* picture, so the strip the
# Russian titles occupied is now empty space below it.
LIFTED_MARGIN_V = MARGIN_V


def _time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, rest = divmod(rest, 60)
    whole = int(rest)
    hundredths = int(round((rest - whole) * 100))
    if hundredths == 100:
        whole += 1
        hundredths = 0
    return f"{int(hours):d}:{int(minutes):02d}:{whole:02d}.{hundredths:02d}"


def escape(text: str) -> str:
    """Braces start an override block in .ass; newlines are mandatory breaks."""
    return (text.replace("\\", r"\\")
                .replace("{", "(").replace("}", ")")
                .replace("\n", r"\N"))


def has_burned_in_subtitles(video: Path) -> bool:
    """Is there a band of subtitle-bright pixels low in the source frame?

    Checked on a handful of frames rather than one: a white shirt or a bright
    wall can fool a single frame, a track that stays put across five does not.
    """
    from . import reel

    duration, width, height = reel.probe(video)
    if duration < 2:
        return False
    hits = 0
    samples = [duration * k / 6 for k in range(1, 6)]
    for stamp in samples:
        try:
            frame = reel.grab(video, stamp)
        except Exception:
            continue
        if _bright_band_share(frame, height) > 0.012:
            hits += 1
    return hits >= 3


def _bright_band_share(frame_path: Path, height: int) -> float:
    """Share of the low band covered by near-white, text-like pixels."""
    from PIL import Image

    image = Image.open(frame_path).convert("L")
    top = int(image.height * BURNED_IN_TOP)
    band = image.crop((0, top, image.width, image.height))
    pixels = band.load()
    hot = 0
    for y in range(0, band.height, 2):
        for x in range(0, band.width, 2):
            if pixels[x, y] > 210:
                hot += 1
    total = (band.width // 2) * (band.height // 2)
    return hot / max(1, total)


def build_ass(cues: list[tuple[float, float, str]], out_path: Path,
              font: str = FONT, size: int = FONT_SIZE,
              margin_v: int = MARGIN_V) -> Path:
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {WIDTH}",
        f"PlayResY: {HEIGHT}",
        "WrapStyle: 0",              # libass breaks long lines itself
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        f"Style: Sub,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,"
        f"&B4000000,-1,0,0,0,100,100,0,0,1,{STROKE},3,2,70,70,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for start, end, text in cues:
        if end <= start or not text.strip():
            continue
        lines.append(f"Dialogue: 0,{_time(start)},{_time(end)},Sub,,0,0,0,,"
                     f"{escape(text.strip())}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path
