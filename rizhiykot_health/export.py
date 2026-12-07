"""Read a chat export from Telegram Desktop.

Why this exists. Getting an `api_id` from my.telegram.org fails often and for
reasons Telegram never explains: it refuses outright when a VPN is on, when the
IP does not match the phone number's country, or when the account is new. None
of that is a reason for the project to be blocked, because every Telegram
Desktop installation can already export a chat:

    right-click the chat -> Export chat history
    -> format: JSON, media: on

The export is a folder with `result.json`, `photos/`, `video_files/` and so on.
This module turns it into the same `content/inbox/<id>/` layout the rest of the
pipeline reads, so nothing downstream knows the difference.

The one trap worth naming: in `result.json` the `text` field is a **list**, not
a string, whenever the post has any formatting. It looks like

    "text": [{"type": "bold", "text": "Пять привычек"}, "\\n", "1. Телефон утром"]

and a reader that assumes a string gets the first character of a dict, or the
string "text". That is the bug this file exists to not have.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path


class ExportError(RuntimeError):
    """The export folder is not the shape Telegram writes."""


@dataclass
class Exported:
    message_id: int
    text: str
    video: Path | None
    photos: list[Path]


def _flatten(text) -> str:
    """Telegram's `text` field, which is a string or a list of parts."""
    if isinstance(text, str):
        return text
    if isinstance(text, list):
        parts = []
        for item in text:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return ""


def read_result(path: Path) -> list[Exported]:
    if not path.exists():
        raise ExportError(f"{path} does not exist; point --export at the folder "
                          f"Telegram Desktop wrote (it contains result.json)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ExportError(f"{path.name} is not valid JSON: {exc}") from None

    if "messages" not in data:
        raise ExportError("result.json has no 'messages' - was the export "
                          "made in the 'Machine-readable JSON' format?")
    base = path.parent
    out: list[Exported] = []
    for message in data["messages"]:
        if message.get("type") != "message":
            continue
        text = _flatten(message.get("text", "")).strip()
        video = None
        photos: list[Path] = []
        file_name = message.get("file") or ""
        if message.get("media_type") in ("video_file", "video_message") and file_name:
            candidate = base / file_name
            if candidate.exists():
                video = candidate
        if message.get("photo") and file_name:
            candidate = base / file_name
            if candidate.exists():
                photos.append(candidate)
        if not text and video is None and not photos:
            continue
        out.append(Exported(message_id=int(message.get("id", 0)), text=text,
                            video=video, photos=photos))
    return out


def import_folder(export_dir: Path, inbox: Path, dry_run: bool = False) -> dict:
    """Copy an export into the inbox layout the pipeline already understands.

    Returns a small report instead of printing: the CLI decides what to show,
    and a test can assert on the numbers.
    """
    items = read_result(export_dir / "result.json")
    report = {"posts": 0, "videos": 0, "texts": 0, "photos": 0, "skipped": 0,
              "bytes": 0}

    for item in items:
        folder = inbox / str(item.message_id)
        if folder.exists() and (folder / "raw.mp4").exists():
            report["skipped"] += 1
            continue
        if dry_run:
            report["posts"] += 1
            report["videos"] += 1 if item.video else 0
            report["texts"] += 1 if item.text else 0
            continue
        folder.mkdir(parents=True, exist_ok=True)
        if item.text:
            (folder / "text.txt").write_text(item.text, encoding="utf-8")
            report["texts"] += 1
        if item.video is not None:
            target = folder / "raw.mp4"
            shutil.copy2(item.video, target)
            report["videos"] += 1
            report["bytes"] += target.stat().st_size
        for index, photo in enumerate(item.photos, start=1):
            shutil.copy2(photo, folder / f"photo-{index}{photo.suffix}")
            report["photos"] += 1
        report["posts"] += 1
    return report
