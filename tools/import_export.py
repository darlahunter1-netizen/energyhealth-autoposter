"""Import a Telegram Desktop export into the inbox.

    python -m tools.import_export --export "/path/to/chat export"

No credentials, no api_id, no bot: this reads the folder Telegram Desktop
writes when you choose Export chat history -> JSON.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rizhiykot_health import export  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--export", required=True, help="folder containing result.json")
    ap.add_argument("--inbox", default=str(ROOT / "content" / "inbox"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    report = export.import_folder(Path(args.export), Path(args.inbox),
                                  dry_run=args.dry_run)
    prefix = "would import" if args.dry_run else "imported"
    print(f"{prefix}: {report['posts']} posts, {report['videos']} video(s) "
          f"({report['bytes'] / 1e6:.1f} MB), {report['texts']} text(s), "
          f"{report['photos']} photo(s)")
    if report.get("skipped"):
        print(f"  skipped {report['skipped']} already present")
    return 0 if report["posts"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
