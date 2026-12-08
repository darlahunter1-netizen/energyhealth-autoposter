"""A Reel rendered as a web page, the way Pixelle-Video does it.

The ffmpeg renderer in `reel.py` burns subtitles in with libass, and every
pixel of layout lives in a filter graph. It works, but making it look designed
means editing strings that describe geometry. Pixelle takes the other road: the
frame is a web page, a browser screenshots it at a series of instants, and
ffmpeg joins the screenshots with the voice. Layout, type and motion become CSS.

This module is that road applied to a testimonial: the words karaoke in time
with the speaker, the picture drifts slowly, a progress bar runs along the
bottom, and the closing card is a page too.

Two constraints shape the code:

* the browser is optional. A runner without Chromium must still publish, so
  every entry point falls back to the ffmpeg renderer rather than failing the
  day;
* screenshots are expensive. The reel is captured at 12 fps rather than 24 and
  played back at 24 - half the screenshots, and a still frame of a talking head
  does not show the difference. The drift and the karaoke step are slow enough
  that 12 fps reads as smooth.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

FPS_CAPTURE = 12


def _ffmpeg() -> str:
    """The ffmpeg that this environment actually has.

    A runner has no ffmpeg on PATH; the wheel installs one and only
    `reel.py` asked it where. The browser renderer called a bare "ffmpeg",
    failed, and quietly fell back to the flat subtitles the owner rejected -
    the good render never ran where it mattered.
    """
    import shutil

    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:                    # noqa: BLE001 - the caller decides
        return "ffmpeg"
WIDTH, HEIGHT = 1080, 1920

# The reel is 9:16 and the source testimonial is not: a phone camera held
# upright is, and these are. The picture is cropped to fill rather than fitted
# with bars, because a letterboxed testimonial looks like a mistake.
TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  @font-face {
    font-family: 'Reel';
    src: url('__FONT__') format('truetype');
    font-weight: 800;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { width: __WIDTH__px; height: __HEIGHT__px; overflow: hidden; }
  body { font-family: 'Reel', sans-serif; background: #141815; color: #f6efe4; }

  /* the testimonial, full bleed, slowly drifting */
  .stage { position: absolute; inset: 0; overflow: hidden; }
  .bg {
    position: absolute; inset: -6%;
    background-size: cover; background-position: center;
    transform: scale(1.08);
  }
  /* warm veil: white type needs something dark beneath it, and a testimonial
     is often shot against a bright wall */
  .veil {
    position: absolute; inset: 0;
    background:
      /* Dark only where type sits: the very top for the kicker, the bottom
         for the spoken line. The middle stays clear, because the face is the
         reason anyone stops scrolling. */
      linear-gradient(to bottom,
        rgba(20,24,21,0.62) 0%,
        rgba(20,24,21,0.10) 14%,
        rgba(20,24,21,0.00) 44%,
        rgba(20,24,21,0.30) 66%,
        rgba(20,24,21,0.92) 100%);
  }

  /* brand line */
  .top {
    position: absolute; top: 92px; left: 80px; right: 80px;
    display: flex; align-items: center; justify-content: space-between;
  }
  .kicker {
    font-size: 28px; letter-spacing: 9px; text-transform: uppercase;
    color: #d9c4a0; opacity: 0.92;
  }

  /* the spoken line: one chunk lit at a time, the rest dimmed */
  .line {
    position: absolute; left: 80px; right: 80px; bottom: 286px;
    font-size: 78px; line-height: 1.2; font-weight: 800;
    text-shadow: 0 8px 30px rgba(0,0,0,0.85);
  }
  .line span { color: rgba(246,239,228,0.38); }
  .line span.on { color: #ffffff; }

  /* the opening hook, fades away after the first beat */
  .hook {
    position: absolute; left: 80px; right: 80px; top: 210px;
    font-size: 92px; line-height: 1.1; font-weight: 800;
    text-shadow: 0 10px 36px rgba(0,0,0,0.85);
  }
  .hook .rule {
    display: block; width: 112px; height: 9px; margin-top: 32px;
    background: #c9762f; border-radius: 5px;
  }

  /* closing card */
  .cta {
    position: absolute; left: 80px; right: 80px; bottom: 330px;
    font-size: 84px; line-height: 1.14; font-weight: 800;
    text-shadow: 0 10px 36px rgba(0,0,0,0.8);
    display: none;
  }
  .cta .handle {
    display: block; margin-top: 40px; font-size: 44px;
    color: #d9c4a0; letter-spacing: 2px;
  }

  /* progress along the bottom edge */
  .track { position: absolute; left: 0; right: 0; bottom: 0; height: 8px;
           background: rgba(255,255,255,0.14); }
  .bar { height: 100%; width: 0; background: #c9762f; }
</style>
</head>
<body>
  <div class="stage">
    <div class="bg" id="bg"></div>
    <div class="veil"></div>
  </div>
  <div class="top">
    <div class="kicker">__KICKER__</div>
  </div>
  <div class="hook" id="hook">__HOOK__<span class="rule"></span></div>
  <div class="line" id="line"></div>
  <div class="cta" id="cta">__CTA__<span class="handle">__HANDLE__</span></div>
  <div class="track"><div class="bar" id="bar"></div></div>
</body>
</html>
"""


class HtmlReelError(RuntimeError):
    """The browser renderer could not produce a file."""


def available() -> bool:
    """Is a headless browser installed where this process can reach it?

    Checked before anything else so the caller can choose the ffmpeg renderer
    knowingly rather than discovering the absence halfway through a build.
    """
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        return False
    return True


def _font() -> str:
    """A bold font, from the project if it ships one, otherwise from the system."""
    local = Path(__file__).resolve().parents[1] / "brand" / "Montserrat-ExtraBold.ttf"
    if local.exists():
        return local.as_uri()
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(candidate).exists():
            return Path(candidate).as_uri()
    raise HtmlReelError("no bold font found for the reel")


def _escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _chunks(text: str) -> list[str]:
    """The pieces the highlight walks through.

    Short words are glued to the next one: lighting "of" and then "the" makes
    the line flicker instead of read. Two or three words per step is what the
    eye follows.
    """
    words = [w for w in (text or "").split() if w]
    out: list[str] = []
    buffer: list[str] = []
    for word in words:
        buffer.append(word)
        if len(" ".join(buffer)) >= 12 or word.endswith((".", "!", "?", ",")):
            out.append(" ".join(buffer))
            buffer = []
    if buffer:
        out.append(" ".join(buffer))
    return out


def _evensteps(marks: list[tuple[float, int, int]]) -> list[tuple[float, int, int]]:
    return marks


def render(source: Path, out: Path, sentences, *, handle: str = "",
           hook: str = "", kicker: str = "TESTIMONIAL",
           width: int = WIDTH, height: int = HEIGHT) -> Path:
    """Build one Reel from a testimonial and its English sentences.

    `sentences` are the objects `speech.make_subtitles` returns: each has
    `start`, `end` and `en`. The video is re-encoded once to get frames the
    browser can show, the page is screenshotted into a frame sequence, and the
    sequence is joined with the original audio.
    """
    if not available():
        raise HtmlReelError("playwright is not installed")

    duration = max((getattr(s, "end", 0.0) for s in sentences), default=0.0)
    if duration <= 0:
        raise HtmlReelError("no timings to build a reel from")

    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="reel-html-", dir=str(out.parent)))
    try:
        # The browser cannot read the frames out of an mp4; it can show a jpg.
        # Extracting them once, at capture rate, is cheaper than seeking the
        # video for every step.
        frames_dir = work / "src"
        frames_dir.mkdir()
        subprocess.run(
            [ _ffmpeg(), "-v", "error", "-i", str(source),
             # The old burned-in subtitles sit in the bottom 380 px of a
             # 1080x1920 testimonial, and they would show under ours. The
             # picture is cropped to the frame above them and scaled back up,
             # which loses a little height and none of the speaker.
             "-vf", f"fps={FPS_CAPTURE},crop=iw:ih*0.80:0:0,"
                    f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                    f"crop={width}:{height}",
             "-q:v", "3", str(frames_dir / "%05d.jpg")],
            check=True, capture_output=True)
        source_frames = sorted(frames_dir.glob("*.jpg"))
        if not source_frames:
            raise HtmlReelError("ffmpeg produced no frames from the testimonial")

        html = (TEMPLATE
                .replace("__FONT__", _font())
                .replace("__WIDTH__", str(width))
                .replace("__HEIGHT__", str(height))
                .replace("__KICKER__", _escape(kicker))
                .replace("__HOOK__", _escape(hook))
                .replace("__CTA__", _escape("Watch the full story"))
                .replace("__HANDLE__", _escape(handle)))
        page_path = work / "page.html"
        page_path.write_text(html, encoding="utf-8")

        shots = work / "shots"
        shots.mkdir()
        # The closing card holds for the last fifth of the reel: it is the only
        # thing on screen, so it needs enough time to be read twice.
        card_from = duration * 0.82

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": width, "height": height},
                                    device_scale_factor=1)
            page.goto(page_path.as_uri())
            page.wait_for_timeout(250)

            steps = max(1, int(round(duration * FPS_CAPTURE)))
            for step in range(steps):
                t = step / FPS_CAPTURE
                frame = source_frames[min(len(source_frames) - 1,
                                          int(t * FPS_CAPTURE))]
                current = None
                for item in sentences:
                    if getattr(item, "start", 0.0) <= t < getattr(item, "end", 0.0):
                        current = item
                        break
                if current is None:
                    current = sentences[-1]

                words = _chunks(getattr(current, "en", "") or "")
                span = max(getattr(current, "end", 0) - getattr(current, "start", 0), 0.001)
                lit = min(len(words), int((t - getattr(current, "start", 0)) / span * len(words)) + 1)
                marked = "".join(
                    f'<span class="{"on" if i < lit else ""}">{_escape(w)} </span>'
                    for i, w in enumerate(words))

                page.evaluate(
                    """(args) => {
                        const bg = document.getElementById('bg');
                        bg.style.backgroundImage = `url('${args.bg}')`;
                        bg.style.transform = `scale(${args.zoom}) translateY(${args.dy}px)`;
                        document.getElementById('bar').style.width = `${args.progress}%`;
                        const line = document.getElementById('line');
                        const hookEl = document.getElementById('hook');
                        const cta = document.getElementById('cta');
                        if (args.card) {
                            line.style.display = 'none';
                            hookEl.style.display = 'none';
                            cta.style.display = 'block';
                        } else {
                            cta.style.display = 'none';
                            hookEl.style.opacity = args.hookOpacity;
                            line.innerHTML = args.words;
                        }
                    }""",
                    {
                        "bg": frame.as_uri(),
                        # a slow push-in: 1.08 → 1.16 over the reel
                        "zoom": round(1.08 + 0.08 * (t / max(duration, 0.001)), 4),
                        "dy": round(-18 * (t / max(duration, 0.001)), 1),
                        "progress": round(100 * t / max(duration, 0.001), 2),
                        "card": t >= card_from,
                        "hookOpacity": 1.0 if t < 2.2 else 0.0,
                        "words": marked,
                    })
                page.screenshot(path=str(shots / f"{step:05d}.png"))
            browser.close()

        silent = work / "silent.mp4"
        subprocess.run(
            [ _ffmpeg(), "-v", "error", "-framerate", str(FPS_CAPTURE),
             "-i", str(shots / "%05d.png"),
             # played back at twice the capture rate: 12 captured frames a
             # second become a 24 fps file, which is what Instagram expects
             "-vf", f"fps={FPS_CAPTURE * 2},format=yuv420p",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(silent)],
            check=True, capture_output=True)

        # The voice is the point of a testimonial; it is copied, not re-encoded.
        subprocess.run(
            [ _ffmpeg(), "-v", "error", "-i", str(silent), "-i", str(source),
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
             "-b:a", "128k", "-shortest", "-movflags", "+faststart", str(out)],
            check=True, capture_output=True)
        _fit_upload_limit(out)
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)

# GitHub's contents API refuses a file over 45 MB, and the media upload goes
# through it. A minute of 1080x1920 at crf 20 does not fit; the Reel was built,
# scheduled, and then lost at the upload step - twice. The size is a property
# of the render, so the render is what has to respect it.
UPLOAD_LIMIT = 40 * 1024 * 1024        # a margin under the API's 45 MB


def _fit_upload_limit(path: Path) -> None:
    """Re-encode in place until the file fits the upload limit.

    The picture is a talking head under CSS type, so it survives a slower
    encoder: two passes of crf 23 and 26 are enough for the longest testimonial
    in the archive, and a clip that still does not fit is worth publishing at a
    lower resolution rather than not publishing at all.
    """
    if not path.exists() or path.stat().st_size <= UPLOAD_LIMIT:
        return
    original = path.with_suffix(".orig.mp4")
    path.replace(original)
    try:
        for crf in (23, 26, 30):
            subprocess.run(
                [ _ffmpeg(), "-v", "error", "-y", "-i", str(original),
                 "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
                 "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                 str(path)],
                check=True, capture_output=True)
            if path.stat().st_size <= UPLOAD_LIMIT:
                return
        # Last resort: a smaller frame. An Instagram Reel is 1080 wide; 720
        # still reads as a Reel on a phone, and it fits.
        subprocess.run(
            [ _ffmpeg(), "-v", "error", "-y", "-i", str(original),
             "-vf", "scale=720:-2", "-c:v", "libx264", "-preset", "medium",
             "-crf", "28", "-c:a", "aac", "-b:a", "96k",
             "-movflags", "+faststart", str(path)],
            check=True, capture_output=True)
    finally:
        original.unlink(missing_ok=True)

