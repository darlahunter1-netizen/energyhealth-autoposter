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


def build_ass(cues: list[tuple[float, float, str]], out_path: Path,
              font: str = FONT, size: int = FONT_SIZE) -> Path:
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
        f"&B4000000,-1,0,0,0,100,100,0,0,1,{STROKE},3,2,70,70,{MARGIN_V},1",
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
