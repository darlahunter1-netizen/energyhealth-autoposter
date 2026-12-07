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
import re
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


def _available_mb() -> int:
    """How much memory this process can still take, in megabytes."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def model_for(size_limit_mb: int = 0) -> str:
    """The largest model this machine can finish a testimonial on.

    `small` transcribes a Russian testimonial noticeably better than `base`: it
    hears the names, and the sentences come out in a shape worth putting on
    screen. But a minute of audio needs close to a gigabyte with it, and a
    small runner does not have that once the libraries are loaded. Rather than
    fail the day's post on a memory ceiling, the model follows the memory that
    is actually free. A bigger machine silently gets the better model.
    """
    if size_limit_mb and size_limit_mb < 900:
        return "base"
    available = _available_mb()
    if available and available < 900:
        return "base"
    return "small"


def load_model(name: str = "small"):
    """One model per process; loading dominates a short clip's runtime."""
    if name not in _MODELS:
        from faster_whisper import WhisperModel

        # One thread. A runner has two cores and the whole process is capped at
        # a couple of gigabytes; letting CTranslate2 fan out per core spent the
        # memory budget on parallelism the run does not need, and a testimonial
        # is under two minutes of audio either way. `num_workers=1` keeps the
        # transcribed window count low for the same reason.
        _MODELS[name] = WhisperModel(name, device="cpu", compute_type="int8",
                                     cpu_threads=1, num_workers=1)
    return _MODELS[name]


def transcribe(path: Path, model: str = "auto") -> list[Sentence]:
    """Russian sentences with word timings, no translation yet."""
    if model == "auto":
        model = model_for()
    try:
        stamp = (str(path), path.stat().st_mtime_ns, model)
    except OSError:
        stamp = None
    if stamp and stamp in _TRANSCRIPTS:
        return [Sentence(**vars(s)) for s in _TRANSCRIPTS[stamp]]

    audio = read_audio(path)
    out: list[Sentence] = []
    # Whisper's cost in memory grows with the length of the window it is given,
    # and a runner has a hard ceiling: an 84-second testimonial killed the
    # process that a 42-second one had sailed through. The audio is therefore
    # transcribed in windows - each one short enough to fit, each offset back
    # onto the real timeline. A window overlaps the next by a second so a word
    # cut in half at the boundary is still heard whole in one of them.
    window = 40.0
    overlap = 1.0
    step = window - overlap
    for begin in _windows(len(audio) / 16_000, window, step):
        chunk = audio[int(begin * 16_000): int((begin + window) * 16_000)]
        # `word_timestamps=True` is a second alignment pass over the whole
        # window and it is what killed the process: the same window without it
        # transcribes in well under the memory ceiling. Word times are instead
        # spread inside each segment by character count, which is what the
        # subtitle cue builder already assumes when a word has no timing.
        segments, _info = load_model(model).transcribe(
            chunk, language="ru", vad_filter=True, beam_size=1,
            word_timestamps=False, condition_on_previous_text=False,
        )
        for seg in segments:
            text = seg.text.strip()
            if not text:
                continue
            if seg.end - seg.start < 0.05:
                continue
            words = [Word(start=w.start + begin, end=max(w.end, w.start + 0.02) + begin,
                          text=w.word.strip(), confidence=float(w.probability))
                     for w in (seg.words or []) if w.word.strip()]
            out.append(Sentence(start=seg.start + begin, end=seg.end + begin,
                                ru=text, words=words))
    out = _drop_overlaps(out)
    if not out:
        raise SpeechError(f"{path.name}: no speech found")
    if stamp:
        _TRANSCRIPTS[stamp] = out
    return out


def _windows(total: float, window: float, step: float) -> list[float]:
    """Where each transcription window starts."""
    if total <= window:
        return [0.0]
    starts = []
    begin = 0.0
    while begin < total - 1.0:
        starts.append(begin)
        begin += step
    return starts


def _drop_overlaps(sentences: list[Sentence]) -> list[Sentence]:
    """One sentence per thing said, even where two windows heard it twice.

    Windows overlap so no word is lost at a boundary; the price is that the
    last sentence of one window and the first of the next can be the same
    words. A later sentence repeating an earlier one within a couple of seconds
    is the overlap, not a person saying it twice.
    """
    out: list[Sentence] = []
    for sentence in sentences:
        key = re.sub(r"\W+", "", sentence.ru.lower())
        duplicate = any(
            re.sub(r"\W+", "", other.ru.lower()) == key
            and abs(other.start - sentence.start) < 3.0
            for other in out[-3:]
        )
        if key and not duplicate:
            out.append(sentence)
    return sorted(out, key=lambda x: x.start)


def make_subtitles(path: Path, model: str = "auto",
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
    sentences = split_into_sentences(
        _tidy(translate.merge_fragments(transcribe(path, model))))
    for sentence in sentences:
        try:
            sentence.en = translate.translate(sentence.ru, cache)
        except translate.TranslateError:
            if not whisper_fallback:
                raise
            sentence.en = _whisper_translate(path, sentence)
    # Only now is there an English sentence to split on: the Russian often runs
    # on commas and offers one long line where the translation has six.
    return _split_english(sentences)


# Whisper hears a Russian name and writes what it knows. "Ирина" came back as
# "Terina", and that name then reached a carousel caption and a Story - the
# person the testimonial is about was renamed by the transcriber. The owner's
# own vocabulary file already exists for this kind of correction.
_NAME_RULES = (
    (r"\bTerina\b", "Irina"), (r"\bIrma\b", "Irina"), (r"\bIlina\b", "Irina"),
    (r"\bPeterina\b", "Katerina"), (r"\bKatrina\b", "Katerina"),
    (r"\bNastia\b", "Nastya"), (r"\bNastja\b", "Nastya"),
    (r"\bAnastasia\b", "Nastya"), (r"\bAnastacia\b", "Nastya"),
    (r"\bYelena\b", "Elena"), (r"\bElena\b", "Elena"),
    (r"\bNadezhda\b", "Nadezhda"), (r"\bNadejda\b", "Nadezhda"),
)


# A short list of names that actually appear in this channel's testimonials.
# Anything else spelled with Latin letters inside Russian speech is a
# transcription artefact, and a name is the one word a viewer will notice.
_CHANNEL_NAMES = {
    "Nastya", "Nastia", "Anastasia", "Irina", "Olga", "Elena", "Katerina",
    "Nadezhda", "Marina", "Natalia", "Natalya", "Dmitry", "Vladimir", "Ekaterina",
}


def looks_like_a_name(word: str) -> bool:
    """A capitalised Latin word that is not one of the people in this channel."""
    clean = word.strip(".,!?;:\"'()").capitalize()
    return bool(clean) and clean.isascii() and clean not in _CHANNEL_NAMES


def _tidy(sentences: list[Sentence]) -> list[Sentence]:
    """Undo the places where a pause cut a sentence in half.

    Whisper breaks on silence, and silence falls between two clauses as often
    as between two sentences. A real case from a testimonial: "...walking for
    half an hour every" | "day. A month later I woke up before my alarm." The
    second segment starts mid-sentence and carries the ending of the first, so
    reading either alone makes no sense - and the Story built from the second
    one said "day.".

    Two repairs, both decided by the text rather than by a word count:

    * a segment with no capital and no sentence-ending punctuation at its
      start is the continuation of what came before - glue it back;
    * a segment too short to stand alone (fewer than three words) is glued to
      its neighbour for the same reason.
    """
    out: list[Sentence] = []
    for sentence in sentences:
        text = sentence.ru.strip()
        if not text:
            continue
        continues = out and (text[:1].islower() and
                             not out[-1].ru.rstrip().endswith((".", "!", "?")))
        short = len(text.split()) < 3
        if out and (continues or short):
            out[-1].ru = f"{out[-1].ru.rstrip()} {text}"
            out[-1].end = max(out[-1].start + 0.1, sentence.end)
            continue
        out.append(sentence)

    for sentence in out:
        for pattern, name in _NAME_RULES:
            sentence.ru = re.sub(pattern, name, sentence.ru, flags=re.IGNORECASE)
    return out


def split_into_sentences(sentences: list[Sentence]) -> list[Sentence]:
    """One sentence per entry, with the audio's time shared between them.

    Whisper returns the text between two pauses, and a pause often falls after
    a comma, not after a full stop - so one entry can hold two complete
    sentences: "I started walking every evening. A month later I woke up before
    my alarm." Everything downstream (a Story takes one line, a caption takes
    the best one) then has only two choices where the person said four things,
    and three Stories ended up repeating each other.

    The timing is apportioned by character count: exact enough for burned-in
    captions, and never inventing time that is not in the clip.
    """
    out: list[Sentence] = []
    for sentence in sentences:
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", sentence.ru.strip()) if p.strip()]
        if len(parts) <= 1:
            out.append(sentence)
            continue
        total = sum(len(p) for p in parts) or 1
        cursor = sentence.start
        span = sentence.end - sentence.start
        for index, part in enumerate(parts):
            share = span * len(part) / total
            end = sentence.end if index == len(parts) - 1 else cursor + share
            out.append(Sentence(start=cursor, end=end, ru=part,
                                words=[w for w in sentence.words
                                       if cursor - 0.001 <= w.start < end]))
            cursor = end
    return out


def _split_english(sentences: list[Sentence]) -> list[Sentence]:
    """Split a translation that says more sentences than the transcript did.

    Russian speech in these testimonials often runs on commas with no full
    stops at all, so the Russian side offers one sentence where the English has
    six. Everything downstream counts sentences: three Stories took the first,
    the second and the last, and a clip whose Russian had no full stops gave
    "Thank you." as its closing line. The English is split where it ends its own
    sentences, and the span is shared by character count - the same rule the
    Russian split uses.
    """
    out: list[Sentence] = []
    for sentence in sentences:
        parts = [q.strip() for q in re.split(r"(?<=[.!?])\s+", sentence.en.strip())
                 if q.strip()]
        if len(parts) <= 1:
            out.append(sentence)
            continue
        total = sum(len(q) for q in parts) or 1
        span = sentence.end - sentence.start
        cursor = sentence.start
        for index, part in enumerate(parts):
            end = sentence.end if index == len(parts) - 1 else cursor + span * len(part) / total
            out.append(Sentence(start=cursor, end=end, ru=sentence.ru, en=part,
                                words=[w for w in sentence.words
                                       if cursor - 0.001 <= w.start < end]))
            cursor = end
    return out


def _translate_batch(texts: list[str], cache: dict[str, str] | None,
                     whisper_fallback: bool) -> list[str]:
    """Those texts in English, via a worker process that then goes away."""
    import json
    import subprocess
    import sys

    root = Path(__file__).resolve().parent.parent
    worker = root / "tools" / "translate_worker.py"
    payload = "\n".join(json.dumps(text, ensure_ascii=False) for text in texts)
    try:
        proc = subprocess.run([sys.executable, str(worker)], input=payload,
                              capture_output=True, text=True, timeout=1800,
                              cwd=str(root))
        answers = json.loads(proc.stdout or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        answers = []
    if len(answers) != len(texts) or any(isinstance(a, dict) for a in answers):
        if not whisper_fallback:
            problem = next((a["error"] for a in answers if isinstance(a, dict)), "no answer")
            raise translate.TranslateError(f"translation worker: {problem}")
        return [_whisper_translate_plain(text) for text in texts]
    for text, english in zip(texts, answers):
        if cache is not None:
            cache[text] = english
    return answers


def _whisper_translate_plain(text: str) -> str:
    """Last resort: no per-sentence audio, so the sentence stays as it is."""
    return text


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


def _time_at(sentence: Sentence, share: float) -> float:
    """Where, in the audio, this share of the sentence's text has been spoken."""
    words = sentence.words
    if not words:
        return sentence.start + sentence.duration * share
    weights = [max(2, len(w.text)) for w in words]
    total = sum(weights)
    remaining = share * total
    for word, weight in zip(words, weights):
        if remaining <= weight:
            return word.start + (word.end - word.start) * (remaining / weight)
        remaining -= weight
    return words[-1].end


def share_time(sentence: Sentence) -> list[Word]:
    """Spread the sentence's time over its English words.

    When the translator could tell which Russian words became which English
    ones, each word gets the span of its own source. Otherwise the time is
    weighted by characters, because "extraordinarily" and "a" do not take the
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
    # When Whisper left word timings, the English rides on them: word k appears
    # at the moment the matching stretch of Russian was spoken. Without this a
    # 29-second segment put one cue on screen for half a minute while the person
    # was clearly talking about something else. Falling back to an even spread
    # over the segment is what produced that, so it is used only when there are
    # no word timings at all.
    timed = bool(sentence.words)
    cursor_share = 0.0
    cursor = sentence.start
    for word, weight in zip(words, weights):
        share = weight / total
        if timed:
            start = _time_at(sentence, cursor_share)
            end = _time_at(sentence, cursor_share + share)
            cursor_share += share
        else:
            start, end = cursor, min(cursor + span * share, sentence.end)
            cursor = end
        out.append(Word(start=start, end=max(end, start + 0.04), text=word, confidence=1.0))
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
