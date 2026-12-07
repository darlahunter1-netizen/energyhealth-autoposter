"""Russian speech to English subtitles, with timings that match the voice.

The job: a testimonial recorded in Russian has to play to an English audience
with English text appearing exactly when the words are said.

Three steps, and the order matters:

1. Whisper transcribes the Russian *with word timings*. Word timings are the
   only part a subtitle cannot invent - if they are wrong the text leads or
   trails the voice and the video looks broken.
2. The Russian text is translated by `translate.py`, not by Whisper. Whisper's
   own translation is worse on health vocabulary (it turns "спорт" into
   "fight"), and this audience is reading the words.
3. Every English word is given a share of its Russian sentence's time, weighted
   by character length so a long word stays on screen longer than "a".

What this cannot do: change how long a person takes to say something. If the
English is half again as long as the Russian, the words are shown faster. That
is why `cues()` keeps lines short - a line that flashes for 400 ms is worse
than two lines that each get 800 ms.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import translate


class SpeechError(RuntimeError):
    """The audio could not be read or held no speech."""


@dataclass
class Word:
    start: float
    end: float
    text: str
    confidence: float = 1.0


@dataclass
class Sentence:
    start: float
    end: float
    ru: str
    en: str = ""
    words: list[Word] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def read_audio(path: Path, rate: int = 16_000) -> np.ndarray:
    """Mono float32 samples, decoded by ffmpeg.

    faster-whisper's own loader goes through PyAV, whose 19.x release renamed
    the `metadata_errors` argument it passes. Rather than pin an old PyAV this
    decodes with the ffmpeg binary we already depend on everywhere else.
    """
    import subprocess

    import imageio_ffmpeg

    proc = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(path),
         "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
        capture_output=True, timeout=600,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise SpeechError(f"could not decode {path.name}: "
                          f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
    samples = np.frombuffer(proc.stdout, np.int16).astype(np.float32) / 32768.0
    if not samples.size:
        raise SpeechError(f"{path.name} decoded to nothing")
    return samples


_MODELS: dict[str, object] = {}
# One clip is transcribed once, not once per post that uses it: a testimonial
# feeds a Reel and three Stories, and the first version ran Whisper four times
# over the same audio, which cost four minutes for nothing.
_TRANSCRIPTS: dict[tuple, list["Sentence"]] = {}


def load_model(name: str = "small"):
    """One model per process; loading dominates a short clip's runtime."""
    if name not in _MODELS:
        from faster_whisper import WhisperModel

        _MODELS[name] = WhisperModel(name, device="cpu", compute_type="int8")
    return _MODELS[name]


def transcribe(path: Path, model: str = "small") -> list[Sentence]:
    """Russian sentences with word timings, no translation yet."""
    try:
        stamp = (str(path), path.stat().st_mtime_ns, model)
    except OSError:
        stamp = None
    if stamp and stamp in _TRANSCRIPTS:
        return [Sentence(**vars(s)) for s in _TRANSCRIPTS[stamp]]

    audio = read_audio(path)
    segments, _info = load_model(model).transcribe(
        audio, language="ru", vad_filter=True, beam_size=5,
        word_timestamps=True,
    )
    out: list[Sentence] = []
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        words = [Word(start=w.start, end=max(w.end, w.start + 0.02),
                      text=w.word.strip(), confidence=float(w.probability))
                 for w in (seg.words or []) if w.word.strip()]
        out.append(Sentence(start=seg.start, end=seg.end, ru=text, words=words))
    if not out:
        raise SpeechError(f"{path.name}: no speech found")
    if stamp:
        _TRANSCRIPTS[stamp] = out
    return out


def make_subtitles(path: Path, model: str = "small",
                   cache: dict[str, str] | None = None,
                   whisper_fallback: bool = False) -> list[Sentence]:
    """Russian audio in, English sentences out, each carrying its timings.

    `whisper_fallback` covers the case where translation is unreachable: the
    result is worse but a video with imperfect subtitles still ships, whereas an
    exception stops the whole day's post.

    The default is False, and that is a considered choice: Whisper's own
    translation turned "спорт казался наказанием" into "the fight seemed to be
    punished". Shipping that to an audience reading the words is worse than
    shipping nothing, so a caller has to ask for it.
    """
    # fragments are joined before translation: "мне" + "41 год" alone
    # each lose their meaning, and the pair came back as "my sentence".
    sentences = translate.merge_fragments(transcribe(path, model))
    for sentence in sentences:
        try:
            sentence.en = translate.translate(sentence.ru, cache)
        except translate.TranslateError:
            if not whisper_fallback:
                raise
            sentence.en = _whisper_translate(path, sentence)
    return sentences


def _whisper_translate(path: Path, sentence: Sentence) -> str:
    """Whisper's own translation for just this sentence's audio."""
    import subprocess
    import tempfile

    import imageio_ffmpeg

    with tempfile.TemporaryDirectory() as tmp:
        clip = Path(tmp) / "clip.wav"
        subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-v", "error",
             "-i", str(path), "-ss", f"{sentence.start:.3f}",
             "-t", f"{sentence.duration:.3f}", str(clip)],
            capture_output=True, timeout=120,
        )
        if not clip.exists():
            return sentence.ru
        segments, _info = load_model().transcribe(
            read_audio(clip), task="translate", vad_filter=False, beam_size=5)
        return " ".join(s.text.strip() for s in segments).strip() or sentence.ru


def share_time(sentence: Sentence) -> list[Word]:
    """Spread the sentence's time over its English words.

    Weighted by characters, because "extraordinarily" and "a" do not take the
    same time to read. Short function words are floored so they are not given
    a sliver no eye can catch.
    """
    words = sentence.en.split()
    if not words:
        return []
    weights = [max(2, len(w)) for w in words]
    total = sum(weights)
    span = sentence.duration
    out: list[Word] = []
    cursor = sentence.start
    for word, weight in zip(words, weights):
        width = span * weight / total
        out.append(Word(start=cursor, end=min(cursor + width, sentence.end),
                        text=word, confidence=1.0))
        cursor += width
    return out


def cues(sentences: list[Sentence], max_chars: int = 38,
         max_words: int = 7, min_seconds: float = 0.45) -> list[tuple[float, float, str]]:
    """Group words into subtitle lines a phone can actually show.

    A cue is whatever fits in `max_chars` / `max_words`, and it always ends at a
    word boundary - libass can wrap a line but it cannot fix a line that is only
    on screen for a third of a second. When a group would be shorter than
    `min_seconds`, it is merged with the next one, because a flicker reads as a
    glitch rather than as a subtitle.
    """
    out: list[tuple[float, float, str]] = []
    for sentence in sentences:
        timed = share_time(sentence)
        group: list[Word] = []
        for word in timed:
            candidate = " ".join(w.text for w in group + [word])
            too_long = len(candidate) > max_chars or len(group) >= max_words
            if group and too_long:
                out.append((group[0].start, group[-1].end, " ".join(w.text for w in group)))
                group = [word]
            else:
                group.append(word)
        if group:
            out.append((group[0].start, group[-1].end, " ".join(w.text for w in group)))

    # A cue shorter than the eye can follow is merged with its neighbour. Two
    # passes, because merging a short cue forwards can leave the merged cue
    # itself short when the next one is also short.
    merged: list[tuple[float, float, str]] = []
    for start, end, text in out:
        if end - start < min_seconds and merged:
            p_start, _p_end, p_text = merged[-1]
            merged[-1] = (p_start, end, (p_text + " " + text).strip())
        else:
            merged.append((start, end, text))
    fixed: list[tuple[float, float, str]] = list(merged)
    for index in range(len(fixed) - 1):
        start, end, text = fixed[index]
        if end - start < min_seconds:
            n_start, n_end, n_text = fixed[index + 1]
            fixed[index] = (start, n_end, (text + " " + n_text).strip())
            fixed[index + 1] = (n_start, n_end, "")
    return [cue for cue in fixed if cue[2]]
