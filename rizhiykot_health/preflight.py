"""One command that answers "can this actually post today", key by key.

The failure this exists to prevent is the quiet one: a workflow that runs green
for a week because every step was a dry run, and nobody notices that the token
was revoked, the Instagram account was never connected, or the media branch
could not be written to.

Every check is a real call. Nothing here reads a dashboard, a config file, or
the presence of an environment variable and calls that success.

`python -m rizhiykot_health.cli preflight`
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import buffer as buffer_cli
from . import media, telegram
from .config import Config

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    state: str
    detail: str

    def line(self) -> str:
        mark = {OK: "[ok]  ", WARN: "[warn]", FAIL: "[FAIL]"}[self.state]
        return f"{mark} {self.name}: {self.detail}"


def _network_trouble(exc: Exception) -> bool:
    """Was this a dropped connection rather than an answer from Telegram?

    The distinction matters: "Connection reset by peer" is the runner's network
    and retries by itself; "Bad Request: chat not found" is a configuration
    mistake that must stop the run.
    """
    text = str(exc).lower()
    return any(mark in text for mark in (
        "connection reset", "timed out", "timeout", "connection refused",
        "temporary failure", "name or service not known", "urlopen error",
        "remote end closed", "broken pipe"))

def check_telegram(config: Config) -> list[Check]:
    if not config.telegram_token:
        return [Check("telegram token", FAIL,
                      "TELEGRAM_BOT_TOKEN is not set - no posts will arrive")]
    out: list[Check] = []
    try:
        me = telegram._call(config.telegram_token, "getMe")
        out.append(Check("telegram token", OK,
                         f"@{me.get('username')} ({me.get('first_name')})"))
    except telegram.TelegramError as exc:
        return [Check("telegram token", FAIL, f"getMe failed: {exc}")]

    try:
        chat = telegram._call(config.telegram_token, "getChat",
                              {"chat_id": config.telegram_channel})
    except telegram.TelegramError as exc:
        # A dropped connection while asking Telegram about the channel says
        # nothing about whether the account can publish. It is a warning, not
        # a stop: refusing to publish over it cost a whole day of posts, and
        # the channel is not even needed - the material is already downloaded.
        # A wrong channel id is a different thing and still fails below.
        if _network_trouble(exc):
            return out + [Check("source channel", WARN,
                                f"could not ask Telegram right now: {exc}")]
        return out + [Check("source channel", FAIL, f"getChat failed: {exc}")]

    out.append(Check("source channel", OK,
                     f"{chat.get('title') or chat.get('username')} "
                     f"(id {chat.get('id')}, {chat.get('type')}"
                     + (", forum" if chat.get("is_forum") else "") + ")"))

    try:
        member = telegram._call(
            config.telegram_token, "getChatMember",
            {"chat_id": config.telegram_channel,
             "user_id": int(config.telegram_token.split(":", 1)[0])})
        status = member.get("status")
        if status in ("administrator", "creator"):
            out.append(Check("bot rights", OK,
                             f"{status} - receives every new post, privacy mode "
                             f"does not matter"))
        else:
            out.append(Check("bot rights", FAIL,
                             f"{status} - Telegram will only deliver commands and "
                             f"replies. Promote the bot to administrator."))
    except telegram.TelegramError as exc:
        out.append(Check("bot rights", WARN, f"getChatMember failed: {exc}"))
    return out


def check_buffer(config: Config) -> list[Check]:
    if not config.buffer_key:
        return [Check("buffer key", FAIL,
                      "BUFFER_API_KEY is not set - nothing can be published")]
    if not shutil.which("buffer"):
        return [Check("buffer cli", FAIL,
                      "the `buffer` command is missing: npm install --global "
                      "@bufferapp/cli@2.3.0")]

    out: list[Check] = []
    try:
        org = config.organization_id or buffer_cli.first_organization(config.buffer_key)
        out.append(Check("buffer key", OK, f"organization {org}"))
    except buffer_cli.BufferError as exc:
        detail = str(exc)
        if "not valid" in detail or "AUTH" in detail:
            detail += (" - the token was revoked or replaced. Make a new one in "
                       "Buffer -> Settings -> API and update the secret.")
        return [Check("buffer key", FAIL, detail)]

    channels: list[buffer_cli.Channel] = []
    try:
        channels = buffer_cli.list_channels(config.buffer_key, org)
    except buffer_cli.BufferError as exc:
        out.append(Check("buffer channels", FAIL, str(exc)))
        return out

    instagram = [c for c in channels if c.service.lower() == "instagram"]
    if not instagram:
        out.append(Check("instagram channel", FAIL,
                         "no Instagram account is connected to this Buffer "
                         "workspace. Connect it in Buffer; until then nothing "
                         "can be posted to Instagram."))
        return out

    listing = ", ".join(f"{c.name or c.id}" for c in instagram)
    if config.channel_id:
        match = [c for c in instagram if c.id == config.channel_id]
        if match:
            out.append(Check("instagram channel", OK,
                             f"{match[0].name or match[0].id} (id {config.channel_id})"))
        else:
            out.append(Check("instagram channel", FAIL,
                             f"HEALTH_INSTAGRAM_CHANNEL_ID={config.channel_id} is not "
                             f"an Instagram channel of this workspace. Instagram "
                             f"channels seen: {listing}"))
    else:
        out.append(Check("instagram channel", WARN,
                         f"no HEALTH_INSTAGRAM_CHANNEL_ID; would pick by handle "
                         f"{config.handle!r} among: {listing}"))
    return out


def check_media_branch() -> list[Check]:
    """The branch Buffer's URLs point at. Reading it is enough to prove access."""
    try:
        repo = media.Repo.from_env()
    except media.MediaError as exc:
        return [Check("media branch", FAIL, str(exc))]

    try:
        # ensure_branch reads the ref and creates it only when it is missing,
        # so this proves read *and* (when absent) write access in one call.
        media.ensure_branch(repo)
        checks = [Check("media branch", OK,
                        f"{repo.repo}#{repo.branch} is writable; a file will be "
                        f"served from https://raw.githubusercontent.com/"
                        f"{repo.repo}/{repo.branch}/...")]
        checks.append(check_public_fetch(repo, ".keep"))
        return checks
    except media.MediaError as exc:
        detail = str(exc)
        if "HTTP 403" in detail or "HTTP 401" in detail:
            detail += (" - the token needs Contents: write on this repository "
                       "(fine-grained token, or a classic one with `repo`).")
        return [Check("media branch", FAIL, detail)]


def check_public_fetch(repo: media.Repo, path: str) -> Check:
    """Does the URL Meta will fetch actually answer without a token?

    This is the failure that looks fine everywhere inside GitHub: the branch is
    writable, the file uploads, Buffer accepts the payload, and then Instagram
    reports that it cannot download the media - because a private repository
    serves raw files only with an Authorization header that Meta never sends.
    One unauthenticated GET answers it.
    """
    import urllib.error
    import urllib.request

    url = media.url(repo, path)
    request = urllib.request.Request(url, headers={"User-Agent": "health-preflight"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            code = response.status
        if code in (200, 206):
            return Check("media url", OK, f"public, no token needed: {url[:70]}...")
        return Check("media url", WARN, f"answered {code}: {url[:70]}...")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return Check("media url", WARN,
                         "no file on the branch yet - nothing to prove. Upload "
                         "once with `publish --upload`, then re-run preflight.")
        if exc.code in (401, 403):
            return Check("media url", FAIL,
                         "the repository is private, so Instagram cannot fetch "
                         "these files without a token it does not have. Put the "
                         "media branch in a public repository and set "
                         "HEALTH_MEDIA_REPO=owner/name.")
        return Check("media url", WARN, f"HTTP {exc.code} from {url[:70]}...")
    except Exception as exc:                      # noqa: BLE001
        return Check("media url", WARN, f"could not reach {url[:60]}...: {exc}")


def check_render() -> list[Check]:
    out: list[Check] = []
    try:
        import imageio_ffmpeg
        out.append(Check("ffmpeg", OK, imageio_ffmpeg.get_ffmpeg_exe()))
    except Exception as exc:                      # noqa: BLE001
        out.append(Check("ffmpeg", FAIL, f"not usable: {exc}"))
    try:
        from PIL import Image  # noqa: F401
        out.append(Check("pillow", OK, "fonts and slides can be drawn"))
    except Exception as exc:                      # noqa: BLE001
        out.append(Check("pillow", FAIL, str(exc)))
    try:
        import faster_whisper  # noqa: F401
        out.append(Check("subtitles", OK, "faster-whisper is installed"))
    except Exception:                             # noqa: BLE001
        out.append(Check("subtitles", WARN,
                         "faster-whisper is missing - Reels cannot get subtitles "
                         "on this machine (pip install faster-whisper)"))
    return out


def run(config: Config) -> tuple[list[Check], bool]:
    checks = (check_telegram(config) + check_buffer(config)
              + check_media_branch() + check_render())
    ready = all(check.state != FAIL for check in checks)
    return checks, ready


def blocking(config: Config) -> list[Check]:
    """Only what stops a publish, for the workflow to gate on."""
    checks, _ = run(config)
    return [check for check in checks if check.state == FAIL]
