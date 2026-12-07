"""Poll the bot for new channel messages and save them into the inbox.

Run this right after the bot is added, or after posting: the Bot API keeps
updates for 24 hours, so whatever happens inside that window is not lost.

    python -m tools.fetch_updates --token ... --channel @abouthealthvlg
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rizhiykot_health import telegram  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--token", default=os.getenv("TELEGRAM_BOT_TOKEN", ""))
    ap.add_argument("--channel", default=os.getenv("TELEGRAM_CHANNEL", "@abouthealthvlg"))
    ap.add_argument("--out", default=str(ROOT / "content" / "inbox"))
    ap.add_argument("--limit", type=int, default=100)
    args = ap.parse_args()

    if not args.token:
        print("no bot token: pass --token or set TELEGRAM_BOT_TOKEN")
        return 2

    out = Path(args.out)
    updates = telegram._call(args.token, "getUpdates",
                             {"limit": args.limit,
                              "allowed_updates": ["message", "channel_post"]})
    count = 0
    for update in updates:
        post = telegram.parse_update(update, args.channel)
        if post is None:
            continue
        folder = out / str(post.message_id)
        folder.mkdir(parents=True, exist_ok=True)
        if post.text:
            (folder / "text.txt").write_text(post.text, encoding="utf-8")
            print(f"  {post.message_id}: text, {len(post.text)} chars, topic {post.thread_id}")
        if post.video:
            try:
                telegram.download_file(args.token, post.video, folder / "raw.mp4")
                print(f"  {post.message_id}: video {post.duration:.0f}s saved")
            except telegram.TelegramError as exc:
                print(f"  {post.message_id}: {exc}")
        count += 1
    print(f"\n{count} post(s) imported into {out}")
    return 0 if count else 1


if __name__ == "__main__":
    raise SystemExit(main())
