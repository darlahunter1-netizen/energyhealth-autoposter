"""Getting the rendered files to a public https URL.

Instagram does not take an upload: Buffer hands Meta a URL and Meta fetches it.
So every asset has to be reachable from the internet before a post can be
created, and a rendered file on a GitHub runner's disk is not.

The fix is a **separate branch** in the same repository, `media`, holding only
the rendered files. It has its own root commit, so the history of the code and
the history of the media never mix, and `main` never grows by a gigabyte of
mp4. URLs come out as

    https://raw.githubusercontent.com/<owner>/<repo>/media/media/<date>/<post>/<file>

which is public, stable, and free for a public repository.

Two details that matter in practice:

* **A file that has not changed is not uploaded again.** The blob sha is
  computed locally and compared with what the branch already has; an unchanged
  carousel costs one GET per slide instead of a new commit per run.
* **The token never goes into a command line.** It is sent as an Authorization
  header. On a shared runner argv is readable by every process.
"""
from __future__ import annotations

import base64
import time
import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

API = "https://api.github.com"
MAX_BYTES = 45 * 1024 * 1024


class MediaError(RuntimeError):
    """A file could not be published, with the reason the API gave."""


@dataclass
class Repo:
    """Where the media branch lives. Read from the Actions environment.

    `HEALTH_MEDIA_REPO` exists for the case the code repository is private:
    Instagram fetches the file itself, and a private repository serves
    `raw.githubusercontent.com` only with a token - which Meta cannot send. So
    the media branch may live in its own *public* repository while the code
    stays closed. When the variable is absent, media goes to the same
    repository, which is correct when that repository is public.
    """
    owner: str
    name: str
    token: str
    branch: str = "media"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Repo":
        env = dict(os.environ if env is None else env)
        slug = env.get("HEALTH_MEDIA_REPO") or env.get("GITHUB_REPOSITORY", "")
        token = (env.get("HEALTH_MEDIA_TOKEN") or env.get("GITHUB_TOKEN")
                 or env.get("GH_TOKEN") or "")
        branch = env.get("HEALTH_MEDIA_BRANCH", "media")
        if "/" not in slug:
            raise MediaError(
                "GITHUB_REPOSITORY is not set (expected owner/repo). Locally, "
                "export GITHUB_REPOSITORY=owner/repo and HEALTH_MEDIA_TOKEN.")
        if not token:
            raise MediaError("no token: set HEALTH_MEDIA_TOKEN (Contents: write)")
        owner, name = slug.split("/", 1)
        return cls(owner=owner, name=name, token=token, branch=branch)

    @property
    def repo(self) -> str:
        return f"{self.owner}/{self.name}"


def _request(repo: Repo, method: str, path: str, body: dict | None = None) -> dict:
    url = f"{API}/repos/{repo.repo}{path}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {repo.token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "health-autoposter",
    })
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = response.read().decode()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise MediaError(f"{method} {path.split('?')[0]}: HTTP {exc.code} {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MediaError(f"{method} {path.split('?')[0]}: {exc}") from None
    return json.loads(payload) if payload.strip() else {}


def blob_sha(data: bytes) -> str:
    """git's blob hash, so "has this file changed" is answered without a diff."""
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data).hexdigest()


def ensure_branch(repo: Repo) -> None:
    """Create the media branch as its own root commit if it does not exist.

    A branch created from `main` would drag the code history along and make
    every media URL depend on a commit that keeps moving. A root commit with no
    parents gives media a history of its own, which is also what makes the
    branch safe to delete and rebuild.
    """
    try:
        _request(repo, "GET", f"/git/ref/heads/{repo.branch}")
        return
    except MediaError as exc:
        if "HTTP 404" not in str(exc):
            raise

    tree = _request(repo, "POST", "/git/trees", {"tree": []})
    commit = _request(repo, "POST", "/git/commits", {
        "message": "media: start of the rendered-files branch",
        "tree": tree["sha"],
        "parents": [],
    })
    _request(repo, "POST", "/git/refs", {
        "ref": f"refs/heads/{repo.branch}",
        "sha": commit["sha"],
    })


def existing_sha(repo: Repo, path: str) -> str:
    """The blob sha of a file already on the branch, or "" if it is not there."""
    try:
        found = _request(repo, "GET",
                         f"/contents/{path}?ref={repo.branch}")
    except MediaError as exc:
        if "HTTP 404" in str(exc):
            return ""
        raise
    return str(found.get("sha") or "")


def upload(repo: Repo, path: str, data: bytes, message: str = "") -> str:
    """Put one file on the media branch. Returns its sha."""
    sha = blob_sha(data)
    if sha == existing_sha(repo, path):
        return sha
    if len(data) > MAX_BYTES:
        raise MediaError(
            f"{path} is {len(data) / 1e6:.1f} MB; GitHub's contents API takes 45 MB. "
            "Cut the Reel shorter or lower crf in reel.render().")
    body = {
        "message": message or f"media: {path}",
        "content": base64.b64encode(data).decode(),
        "branch": repo.branch,
    }
    # The API refuses an update without the current sha; empty means "new file".
    current = existing_sha(repo, path)
    if current:
        body["sha"] = current
    # GitHub answers a multi-megabyte contents PUT with 502 now and then - a
    # Reel that had already been rendered once was lost to one. Five tries
    # with a growing pause; the sha check above keeps a retry from duplicating
    # a file that did land.
    last: MediaError | None = None
    for attempt in range(5):
        try:
            _request(repo, "PUT", f"/contents/{path}", body)
            return sha
        except MediaError as exc:
            last = exc
            if "HTTP 5" not in str(exc) and "HTTP 429" not in str(exc):
                raise
            time.sleep(3 * (attempt + 1))
    raise last if last else MediaError(f"cannot upload {path}")


def url(repo: Repo, path: str) -> str:
    """The public URL Buffer will hand to Meta."""
    return (f"https://raw.githubusercontent.com/{repo.repo}/"
            f"{repo.branch}/{urllib.parse.quote(path)}")


def publish_files(repo: Repo, paths: list[Path], workdir: Path,
                  commit_note: str = "") -> dict[str, str]:
    """Upload a whole post and return local path -> public URL.

    Paths keep their position under `media/`, which is also the path they have
    in the checkout, so a URL can always be traced back to the file it came
    from when something looks wrong on Instagram.
    """
    ensure_branch(repo)
    mapping: dict[str, str] = {}
    for path in paths:
        try:
            relative = path.resolve().relative_to(workdir.resolve())
        except ValueError:
            relative = Path("media") / path.name
        # A rendered file is already `media/<date>/<post>/<file>`. It is stored
        # at that exact path, not under `media/media/...`: the doubled folder
        # made every URL a 404 while the upload itself reported success, which
        # is the worst shape a bug can take - green logs, dead links.
        if relative.parts and relative.parts[0] == "media":
            relative = Path(*relative.parts[1:])
        target = Path("media") / relative
        key = target.as_posix().lstrip("./")
        upload(repo, key, path.read_bytes(), message=commit_note or f"media: {key}")
        mapping[str(path)] = url(repo, key)
    return mapping
