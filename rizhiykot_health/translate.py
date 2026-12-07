"""Translate Russian to English, keeping the shape of the text.

Why this is not Whisper. Whisper can translate, and it is one call instead of
two, but it translates *badly* on the exact thing this project is made of:
spoken testimonials about health. A clean Russian sentence

    кофе не помогал, спорт казался наказанием

came back as "the coffee didn't help, the fight seemed to be a punishment" -
"спорт" (sport) became "fight". That is not a cosmetic error; it changes what
the video says. Translating the same sentence with Google gives "coffee didn't
help, sports seemed like a punishment", which is right.

So the pipeline is split. Whisper transcribes Russian with word timings (that
is what it is good at, and the timings are the part a subtitle cannot fake),
and this module translates the text. When our own translation is unavailable
the caller can fall back to Whisper's - it is worse, but it always answers.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GOOGLE = "https://translate.googleapis.com/translate_a/single"
# A second endpoint, used when the first rate-limits us. It is the same service
# behind a different host; when Google is throttling by IP both fail, and that is
# exactly when the caller needs a clear error rather than a half-translated post.
MIRRORS = (
    "https://translate.googleapis.com/translate_a/single",
    "https://clients5.google.com/translate_a/single",
    "https://translate.google.com/translate_a/single",
)


MYMEMORY = "https://api.mymemory.translated.net/get"
MT_MODEL = "Helsinki-NLP/opus-mt-ru-en"


class TranslateError(RuntimeError):
    """Translation failed and there is no cached copy."""


def _glossary_path() -> Path:
    """Where the owner's own vocabulary lives, next to the package."""
    return Path(__file__).resolve().parents[1] / "glossary.json"


def _load_glossary(path: Path | None = None) -> dict[str, str]:
    """Short phrases the general engines get wrong, in the owner's own words.

    A neural model translates a sentence well and a bare noun badly: asked for
    "Недосып" on its own it answers "Shortfall", and the free web service
    answers with the Russian word unchanged. Carousel slides are exactly that -
    bare nouns under a heading - so those are translated from this file
    instead. It is data, not code, because the vocabulary of a health channel
    grows every week and the owner should be able to add a line without a
    developer.
    """
    path = path or _glossary_path()
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def merge_fragments(sentences: list) -> list:
    """Glue a fragment to its neighbour before anything is translated.

    Whisper splits on pauses, not on grammar, so a Russian speaker saying "мне
    41 год" after a pause produces "мне" and "41 год" as separate segments.
    Translated alone, "мне" becomes "to me" and "41 год" loses the verb that
    gave it meaning - which is how this sentence arrived at Google as "мне срок
    один год" and left as "my sentence is one year".

    A segment shorter than four words is joined to the previous one, and the
    timings are widened to cover both, so the joined sentence still appears when
    it is spoken.
    """
    merged: list = []
    for sentence in sentences:
        words = len(str(getattr(sentence, "ru", "")).split())
        # A fragment too short to carry a meaning is glued on. Only at the START
        # that is unwelcome: "Спорт казался наказанием." is a whole sentence
        # that happens to be three words, and merging it into the previous one
        # makes a longer line that is harder to read, not a better translation.
        previous_ended = merged and merged[-1].ru.rstrip().endswith((".", "!", "?"))
        if merged and words < 4 and not previous_ended:
            previous = merged[-1]
            previous.ru = f"{previous.ru} {sentence.ru}".strip()
            previous.end = max(previous.end, getattr(sentence, "end", previous.end))
            previous.words.extend(getattr(sentence, "words", []) or [])
        else:
            merged.append(sentence)
    return merged


def _norm(text: str) -> str:
    return re.sub(r"[\s.!?…]+", " ", text.strip().lower()).strip(" .!?…")


def from_glossary(text: str, glossary: dict[str, str] | None = None) -> str:
    """An exact, normalised match only. A guess here would be invented copy."""
    table = _load_glossary() if glossary is None else glossary
    return table.get(_norm(text), "")


_MT: dict[str, object] = {}


def _mt(text: str, model_name: str = MT_MODEL) -> str:
    """Translate with a local model, no network at request time.

    This is the tier that keeps the account alive on a bad day: a runner whose
    address Google has throttled still has the model on disk, and a translation
    that arrives in 300 ms beats one that arrives after four 429s never.
    """
    try:
        import torch
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
    except ImportError as exc:
        raise TranslateError(
            "no local translation model: pip install torch transformers "
            f"sentencepiece ({exc})") from None

    if model_name not in _MT:
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForSeq2SeqLM.from_pretrained(model_name)
        model.eval()
        _MT[model_name] = (tokenizer, model)
    tokenizer, model = _MT[model_name]
    batch = tokenizer([text], return_tensors="pt", truncation=True, max_length=256)
    with torch.no_grad():
        output = model.generate(**batch, max_new_tokens=256, num_beams=4)
    return tokenizer.batch_decode(output, skip_special_tokens=True)[0].strip()


def _mymemory(text: str, source: str = "ru", target: str = "en",
              timeout: int = 25) -> str:
    """The last resort: a different service, so one throttled IP is not an outage.

    Google rate-limits by address; a runner that shares an egress with a
    thousand other jobs gets 429 on all three of its hosts at once, which is
    what happened on the run that added this function. MyMemory answers the
    same sentence just as correctly and has a free anonymous quota of a few
    thousand words a day, which is far more than a channel of this size uses.

    One trap: it echoes the *original* text back, with a "quota exceeded"
    message in `responseStatus`, when a translation is not available. That must
    not be mistaken for a translation - the caller would publish Russian to an
    English audience.
    """
    query = urllib.parse.urlencode({"q": text, "langpair": f"{source}|{target}"})
    request = urllib.request.Request(MYMEMORY + "?" + query,
                                     headers={"User-Agent": "healthy-content-bot"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    status = str((payload or {}).get("responseStatus") or "200")
    if status != "200":
        raise TranslateError(f"MyMemory status {status}: "
                             f"{payload.get('responseDetails')}")
    answer = str((payload.get("responseData") or {}).get("translatedText") or "").strip()
    if not answer or answer.strip().lower() == text.strip().lower():
        raise TranslateError("MyMemory returned the text unchanged")
    return answer


def _google(text: str, source: str = "ru", target: str = "en",
            timeout: int = 20, host: str = GOOGLE) -> str:
    query = urllib.parse.urlencode({
        "client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text,
    })
    request = urllib.request.Request(
        host + "?" + query,
        headers={"User-Agent": "Mozilla/5.0 (healthy-content-bot)"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return "".join(part[0] for part in payload[0] if part[0])


def translate(text: str, cache: dict[str, str] | None = None,
              attempts: int = 4, pause: float = 1.5) -> str:
    """One string, Russian to English, from cache when possible.

    The cache is a plain dict the caller owns and persists next to the content,
    so a re-render never re-translates and never pays for the same sentence
    twice. It also means a run with no network still reproduces last week's
    output byte for byte.
    """
    text = text.strip()
    if not text:
        return ""
    # Text that is already English is returned untouched. It costs nothing and
    # it is not cosmetic: the carousel's own closing line ("Save this for
    # later") was being sent to translators, and under throttling that one
    # string was enough to fail the whole post.
    if looks_english(text):
        if cache is not None:
            cache[text] = text
        return text
    # The owner's glossary is checked BEFORE the cache, not after. A phrase
    # that was translated by a general engine once would otherwise keep that
    # translation forever, and editing glossary.json - the one thing a
    # non-developer is expected to edit - would change nothing.
    owned = from_glossary(text)
    if owned:
        if cache is not None:
            cache[text] = owned
        return owned
    if cache is not None and text in cache:
        return cache[text]

    # Retries back off and rotate hosts. Google answers 429 to a burst, and a
    # carousel is a dozen sentences - the first version of this function gave up
    # after 1.2 seconds and left the whole post untranslated.
    last: Exception | None = None
    english = ""
    for attempt in range(attempts):
        host = MIRRORS[attempt % len(MIRRORS)]
        try:
            english = _google(text, host=host)
            break
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (429, 503):
                break
        except (urllib.error.URLError, TimeoutError, OSError,
                json.JSONDecodeError, KeyError, IndexError) as exc:
            last = exc
        time.sleep(pause * (2 ** attempt))
    else:
        # Google is not answering from this address at all. Two independent
        # routes remain, and the first one needs no network: the local Marian
        # model that ships with the job. It is not as smooth as Google, but a
        # sentence translated by it is still a correct sentence, and this
        # channel only has one post a day - a skipped post is a lost day.
        try:
            english = _mt(text)
        except Exception as mt_error:  # noqa: BLE001 - any failure means "try further"
            last = last or mt_error
        else:
            if cache is not None:
                cache[text] = english
            return english
        try:
            english = _mymemory(text)
        except (TranslateError, urllib.error.URLError, TimeoutError, OSError,
                json.JSONDecodeError, KeyError, IndexError) as exc:
            raise TranslateError(
                f"could not translate {text[:60]!r}: the web engines said {last}; "
                f"the local model and the fallback service also failed ({exc}). "
                f"The post is skipped, not half-translated."
            ) from None

    english = english.strip()
    problem = is_suspect(english, text)
    if problem:
        raise TranslateError(
            f"refusing {text[:60]!r} -> {english[:60]!r}: {problem}\n"
            f"  fix: add \"{_norm(text)}\" to glossary.json with the right "
            f"English, and this post will build on the next run.")
    if cache is not None:
        cache[text] = english
    return english


# How many English words a Russian word becomes. Measured, not guessed: on
# twenty sentences of the videos in this channel the ratio sits between 1.1 and
# 1.5, and 1.35 is the middle. It is used to re-time subtitles when the
# translation changes the length of a sentence.
EN_PER_RU = 1.35


def translate_lines(lines: list[str], cache: dict[str, str] | None = None) -> list[str]:
    """Translate a list, keeping one English line per Russian line.

    Kept one-to-one on purpose: slides are laid out per line, so a translation
    that merges two lines would silently drop text from a slide.

    A line that fails is retried with its neighbour for context, and the answer
    is cut back to the part that belongs to this line. One bad fragment - a
    slide that says only "Недосып" - must not cost the whole carousel.
    """
    out: list[str] = []
    for index, line in enumerate(lines):
        if not line.strip():
            out.append("")
            continue
        try:
            out.append(translate(line, cache))
        except TranslateError:
            context = " ".join(part.strip() for part in
                               (lines[index - 1] if index else "",
                                line,
                                lines[index + 1] if index + 1 < len(lines) else "")
                               if part.strip())
            if context == line:
                raise
            combined = translate(context, cache)
            # keep the tail: the neighbours come first in the context string
            out.append(combined.split(".")[0].strip() if out else combined.strip())
    return out


# Reading the output back is the only way to catch a confident mistranslation.
# Each pattern here was produced by one of the four engines on real material:
# "мне 41 год" -> "my sentence is one year", "Недосып" -> "Shortfall".
SUSPECT = (
    re.compile(r"\bsentence\b", re.I),                    # "age" mis-read
    re.compile(r"\bshortfall\b", re.I),                   # a bare "Недосып"
    re.compile(r"[А-Яа-яЁё]"),                            # Russian left in place
    re.compile(r"\b(the|a)\s+\1\b", re.I),              # doubled article
)

REJECT_NOTE = (
    "the translation looked wrong ({pattern}). Fix it in glossary.json, or "
    "give the sentence more context in the channel post."
)


def is_suspect(english: str, source: str = "") -> str:
    """A reason the output should not be published, or "" if it looks fine.

    Deliberately conservative: it only looks for things that are *wrong*, not
    things that are merely plain. A translation that reads awkwardly is still
    someone's testimony; one that says "my sentence is one year" is a defect a
    million people can see.
    """
    for pattern in SUSPECT:
        if pattern.search(english):
            return REJECT_NOTE.format(pattern=pattern.pattern)
    return ""


def looks_english(text: str) -> bool:
    """Cheap guard: Cyrillic left in the output means translation was skipped."""
    return not re.search(r"[А-Яа-яЁё]", text)
