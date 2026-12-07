"""A testimonial video becomes an English Reel.

The input is what actually comes out of the channel: a phone video, usually
vertical, usually 30-90 seconds, with a person talking Russian at the camera and
whatever sound the room had.

The output is 1080x1920, muted, with a burned-in English subtitle track and a
quiet bed of music, because the room sound of a phone recording is the single
loudest thing that makes a video look amateur.

Design decisions worth knowing:

* The source is **cropped, never stretched**. A horizontal clip becomes a
  vertical one by cutting the sides; a stretch is instantly visible on a face.
* Silence at the ends is trimmed, but only to a point - a clip that starts
  mid-word looks like it was cut, not like it was edited.
* If the person is quieter than the room, the voice is lifted rather than the
  whole track, so the noise floor does not come up with it.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

WIDTH, HEIGHT = 1080, 1920
FPS = 30
SAFE_MARGIN_V = 340          # keep subtitles clear of the Instagram UI


class ReelError(RuntimeError):
    """The clip could not be turned into a Reel."""


def _ffmpeg() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    proc = subprocess.run([_ffmpeg()] + args, capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise ReelError(proc.stderr.decode("utf-8", "replace")[-600:])
    return proc


def probe(path: Path) -> tuple[float, int, int]:
    """Duration and frame size, parsed from ffmpeg itself (no ffprobe here)."""
    proc = subprocess.run([_ffmpeg(), "-i", str(path)], capture_output=True)
    text = proc.stderr.decode("utf-8", "replace")
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", text)
    if not match:
        raise ReelError(f"{path.name}: not a media file")
    hours, minutes, seconds = match.groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    size = re.search(r"Video: .*?(\d{2,4})x(\d{2,4})", text)
    width, height = (int(size.group(1)), int(size.group(2))) if size else (0, 0)
    return duration, width, height


def has_audio(path: Path) -> bool:
    proc = subprocess.run([_ffmpeg(), "-i", str(path)], capture_output=True)
    return "Audio:" in proc.stderr.decode("utf-8", "replace")


def extract_audio(path: Path, out: Path) -> Path:
    """Mono 16 kHz wav, the shape the speech model wants."""
    out.parent.mkdir(parents=True, exist_ok=True)
    _run(["-y", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
          "-ar", "16000", "-f", "wav", str(out)])
    return out


def silence_trim(path: Path, threshold: float = -35.0) -> tuple[float, float]:
    """How much silence to drop at the head and tail.

    Capped at 1.2 s per side: a long pause is a stylistic choice by the person
    on camera, and cutting it makes the video feel rushed. This only removes
    the dead air before they start and after they stop.
    """
    proc = subprocess.run(
        [_ffmpeg(), "-v", "info", "-i", str(path), "-af",
         f"silencedetect=noise={threshold}dB:d=0.35", "-f", "null", "-"],
        capture_output=True)
    log = proc.stderr.decode("utf-8", "replace")
    duration, _w, _h = probe(path)
    head = 0.0
    tail = duration
    starts = [float(m) for m in re.findall(r"silence_start: (-?\d+\.?\d*)", log)]
    ends = [float(m) for m in re.findall(r"silence_end: (-?\d+\.?\d*)", log)]
    if starts and starts[0] <= 0.05 and ends:
        head = min(ends[0], 1.2)
    if "silence_start" in log:
        last = starts[-1]
        if last > head and not ends or (ends and ends[-1] < last):
            tail = max(head + 1.0, min(last, duration))
    return head, max(0.0, duration - tail)


def crop_filter(width: int, height: int) -> str:
    """Fill 1080x1920 without distorting the face.

    A vertical clip that is merely the wrong size is scaled to fill and cropped
    by a few pixels. A landscape clip is scaled to the height and the middle
    1080-ish columns are kept, which is where the person is.
    """
    source_ratio = width / height if height else 9 / 16
    target = WIDTH / HEIGHT
    if abs(source_ratio - target) < 0.02:
        return f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT}"
    if source_ratio > target:      # wider than the target: cut the sides
        return (f"scale=-2:{HEIGHT},crop={WIDTH}:{HEIGHT}:"
                f"(iw-{WIDTH})/2:(ih-{HEIGHT})/2")
    return (f"scale={WIDTH}:-2,crop={WIDTH}:{HEIGHT}:"
            f"(iw-{WIDTH})/2:(ih-{HEIGHT})/2")


def grab(source: Path, at: float) -> Path:
    """One frame as a JPEG, so a picture can be judged without a player."""
    out = Path(tempfile.mkdtemp()) / f"frame-{at:.2f}.jpg"
    subprocess.run([_ffmpeg(), "-y", "-v", "error", "-ss", f"{at:.3f}", "-i", str(source),
                    "-frames:v", "1", str(out)], check=True)
    if not out.exists():
        raise ReelError(f"could not read a frame at {at:.1f}s from {source.name}")
    return out


def render(source: Path, out: Path, cuts: list[tuple[float, float, str]] | None = None,
           trim: tuple[float, float] | None = None, music: Path | None = None,
           music_gain: float = -26.0, voice_gain: float = 0.0) -> Path:
    """Cut, crop, mute the room, put the subtitles on.

    `cuts` is the list (start, end, text) from `speech.cues()`; they are written
    to a temporary .ass file because ffmpeg's `drawtext` cannot wrap Russian or
    English cleanly and libass can.
    """
    duration, width, height = probe(source)
    head, tail = trim if trim is not None else (0.0, 0.0)
    keep = max(0.5, duration - head - tail)
    out.parent.mkdir(parents=True, exist_ok=True)

    vf = [f"trim=start={head:.3f}:duration={keep:.3f}", "setpts=PTS-STARTPTS",
          crop_filter(width, height), f"fps={FPS}", "format=yuv420p"]

    if cuts:
        from . import subtitles

        ass_path = out.with_suffix(".ass")
        # A testimonial that already carries its own Russian subtitles needs the
        # English above them and the Russian hidden; everything else keeps the
        # usual margin.
        lift = subtitles.has_burned_in_subtitles(source)
        subtitles.build_ass([(s - head, e - head, t) for s, e, t in cuts if e - head > 0],
                            ass_path,
                            margin_v=(subtitles.INSIDE_BAND_MARGIN_V if lift
                                      else subtitles.MARGIN_V))
        if lift:
            # The source's own Russian titles sit low in the frame, and .ass
            # cannot paint a rectangle over them (a drawing inside an event is
            # ignored by libass). So that strip is cut off and the space it
            # leaves is filled flat: the picture keeps its scale and position,
            # the Russian goes entirely, and the English takes its place inside
            # the filled strip - one language on screen, in the place a viewer
            # already expects subtitles.
            band = subtitles.COVER_BAND
            vf.append(f"crop={WIDTH}:{HEIGHT - band}:0:0")
            vf.append(f"pad={WIDTH}:{HEIGHT}:0:0:color=0x141815")
        vf.append(f"ass='{_quote(ass_path)}'")

    args = ["-y", "-v", "error", "-i", str(source)]
    if music is not None:
        args += ["-i", str(music)]
    args += ["-vf", ",".join(vf), "-t", f"{keep:.3f}"]

    if music is not None:
        # the room sound is discarded on purpose; a phone microphone in a room
        # is not a soundtrack. The voice stays, the bed goes under it.
        args += ["-filter_complex",
                 f"[0:a]volume={voice_gain:.1f}dB[voice];"
                 f"[1:a]volume={music_gain:.1f}dB,afade=t=in:st=0:d=1.0,"
                 f"afade=t=out:st={max(0.0, keep - 1.5):.2f}:d=1.5[bed];"
                 f"[voice][bed]amix=inputs=2:duration=first:dropout_transition=0[a]",
                 "-map", "0:v", "-map", "[a]"]
    else:
        args += ["-map", "0:v"]
        if has_audio(source):
            args += ["-map", "0:a", "-af", f"volume={voice_gain:.1f}dB"]

    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-profile:v", "high", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
             "-movflags", "+faststart", str(out)]
    _run(args)
    return out


def _quote(path: Path) -> str:
    """libass takes the filename inside a filter graph, where : and \\ cut."""
    return str(path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def cover(source: Path, out: Path, at: float = 1.5,
          title: str = "", kicker: str = "") -> Path:
    """A still from the video with one line of English over it, for a Story.

    Two things here were wrong in a way that only a rendered file reveals:

    * **The text was drawn at PIL's default bitmap size** - about 11 px on a
      1080-wide frame, which is unreadable in a phone's story viewer. It now
      uses the project's font at 52 px and wraps, like every other surface.
    * **The crop did not fill the frame.** A 720x1280 source was scaled to
      1080 wide and came out 1920 tall only by accident of its ratio; a source
      that is a little wider or narrower left a black band at the bottom, with
      the caption sitting in the gap. The frame is now covered first, then the
      caption is laid over it.
    """
    from PIL import Image, ImageDraw

    from .carousel import find_font, wrap

    frame = out.with_suffix(".frame.png")
    _run(["-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(source),
          "-frames:v", "1", "-vf", crop_filter(*probe(source)[1:]), str(frame)])
    image = Image.open(frame).convert("RGB")
    # A source that carries its own Russian subtitles must not have them show
    # through the story: the strip is cut off and filled with the same flat
    # colour the Reel uses, so the sequence speaks one language.
    from . import subtitles

    if subtitles.has_burned_in_subtitles(source):
        band = int(image.height * (1 - subtitles.BURNED_IN_TOP)) + 40
        image = image.crop((0, 0, image.width, image.height - band))
    if image.size != (WIDTH, HEIGHT) and image.width == WIDTH:
        canvas = Image.new("RGB", (WIDTH, HEIGHT), (0x14, 0x18, 0x15))
        canvas.paste(image, (0, 0))
        image = canvas
    if image.size != (WIDTH, HEIGHT):
        scale = max(WIDTH / image.width, HEIGHT / image.height)
        resized = image.resize((round(image.width * scale),
                                round(image.height * scale)), Image.LANCZOS)
        left = (resized.width - WIDTH) // 2
        top = (resized.height - HEIGHT) // 2
        image = resized.crop((left, top, left + WIDTH, top + HEIGHT))
    draw = ImageDraw.Draw(image, "RGBA")

    # A gradient rather than a flat block: a hard edge across a face reads as a
    # mistake, and the caption needs the contrast either way.
    band_top = HEIGHT - SAFE_MARGIN_V - 420
    for offset in range(HEIGHT - band_top):
        alpha = int(180 * min(1.0, offset / 260))
        draw.line([(0, band_top + offset), (WIDTH, band_top + offset)],
                  fill=(0, 0, 0, alpha))

    y = HEIGHT - SAFE_MARGIN_V - 300
    if kicker:
        kicker_font = find_font(30, bold=True)
        draw.text((72, y), kicker.upper(), font=kicker_font, fill=(255, 214, 170, 240))
        y += 62
    if title:
        font = find_font(52, bold=True)
        for line in wrap(title, font, WIDTH - 144)[:4]:
            draw.text((72, y), line, font=font, fill=(255, 255, 255, 248))
            y += 64
    image.save(out, quality=92)
    frame.unlink(missing_ok=True)
    return out
