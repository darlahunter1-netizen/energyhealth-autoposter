"""One translation per process, so the model's memory never meets the transcriber's.

The two heavy models in this project - Whisper for the audio, Marian for the
translation - each want several hundred megabytes, and a small runner cannot
hold both. Keeping them in one process is what killed the build of an
84-second testimonial. This worker loads Marian, translates a batch, and
exits: the memory goes back to the system before ffmpeg needs it.

It reads JSON lines on stdin and writes JSON lines on stdout, one answer per
request, so a caller can stream a whole post through it.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    from rizhiykot_health import translate

    raw = sys.stdin.buffer.read().decode("utf-8", "replace") if sys.stdin else ""
    answers = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            text = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            answers.append(translate.translate(text, cache=None))
        except Exception as exc:  # noqa: BLE001 - the caller decides what to do
            answers.append({"error": str(exc)})
    json.dump(answers, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
