"""From an inbox to a queue of publishable posts.

This is the only module that knows the whole pipeline, and it exists so that
every other module can be tested on its own:

    inbox/<message_id>/raw.mp4  ──speech──▶ English cues
                                ──reel────▶ 1080x1920 with burned-in text
                                ──publish─▶ Buffer payload

    inbox/<message_id>/text.txt ──planner──▶ carousel outline
                                ──translate▶ English slides
                                ──carousel─▶ 1080x1350 jpegs

Everything is written to `media/<date>/<role>/`, and `queue.json` at the end
lists what would be posted and when. The media is the artefact: once it exists,
publishing is a matter of uploading it, which is why the daily job can run in a
few minutes and does not depend on any model being available.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import brand as brand_file
from . import carousel, planner, publish, reel, reel_html, speech, telegram, translate
from .config import Config


class BuildError(RuntimeError):
    """A post could not be built, with the reason and the source id."""


@dataclass
class Built:
    date: str
    role: str
    time: str
    media: list[Path]
    caption: str
    source_id: int
    title: str = ""
    errors: list[str] = field(default_factory=list)
    alt: list[str] = field(default_factory=list)   # one per media file, for images


def load_cache(path: Path) -> dict[str, str]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_cache(path: Path, cache: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def _source_video(config: Config, post_id: int) -> Path:
    """Where the raw clip for a source message lives after import.

    A clip from the owner's Drive is planned by one tick and rendered by
    another, and the inbox is not committed - the clip is a hundred megabytes
    of video, not a line of state. So a plan whose file is missing fetches it
    again, by id, once. Without this the day failed with "no video for message
    ... at ..." and the Reel slot stayed empty while the story went out.
    """
    path = config.paths()["inbox"] / str(post_id) / "raw.mp4"
    if not path.exists() and getattr(config, "drive_folder", ""):
        from . import drive as drive_module

        try:
            file_id = drive_module.file_id_for(post_id, config.drive_folder)
            if file_id:
                drive_module.download(file_id, path)
        except Exception as exc:              # noqa: BLE001 - the check below decides
            print(f"  reel: cannot fetch the clip again ({exc})")
    if not path.exists():
        raise BuildError(f"no video for message {post_id} at {path}")
    return path


def _source_text(config: Config, post_id: int) -> str:
    path = config.paths()["inbox"] / str(post_id) / "text.txt"
    if not path.exists():
        raise BuildError(f"no text for message {post_id} at {path}")
    return path.read_text(encoding="utf-8")


def build_reel(config: Config, post_id: int, out_dir: Path,
               cache: dict[str, str], model: str = "small") -> Built:
    """One testimonial video becomes a Reel with English subtitles."""
    source = _source_video(config, post_id)
    duration, width, height = reel.probe(source)
    if duration < 4:
        raise BuildError(f"message {post_id}: clip is {duration:.1f}s, too short")

    audio = out_dir / "audio.wav"
    reel.extract_audio(source, audio)
    sentences = speech.make_subtitles(audio, model=model, cache=cache,
                                      whisper_fallback=False)
    cues = speech.cues(sentences)
    if not cues:
        raise BuildError(f"message {post_id}: no speech found, nothing to subtitle")

    head, tail = 0.0, 0.0
    if duration > 12:
        head, tail = reel.silence_trim(source)
        head, tail = min(head, 1.2), min(tail, 1.2)

    out = out_dir / "reel.mp4"
    # The browser renderer is the good-looking one: karaoke type, a slow push
    # in, a progress bar and a closing card, all laid out in CSS instead of a
    # filter graph. It needs Chromium, which a runner may not have, so the
    # ffmpeg renderer stays as the fallback - a plain reel today beats a
    # beautiful one that never ships.
    rendered = False
    if reel_html.available():
        try:
            reel_html.render(source, out, sentences, handle=config.handle,
                             hook=brand_file.hook(brand_file.load(), "reel"),
                             kicker=_reel_kicker(sentences))
            rendered = True
        except Exception as exc:               # noqa: BLE001 - fall back, never fail
            print(f"  reel: browser render failed ({exc}); using ffmpeg")
    if not rendered:
        reel.render(source, out, cuts=cues, trim=(head, tail))
    # Whichever renderer ran, the file still has to fit through GitHub's
    # contents API: a 70 MB Reel is built, scheduled, and then refused at the
    # upload, which costs the day. Compressing here covers both paths.
    reel_html._fit_upload_limit(out)

    english = _fix_names(" ".join(s.en for s in sentences).strip())
    brand = brand_file.load()
    caption = publish.caption(
        _fix_names(english),
        source_note=brand_file.attribution(brand)
        or "Translated from a testimonial in the Russian health channel.",
        handle=config.handle,
        hashtags=brand_file.hashtags(brand, "reel"),
        hook=brand_file.hook(brand, "reel"),
    )
    # A Reel carries no alt text: Meta's API has no field for it on video. The
    # spoken words are the description, and Instagram transcribes them anyway.
    return Built(date=out_dir.parent.name, role="reel", time=config.reel_slot,
                 media=[out], caption=caption, source_id=post_id,
                 title=english[:80])


def _reel_kicker(sentences) -> str:
    """The word above the hook: what kind of post this is.

    Kept to one word so it never competes with the hook, and always the same
    word for the same kind of material, because it is the account's furniture
    rather than part of the sentence.
    """
    return "TESTIMONIAL"

def build_carousel(config: Config, post_id: int, out_dir: Path,
                   cache: dict[str, str]) -> Built:
    """One text post becomes a translated carousel."""
    text = _source_text(config, post_id)
    outline = planner.split_text_post(text)
    # A name the transcriber invented must not survive into slides either.

    outline["title"] = translate.translate(outline["title"], cache)
    outline["closing"] = translate.translate(outline["closing"], cache)
    if outline.get("kicker"):
        outline["kicker"] = translate.translate(outline["kicker"], cache)
    for slide in outline["slides"]:
        slide["title"] = _fix_names(translate.translate(slide["title"], cache))
        slide["lines"] = [_fix_names(x) for x in
                          translate.translate_lines(slide.get("lines") or [], cache)]
    outline["title"] = _fix_names(outline["title"])
    outline["closing"] = _fix_names(outline["closing"])

    paths = carousel.build(outline, out_dir, handle=config.handle)
    brand = brand_file.load()
    caption = publish.caption(
        outline["title"],
        source_note=brand_file.attribution(brand)
        or "Translated from a text post in the Russian health channel.",
        handle=config.handle,
        hashtags=brand_file.hashtags(brand, "carousel"),
        hook=brand_file.hook(brand, "carousel"),
    )
    return Built(date=out_dir.parent.name, role="carousel", time=config.carousel_slot,
                 media=paths, caption=caption, source_id=post_id,
                 title=outline["title"], alt=_slide_alts(brand, outline, len(paths)))


# A Story carries one line, and that line has to be something a person would
# say out loud on its own. Whisper cuts audio where the speaker pauses, and a
# pause falls just as often in the middle of a thought: the same testimonial
# produced "On the one hand." and "which I didn't even expect, and I enjoyed
# it so much...". Both are real fragments of speech and both look like a bug
# under a photo, so the fragments are filtered by what they say, not by length.
_DANGLING_ENDS = ("and", "but", "or", "that", "which", "from", "of", "to",
                  "the", "a", "an", "with", "for", "because", "if", "when")
# A line that opens with one of these was cut out of the middle of a longer
# sentence: the words only mean something next to the clause they lost. The
# multi-word ones are listed first because "on the one hand" is caught by its
# own phrase, not by "on".
_FRAGMENT_OPENERS = (
    "on the one hand", "on the other hand", "on the other", "but here",
    "and today", "and so", "and yet", "but then",
    "and", "but", "or", "so", "which", "that", "because", "although", "while",
)


def _sameness(line: str) -> str:
    """A line reduced to what it says, for spotting a repeat.

    The translator renders the same Russian sentence two ways across runs
    ("so much pleasure" / "such pleasure"), so comparing characters misses a
    duplicate that a reader sees instantly. Function words are dropped and the
    rest is cut to stems, which is enough to tell "the same sentence again"
    from "a different sentence about the same massage".
    """
    words = re.findall(r"[a-z']+", line.lower())
    stop = {"a", "an", "the", "so", "such", "much", "very", "that", "this",
            "of", "and", "but", "i", "it", "was", "were", "is", "to", "in",
            "me", "my", "we", "our", "here", "there", "kind", "like", "get",
            "got", "had", "have", "been", "im", "ive", "dont", "didnt", "not"}
    stems = [w[:5] for w in words if w not in stop]
    return " ".join(stems[:8])


def _standalone_sentence(line: str, min_words: int = 5) -> bool:
    """Could this line stand alone on a Story without looking broken?

    Whisper cuts audio where the speaker pauses, and a pause falls as often in
    the middle of a thought as at its end. The clip this rule was written for
    produced "On the one hand." and "Which I didn't even get." - both real
    fragments of speech, both looking like a bug under a photograph.

    Three tests, each earned by a Story that shipped badly:

    * it opens like a sentence and ends like one - fragments do neither;
    * it does not open with a linker ("And ...", "On the one hand, ..."), which
      means the line lost the clause it belonged to;
    * it does not end on a word that promises more ("...that from a").
    """
    text = line.strip()
    if not text or not text[:1].isupper() or not text.endswith((".", "!", "?")):
        return False
    words = text.rstrip(".!?").split()
    if len(words) < min_words:
        return False
    if words[-1].lower().strip(".,;:!?") in _DANGLING_ENDS:
        return False
    # "On the one hand," and "On the one hand " are the same phrase; a comma
    # after it would otherwise hide it from this test, which is exactly how a
    # fragment reached a real Story.
    lowered = re.sub(r"[,;:]+", " ", text.lower()).strip()
    for opener in _FRAGMENT_OPENERS:
        if lowered == opener or lowered.rstrip(".!?") == opener:
            return False
        if not lowered.startswith(opener + " "):
            continue
        if opener.startswith("on the"):
            # "On the one hand, but there were moments..." - the phrase is
            # whole, and what follows starts a fresh contrast halfway through
            # someone else's thought.
            rest = lowered[len(opener):].lstrip(" ,;:")
            if rest.split()[0] in ("but", "and", "yet", "though"):
                return False
            continue
        return False
    return True


def build_story(config: Config, post_id: int, out_dir: Path,
                cache: dict[str, str], model: str = "small",
                variant: int = 0) -> Built:
    """A Story is a still from the same video, with one line of English on it.

    Three Stories from one testimonial used to come out identical, because the
    only thing that varied was the slot time. Now the frame and the line vary
    with `variant`: the person's strongest sentence, then a different moment
    from the clip with a different sentence. Same video, three different
    pictures - which is what a story sequence is supposed to look like.
    """
    source = _source_video(config, post_id)
    duration, _, _ = reel.probe(source)
    sentences = speech.make_subtitles(source, cache=cache, model=model,
                                      whisper_fallback=False)
    if not sentences:
        raise BuildError(f"message {post_id}: no speech to caption a story with")

    # Three stories must not say the same thing. "WATCH THE FULL REEL" used to
    # sit on the person's first sentence, which is the sentence the opening
    # story already shows - the sequence looked broken to anyone who flipped
    # through it. Each variant now takes a sentence nobody else has, and the
    # closing one takes the last thing said, which is where a testimonial puts
    # its result.
    # A Story is one sentence a stranger can read; a fragment with neither a
    # capital nor a full stop is the tail of the previous sentence and reads as
    # a mistake ("evening."). Only whole sentences are candidates.
    whole = [x for x in sentences if _standalone_sentence(x.en)]
    # Thanks are not a story. A testimonial is full of "thank you so much" and
    # "I really recommend it", which say nothing a stranger can hold on to; a
    # Story built from them looks like the pipeline grabbed a random line.
    # A sentence that splits into two ("Thanks. Would you recommend it?") is
    # judged by its longest part, so an apology is not sorted by "Thanks.".
    def substance(item) -> int:
        parts = [q.strip() for q in item.en.split(". ") if q.strip()]
        best = max(parts, key=len) if parts else item.en
        # The translator varies its punctuation ("didn't really like it; it was
        # very direct"), so the phrases are matched against a normalised line.
        is_courtesy = _is_courtesy(best)
        is_negative = _is_negative(best)
        return (is_negative, is_courtesy, -len(best.split()))

    whole = sorted(whole, key=substance)
    candidates = whole or sentences
    # A testimonial often has two long sentences, not three short ones. Splitting
    # the longest at its own comma gives a third honest line instead of making
    # two Stories say the same thing.
    if len(candidates) < 3:
        longest = max(candidates, key=lambda x: len(x.en))
        head, sep, tail = longest.en.partition(", ")
        while sep and (len(head) < 45 or len(tail) < 45):
            head, sep, tail = head.partition(", ") if ", " in head else (head, "", "")
        if sep:
            import copy
            left = copy.copy(longest); left.en = head + "."
            right = copy.copy(longest); right.en = tail[0].upper() + tail[1:]
            if not right.en.endswith((".", "!", "?")):
                right.en += "."
            at = candidates.index(longest)
            candidates = candidates[:at] + [left, right] + candidates[at + 1:]
    count = len(candidates)

    def pick(index: int) -> str:
        return candidates[max(0, min(index, count - 1))].en

    # Each Story in a day must say something the others do not. Three Stories
    # built from two suitable sentences used to collapse onto the same line,
    # and the sequence read as a bug to anyone who flipped through it. The
    # first takes the opening, the last takes the result, and the middle one
    # takes whatever is left - if that is nothing, it shows a different moment
    # of the clip with a different headline instead of repeating a sentence.
    # Distinct-first: the whole point of a sequence is that it says three
    # things, so a variant takes the first unused sentence that fits its job,
    # and only falls back to a repeat when the clip truly has nothing else.
    if variant == 0:
        index, kicker = 0, ""
    elif variant == 1:
        index, kicker = 1, "IN THEIR OWN WORDS"
    else:
        # The last Story is the one that should make someone watch the Reel, so
        # it must not be a courtesy. "Thank you." under WATCH THE FULL REEL is a
        # promise the clip does not keep.
        index, kicker = count - 1, "WATCH THE FULL REEL"
        if candidates and candidates[index].en.strip().lower().rstrip(".!") in (
                "thank you", "thanks", "thank you very much", "i thank you",
                "thank you so much", "bye", "goodbye"):
            index = max(0, index - 1)
    # A repeat is a repeat even when the translator worded it differently: the
    # same Russian sentence came back as "so much pleasure" and as "such
    # pleasure", and the two Stories looked like one Story posted twice. The
    # comparison is by what the line says, not by how it is spelled.
    if variant and _sameness(pick(index)) == _sameness(pick(0)):
        spare = next((i for i in range(count)
                      if _sameness(pick(i)) != _sameness(pick(0))
                      and substance(candidates[i])[0:2] == (False, False)),
                     None)
        if spare is None:
            spare = next((i for i in range(count)
                          if _sameness(pick(i)) != _sameness(pick(0))), None)
        if spare is not None:
            index = spare
    if variant and pick(index) == pick(0):
        # A spare must be a sentence with substance, not just a different one:
        # taking the first unused line here is what put "Thank you." under
        # WATCH THE FULL REEL while the clip had six better sentences.
        spare = next((i for i in range(count)
                      if pick(i) != pick(0) and substance(candidates[i])[0:2] == (False, False)),
                     None)
        if spare is None:
            spare = next((i for i in range(count) if pick(i) != pick(0)), None)
        if spare is not None:
            index = spare
    # The last Story invites the viewer to watch the reel; a courtesy or a
    # complaint in that slot breaks the invitation, so it steps back to the
    # best remaining line.
    if variant == 2:
        taken = {pick(0), pick(1)}
        told = {_sameness(pick(0)), _sameness(pick(1))}
        better = next((i for i in range(count)
                       if substance(candidates[i])[0:2] == (False, False)
                       and pick(i) not in taken
                       and _sameness(pick(i)) not in told), None)
        if better is None:
            better = next((i for i in range(count) if pick(i) not in taken), None)
        if better is not None:
            index = better
    line = pick(index)
    if variant == 0:
        at = min(2.0, max(0.5, candidates[0].start + 0.5))
    elif variant == 1:
        at = duration * 0.4
    else:
        at = duration * 0.65
    headline = _fix_names(_story_headline(line))

    still = out_dir / "story.jpg"
    reel.cover(source, still, at=max(0.2, min(at, max(0.3, duration - 0.3))),
               title=headline, kicker=kicker)
    # The headline is what the picture says; a Story still needs a caption,
    # and a caption that continues mid-thought ("Yeah, my colleagues gave me a
    # New Year's certificate...") reads like a broken upload under the sticker.
    # One testimonial in the owner's voice, with the handle, is what he asks
    # for everywhere else.
    return Built(date=out_dir.parent.name, role="story", time=config.story_slots[0],
                 media=[still], caption=_story_caption(headline, config.handle),
                 source_id=post_id, title=headline[:80])


_NAMES_AFTER_TRANSLATION = (
    (r"\bTerina\b", "Irina"), (r"\bIrma\b", "Irina"),
    (r"\bYelena\b", "Elena"), (r"\bOlya\b", "Olga"),
)


def _fix_names(text: str) -> str:
    """The transcriber invents names; the audience reads them.

    "Ирина" came out of Whisper as "Terina" - in Cyrillic, so the correction
    has to happen on the English side too, or every slide and caption of that
    testimonial carries a stranger's name.
    """
    import re
    for pattern, name in _NAMES_AFTER_TRANSLATION:
        text = re.sub(pattern, name, text, flags=re.IGNORECASE)
    return text


def _story_caption(headline: str, handle: str = "") -> str:
    """The words under a Story: one clean line, then the handle.

    Not the raw transcript and not a fragment of it. The Story's picture
    already carries the sentence it was built from, so the caption says what
    the account is, in the same voice the Reels use.
    """
    line = (headline or "").strip().rstrip(".")
    body = f"\u201c{line}.\u201d" if line else "A real story about getting energy back."
    tail = f"\n\nFollow {handle} for daily energy, sleep and movement." if handle else ""
    return body + tail


def _story_headline(line: str, limit: int = 100) -> str:
    """One whole sentence for a Story, never a clause cut in half.

    The old rule kept twelve words and dropped the rest, so a real testimonial
    read "I would wake up feeling exhausted and couldn't get" - which looks
    like a bug on a Story that strangers flip past. A whole sentence, or a
    clean break with an ellipsis, is what a person would put there.
    """
    sentence = line.split(". ")[0].rstrip(".")
    if len(sentence) <= limit:
        if not sentence[:1].isupper():
            # A Story is a thing a person says, so it opens like one: the
            # clip gave "which I didn't even get" and the cover put it on a
            # stranger's screen with a lowercase first letter.
            sentence = sentence[:1].upper() + sentence[1:]
        return sentence + "."
    # Too long for the cover: break at a comma if that leaves a full thought,
    # otherwise at the last whole word that fits.
    head = sentence.split(",")[0].strip()
    if 20 <= len(head) <= limit:
        return head + "."
    cut = sentence[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "..."


def _slide_alts(brand: dict, outline: dict, count: int) -> list[str]:
    """Alt text for every slide, in the order the slides are written.

    The cover carries the title, the closing slide carries the call to action,
    and each numbered slide carries its own heading. Written per slide because
    that is how Meta accepts it: ten slides are ten separate alt_text values,
    and there is no parent field that describes the set.
    """
    alts = [brand_file.alt_text(brand, "carousel_cover", outline.get("title", ""))]
    for index, slide in enumerate(outline.get("slides") or [], start=1):
        line = slide.get("title") or " ".join(slide.get("lines") or [])
        alts.append(brand_file.alt_text(brand, "carousel_slide", line, index=index))
    closing = brand_file.alt_text(brand, "carousel_closing", outline.get("closing", ""))
    # the closing slide is last; keep one alt per rendered file either way
    alts = alts[:max(0, count - 1)] + [closing]
    return alts[:count]


BUILDERS = {"reel": build_reel, "carousel": build_carousel, "story": build_story}


def _skip_reason(build_error: Exception, post_id: int) -> str:
    return f"message {post_id}: {build_error}"


def build_day(config: Config, slots: list[planner.Slot], model: str = "small",
              translate_only: bool = False) -> list[Built]:
    """Build everything planned for one day into media/<date>/<role>-<source>/.

    The folder is keyed by role *and* source id. Keying by role alone meant the
    three Stories of a day all wrote to `media/<date>/story/story.jpg`, so the
    last one won and the queue pointed three times at the same file.
    """
    cache = load_cache(config.paths()["cache"])
    built: list[Built] = []
    counts: dict[tuple[str, int], int] = {}
    for slot in slots:
        if slot.role not in BUILDERS:
            continue
        key = (slot.role, slot.source_id)
        counts[key] = counts.get(key, 0) + 1
        variant = counts[key] - 1
        name = f"{slot.role}-{slot.source_id}"
        if variant:
            name += f"-{variant + 1}"
        out_dir = config.paths()["media"] / slot.date / name
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            # reels and stories transcribe, so they take the model; carousels
            # are text only and would only make the model load for nothing
            if slot.role == "carousel":
                item = build_carousel(config, slot.source_id, out_dir, cache)
            elif slot.role == "story":
                item = build_story(config, slot.source_id, out_dir, cache, model,
                                   variant=variant)
            else:
                item = build_reel(config, slot.source_id, out_dir, cache, model)
            item.time = slot.time
            built.append(item)
        except (BuildError, speech.SpeechError, reel.ReelError,
                carousel.CarouselError, translate.TranslateError,
                planner.PlanError) as exc:
            # A short or shapeless post is a fact about the channel, not a
            # crash: yesterday's five-line announcement came back as a
            # traceback and took the whole day with it. One unbuildable slot
            # is skipped and named; the rest of the day still ships.
            built.append(Built(date=slot.date, role=slot.role, time=slot.time,
                               media=[], caption="", source_id=slot.source_id,
                               errors=[str(exc)]))
        finally:
            save_cache(config.paths()["cache"], cache)
    return built


def to_queue(config: Config, built: list[Built]) -> list[dict]:
    """What `queue.json` holds: one entry per post, ready for a URL rewrite."""
    queue = []
    for item in built:
        if item.errors or not item.media:
            queue.append({"date": item.date, "role": item.role, "time": item.time,
                          "source_id": item.source_id, "error": "; ".join(item.errors)})
            continue
        queue.append({
            "date": item.date,
            "role": item.role,
            "time": item.time,
            "source_id": item.source_id,
            "title": item.title,
            "caption": item.caption,
            "alt": item.alt,
            "media": [str(path.relative_to(config.workdir)) for path in item.media],
            "due_at": publish.schedule_iso(item.date, item.time, config.timezone_offset),
        })
    return queue


# A Story is a line on a stranger's screen, and two kinds of sentence must not
# be lifted out of a testimonial into one:
#
# * a courtesy - "Thank you very much" says nothing about the person's health,
#   and under WATCH THE FULL REEL it reads as filler;
# * a complaint - a warm testimonial often carries one doubt ("in the end I
#   didn't really like the practice"), and that is the single sentence a
#   competitor would quote.
_COURTESY = ("thank", "thanks", "благодар", "спасибо", "you're welcome", "goodbye", "bye")
_NEGATIVE = ("didn't like", "didn't really like", "did not like", "not really",
             "disappointed", "didn't help", "no effect", "не понравил", "не помог")


def _normalised(text: str) -> str:
    """The translator varies its punctuation; the rules must not care."""
    return text.lower().replace(";", ",").replace("\u2019", "'").replace("\u2014", "-")


def _is_courtesy(text: str) -> bool:
    low = _normalised(text)
    return any(word in low for word in _COURTESY)


def _is_negative(text: str) -> bool:
    low = _normalised(text)
    return any(word in low for word in _NEGATIVE)
