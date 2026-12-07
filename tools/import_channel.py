"""Import the channel's history once, through a user session.

The Bot API cannot scroll back, so the first import - the two hundred posts that
already exist - has to come through MTProto. This script does that once and
writes the same `content/inbox/<id>/` layout the daily flow uses, so nothing
downstream knows or cares where the material came from.

It needs Telethon and an interactive login:

    pip install telethon
    python -m tools.import_channel --mtproto --limit 200
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def run(channel: str, limit: int, out: Path, api_id: int, api_hash: str,
              session: str) -> int:
    from telethon import TelegramClient

    os.makedirs(session, exist_ok=True)
    client = TelegramClient(session, api_id, api_hash)
    await client.start()
    saved = 0
    async for message in client.iter_messages(channel, limit=limit):
        folder = out / str(message.id)
        folder.mkdir(parents=True, exist_ok=True)
        if message.message:
            (folder / "text.txt").write_text("", encoding="utf-8")
            (folder / "text.txt").write_text(message.message, encoding="utf-8")
        if message.video or message.video_note:
            target = folder / "raw.mp4"
            if not target.exists():
                await message.download_media(file=str(target))
            saved += 1
            print(f"  {message.id}: video -> {target.stat().st_size / 1e6:.1f} MB")
        elif message.message:
            print(f"  {message.id}: text, {len(message.message)} chars")
    await client.disconnect()
    return saved


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", default=os.getenv("TELEGRAM_CHANNEL", "@abouthealthvlg"))
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--out", default=str(ROOT / "content" / "inbox"))
    parser.add_argument("--mtproto", action="store_true")
    parser.add_argument("--session", default=str(ROOT / ".telethon"))
    args = parser.parse_args()

    api_id = os.getenv("TELEGRAM_API_ID", "")
    api_hash = os.getenv("TELEGRAM_API_HASH", "")
    if not args.mtproto:
        print("the Bot API cannot read history; pass --mtproto")
        return 2
    if not api_id or not api_hash:
        print("set TELEGRAM_API_ID and TELEGRAM_API_HASH (my.telegram.org)")
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    videos = asyncio.run(run(args.channel, args.limit, out,
                             int(api_id), api_hash, args.session))
    print(f"\n{videos} video(s) imported into {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
