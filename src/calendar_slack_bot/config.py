from __future__ import annotations

from dataclasses import dataclass
from datetime import time
import os
from pathlib import Path
import tempfile


def default_heartbeat_path() -> Path:
    # /dev/shm is tmpfs on Linux and inside every Docker container, so the
    # per-loop heartbeat stays in RAM instead of wearing the disk.
    shm = Path("/dev/shm")
    base = shm if shm.is_dir() else Path(tempfile.gettempdir())
    return base / "calendar-bot.heartbeat"


@dataclass(frozen=True)
class BotConfig:
    calendar_id: str
    poll_seconds: int
    google_credentials_path: Path
    google_token_path: Path
    calendar_bot_db_path: Path
    slack_bot_token: str | None
    slack_dm_channel_id: str
    headless: bool
    ignored_creator_emails: frozenset
    slack_mention_user_id: str | None
    slack_rate_limit_warning_cooldown_seconds: int
    notification_horizon_days: int
    validation_schedule_local_times: tuple[time, ...]
    validation_timezone: str | None
    calendar_bot_build_ref: str
    heartbeat_path: Path = default_heartbeat_path()


SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]


def load_config_from_env() -> BotConfig:
    raw_emails = os.getenv("IGNORED_CREATOR_EMAILS", "")
    ignored = frozenset(e.strip().lower() for e in raw_emails.split(",") if e.strip())
    return BotConfig(
        calendar_id=os.getenv("CALENDAR_ID", "primary"),
        poll_seconds=int_env("POLL_SECONDS", 60, minimum=10),
        google_credentials_path=Path(os.getenv("GOOGLE_CREDENTIALS_PATH", "credentials.json")),
        google_token_path=Path(os.getenv("GOOGLE_TOKEN_PATH", "token.json")),
        calendar_bot_db_path=Path(os.getenv("CALENDAR_BOT_DB_PATH", "data/calendar-bot.sqlite")),
        slack_bot_token=read_secret_env_or_file("SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN_FILE"),
        slack_dm_channel_id=os.getenv("SLACK_DM_CHANNEL_ID", ""),
        headless=os.getenv("HEADLESS", "true").lower() in {"1", "true", "yes", "y"},
        ignored_creator_emails=ignored,
        slack_mention_user_id=os.getenv("SLACK_MENTION_USER_ID") or None,
        slack_rate_limit_warning_cooldown_seconds=int_env(
            "SLACK_RATE_LIMIT_WARNING_COOLDOWN_SECONDS", 900, minimum=0
        ),
        notification_horizon_days=int_env("NOTIFICATION_HORIZON_DAYS", 7, minimum=1),
        validation_schedule_local_times=parse_local_times(
            os.getenv("VALIDATION_SCHEDULE_LOCAL_TIMES", "06:00,18:00")
        ),
        validation_timezone=os.getenv("VALIDATION_TIMEZONE") or os.getenv("TZ") or None,
        calendar_bot_build_ref=os.getenv("CALENDAR_BOT_BUILD_REF", "local"),
        heartbeat_path=Path(os.getenv("CALENDAR_BOT_HEARTBEAT_PATH") or default_heartbeat_path()),
    )


def int_env(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}.") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {value}.")
    return value


def read_secret_env_or_file(env_name: str, file_env_name: str) -> str | None:
    if os.getenv(env_name):
        return os.getenv(env_name)
    file_path = os.getenv(file_env_name)
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"{file_env_name} could not be read ({exc.strerror}): {file_path}") from exc
    return None


def missing_required_settings(config: BotConfig) -> list[str]:
    missing = []
    if not config.slack_bot_token:
        missing.append("SLACK_BOT_TOKEN (or SLACK_BOT_TOKEN_FILE)")
    if not config.slack_dm_channel_id:
        missing.append("SLACK_DM_CHANNEL_ID (a C... or D... conversation id)")
    return missing


def parse_local_times(value: str) -> tuple[time, ...]:
    parsed = []
    seen = set()
    for raw_part in value.split(","):
        part = raw_part.strip()
        if not part:
            continue
        fields = part.split(":")
        if len(fields) not in {2, 3}:
            raise ValueError(f"Invalid local time '{part}'. Expected HH:MM or HH:MM:SS.")
        try:
            hour = int(fields[0])
            minute = int(fields[1])
            second = int(fields[2]) if len(fields) == 3 else 0
            parsed_time = time(hour=hour, minute=minute, second=second)
        except ValueError as exc:
            raise ValueError(f"Invalid local time '{part}'. Expected HH:MM or HH:MM:SS.") from exc
        key = (parsed_time.hour, parsed_time.minute, parsed_time.second)
        if key not in seen:
            parsed.append(parsed_time)
            seen.add(key)
    if not parsed:
        raise ValueError("VALIDATION_SCHEDULE_LOCAL_TIMES must contain at least one time.")
    return tuple(sorted(parsed))
