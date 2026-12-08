"""The Buffer CLI, the way the first project learned to use it.

Everything in this module was verified against Buffer CLI 2.3.0 by running it,
not by reading a schema. The three facts that cost a live run each:

* `--dry-run` is **ignored** when the payload arrives through `--json`. The CLI
  merges the JSON over its own argument base and drops the flag, so a "dry run"
  there creates a real post. A dry run therefore prints the payload and stops;
  a live run writes a file and passes `--input`.
* `posts list` has no `--channel-id` and no `--status` flags. Filters travel
  inside the `--json` body as `filter.channelIds`.
* Instagram has no `carousel` post type. Buffer answers
  "Instagram does not support the 'carousel' post type. Valid types are post,
  story, or reel." A carousel is a `post` with several images.

`publish.py` builds the payload and decides whether it is allowed to leave; this
module only talks to the CLI and reports what happened.
"""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STATUSES_OCCUPYING = {"scheduled", "buffer", "sending", "sent", "needs_approval"}
SLOT_TOLERANCE_MINUTES = 20


class BufferError(RuntimeError):
    """A safe, printable Buffer error."""


@dataclass
class Post:
    id: str
    status: str
    due_at: str
    channel_id: str
    text: str = ""


def _run(args: list[str], timeout: int = 120,
         env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Run the CLI. The key goes through the environment, never argv.

    argv is visible in `ps` to every other process on a shared runner.
    """
    merged = dict(os.environ)
    merged.setdefault("NO_COLOR", "1")
    for name, value in (env or {}).items():
        if value:
            merged[name] = value
    try:
        completed = subprocess.run(args, capture_output=True, text=True,
                                   timeout=timeout, check=False, env=merged)
    except FileNotFoundError:
        return 127, "", ("the buffer CLI is not installed "
                         "(npm install --global @bufferapp/cli@2.3.0)")
    except subprocess.TimeoutExpired:
        return 124, "", f"buffer CLI timed out after {timeout}s"
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _parse_json(text: str) -> Any:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                return None
        return None


def parse_posts(payload: Any) -> list[Post]:
    """Whatever shape the CLI returns becomes Posts.

    Buffer has shipped both `items` (current) and `edges[].node` (GraphQL-era).
    Parsing both means an upgrade does not produce an empty queue - which would
    read as "nothing scheduled" and duplicate every slot.
    """
    if not isinstance(payload, dict):
        return []
    items = payload.get("items")
    if items is None:
        items = [e.get("node") for e in payload.get("edges", []) if isinstance(e, dict)]
    posts = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        posts.append(Post(
            id=str(item.get("id") or ""),
            status=str(item.get("status") or "").lower(),
            due_at=str(item.get("dueAt") or item.get("due_at") or ""),
            channel_id=str(item.get("channelId") or item.get("channel_id") or ""),
            text=str(item.get("text") or "")))
    return posts


LIST_FIELDS = "items.{id,status,dueAt,channelId,text},pageInfo.{hasNextPage,endCursor}"


def posts_list_args(org_id: str, channel_id: str, limit: int = 100) -> list[str]:
    body = {"organizationId": org_id, "filter": {"channelIds": [channel_id]}}
    return ["buffer", "posts", "list", "--json", json.dumps(body, ensure_ascii=False),
            "--fields", LIST_FIELDS, "--limit", str(limit), "--output", "json"]


def list_posts(buffer_key: str, org_id: str, channel_id: str) -> list[Post]:
    """Future posts on exactly this channel.

    No status filter on purpose: Buffer's status enum has changed over time, and
    a value it no longer lists must still count as "this slot is taken".
    """
    code, out, err = _run(posts_list_args(org_id, channel_id),
                          env={"BUFFER_API_KEY": buffer_key})
    if code != 0:
        raise BufferError(f"buffer posts list failed ({code}): {err.strip()[:200]}")
    return parse_posts(_parse_json(out))


def slot_is_taken(posts: list[Post], due_at: str, channel_id: str,
                  tolerance_minutes: int = SLOT_TOLERANCE_MINUTES) -> bool:
    """True if something already occupies this slot.

    Compared as datetimes, not strings: the CLI has returned both `...Z` and
    `...+00:00` for the same instant.
    """
    from datetime import datetime, timedelta

    def parse(value: str) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    target = parse(due_at)
    if target is None:
        raise BufferError(f"cannot read dueAt {due_at!r}")
    window = timedelta(minutes=tolerance_minutes)
    for post in posts:
        if post.channel_id and post.channel_id != channel_id:
            continue
        if post.status not in STATUSES_OCCUPYING:
            continue
        when = parse(post.due_at)
        if when is not None and abs(when - target) <= window:
            return True
    return False


def create_post(payload: dict, payload_path: Path, dry_run: bool = True,
                env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Write the payload and hand it to the CLI.

    Dry run never reaches the CLI at all - see the module docstring for why a
    `--dry-run` flag next to `--json` is not enough.
    """
    payload_path.parent.mkdir(parents=True, exist_ok=True)
    payload_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    if dry_run:
        return 0, f"dry-run: wrote {payload_path.name}, nothing sent", ""
    args = ["buffer", "posts", "create", "--input", str(payload_path),
            "--output", "json"]
    return _run(args, timeout=180, env=env)


# ── channel resolution ──────────────────────────────────────────────────────

CHANNELS_FIELDS = "id,name,service,displayName,descriptor,externalLink"


@dataclass
class Channel:
    id: str
    name: str = ""
    display_name: str = ""
    service: str = ""
    descriptor: str = ""
    external_link: str = ""

    @property
    def handles(self) -> list[str]:
        """Every string a person could reasonably type for this channel."""
        values: list[str] = []
        for raw in (self.name, self.display_name, self.descriptor, self.external_link):
            if not raw:
                continue
            text = str(raw).strip()
            values.append(text.lower())
            if "instagram.com/" in text:
                values.append(text.rstrip("/").rsplit("/", 1)[-1].lower())
            if text.startswith("@"):
                values.append(text[1:].lower())
        return [v for v in dict.fromkeys(values) if v]


def parse_channels(payload: Any) -> list[Channel]:
    raw: Any = payload
    if isinstance(payload, dict):
        for key in ("channels", "items", "data"):
            if key in payload:
                raw = payload[key]
                break
        else:
            raw = list(payload.values())
    channels = []
    for item in raw or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        channels.append(Channel(
            id=str(item["id"]),
            name=str(item.get("name") or ""),
            display_name=str(item.get("displayName") or ""),
            service=str(item.get("service") or ""),
            descriptor=str(item.get("descriptor") or ""),
            external_link=str(item.get("externalLink") or "")))
    return channels


def parse_organizations(payload: Any) -> list[str]:
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            orgs = node.get("organizations")
            if isinstance(orgs, list):
                for org in orgs:
                    if isinstance(org, dict) and org.get("id"):
                        found.append(str(org["id"]))
            for key, value in node.items():
                if key != "organizations" and isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return list(dict.fromkeys(found))


def first_organization(buffer_key: str) -> str:
    code, out, err = _run(["buffer", "account", "--fields", "id,name,organizations.{id,name}",
                           "--output", "json"], env={"BUFFER_API_KEY": buffer_key})
    if code != 0:
        raise BufferError(f"buffer account failed ({code}): {err.strip()[:200]}")
    orgs = parse_organizations(_parse_json(out))
    if len(orgs) == 1:
        return orgs[0]
    if not orgs:
        raise BufferError("no organization is visible to this key")
    raise BufferError(f"this key sees {len(orgs)} organizations; set BUFFER_ORG_ID "
                      "explicitly so a run cannot land in the wrong workspace")


def list_channels(buffer_key: str, org_id: str) -> list[Channel]:
    code, out, err = _run(["buffer", "channels", "list", "--organization-id", org_id,
                           "--fields", CHANNELS_FIELDS, "--output", "json"],
                          env={"BUFFER_API_KEY": buffer_key})
    if code != 0:
        raise BufferError(f"buffer channels list failed ({code}): {err.strip()[:200]}")
    return parse_channels(_parse_json(out))


def resolve_channel(buffer_key: str, org_id: str, wanted: str) -> Channel:
    """Exactly one channel by handle, or an error that lists what exists.

    Posting to the wrong Instagram account cannot be undone, so ambiguity is an
    error here and never a guess.
    """
    norm = wanted.strip().lower().lstrip("@")
    if not norm:
        raise BufferError("no channel id and no handle to look for")
    channels = list_channels(buffer_key, org_id)
    matches = [c for c in channels if any(norm in h for h in c.handles)]
    exact = [c for c in matches if norm in c.handles]
    pool = exact or matches
    if not pool:
        listing = ", ".join(f"{c.service}:{c.name or c.id}" for c in channels) or "none"
        raise BufferError(f"no channel matches {wanted!r}. Seen: {listing}. "
                          "Refusing to post: there is no fallback channel.")
    if len(pool) > 1:
        listing = ", ".join(f"{c.service}:{c.name or c.id}" for c in pool)
        raise BufferError(f"{wanted!r} matches {len(pool)} channels ({listing}); "
                          "set HEALTH_INSTAGRAM_CHANNEL_ID explicitly.")
    return pool[0]

GRAPHQL_URL = "https://api.buffer.com/graphql"

_LIST_QUERY = """query($input: PostsInput!, $after: String) {
  posts(input: $input, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node { id status dueAt channelId text } }
  }
}"""


def list_posts_api(buffer_key: str, org_id: str, timeout: int = 60) -> list[Post]:
    """Every scheduled post in the organization, read over GraphQL.

    The CLI's own filter is not trustworthy: `buffer posts list --json
    '{"filter":{"channelIds":[...]}}'` came back with posts from other channels
    in the same organization, without a `channelId` field to tell them apart.
    The result was a slot that looked taken when nothing of ours was there, so
    the day silently did not publish. The GraphQL endpoint returns channelId
    for every post, so the caller can decide for itself.
    """
    import urllib.request

    if not buffer_key:
        raise BufferError("no BUFFER_API_KEY to list posts with")
    # The listing is paginated at ten posts a page, and the first page held the
    # other channels' posts as well as ours. Counting our scheduled posts from
    # one page undercounted the plan, so a full plan looked half empty and the
    # tick kept building days Buffer would refuse. Walk every page.
    posts: list[Post] = []
    cursor = ""
    for _ in range(20):
        body = json.dumps({"query": _LIST_QUERY,
                           "variables": {"input": {"organizationId": org_id},
                                         "after": cursor or None}}).encode()
        request = urllib.request.Request(
            GRAPHQL_URL, data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + buffer_key})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                answer = json.loads(response.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise BufferError(f"cannot list posts: {exc}") from exc
        if answer.get("errors"):
            raise BufferError(
                f"buffer refused the listing: {answer['errors'][0].get('message')}")
        page = (answer.get("data") or {}).get("posts") or {}
        posts.extend(parse_posts(page))
        info = page.get("pageInfo") or {}
        cursor = info.get("endCursor") or ""
        if not info.get("hasNextPage") or not cursor:
            break
    return posts
