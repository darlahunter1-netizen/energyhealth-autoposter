"""Prove the whole chain with one real post, instead of waiting for luck.

The team that owns the channel posts irregularly, so "why is nothing arriving"
is the normal question and a green workflow does not answer it. This script
waits on the channel for a bounded time and says exactly what it received.

    python -m tools.test_channel --minutes 10

Ask the channel owner to post one test message while it runs. Everything the
bot receives is printed and saved; if nothing arrives, the output says which of
the three possible reasons it is.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rizhiykot_health import intake, planner, telegram  # noqa: E402
from rizhiykot_health.config import Config  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=10.0)
    args = ap.parse_args()

    config = Config.from_env(None)
    if not config.telegram_token:
        print("TELEGRAM_BOT_TOKEN is not set", file=sys.stderr)
        return 2

    state_path = config.paths()["state"]
    state = planner.load_state(state_path)
    print(f"listening to {config.telegram_channel} for {args.minutes:.0f} minute(s)")
    print("ask the channel owner to post one message now\n")

    report = intake.watch(config, state, minutes=args.minutes, timeout=25,
                          save=lambda st: planner.save_state(state_path, st))
    planner.save_state(state_path, state)

    print(f"received: {report.new_posts} post(s), {report.downloaded} video(s)")
    for line in report.errors:
        print(f"  error: {line}")
    if report.new_posts:
        for item in intake.tg_state(state)["pending"]:
            kind = "video" if item.get("file_id") or item.get("local_video") else "text"
            print(f"  message {item['message_id']}: {kind}, "
                  f"{len(item.get('text') or '')} chars"
                  + (f", clip {item['duration']:.0f}s" if item.get("duration") else ""))
        print("\nthe chain works: this post is now queued for the next build")
        return 0

    print("\nnothing arrived. Three possible reasons, in order of likelihood:")
    print("  1. nobody posted while this was listening (most likely)")
    print("  2. the bot lost its administrator seat - run: health doctor")
    print("  3. a webhook is set on the bot, so getUpdates returns nothing - run:")
    print("     curl https://api.telegram.org/bot<TOKEN>/getWebhookInfo")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
