"""Testimonials that live in a shared Google Drive folder.

The channel is a private group, and Telegram hands a bot nothing that was
posted before it joined. The owner's own archive of testimonial videos sits in
a Drive folder instead, so that is a second source of material: the same
folder, the same files, and the same queue every other source feeds.

A folder shared "anyone with the link can view" needs no credentials at all -
`embeddedfolderview` lists the file ids and `drive.usercontent` serves the
bytes - which matters here because the runner has no Google account. Files
that are not public are skipped with a reason rather than failing the run: one
private file in a folder must not stop a day's post.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

LIST_URL = "https://drive.google.com/embeddedfolderview?id={folder}#list"
FILE_URL = "https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
ENTRY = re.compile(r'id="entry-([A-Za-z0-9_-]{20,})"')

# A testimonial longer than this is a workshop recording, not a post; shorter
# than the first, it is a fragment with no story in it. The range is generous
# on purpose - the clip is trimmed later, not rejected here.
MIN_BYTES = 200_000
MAX_BYTES = 120_000_000


class DriveError(Exception):
    """The folder could not be read at all."""


@dataclass
class DriveFile:
    file_id: str
    name: str = ""


def folder_id(value: str) -> str:
    """Accept a folder URL or a bare id and return the id.

    The owner pastes a link; the config holds an id. Both must work, because
    the same value is written by hand in one place and by an install script in
    the other.
    """
    value = (value or "").strip()
    if not value:
        return ""
    match = re.search(r"/folders/([A-Za-z0-9_-]{10,})", value)
    if match:
        return match.group(1)
    match = re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", value)
    if match:
        return match.group(1)
    return value


def list_files(folder: str, timeout: int = 30) -> list[DriveFile]:
    """Every file id in a folder shared by link, in Google's own order."""
    folder = folder_id(folder)
    if not folder:
        return []
    url = LIST_URL.format(folder=urllib.parse.quote(folder))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            page = response.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise DriveError(f"cannot read the Drive folder {folder}: {exc}") from exc
    ids = list(dict.fromkeys(ENTRY.findall(page)))
    if not ids:
        # An empty page is indistinguishable from a folder that is no longer
        # shared, and those mean opposite things, so the caller is told.
        raise DriveError(
            f"the Drive folder {folder} lists no files; it may no longer be "
            "shared with anyone who has the link")
    return [DriveFile(file_id=file_id) for file_id in ids]


def download(file_id: str, out: Path, timeout: int = 300) -> Path:
    """Fetch one file. Its real size decides whether it is usable."""
    out.parent.mkdir(parents=True, exist_ok=True)
    url = FILE_URL.format(file_id=urllib.parse.quote(file_id))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read()
    out.write_bytes(data)
    return out


def id_for(file_id: str) -> int:
    """A stable queue number for a Drive file.

    Every other source identifies material by a Telegram message id; the queue,
    the planner and the `used` list are all keyed by that number. A Drive id is
    a string, so it is hashed into the same space. The range is high enough
    that a real message id cannot collide with it, and the hash is stable
    across runs, which is what stops the same clip being published twice.
    """
    import hashlib

    digest = hashlib.sha1(file_id.encode("utf-8")).hexdigest()
    return 6_000_000_000 + int(digest[:9], 16)


def file_id_for(message_id: int, folder: str) -> str:
    """The Drive file whose stable queue number is `message_id`.

    `id_for` maps an id to a number; building with a plan needs the reverse,
    because the plan remembers the number and the bytes are in Drive. Listing
    the folder is enough: the hash is cheap and the folder holds thirteen files.
    """
    folder = folder_id(folder)
    if not folder:
        return ""
    for item in list_files(folder):
        if id_for(item.file_id) == message_id:
            return item.file_id
    return ""


# What a testimonial sounds like, in the words these clips actually use. The
# folder holds 13 files and they are not all testimonials: drive-08 is a
# motivational monologue about psychology with no client in it, and it was
# picked for a day of Stories simply because Google listed it first. A clip is
# chosen by what is said in it, not by its position in the folder.
_TESTIMONIAL_WORDS = (
    "массаж", "массажист", "отзыв", "понравилось", "рекомендую", "благодарю",
    "спасибо", "ощущен", "тело", "мышц", "расслаб", "клиент", "пришл",
    "приходила", "пришел", "сеанс", "работа", "настя", "катерина", "марина",
    "наталья", "дмитрий", "владимир", "надежда", "девочк", "женщин",
)
# Words that mark a clip as something other than a testimonial: a lecture, a
# quote board, a motivational monologue.
_NOT_A_TESTIMONIAL = (
    "психология", "ты – это", "ты - это", "твои мысли", "привычка", "эмоции",
    "мотивация", "цитата", "лайфхак", "совет дня",
)


def testimonial_score(text: str) -> int:
    """How much this transcript reads like a client talking about a massage.

    Positive evidence is a client vocabulary ("I liked it", "I recommend",
    "thank you"); negative evidence is a lecture ("psychology in 30 seconds",
    "your thoughts are you"). The score is deliberately simple: it exists to
    tell a testimonial from a monologue, not to rank two good testimonials.
    """
    lowered = (text or "").lower()
    if not lowered.strip():
        return 0
    if any(phrase in lowered for phrase in _NOT_A_TESTIMONIAL):
        return -10
    hits = sum(1 for word in _TESTIMONIAL_WORDS if word in lowered)
    # A first-person account is the thing itself: "мне понравилось" is a client
    # speaking, and a clip without one is commentary about massage.
    return hits + (2 if ("мне " in lowered or " я " in lowered) else 0)


def sync(config, state: dict, limit: int = 1) -> dict:
    """Bring the Drive folder into the queue. Returns a small report.

    Idempotent: a clip already downloaded or already used is skipped, so the
    tick can call this every five minutes without fetching anything twice.

    `limit` is deliberately small. The folder is the archive and Drive is where
    the bytes live; a day's post needs exactly one testimonial, so downloading
    the whole folder on every run would put a couple of hundred megabytes
    through the runner to render twenty seconds of video. One clip per run,
    taken as the day needs it.
    """
    from . import intake

    report = {"listed": 0, "taken": 0, "skipped": 0, "errors": []}
    folder = folder_id(getattr(config, "drive_folder", "") or "")
    if not folder:
        return report
    try:
        files = list_files(folder)
    except DriveError as exc:
        report["errors"].append(str(exc))
        return report
    report["listed"] = len(files)

    for item in files:
        if report["taken"] >= limit:
            break
        message_id = id_for(item.file_id)
        if intake.is_known(state, message_id):
            report["skipped"] += 1
            continue
        folder_path = intake.inbox_dir(config, message_id)
        video = folder_path / "raw.mp4"
        if video.exists() and video.stat().st_size >= MIN_BYTES:
            intake.queue_from_inbox(config, state)
            report["taken"] += 1
            continue
        try:
            download(item.file_id, video)
        except (urllib.error.URLError, TimeoutError) as exc:
            report["errors"].append(f"{item.file_id}: {exc}")
            continue
        size = video.stat().st_size if video.exists() else 0
        if MIN_BYTES <= size <= MAX_BYTES and not _looks_like_a_testimonial(video):
            # The owner's archive is not a curated set: a monologue about
            # psychology sits next to the client videos. Publishing that on a
            # day of Stories is worse than publishing nothing, so it is
            # dropped here and marked used, or every run would pull it again.
            video.unlink(missing_ok=True)
            state.setdefault("used", []).append(message_id)
            report["skipped"] += 1
            print(f"  drive: {item.file_id[:12]} is not a testimonial, skipped")
            continue
        if not MIN_BYTES <= size <= MAX_BYTES:
            # Not a testimonial: a still image, a document, a truncated file.
            video.unlink(missing_ok=True)
            report["skipped"] += 1
            continue
        report["taken"] += 1

    if report["taken"]:
        intake.queue_from_inbox(config, state)
    return report


def summary(report: dict) -> str:
    if not report.get("listed"):
        return "drive: nothing to look at"
    line = (f"drive: {report['listed']} file(s) in the folder, "
            f"{report['taken']} taken, {report['skipped']} already had")
    if report["errors"]:
        line += f"; {len(report['errors'])} problem(s): " + "; ".join(report["errors"][:2])
    return line


# ── topics: the carousels the channel does not supply ─────────────────────
#
# The channel is a testimonial channel: it posts video and the occasional
# text, and weeks pass with no text at all. A day needs both posts, so with no
# text the carousel slot stayed empty - the account went quiet at 19:00 for no
# reason a reader could see. The topics file is the answer: written once, in
# the owner's own words, and used only when the channel has nothing.

TOPICS_FILE = "content/topics.json"


def topics(path: Path) -> list[dict]:
    """Every topic in the file, in the order it should be published."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return [item for item in (data.get("topics") or []) if item.get("title")]


def topic_text(topic: dict) -> str:
    """A topic as the text post the carousel builder already understands.

    The carousel is built from a *numbered list*, because that is the shape a
    real channel post has and the shape `split_text_post` turns into one slide
    per item. Writing the topic in that shape here means one code path builds
    both the owner's themes and the channel's own posts.
    """
    lines = [topic["title"], ""]
    for index, slide in enumerate(topic.get("slides") or [], start=1):
        title = slide.get("title", "")
        detail = " ".join(slide.get("lines") or [])
        lines.append(f"{index}. {title}: {detail}" if detail else f"{index}. {title}")
    closing = topic.get("closing") or ""
    if closing:
        lines += ["", closing]
    return "\n".join(lines)


def take_topic(path: Path, state: dict) -> dict | None:
    """The next unused topic, oldest first, wrapping only when all are used.

    Rotation matters more than novelty: a reader should not get three sleep
    posts in a row, and the file is written in that rotation on purpose. The
    used list is capped so the file cycles instead of running dry - a topic
    from two months ago is new to almost everyone who follows the account.
    """
    items = topics(path)
    if not items:
        return None
    used = list(state.get("topics_used") or [])
    fresh = [item for item in items if item.get("id") not in used]
    if not fresh:
        # Everything has been used: start the rotation again rather than leave
        # the evening without a post.
        state["topics_used"] = []
        fresh = items
    return fresh[0]


def mark_topic(state: dict, topic: dict, total: int) -> None:
    """Remember the topic was published, keeping the list at one full cycle."""
    used = list(state.get("topics_used") or [])
    if topic.get("id") and topic["id"] not in used:
        used.append(topic["id"])
    # Kept at one cycle: the next time every topic is spent, the oldest falls
    # off and the rotation starts over instead of growing forever.
    state["topics_used"] = used[-max(1, total):]


def _looks_like_a_testimonial(video: Path) -> bool:
    """Is the speech in this clip a client talking about a massage?

    Runs the cheap ASR model on one clip, which is a few seconds of work, and
    says yes when the transcript reads like a testimonial. A failure to hear
    anything is *not* evidence either way: an unreadable clip is left for the
    real pipeline, which has a model big enough to try properly.
    """
    from . import speech

    try:
        heard = speech.transcribe(video, "base")
    except Exception:                      # noqa: BLE001 - never block a day
        return True
    text = " ".join(segment.ru for segment in heard)
    if not text.strip():
        return True
    return testimonial_score(text) >= 0
