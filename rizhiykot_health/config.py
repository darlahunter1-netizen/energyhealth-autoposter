"""Settings, read once from the environment.

Nothing here has a default that could publish something by accident: the Buffer
token and the channel ids have no fallback, and a live run requires an explicit
confirmation string. A missing setting is a clear error at the start of a run,
not a surprise in the middle of one.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(RuntimeError):
    """A required setting is missing or wrong."""


@dataclass
class Config:
    buffer_key: str = ""
    organization_id: str = ""
    channel_id: str = ""              # the Instagram account this project posts to
    telegram_api_id: str = ""
    telegram_api_hash: str = ""
    telegram_channel: str = ""        # @abouthealthvlg
    telegram_session: str = ""
    telegram_token: str = ""          # the bot that sits in the channel and feeds the queue
    # A Google Drive folder of testimonials, shared by link. Telegram gives a
    # bot nothing that was posted before it joined, and the channel's archive
    # is exactly that; the owner's folder is where it lives.
    drive_folder: str = ""
    handle: str = "@abouthealth.en"
    workdir: Path = field(default_factory=lambda: Path(".").resolve())
    story_slots: tuple[str, ...] = ("13:00",)
    reel_slot: str = "12:00"
    carousel_slot: str = "19:00"
    timezone_offset: int = 7          # Bangkok, UTC+7, no daylight saving

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None,
                 workdir: Path | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        # One Story a day, at midday: the Reel is the same clip, and three
        # Stories of the same person was the owner's complaint, not the plan.
        slots = env.get("HEALTH_STORY_SLOTS", "13:00")
        return cls(
            buffer_key=env.get("BUFFER_API_KEY", ""),
            organization_id=env.get("BUFFER_ORG_ID", ""),
            channel_id=env.get("HEALTH_INSTAGRAM_CHANNEL_ID", ""),
            telegram_api_id=env.get("TELEGRAM_API_ID", ""),
            telegram_api_hash=env.get("TELEGRAM_API_HASH", ""),
            telegram_channel=env.get("TELEGRAM_CHANNEL", "@abouthealthvlg"),
            telegram_session=env.get("TELEGRAM_SESSION", ""),
            telegram_token=env.get("TELEGRAM_BOT_TOKEN", ""),
            drive_folder=env.get("HEALTH_DRIVE_FOLDER", ""),
            handle=env.get("HEALTH_HANDLE", "@abouthealth.en"),
            workdir=workdir or Path(env.get("HEALTH_WORKDIR", ".")).resolve(),
            story_slots=tuple(s.strip() for s in slots.split(",") if s.strip()),
            reel_slot=env.get("HEALTH_REEL_SLOT", "12:00"),
            carousel_slot=env.get("HEALTH_CAROUSEL_SLOT", "19:00"),
            timezone_offset=int(env.get("HEALTH_TZ_OFFSET", "7")),
        )

    def require_publish(self) -> None:
        """Every setting a real publish needs, named in one error."""
        missing = [name for name, value in (
            ("BUFFER_API_KEY", self.buffer_key),
            ("HEALTH_INSTAGRAM_CHANNEL_ID", self.channel_id),
        ) if not value]
        if missing:
            raise ConfigError(
                "cannot publish without: " + ", ".join(missing)
                + " - see SETUP.md for where each one comes from")

    def require_telegram(self) -> None:
        missing = [name for name, value in (
            ("TELEGRAM_API_ID", self.telegram_api_id),
            ("TELEGRAM_API_HASH", self.telegram_api_hash),
            ("TELEGRAM_SESSION", self.telegram_session),
        ) if not value]
        if missing:
            raise ConfigError(
                "cannot read the channel without: " + ", ".join(missing)
                + " - see SETUP.md for the one-time login")

    def require_telegram_token(self) -> None:
        if not self.telegram_token:
            raise ConfigError(
                "TELEGRAM_BOT_TOKEN is not set - the bot that reads the channel "
                "needs its @BotFather token (see SETUP.md)")

    def paths(self) -> dict[str, Path]:
        base = self.workdir
        return {
            "content": base / "content",
            "inbox": base / "content" / "inbox",
            "media": base / "media",
            "state": base / ".health-state.json",
            "cache": base / "content" / "translations.json",
        }
