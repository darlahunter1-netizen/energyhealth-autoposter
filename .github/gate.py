"""Is there anything to do this tick? Prints one line, exits zero either way.

Runs before checkout, on a bare runner, so it reads the repository through the
API rather than off disk and imports nothing from the project. Three questions,
in the order that answers most cheaply:

* is a built day still waiting to be published (a queue file with content)?
* is there material the account has never used - in the channel, or in the
  owner's Drive folder of testimonials?
* anything else means this tick is a no-op, and a no-op must cost one call.

Printing "due: ..." means yes. Anything else means no.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import urllib.request

TIMEOUT = 20
STATE_PATH = "/contents/.health-state.json"
QUEUE_PATH = "/contents/content/queue.json"


def raw(path: str, token: str) -> str:
    url = "https://api.github.com/repos/" + os.environ.get("GITHUB_REPOSITORY", "") + path
    request = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github.raw",
        "User-Agent": "health-gate",
    })
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read().decode("utf-8", "replace")


def main() -> int:
    token = os.environ.get("HEALTH_TICK_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")

    # 1. A built day waiting for Buffer is the strongest reason to run.
    if token and repo:
        try:
            text = raw(QUEUE_PATH, token).strip()
            if text and text != "[]":
                print("due: a built day is waiting to be published")
                return 0
        except Exception:
            pass

    used: set[int] = set()
    pending = 0
    offset = 0
    if token and repo:
        try:
            state = json.loads(raw(STATE_PATH, token) or "{}")
            used = set(state.get("used") or [])
            tg = state.get("tg") or {}
            pending = len(tg.get("pending") or [])
            offset = int(tg.get("offset") or 0)
        except Exception:
            pass
    if pending:
        print(f"due: {pending} post(s) waiting to be built")
        return 0

    # 2. The owner's Drive folder: testimonials the bot never saw.
    folder = (os.environ.get("HEALTH_DRIVE_FOLDER") or "").strip()
    if folder:
        found = re.search(r"/folders/([A-Za-z0-9_-]{10,})", folder) or \
            re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", folder)
        folder_id = found.group(1) if found else folder
        url = "https://drive.google.com/embeddedfolderview?id=" + urllib.parse.quote(folder_id) + "#list"
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                page = response.read().decode("utf-8", "replace")
            ids = list(dict.fromkeys(re.findall(r'id="entry-([A-Za-z0-9_-]{20,})"', page)))
            fresh = [i for i in ids
                     if 6_000_000_000 + int(hashlib.sha1(i.encode()).hexdigest()[:9], 16) not in used]
            if fresh:
                print(f"due: {len(fresh)} file(s) waiting in the Drive folder")
                return 0
        except Exception as exc:
            print(f"drive: cannot list the folder ({exc})")

    # 3. The channel itself.
    token_tg = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("HEALTH_TELEGRAM_CHANNEL", "")
    if token_tg:
        url = ("https://api.telegram.org/bot" + token_tg + "/getUpdates?" + urllib.parse.urlencode(
            {"offset": offset, "timeout": 0, "limit": 1,
             "allowed_updates": json.dumps(["message", "channel_post"])}))
        try:
            with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
                updates = json.loads(response.read().decode()).get("result") or []
            if updates:
                print("due: the channel has a new post")
                return 0
        except Exception as exc:
            # Cannot ask: run the full path rather than miss a post.
            print(f"due: cannot ask the channel ({exc})")
            return 0

    print(f"not due: nothing new for {chat or 'the channel'}, nothing in the folder, nothing waiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
