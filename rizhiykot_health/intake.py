"""Taking new posts out of the channel without anyone touching anything.

The setup is already the good one: the bot is an **administrator** of the source
group. Telegram delivers every new message to an administrator bot regardless of
privacy mode - privacy mode only limits a bot that is a plain member. So there
is nothing to switch on, no `/setprivacy`, no re-adding, and no `api_id`.

What this module adds is the part that a naive poll loop gets wrong.

**Updates live for 24 hours.** A daily cron that only runs at 08:30 would miss
everything posted at 10:00. So the poller runs often and cheaply, and every post
it sees is written into `.health-state.json`, which is the one file the repo
carries between runs.

**Media is not downloaded into the repo.** A testimonial clip is 10-40 MB; a
year of them would bloat the repo past usefulness. What is stored instead is the
`file_id`, which Telegram keeps valid, and the video is fetched again by
whichever run actually builds the post. Text posts are stored verbatim in the
state file, because text has no `file_id` and cannot be re-fetched.

**The offset is confirmed before the download starts.** Telegram redelivers
anything not acknowledged, up to 100 updates at a time. Acknowledging first and
downloading second - with the `file_id` already safely on disk - means a run that
dies halfway through a slow video neither redelivers the post nor loses it.

The result is a queue that behaves like a queue: every source message is either
in `.health-state.json` or marked used, never in both, and a rerun after a crash
is the ordinary case rather than the exceptional one.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import planner, telegram
from .config import Config

SEEN_CAP = 5000


class IntakeError(RuntimeError):
    """The channel could not be polled, and the reason is worth printing."""


@dataclass
class Report:
    """What one intake run did, in numbers a log can be read off."""

    new_posts: int = 0
    downloaded: int = 0
    texts: int = 0
    rounds: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"{self.new_posts} new post(s)",
                 f"{self.downloaded} video(s) downloaded",
                 f"{self.texts} text(s) stored"]
        if self.skipped:
            parts.append(f"{len(self.skipped)} skipped")
        if self.errors:
            parts.append(f"{len(self.errors)} error(s)")
        return ", ".join(parts)


def tg_state(state: dict) -> dict:
    """The Telegram half of the state file, created on first use."""
    tg = state.setdefault("tg", {})
    tg.setdefault("offset", 0)
    tg.setdefault("pending", [])
    tg.setdefault("seen", [])
    return tg


def is_known(state: dict, message_id: int) -> bool:
    """True if this source is already queued, already used, or already seen."""
    if message_id in (state.get("used") or []):
        return True
    tg = tg_state(state)
    if message_id in tg["seen"]:
        return True
    return any(item.get("message_id") == message_id for item in tg["pending"])


def queue_post(state: dict, post: telegram.Post) -> bool:
    """Put one post into the durable queue. False if it was already there.

    A pending entry is the unit of "material we have and must not lose". It is
    removed only by `mark_used`, after a post built from it has been published,
    which is what keeps a crash from silently dropping a testimonial.
    """
    if is_known(state, post.message_id):
        return False
    tg = tg_state(state)
    item = {"message_id": post.message_id, "date": post.date,
            "text": post.text, "file_id": post.video,
            "duration": post.duration, "thread_id": post.thread_id,
            "attempts": 0, "last_error": ""}
    tg["pending"].append(item)
    tg["seen"] = (tg["seen"] + [post.message_id])[-SEEN_CAP:]
    return True


def queue_from_inbox(config: Config, state: dict) -> int:
    """Material already on disk joins the same queue.

    An export, a manual drop, a folder copied in by hand - all of it is
    `content/inbox/<id>/`, and all of it has to be planned and marked used
    exactly like a post that arrived from the bot. Without this the two routes
    would keep two separate memories and re-publish each other's material.
    """
    inbox = config.paths()["inbox"]
    if not inbox.exists():
        return 0
    added = 0
    for folder in sorted(inbox.iterdir()):
        if not folder.is_dir() or not folder.name.isdigit():
            continue
        message_id = int(folder.name)
        if is_known(state, message_id):
            continue
        text_path = folder / "text.txt"
        video = folder / "raw.mp4"
        if not text_path.exists() and not video.exists():
            continue
        tg_state(state)["pending"].append({
            "message_id": message_id, "date": "0",
            "text": text_path.read_text(encoding="utf-8") if text_path.exists() else "",
            "file_id": "",           # it is already on disk
            # Without this flag an exported testimonial is indistinguishable
            # from a text post: it has a caption and no file_id, so the planner
            # sent it to the carousel slot and the video was never rendered.
            "local_video": video.exists(),
            "duration": 0.0, "thread_id": 0, "attempts": 0, "last_error": "",
        })
        added += 1
    return added


def posts_from_state(state: dict) -> list[telegram.Post]:
    """The queue as Posts, which is what the planner understands."""
    posts = []
    for item in tg_state(state)["pending"]:
        posts.append(telegram.Post(
            message_id=int(item["message_id"]), date=str(item.get("date") or "0"),
            text=item.get("text") or "", video=item.get("file_id") or "",
            duration=float(item.get("duration") or 0),
            thread_id=int(item.get("thread_id") or 0),
            local_video=bool(item.get("local_video")),
            # An earlier run may already have learned that the file cannot be
            # served; the error text is the durable record of that.
            too_big=bool(item.get("too_big"))
            or "too big" in (item.get("last_error") or "").lower()
            or "20 MB" in (item.get("last_error") or "")))
    return posts


def inbox_dir(config: Config, message_id: int) -> Path:
    return config.paths()["inbox"] / str(message_id)


def drain(config: Config, state: dict, report: Report | None = None) -> Report:
    """Make sure every pending post exists on disk as inbox/<id>/.

    Idempotent by design: a video already sitting in the inbox is not fetched
    again, and a text is rewritten from the state file every time, which costs
    nothing and repairs a folder someone deleted by hand.
    """
    report = report or Report()
    token = config.telegram_token
    tg = tg_state(state)
    for item in list(tg["pending"]):
        message_id = int(item["message_id"])
        folder = inbox_dir(config, message_id)
        folder.mkdir(parents=True, exist_ok=True)

        text = item.get("text") or ""
        if text:
            target_text = folder / "text.txt"
            # counted once, not once per long-poll round: a text is rewritten
            # every round on purpose (it repairs a folder deleted by hand), and
            # the log should not read as if four texts arrived.
            fresh = not target_text.exists()
            target_text.write_text(text, encoding="utf-8")
            report.texts += 1 if fresh else 0

        file_id = item.get("file_id") or ""
        if not file_id:
            # Either a text post, or an imported clip that is already here.
            if item.get("local_video") and not (folder / "raw.mp4").exists():
                report.errors.append(
                    f"message {message_id}: the imported video is gone from the inbox")
            continue
        target = folder / "raw.mp4"
        if target.exists() and target.stat().st_size > 1000:
            continue        # already here; "downloaded" must mean downloaded
        if not token:
            report.errors.append(f"message {message_id}: no TELEGRAM_BOT_TOKEN to download with")
            continue
        try:
            telegram.download_file(token, file_id, target,
                                   size_hint=int(item.get("size") or 0))
            report.downloaded += 1
            item["last_error"] = ""
        except telegram.TelegramError as exc:
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["last_error"] = str(exc)
            message = str(exc)
            if "20 MB" in message or "too big" in message.lower():
                # The Bot API will never serve this file, so there is no point
                # downloading it again on every run. The post itself is not
                # lost: it keeps its words, is marked as video-blocked, and the
                # planner publishes it as a carousel instead.
                item["too_big"] = True
                report.skipped.append(
                    f"message {message_id}: video is too large for the Bot API; "
                    f"publishing its text instead")
            else:
                report.errors.append(f"message {message_id}: {message}")
    return report


def poll(config: Config, state: dict, *, rounds: int = 1,
         timeout: int = 25, save=None) -> Report:
    """Long-poll the bot, queue what arrives, download it.

    `rounds` is how many long-poll cycles to run. One cycle waits up to
    `timeout` seconds for a single update, so `rounds=12, timeout=25` covers
    about five minutes of a scheduled job without burning CPU between updates.

    `save(state)` is called after every round, and it is not optional in
    practice: it is what makes a killed run resumable instead of replayed.
    Telegram's own retention is 24 hours, so the state file - not the process -
    is the thing that has to be durable.
    """
    if not config.telegram_token:
        raise IntakeError("no TELEGRAM_BOT_TOKEN: nothing to poll with")
    report = Report()
    tg = tg_state(state)

    for _ in range(max(1, rounds)):
        try:
            updates = telegram._call(
                config.telegram_token, "getUpdates",
                {"offset": tg["offset"], "timeout": timeout,
                 "limit": 100, "allowed_updates": ["message", "channel_post"]},
                timeout=timeout + 20)
        except telegram.TelegramError as exc:
            report.errors.append(f"getUpdates: {exc}")
            break
        report.rounds += 1
        if not updates:
            continue

        # Acknowledge first: the next getUpdates must not hand these back.
        for update in updates:
            update_id = int(update.get("update_id") or 0)
            if update_id >= tg["offset"]:
                tg["offset"] = update_id + 1
            post = telegram.parse_update(update, config.telegram_channel)
            if post and queue_post(state, post):
                report.new_posts += 1
        if save:
            save(state)
        drain(config, state, report)
        if save:
            save(state)
    return report


def watch(config: Config, state: dict, *, minutes: float = 5.0, timeout: int = 25,
          save=None) -> Report:
    """Poll for a wall-clock budget, so a scheduled job's length is predictable."""
    deadline = time.monotonic() + max(0.0, minutes) * 60
    report = Report()
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        part = poll(config, state, rounds=1,
                    timeout=min(timeout, max(1, int(remaining))), save=save)
        report = _merge(report, part)
        if part.errors:
            break
    return report


def _merge(total: Report, part: Report) -> Report:
    total.new_posts += part.new_posts
    total.downloaded += part.downloaded
    total.texts += part.texts
    total.rounds += part.rounds
    total.skipped.extend(part.skipped)
    total.errors.extend(part.errors)
    return total


def mark_used(state: dict, message_ids: list[int]) -> dict:
    """Source ids that became a published post leave the queue for good.

    Called after the media exists, never before: a render that throws halfway
    must leave the material in the queue so the next run tries again.
    """
    tg = tg_state(state)
    done = set(int(i) for i in message_ids)
    tg["pending"] = [item for item in tg["pending"]
                     if int(item.get("message_id") or 0) not in done]
    state["used"] = sorted(set(state.get("used") or []) | done)
    return state


def diagnose(config: Config, state: dict) -> list[str]:
    """The facts that decide whether posts will arrive, printed one per line.

    Written because "the bot should work" is not a diagnosis. Every line here
    is read from the API, not assumed.
    """
    lines: list[str] = []
    token = config.telegram_token
    if not token:
        return ["TELEGRAM_BOT_TOKEN is not set - nothing can be polled"]
    try:
        me = telegram._call(token, "getMe")
        lines.append(f"bot: @{me.get('username')} ({me.get('first_name')})")
        lines.append(
            "privacy mode: "
            + ("ON - irrelevant here, an administrator bot receives every post"
               if not me.get("can_read_all_group_messages") else "OFF"))
    except telegram.TelegramError as exc:
        return [f"getMe failed: {exc}"]

    try:
        chat = telegram._call(token, "getChat", {"chat_id": config.telegram_channel})
        lines.append(f"source: {chat.get('title') or chat.get('username')} "
                     f"(id {chat.get('id')}, {chat.get('type')}"
                     + (", forum" if chat.get("is_forum") else "") + ")")
    except telegram.TelegramError as exc:
        return lines + [f"getChat failed: {exc} - is the bot still in the channel?"]

    try:
        me_id = int(me_id_from(token))
        member = telegram._call(token, "getChatMember",
                                {"chat_id": config.telegram_channel, "user_id": me_id})
        status = member.get("status")
        lines.append(f"bot status in source: {status}")
        if status not in ("administrator", "creator"):
            lines += ["", "VERDICT: the bot is not an administrator. Telegram will only "
                          "deliver commands and replies to it. Promote it under "
                          "Administrators, or disable privacy mode in @BotFather and "
                          "re-add the bot."]
            return lines
    except telegram.TelegramError as exc:
        lines.append(f"getChatMember failed: {exc}")

    tg = tg_state(state)
    lines.append(f"next update expected from: {tg['offset'] or 'the beginning'}")
    lines.append(f"queued and not yet published: {len(tg['pending'])}")
    lines.append(f"already used: {len(state.get('used') or [])}")
    lines += ["", "VERDICT: every new post in the source will be picked up "
                  "automatically. Old posts are not reachable this way - use "
                  "the Telegram Desktop export for those."]
    if not tg["seen"] and not state.get("used"):
        lines += ["", "NOTE: nothing has been received yet. That is expected on a "
                      "fresh install - posts published before the bot became an "
                      "administrator are not redelivered, and a poll only "
                      "returns what arrives while it is waiting.",
                  "To prove the chain end to end, publish one test post in the "
                  "channel right after starting `watch`."]
    return lines


def me_id_from(token: str) -> str:
    """The bot's numeric id, which `getChatMember` needs and getMe returns last."""
    return token.split(":", 1)[0]
