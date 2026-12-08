"""The Buffer half: carousels, Reels and Stories for the English account.

Nothing here is new API surface - Buffer's shape is the same one the first
project used, down to the detail that Instagram has no `carousel` post type: a
carousel is a plain `post` carrying an ordered list of images.

The one thing that *is* specific to this project is Stories. A Story is
`metadata.instagram.type = "story"`, it takes exactly one image or video, and it
does not go to the feed. That is the format that keeps the account alive between
the bigger Reels: a quote, a poll, a 15-second cut of yesterday's testimonial.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import brand as brand_file
from . import buffer as buffer_cli
from .config import Config

STORY = "story"
REEL = "reel"
CAROUSEL = "carousel"

ROLES = {STORY, REEL, CAROUSEL}


class PostError(RuntimeError):
    """A payload that Buffer would reject, caught before it is sent."""


def instagram_type(role: str) -> str:
    """Buffer's vocabulary for what we call a role.

    `carousel` does not exist there. Buffer answers
    "Instagram does not support the 'carousel' post type. Valid types are
    post, story, or reel." - so a carousel is a `post` with several images.
    """
    if role == REEL:
        return "reel"
    if role == STORY:
        return "story"
    if role == CAROUSEL:
        return "post"
    raise PostError(f"unknown role {role!r}; expected one of {sorted(ROLES)}")


def build_payload(channel_id: str, text: str, due_at: str, role: str,
                  assets: list[dict], share_to_feed: bool = True) -> dict:
    """Assemble and check a create payload.

    The asset rules are the ones Instagram itself enforces, so a mistake here is
    a mistake we can catch offline instead of at the API.
    """
    kinds = [next(iter(a)) for a in assets]
    if role == REEL:
        if kinds != ["video"]:
            raise PostError(f"a reel needs exactly one video, got {kinds}")
    elif role == STORY:
        if len(kinds) != 1 or kinds[0] not in ("image", "video"):
            raise PostError(f"a story needs exactly one image or video, got {kinds}")
    elif role == CAROUSEL:
        if not 2 <= len(kinds) <= 10:
            raise PostError(f"Instagram allows 2-10 carousel slides, got {len(kinds)}")
        if set(kinds) != {"image"}:
            raise PostError(f"a carousel holds only images, got {set(kinds)}")

    payload = {
        "channelId": channel_id,
        "text": text,
        "dueAt": due_at,
        "mode": "customScheduled",
        "schedulingType": "automatic",
        "assets": assets,
        "metadata": {
            "instagram": {
                "type": instagram_type(role),
                "shouldShareToFeed": bool(share_to_feed) or role != STORY,
            }
        },
    }
    validate(payload)
    return payload


def validate(payload: dict) -> None:
    if not payload.get("channelId"):
        raise PostError("payload has no channelId; refusing to guess a channel")
    if not str(payload.get("dueAt", "")).endswith("Z"):
        raise PostError("dueAt must be an ISO-8601 UTC timestamp ending in Z")
    instagram = (payload.get("metadata") or {}).get("instagram") or {}
    if instagram.get("type") not in ("reel", "post", "story"):
        raise PostError("metadata.instagram.type must be reel, post or story")
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict) or len(asset) != 1:
            raise PostError("each asset is one object with exactly one media key")
        kind, body = next(iter(asset.items()))
        if kind not in ("image", "video"):
            raise PostError(f"unknown asset kind {kind!r}")
        url = (body or {}).get("url") or ""
        if not url.startswith("https://"):
            raise PostError(f"asset urls must be https, got {url[:40]!r}")


def image(url: str, alt: str = "") -> dict:
    """One image asset, with alt text when we have it.

    Buffer passes `metadata.altText` to Instagram, which accepts it on a single
    image and on each carousel slide - and not on Reels or Stories, where Meta's
    API has no field for it. Sending it there is silently pointless, so it is
    only attached where it lands.
    """
    body: dict = {"url": url}
    if alt:
        body["metadata"] = {"altText": alt[:brand_file.MAX_ALT]}
    return {"image": body}


def video(url: str, thumbnail: str = "") -> dict:
    body = {"url": url}
    if thumbnail:
        body["thumbnailUrl"] = thumbnail
    return {"video": body}


def caption(english: str, source_note: str = "", handle: str = "",
            hashtags: list[str] | None = None, hook: str = "") -> str:
    """The caption under a post.

    Two things are deliberate. The source is credited in one short line at the
    bottom, because these are other people's words translated, and an English
    audience that later finds the Russian channel should be able to see where it
    came from. And the hashtags are capped at five: Instagram treats a wall of
    tags as spam, and this account is new.
    """
    # The hook goes first, because the first 125 characters are what the feed
    # shows before "more" and what a search result carries. For a carousel the
    # title is already a keyword phrase and needs no hook.
    parts = [part for part in (hook.strip(), english.strip()) if part]
    if handle:
        parts.append(f"Follow {handle} for daily energy, sleep and movement.")
    if source_note:
        parts.append(source_note.strip())
    if hashtags:
        # five, not thirty: Instagram capped it in December 2025 and a sixth tag
        # makes the post fail, not merely do less.
        parts.append(" ".join(f"#{tag.lstrip('#')}" for tag in hashtags[:5]))
    return "\n\n".join(part for part in parts if part)


def schedule_iso(date: str, hhmm: str, tz_offset_hours: int = 7) -> str:
    """A local time in the channel's day becomes a UTC `dueAt`.

    Bangkok is UTC+7 and has no daylight saving, so the offset is a constant -
    but it is a parameter, not a hard-coded "+07:00", because the account might
    one day be run from somewhere else.
    """
    from datetime import datetime, timedelta, timezone

    local = datetime.strptime(f"{date} {hhmm}", "%Y-%m-%d %H:%M")
    utc = (local - timedelta(hours=tz_offset_hours)).replace(tzinfo=timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def write_plan(posts: list[dict], out: Path) -> Path:
    """Keep the outgoing queue on disk, so a failed run can be inspected."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"posts": posts}, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    return out


def next_free_day(due_at: str, slot_time: str, offset: float) -> str | None:
    """The slot, moved to the first day on which it is still in the future.

    A build that runs late - the first tick of a day at 23:47, or a recovery
    run the morning after - would otherwise hand Buffer a time that has passed.
    Buffer answers "Scheduled time must be in the future", the post never
    appears, and the material looks lost. Moving it to the next day keeps both
    the post and the hour the audience expects.

    `slot_time` is the wall-clock hour in the account's own time zone, exactly
    as the planner wrote it, so "19:00" stays 19:00 after the move.
    """
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=offset))
    due = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    if due > now + timedelta(minutes=1):
        return None
    hour, _, minute = slot_time.partition(":")
    day = datetime.now(tz).date()
    for _ in range(8):
        candidate = datetime(day.year, day.month, day.day, int(hour),
                             int(minute or 0), tzinfo=tz)
        if candidate.astimezone(timezone.utc) > now + timedelta(minutes=1):
            return (candidate.astimezone(timezone.utc)
                    .isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        day += timedelta(days=1)
    return None


# Buffer refuses the eleventh scheduled post per channel. It is a property of
# the plan, not a bug to retry: the account fills three slots a day, so a full
# plan is the normal state of a healthy channel three days out.
SCHEDULED_LIMIT = 10


def free_slots(config: Config) -> int:
    """How many scheduled posts Buffer will still take for our channel."""
    from . import buffer as buffer_cli

    try:
        posts = buffer_cli.list_posts_api(config.buffer_key, config.organization_id)
    except buffer_cli.BufferError as exc:
        # Cannot count: assume there is room. A refusal later is recoverable;
        # refusing to plan because a listing failed is not.
        print(f"  buffer: cannot count the plan ({exc})")
        return SCHEDULED_LIMIT
    scheduled = sum(1 for post in posts
                    if getattr(post, "channel_id", "") == config.channel_id
                    and getattr(post, "status", "") == "scheduled")
    return max(0, SCHEDULED_LIMIT - scheduled)


def roles_taken(config: Config, days: list[str]) -> dict[str, set[str]]:
    """Which roles Buffer already holds, per day, for our channel only.

    The planner used to know nothing about what was already scheduled: every
    tick rebuilt tomorrow from scratch, spent ten minutes rendering a Reel and
    two Stories, and had all three refused as duplicates. A twelve-minute
    clock against a twenty-minute build meant the account never got further
    than the one day it had already filled.

    Roles are recovered from the post's own due time: the slot an hour value
    belongs to is a property of the config, not of the post. A post whose hour
    matches no slot still counts as "something is published that day" for the
    carousel, which is the slot a fallback lands in.
    """
    from datetime import datetime, timedelta

    from . import buffer as buffer_cli

    wanted = set(days)
    found: dict[str, set[str]] = {day: set() for day in days}
    if not wanted:
        return found
    try:
        posts = buffer_cli.list_posts_api(config.buffer_key, config.organization_id)
    except buffer_cli.BufferError as exc:
        print(f"  buffer: cannot read what is scheduled ({exc})")
        return found
    slots = {config.reel_slot: "reel", config.carousel_slot: "carousel"}
    for slot_time in config.story_slots:
        slots[slot_time] = "story"
    for post in posts:
        if getattr(post, "channel_id", "") != config.channel_id:
            continue
        due = getattr(post, "due_at", "") or ""
        try:
            due_dt = datetime.fromisoformat(due.replace("Z", "+00:00"))
        except ValueError:
            continue
        local = due_dt + timedelta(hours=config.timezone_offset)
        day = local.strftime("%Y-%m-%d")
        if day not in wanted:
            continue
        found[day].add(slots.get(local.strftime("%H:%M"), "carousel"))
    return found


def send(config: Config, payload: dict, dry_run: bool = True,
         payload_path: Path | None = None) -> str:
    """Hand one payload to the Buffer CLI, or explain why it will not go.

    Order matters and is deliberate: the slot is checked against the channel's
    real queue *before* anything is created. A cron that runs twice, a manual
    dispatch during the scheduled run, a retry after a timeout - none of them
    may put the same post on Instagram twice.
    """
    validate(payload)
    role = (payload.get("metadata") or {}).get("instagram", {}).get("type", "?")
    if dry_run:
        return (f"dry-run: {role} at {payload['dueAt']} with "
                f"{len(payload.get('assets') or [])} asset(s)")

    config.require_publish()
    org_id = config.organization_id or buffer_cli.first_organization(config.buffer_key)
    channel_id = config.channel_id
    if not channel_id:
        channel = buffer_cli.resolve_channel(config.buffer_key, org_id, config.handle)
        channel_id = channel.id
    payload["channelId"] = channel_id

    from datetime import datetime, timedelta

    due_dt = datetime.fromisoformat(payload["dueAt"].replace("Z", "+00:00"))
    slot_time = (due_dt + timedelta(hours=config.timezone_offset)).strftime("%H:%M")
    moved = next_free_day(payload["dueAt"], slot_time, config.timezone_offset)
    if moved:
        print(f"  slot {payload['dueAt']} is in the past - moving it to {moved}")
        payload["dueAt"] = moved

    # The API listing is used rather than the CLI one because it reports
    # channelId for every post; without that field a post from another channel
    # looked like ours and blocked the slot. If the API call fails the CLI is
    # still tried, so a listing problem never stops a publish outright.
    try:
        scheduled = buffer_cli.list_posts_api(config.buffer_key, org_id)
    except buffer_cli.BufferError as exc:
        print(f"  buffer: API listing failed ({exc}); asking the CLI")
        scheduled = buffer_cli.list_posts(config.buffer_key, org_id, channel_id)
    if buffer_cli.slot_is_taken(scheduled, payload["dueAt"], channel_id):
        return f"skipped: {role} at {payload['dueAt']} is already in the queue"

    path = payload_path or (config.workdir / "content" / "payloads"
                            / f"{role}-{payload['dueAt'].replace(':', '')}.json")
    # Buffer's endpoint drops connections often enough to matter: a single
    # reset used to end the day with nothing published. Three tries with a
    # short pause between them, and the slot check above means a retry cannot
    # create the same post twice.
    code, out, err = 1, "", ""
    for attempt in range(3):
        code, out, err = buffer_cli.create_post(
            payload, path, dry_run=False,
            env={"BUFFER_API_KEY": config.buffer_key})
        if code == 0:
            break
        text = f"{err or out}".lower()
        if not any(mark in text for mark in ("reset", "timeout", "timed out",
                                             "connection", "temporarily")):
            break
        if attempt < 2:
            print(f"  buffer: attempt {attempt + 1} failed ({text.strip()[:60]}); retrying")
            time.sleep(5 * (attempt + 1))
    if code != 0:
        raise PostError(f"buffer posts create failed ({code}): "
                        f"{(err or out).strip()[:300]}")
    created = buffer_cli._parse_json(out) or {}
    post_id = (created.get("id") if isinstance(created, dict) else "") or "?"
    return f"created: {role} at {payload['dueAt']} (id {post_id})"


# The Buffer GraphQL result type is a union: `post` is only reachable through
# an inline fragment, and asking for it directly fails validation. That cost a
# manual repair of three live Stories, so the shape lives here now.
CREATE_POST_MUTATION = """mutation($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess { post { id dueAt status } }
    ... on InvalidInputError { message }
  }
}"""
