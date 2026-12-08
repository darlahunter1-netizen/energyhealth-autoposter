"""Reading the channel the content comes from.

Two ways to get the material, and they are not equivalent:

* **Bot API** - a bot added to the channel as an administrator receives new
  posts as updates. This is the only way to run unattended, and it is what the
  daily job uses. Its limits are real: a bot can only fetch *new* messages, it
  cannot scroll back through the channel's history, and files over 20 MB come
  down only via `getFile` after the update, capped at 20 MB for bots.
* **MTProto** - a user session (api_id + api_hash + a saved session) can read
  history and download any size. It needs a one-time interactive login, so it is
  used for the first import and for any video over 20 MB.

This module implements the boundary, not a guessing game: it asks the Bot API
first, and when a file is too large for it, the error says to use MTProto rather
than silently skipping the video.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, ConfigError

# The base URL is configurable for two real reasons: a test server, and a
# deployment that has to go through a proxy. It is not a place for secrets.
BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")
API = BASE + "/bot{token}/{method}"
FILE_BASE = BASE + "/file/bot{token}/{path}"
OUR_BOT_ID = 9027661934  # @publuckbot, the poster this project runs as
BOT_FILE_LIMIT = 20 * 1024 * 1024


class TelegramError(RuntimeError):
    """The channel could not be read, and the message says which way to fix it."""


@dataclass
class Post:
    message_id: int
    date: str
    text: str = ""
    video: str = ""          # file_id of the video attached to this post
    photos: list[str] = field(default_factory=list)
    duration: float = 0.0
    thread_id: int = 0        # set in a forum: which topic the post is in
    local_video: bool = False  # the clip is already in the inbox (an export, not a file_id)
    too_big: bool = False     # the Bot API refused this file for its size

    @property
    def blocked(self) -> bool:
        """A video the Bot API cannot hand over, so it can never be rendered.

        Telegram serves a bot files up to 20 MB. A longer testimonial arrives
        as a post whose `file_id` cannot be downloaded, and a plan built around
        it fails every slot of the day. The post still has its words, so it is
        planned as a carousel instead of being dropped.
        """
        return bool(self.video) and not self.local_video and self.too_big

    @property
    def kind(self) -> str:
        if self.video or self.local_video:
            return "video"
        if self.photos:
            return "photo"
        return "text"


def _call(token: str, method: str, params: dict | None = None,
          timeout: int = 60) -> dict:
    url = API.format(token=token, method=method)
    data = None
    if params:
        data = json.dumps(params).encode()
    request = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise TelegramError(f"{method}: HTTP {exc.code} {exc.read()[:200]!r}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TelegramError(f"{method}: {exc}") from None
    if not payload.get("ok"):
        raise TelegramError(f"{method}: {payload.get('description')}")
    return payload["result"]


def parse_update(update: dict, channel: str) -> Post | None:
    """One Bot API update becomes one Post, or None when it is not for us.

    Two shapes are accepted, because the source turned out to be both:

    * `channel_post` - a real channel.
    * `message` - a group. @abouthealthvlg is a supergroup with topics
      enabled (Telegram calls it a forum), so its posts arrive as ordinary
      messages, and each topic has a `message_thread_id`. The post is still a
      post; only the field name differs.

    An *edited* post is a different field again and is deliberately ignored:
    re-posting an edit is how an account ends up showing the same testimonial
    twice.
    """
    message = update.get("channel_post") or update.get("message")
    if not message:
        return None
    chat = message.get("chat") or {}
    username = chat.get("username") or ""
    if channel and username and username.lower() != channel.lstrip("@").lower():
        return None
    # A post published anonymously on behalf of the group carries the *group*
    # as its sender, and Telegram marks a group `is_bot: true`. Rejecting it
    # threw away every such post before it reached the queue, which is exactly
    # what @abouthealthvlg does. Our own bot is still skipped, and a different
    # chat already returned above, so the only bot left to skip is us.
    sender = message.get("from") or {}
    if sender.get("is_bot") and str(sender.get("id")) == str(OUR_BOT_ID):
        return None

    post = Post(message_id=message.get("message_id", 0),
                date=str(message.get("date", "")),
                thread_id=int(message.get("message_thread_id") or 0))
    if message.get("text"):
        post.text = message["text"]
    elif message.get("caption"):
        post.text = message["caption"]

    # a video can arrive as `video`, `video_note` (the round one) or as a
    # document that happens to be an mp4 - all three are things people post
    video = (message.get("video") or message.get("video_note")
             or (message.get("document")
                 if (message.get("document") or {}).get("mime_type", "").startswith("video/")
                 else None))
    if video:
        post.video = video.get("file_id", "")
        post.duration = float(video.get("duration") or 0)
    for item in (message.get("photo") or [])[-1:]:
        post.photos.append(item.get("file_id", ""))
    return post


def download_file(token: str, file_id: str, out: Path, size_hint: int = 0) -> Path:
    """Fetch one file, refusing the sizes the Bot API cannot serve."""
    if size_hint > BOT_FILE_LIMIT:
        raise TelegramError(
            f"file is {size_hint / 1e6:.1f} MB; the Bot API serves at most 20 MB. "
            "Import this one with the MTProto session instead "
            "(python -m tools.import_channel --mtproto).")
    try:
        info = _call(token, "getFile", {"file_id": file_id})
    except TelegramError as exc:
        if "too big" in str(exc).lower():
            raise TelegramError(
                f"file is more than the 20 MB the Bot API serves: {exc}") from exc
        raise
    path = info.get("file_path")
    if not path:
        raise TelegramError("getFile returned no file_path")
    url = FILE_BASE.format(token=token, path=path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=600) as response:
        out.write_bytes(response.read())
    if out.stat().st_size < 1000:
        raise TelegramError(f"{out.name} came down as {out.stat().st_size} bytes")
    return out


def set_webhook(token: str, url: str) -> dict:
    """Point the bot at a worker, so new posts arrive without polling."""
    return _call(token, "setWebhook", {"url": url})


def webhook_updates(payload: dict, channel: str) -> list[Post]:
    """Posts out of a webhook body (one update per call)."""
    post = parse_update(payload, channel)
    return [post] if post else []


def is_configured(config: Config) -> bool:
    return bool(config.telegram_api_id and config.telegram_api_hash)
