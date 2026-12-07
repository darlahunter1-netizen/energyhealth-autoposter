"""The account's own words: handle, name field, bio, hashtags, alt text.

Kept in `brand.json` rather than in code for one reason: the vocabulary of a
health account changes faster than the pipeline does. The name field and the
bio are the two fields Instagram search weights most, and they are also the two
the owner will want to reword without asking anyone.

What the research behind this file says, because it is not what the guides of
2023 said:

* The **name field** (30 characters, separate from the handle) is the strongest
  text signal in account search. Spending it on a second copy of the brand is
  the most common waste on the platform.
* **Hashtags** were capped at **five per post** in December 2025. Thirty is not
  "more reach", it is a spam signal. Five is a ceiling, not a target.
* **Captions** are read as text; the first 125 characters are what both the feed
  and search see, so the keyword phrase belongs at the front, in a sentence a
  person would say.
* **Alt text** exists for screen readers first. It is passed through for images
  only - Meta's API accepts it on single images and carousel slides, and
  explicitly not on Reels or Stories.
* **Text burned into an image is not text Instagram can read.** A slide that
  says "Five habits that steal your energy" tells search nothing until that
  phrase is in the caption or the alt text, which is why every slide carries
  one.
"""
from __future__ import annotations

import json
from pathlib import Path

DEFAULTS = {
    "handle": "@abouthealth.en",
    "name_field": "Daily Energy & Health Habits",
    "bio": "Real stories about energy, sleep and movement.",
    "hashtags": {"reel": ["#healthyhabits"], "carousel": ["#healthyhabits"],
                 "story": ["#healthyhabits"]},
    "caption_hook": {},
    "alt_template": {
        "reel": "{text}",
        "carousel_cover": "{text}",
        "carousel_slide": "{text}",
        "carousel_closing": "{text}",
        "story": "{text}",
    },
    "attribution": "",
}

MAX_HASHTAGS = 5          # Instagram's own cap since 18 December 2025
MAX_ALT = 1000            # Meta's documented limit for alt_text
NAME_FIELD_LIMIT = 30
BIO_LIMIT = 150


def load(path: Path | None = None) -> dict:
    """The brand file, with sensible values for anything it does not set."""
    path = path or Path(__file__).resolve().parents[1] / "brand.json"
    data = dict(DEFAULTS)
    try:
        data.update(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        pass
    return data


def hashtags(brand: dict, role: str) -> list[str]:
    """The tags for this kind of post, trimmed to what Instagram accepts.

    Trimmed rather than trusted: a sixth tag in the file does not fail a post,
    it is just dropped, because the API would reject the whole thing over it.
    """
    tags = list((brand.get("hashtags") or {}).get(role) or [])
    return tags[:MAX_HASHTAGS]


def alt_text(brand: dict, kind: str, text: str, index: int = 0) -> str:
    """Alt text for one image, from the template for its role.

    Written as a sentence about the picture, not a keyword string: the person
    it is really for is using a screen reader, and a list of words read aloud is
    worse than useless to them.
    """
    template = (brand.get("alt_template") or {}).get(kind, "{text}")
    line = str(text or "").strip().replace("\n", " ")
    if len(line) > 180:
        line = line[:177].rsplit(" ", 1)[0] + "..."
    return template.format(text=line, index=index)[:MAX_ALT]


def hook(brand: dict, role: str) -> str:
    return str((brand.get("caption_hook") or {}).get(role) or "").strip()


def attribution(brand: dict) -> str:
    return str(brand.get("attribution") or "").strip()


def profile(brand: dict) -> dict:
    """What the owner pastes into the app, plus what is wrong with it.

    The checks are the ones that are mechanically true - a name field over 30
    characters is rejected by the app, a bio over 150 is cut. Everything else
    about a profile is a judgement call and does not belong in an assertion.
    """
    name = str(brand.get("name_field") or "")
    bio = str(brand.get("bio") or "")
    problems = []
    if len(name) > NAME_FIELD_LIMIT:
        problems.append(f"name field is {len(name)} chars, Instagram allows "
                        f"{NAME_FIELD_LIMIT}")
    if len(bio) > BIO_LIMIT:
        problems.append(f"bio is {len(bio)} chars, Instagram allows {BIO_LIMIT}")
    if "#" in bio:
        problems.append("a hashtag in the bio takes a searchable word slot and "
                        "links nowhere useful")
    for role, tags in (brand.get("hashtags") or {}).items():
        if len(tags) > MAX_HASHTAGS:
            problems.append(f"{role}: {len(tags)} tags, the cap is {MAX_HASHTAGS}")
    return {"handle": brand.get("handle", ""), "name": name, "bio": bio,
            "problems": problems}
