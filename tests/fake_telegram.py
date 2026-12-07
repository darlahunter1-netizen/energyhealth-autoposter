"""A Telegram Bot API good enough to watch: posts arrive while we poll.

Used by the end-to-end check so "automatic intake" is proven by a process that
starts before the post exists, not by a mock that hands it over.

    python tests/fake_telegram.py --port 8099 --script "2:0,4:text,6:video"
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VIDEO = bytes.fromhex("00") * 60_000   # 60 kB of noise, enough to be a file

STATE = {"next_update": 1000, "batches": [], "posts": [], "offset": 0,
         "started": time.time()}


def schedule(script: str) -> None:
    """`at_seconds:kind` - post something a few seconds into the run."""
    for part in script.split(","):
        if not part.strip():
            continue
        delay, kind = part.split(":", 1)
        STATE["posts"].append((float(delay), kind.strip()))


def make_update(kind: str) -> dict:
    message_id = 4242 + len(STATE["batches"])
    STATE["next_update"] += 1
    message = {"message_id": message_id, "date": str(int(time.time())),
               "chat": {"id": -1002376914140, "username": "abouthealthvlg",
                        "type": "supergroup", "title": "Энергии Здоровья"},
               "message_thread_id": 7}
    if kind.startswith("text"):
        message["text"] = ("Пять привычек, которые крадут вашу энергию\n"
                           "1. Телефон утром\n2. Кофе вместо завтрака\n"
                           "3. Сидячий день\n4. Поздний ужин\n5. Недосып")
    if kind.startswith("video"):
        message["video"] = {"file_id": "VIDEO-ID", "duration": 26,
                            "file_size": len(VIDEO), "mime_type": "video/mp4"}
    return {"update_id": STATE["next_update"], "message": message}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):     # keep the log readable
        pass

    def _json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/file/bot1:abc/videos/file_1.mp4"):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(VIDEO)))
            self.end_headers()
            self.wfile.write(VIDEO)
            return
        self._json({"ok": False, "description": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        params = json.loads(self.rfile.read(length) or b"{}")
        if self.path.endswith("/getUpdates"):
            wanted = int(params.get("timeout") or 0)
            deadline = time.time() + wanted
            while time.time() < deadline:
                due = [p for p in STATE["posts"] if p[0] <= time.time() - STATE["started"]]
                for post in due:
                    STATE["posts"].remove(post)
                    STATE["batches"].append(make_update(post[1]))
                ready = [u for u in STATE["batches"]
                         if u["update_id"] >= int(params.get("offset") or 0)]
                if ready:
                    return self._json({"ok": True, "result": ready})
                time.sleep(0.2)
            return self._json({"ok": True, "result": []})
        if self.path.endswith("/getFile"):
            return self._json({"ok": True, "result": {"file_path": "videos/file_1.mp4",
                                                      "file_size": len(VIDEO)}})
        self._json({"ok": False, "description": "unknown method"}, 404)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--script", default="2:video,4:text")
    args = ap.parse_args()
    schedule(args.script)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"fake telegram on :{args.port}, script {args.script}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
