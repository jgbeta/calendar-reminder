from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .config import BotConfig
from .state_store import SQLiteStateStore

logger = logging.getLogger(__name__)

VALIDATION_OK = "ok"
VALIDATION_FAILED = "failed"
TOKEN_FIX_HINT = (
    "Re-run scripts/bootstrap_google_token.py on a machine with a browser, copy the new "
    "token.json into the server's data/ folder, and restart the container."
)
# Google's OAuth error codes for a refresh token that no longer works.
DEAD_TOKEN_ERRORS = ("invalid_grant", "Missing or invalid Google OAuth token")


@dataclass(frozen=True)
class ValidationResult:
    status: str
    checked_at: datetime
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == VALIDATION_OK


def validate_google_calendar(service, calendar_id: str, checked_at: datetime) -> ValidationResult:
    try:
        service.events().list(
            calendarId=calendar_id,
            maxResults=1,
            singleEvents=True,
            showDeleted=False,
            fields="kind",
        ).execute()
    except Exception as exc:
        return ValidationResult(VALIDATION_FAILED, checked_at, sanitize_error(exc))
    return ValidationResult(VALIDATION_OK, checked_at)


def record_google_validation(store: SQLiteStateStore, result: ValidationResult) -> None:
    store.record_google_validation(result.status, result.checked_at, result.error)


def should_alert_google_validation(store: SQLiteStateStore, result: ValidationResult, *, force: bool = False) -> bool:
    if force:
        return True
    state = store.get_google_validation_state()
    return state.last_alerted_status != result.status


def mark_google_validation_alerted(store: SQLiteStateStore, result: ValidationResult) -> None:
    store.mark_google_validation_alerted(result.status, result.checked_at)


def render_startup_success(config: BotConfig) -> str:
    return (
        f"Calendar bot started. Version `{__version__}` build `{config.calendar_bot_build_ref}`. "
        "Google Calendar credentials are valid "
        f"for calendar `{config.calendar_id}`. "
        f"Notification horizon: {config.notification_horizon_days} days. "
        "Slack delivery validation succeeded."
    )


def render_google_validation_failure(config: BotConfig, result: ValidationResult, *, startup: bool = False) -> str:
    prefix = "Calendar bot started, but" if startup else "Calendar bot validation failed:"
    error = result.error or "unknown Google Calendar error"
    message = f"{prefix} Google Calendar credentials are not working for `{config.calendar_id}`. {error}"
    if any(marker in error for marker in DEAD_TOKEN_ERRORS):
        message += f"\n{TOKEN_FIX_HINT}"
    return message


def render_google_validation_recovery(config: BotConfig) -> str:
    return f"Google Calendar validation recovered for `{config.calendar_id}`. Calendar sync can resume."


def should_run_periodic_validation(store: SQLiteStateStore, config: BotConfig, now: datetime) -> bool:
    previous_slot = previous_validation_slot(config, now)
    state = store.get_google_validation_state()
    if state.last_checked_at is None:
        return True
    return state.last_checked_at.astimezone(timezone.utc) < previous_slot.astimezone(timezone.utc)


def previous_validation_slot(config: BotConfig, now: datetime) -> datetime:
    local_zone = get_validation_timezone(config)
    local_now = now.astimezone(local_zone)
    for scheduled_time in sorted(config.validation_schedule_local_times, reverse=True):
        candidate = datetime.combine(local_now.date(), scheduled_time, tzinfo=local_zone)
        if candidate <= local_now:
            return candidate
    yesterday = local_now.date() - timedelta(days=1)
    return datetime.combine(yesterday, max(config.validation_schedule_local_times), tzinfo=local_zone)


def validation_stale_after_seconds(config: BotConfig) -> int:
    schedule_gap = max_schedule_gap_seconds(config.validation_schedule_local_times)
    grace_seconds = max(config.poll_seconds * 3, 180)
    return schedule_gap + grace_seconds


def max_schedule_gap_seconds(schedule: tuple[time, ...]) -> int:
    seconds = sorted(time_to_seconds(item) for item in schedule)
    if len(seconds) == 1:
        return 24 * 60 * 60
    gaps = [later - earlier for earlier, later in zip(seconds, seconds[1:])]
    gaps.append((24 * 60 * 60 - seconds[-1]) + seconds[0])
    return max(gaps)


def time_to_seconds(value: time) -> int:
    return value.hour * 3600 + value.minute * 60 + value.second


def get_validation_timezone(config: BotConfig) -> tzinfo:
    if config.validation_timezone:
        try:
            return ZoneInfo(config.validation_timezone)
        except ZoneInfoNotFoundError:
            logger.warning(
                "Validation timezone %s is not available; using the container local timezone",
                config.validation_timezone,
            )
    return datetime.now().astimezone().tzinfo or timezone.utc


def is_google_auth_error(exc: Exception) -> bool:
    """True when Google rejected the credentials, not for network or server errors.

    Covers an expired or revoked refresh token (google.auth RefreshError, raised
    when the hourly access-token refresh fails) and HTTP 401 from the API.
    """

    if any(cls.__name__ == "RefreshError" for cls in type(exc).__mro__):
        return True
    response = getattr(exc, "resp", None) or getattr(exc, "response", None)
    status = getattr(response, "status", None) or getattr(response, "status_code", None)
    return status == 401


def sanitize_error(exc: Exception) -> str:
    response = getattr(exc, "resp", None) or getattr(exc, "response", None)
    status = getattr(response, "status", None) or getattr(response, "status_code", None)
    reason = getattr(response, "reason", None)
    if status and reason:
        return f"HTTP {status} {reason}"
    if status:
        return f"HTTP {status}"
    # RefreshError carries (message, response_json); the message alone is readable.
    first_arg = exc.args[0] if exc.args and isinstance(exc.args[0], str) else None
    message = (first_arg or str(exc)).replace("\n", " ").strip()
    if not message:
        message = exc.__class__.__name__
    return message[:500]
