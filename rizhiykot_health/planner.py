"""Deciding what goes out, and in what order.

The channel produces material irregularly: a testimonial video one week, a wall
of text the next. The Instagram side wants a fixed rhythm - a Reel at noon, a
carousel in the evening, three Stories in between - so something has to sit in
the middle and pretend the input is regular.

That is this module. It takes what is in the inbox, sorts it into the two shapes
Instagram can use, and fills a run of days without ever reusing a source:

    videos     -> Reels (subtitled), plus a Story cut from the same video
    texts      -> carousels, split into slides
    photos     -> Stories, or the closing slide of a carousel

The rule that matters: **nothing is published twice**. Every source message id
is recorded in the state file the moment its post is planned, so a second run -
after a crash, a re-deploy, or someone running the command by hand - cannot
repeat a testimonial the audience has already seen.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .telegram import Post


class PlanError(RuntimeError):
    """There is not enough material, or the state is unreadable."""


@dataclass
class Slot:
    date: str
    time: str
    role: str            # reel | carousel | story
    source_id: int
    title: str = ""
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"date": self.date, "time": self.time, "role": self.role,
                "source_id": self.source_id, "title": self.title, **self.extra}

    @classmethod
    def from_dict(cls, item: dict) -> "Slot":
        """Read back what `as_dict` wrote.

        `Slot(**item)` is not enough: a slot carries `extra` such as
        `{"from": "reel"}`, and `from` is a Python keyword, so unpacking the
        dict raises TypeError on a file the planner itself wrote. Reserved
        words in JSON are the caller's business, not the format's.
        """
        known = ("date", "time", "role", "source_id", "title")
        fields = {key: item[key] for key in known if key in item}
        extra = {key: value for key, value in item.items() if key not in known}
        return cls(**fields, extra=extra)


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"used": [], "planned": []}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PlanError(f"{path.name} is not valid JSON: {exc}") from None
    state.setdefault("used", [])
    state.setdefault("planned", [])
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def split_text_post(text: str, max_slides: int = 8) -> dict:
    """A wall of Russian text becomes a carousel outline.

    The shape is guessed from the text itself rather than from a template:
    a numbered list becomes one slide per item, a run of paragraphs becomes one
    slide per paragraph, and the last paragraph always becomes the closing
    slide, because that is where a channel usually puts the call to action.

    Returns the structure `carousel.build()` expects, with the text still in
    Russian - translation happens later, in one place.
    """
    text = text.strip()
    if not text:
        raise PlanError("empty post")

    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if not lines:
        raise PlanError("post has no text")

    # a numbered list: "1. ...", "1) ...", "— ..." repeated
    numbered = [line for line in lines if re.match(r"^\s*(\d+[.)]|[-—•])\s+\S", line)]
    if len(numbered) >= 3:
        kicker = ""
        title = next((line for line in lines
                      if line not in numbered and len(line) > 12), "")
        items = []
        for line in numbered:
            clean = re.sub(r"^\s*(\d+[.)]|[-—•])\s+", "", line)
            head, _, rest = clean.partition(":")
            if rest and len(head) < 60:
                items.append({"title": head.strip(), "lines": [rest.strip()]})
            else:
                # split long items at the first sentence break so a slide is
                # not a single unreadable block
                sentences = re.split(r"(?<=[.!?])\s+", clean)
                items.append({"title": sentences[0],
                              "lines": [" ".join(sentences[1:])] if len(sentences) > 1 else []})
        closing = lines[-1] if lines[-1] not in numbered else "Save this for later"
        return {"kicker": kicker, "title": title or "What the channel says",
                "slides": items[:max_slides], "closing": closing,
                "closing_lines": []}

    # A testimonial is often one paragraph, not five. Refusing it was the most
    # expensive rule in the pipeline: people write a story as a single wall of
    # text, and "post is too short to become a carousel" silently threw away
    # the best material the channel produces. Split it into sentences and give
    # each a slide instead of refusing the post.
    paragraphs = [line for line in lines if len(line) > 20]
    if len(paragraphs) < 2:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", " ".join(paragraphs))
                     if len(s.strip()) > 25]
        # Two sentences make a carousel: a cover and a closing slide. Demanding
        # three threw away a real testimonial the channel had just posted -
        # "Спортсменам нужен массаж..." - and the whole day went unpublished
        # over one short paragraph.
        if len(sentences) < 2:
            raise PlanError("post is too short to become a carousel")
        title = sentences[0]
        body = [{"title": "", "lines": [s]} for s in sentences[1:-1]]
        # Instagram needs at least two images, and a cover plus a closing is
        # exactly two: with two sentences there is nothing in between, so the
        # second sentence becomes the closing slide rather than a body slide.
        closing = sentences[-1] if len(sentences) > 1 else "Save this for later"
        return {"kicker": "", "title": title, "slides": body[:max_slides],
                "closing": closing, "closing_lines": []}

    title = paragraphs[0]
    body = paragraphs[1:-1] or paragraphs[1:]
    closing = paragraphs[-1]

    slides = []
    for paragraph in body[:max_slides]:
        sentences = re.split(r"(?<=[.!?])\s+", paragraph)
        slides.append({"title": sentences[0],
                       "lines": [" ".join(sentences[1:])] if len(sentences) > 1 else []})
    return {"kicker": "", "title": title, "slides": slides,
            "closing": closing, "closing_lines": []}


def plan(posts: list[Post], state: dict, config: Config, days: int,
         start: str, taken: dict[str, set[str]] | None = None,
         limit: int | None = None) -> list[Slot]:
    """Fill `days` days of slots from the posts that have not been used yet.

    Order is deliberate: videos first, because a testimonial is the strongest
    thing an account like this can post and the Reel slot is the one that
    matters; texts fill the carousels; whatever is left over becomes Stories.

    `taken` maps a day to the roles Buffer already holds for it. Without it the
    planner rebuilt the whole of tomorrow on every tick - ten minutes of
    rendering for three posts that were refused as duplicates at the end. The
    day was ready; the planner did not know, so nothing else ever got a turn.

    `limit` is how many posts Buffer will still accept. The account's plan
    holds ten scheduled posts and no more: planning an eleventh renders a Reel,
    uploads it, and is then refused - which burns the testimonial for nothing.
    """
    from datetime import date, timedelta

    used = set(state.get("used") or []) | set(state.get("planned") or [])
    fresh = [post for post in posts if post.message_id not in used]
    taken = taken or {}
    # A testimonial video the Bot API cannot serve (anything over 20 MB) is
    # still a post with words in it. Trying to render it as a Reel failed every
    # slot of the day and the account went silent, when the honest fallback is
    # to publish what the channel said as a carousel. `blocked` is set by the
    # intake when the download was refused for size.
    videos = [post for post in fresh
              if post.kind == "video" and not getattr(post, "blocked", False)]
    texts = [post for post in fresh
             if len(post.text) > 80
             and (post.kind == "text" or getattr(post, "blocked", False))]

    if not videos and not texts:
        raise PlanError("nothing new in the inbox: no unused videos or texts")

    start_date = date.fromisoformat(start)
    slots: list[Slot] = []
    video_iter = iter(videos)
    text_iter = iter(texts)

    for offset in range(days):
        day = (start_date + timedelta(days=offset)).isoformat()
        have = taken.get(day) or set()
        # A role already in Buffer is skipped, and skipping it does not consume
        # the material: the next day's slot can still use that clip.
        video = None
        # The clip is taken whenever the day needs either of the two things it
        # produces: a day that holds its Reel but lost its Story still needs
        # the same video, so the condition is "missing a role", not "missing a
        # Reel".
        if "reel" not in have or "story" not in have:
            video = next(video_iter, None)
        if video is not None and "reel" not in have:
            slots.append(Slot(day, config.reel_slot, "reel", video.message_id,
                              title=video.text.split("\n")[0][:80]))
        if video is not None and "story" not in have:
            # A day can have its Reel and still be missing its Story - the
            # upload failed, the slot was cleared by hand. The Story comes from
            # the same clip, so it is added whenever the Story is absent.
            for time in config.story_slots:
                slots.append(Slot(day, time, "story", video.message_id,
                                  extra={"from": "reel"}))
        text = None if "carousel" in have else next(text_iter, None)
        if text is not None:
            slots.append(Slot(day, config.carousel_slot, "carousel", text.message_id,
                              title=text.text.split("\n")[0][:80]))
        if video is None and text is None and not have:
            break
        if limit is not None and len(slots) >= limit:
            break
    if limit is not None and len(slots) > limit:
        slots = slots[:limit]
    return slots


def commit(state: dict, slots: list[Slot]) -> dict:
    """Record the sources as used. Called once, after the media exists.

    Deliberately *after*: if rendering throws halfway, nothing is marked used
    and the next run tries the same material again instead of losing it.
    """
    state.setdefault("used", [])
    state["used"] = sorted(set(state["used"]) | {slot.source_id for slot in slots})
    state["planned"] = []
    return state
