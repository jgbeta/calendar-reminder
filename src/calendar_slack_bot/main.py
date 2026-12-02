from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import math
import signal
import sqlite3
import sys
import time
from typing import Any

from . import __version__
from .auth import load_google_credentials
from .calendar_events import NormalizedEvent, safe_normalize_event
from .config import BotConfig, SCOPES, load_config_from_env, missing_required_settings
from .heartbeat import write_heartbeat
from .message_rendering import (
    render_slack_cancelled,
    render_slack_cancelled_digest,
    render_slack_reminder,
    render_slack_rescheduled,
)
from .slack_client import SlackMessenger
from .state_store import DueReminder, SQLiteStateStore
from .sync import CalendarSyncClient, SyncTokenExpired
from .validation import (
    VALIDATION_FAILED,
    VALIDATION_OK,
    ValidationResult,
    is_google_auth_error,
    mark_google_validation_alerted,
    record_google_validation,
    render_google_validation_failure,
    render_google_validation_recovery,
    render_startup_success,
    sanitize_error,
    should_alert_google_validation,
    should_run_periodic_validation,
    validate_google_calendar,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

REMINDER_OFFSETS_MINUTES = (30, 5)
HISTORY_RETENTION_DAYS = 7
POST_SENT = "sent"
POST_FAILED = "failed"
POST_RATE_LIMITED = "rate_limited"
POST_SUPPRESSED = "suppressed"
POST_DEFERRED = "deferred"
MAX_SLACK_POSTS_PER_SYNC = 10
# Entries Google shows on the calendar that are not meetings to join.
NON_MEETING_EVENT_TYPES = frozenset({"workingLocation", "focusTime", "outOfOffice", "birthday"})
CANCELLATION_SUPPRESSION_REASONS = (
    "outside_horizon",
    "missing_start",
    "past",
    "all_day",
    "ignored_creator",
    "declined",
    "not_meeting",
    "already_cancelled",
    "uncached",
    "other",
)


@dataclass(frozen=True)
class SlackPostResult:
    status: str
    retry_after_seconds: int | None = None


@dataclass(frozen=True)
class GoogleRuntime:
    service: Any
    sync_client: CalendarSyncClient


@dataclass
class CancellationBatch:
    config: BotConfig
    now: datetime
    events: list[NormalizedEvent] = field(default_factory=list)
    total: int = 0
    suppressed: Counter = field(default_factory=Counter)

    def add(self, event: NormalizedEvent) -> None:
        self.total += 1
        self.events.append(event)

    def suppress(self, reason: str) -> None:
        self.total += 1
        self.suppressed[reason if reason in CANCELLATION_SUPPRESSION_REASONS else "other"] += 1

    def flush(self, notifier: SlackNotifier) -> SlackPostResult | None:
        if self.total == 0:
            return None

        result = None
        if len(self.events) == 1:
            result = notifier.post(render_slack_cancelled(self.events[0]))
        elif len(self.events) > 1:
            result = notifier.post(render_slack_cancelled_digest(self.events, self.config.notification_horizon_days))

        logger.info(
            "Cancellation sync summary: total=%s eligible=%s %s slack_status=%s",
            self.total,
            len(self.events),
            " ".join(f"{reason}={self.suppressed[reason]}" for reason in CANCELLATION_SUPPRESSION_REASONS),
            result.status if result else "not_sent",
        )
        return result


class SlackNotifier:
    """Posts Slack messages, pausing only as long as Slack asks after a rate limit.

    One notifier covers one batch of posts (a sync, or one round of reminders).
    After a rate limit the rest of the batch is held back until Slack's
    Retry-After has passed. Dropped messages are counted, and one summary
    warning goes out after SLACK_RATE_LIMIT_WARNING_COOLDOWN_SECONDS.
    """

    def __init__(
        self,
        store: SQLiteStateStore,
        slack: SlackMessenger,
        config: BotConfig,
        now: datetime,
        *,
        max_posts: int | None = None,
    ):
        self.store = store
        self.slack = slack
        self.config = config
        self.now = now
        self.max_posts = max_posts
        self.post_attempts = 0
        self.blocked = False
        self.state_checked = False
        self.max_posts_warning_logged = False

    def post(self, message: str, *, deferrable: bool = False) -> SlackPostResult:
        """Post a message.

        deferrable=True means the caller retries later (reminders). While
        blocked, such a message is returned as POST_DEFERRED and not counted as
        dropped.
        """

        if not self.state_checked:
            self.state_checked = True
            self._check_rate_limit_state()

        if self.blocked:
            if deferrable:
                return SlackPostResult(POST_DEFERRED)
            self.store.record_suppressed_slack_notification(self.now)
            return SlackPostResult(POST_SUPPRESSED)

        result = self._send(message)
        if result.status == POST_RATE_LIMITED:
            self._record_rate_limit(result, dropped=0 if deferrable else 1)
        return result

    def _send(self, message: str) -> SlackPostResult:
        if self.max_posts is not None and self.post_attempts >= self.max_posts:
            # Not a Slack rate limit, so it must not feed the rate-limit warning.
            if not self.max_posts_warning_logged:
                logger.warning(
                    "Slack post safety limit reached for this sync cycle; suppressing further messages limit=%s",
                    self.max_posts,
                )
                self.max_posts_warning_logged = True
            return SlackPostResult(POST_SUPPRESSED)
        self.post_attempts += 1
        result = _post(self.slack, self.config, message)
        record_slack_delivery_result(self.store, result, self.now)
        return result

    def _record_rate_limit(self, result: SlackPostResult, *, dropped: int) -> None:
        self.blocked = True
        self.store.record_slack_rate_limit(
            self.now,
            self.config.slack_rate_limit_warning_cooldown_seconds,
            result.retry_after_seconds,
            suppressed_count=dropped,
        )

    def _check_rate_limit_state(self) -> None:
        state = self.store.get_slack_rate_limit_state()
        if state.blocked_until is not None and self.now < state.blocked_until:
            self.blocked = True
            return
        if state.suppressed_count <= 0:
            return
        if state.warning_after is not None and self.now < state.warning_after:
            # Posting has resumed; only the summary warning waits for the cooldown.
            return

        result = self._send(
            f"Calendar bot hit Slack rate limits and suppressed {state.suppressed_count} notifications."
        )
        if result.status == POST_SENT:
            self.store.clear_slack_rate_limit_state()
        elif result.status == POST_RATE_LIMITED:
            self._record_rate_limit(result, dropped=0)
        else:
            self.store.postpone_slack_rate_limit_warning(
                self.now,
                self.config.slack_rate_limit_warning_cooldown_seconds,
            )


@dataclass
class ReconnectBackoff:
    """Spaces out Google reconnect attempts while credentials or the API fail.

    Each attempt refreshes the OAuth token and records validation state, so
    retrying on every poll would call Google and write to disk every minute
    for as long as the outage lasts. Waits 5, 10, 20, then 30 minutes.
    """

    initial: timedelta = timedelta(minutes=5)
    maximum: timedelta = timedelta(minutes=30)
    delay: timedelta | None = None
    next_attempt_at: datetime | None = None

    def ready(self, now: datetime) -> bool:
        return self.next_attempt_at is None or now >= self.next_attempt_at

    def record(self, now: datetime, *, ok: bool) -> None:
        if ok:
            self.delay = None
            self.next_attempt_at = None
            return
        self.delay = self.initial if self.delay is None else min(self.delay * 2, self.maximum)
        self.next_attempt_at = now + self.delay
        logger.info(
            "Google Calendar unavailable; next reconnect attempt in %s minutes",
            int(self.delay.total_seconds() // 60),
        )


def load_dotenv_file() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    # Real environment variables (docker-compose, shell) win over a stray .env.
    load_dotenv(override=False)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _post(slack: SlackMessenger, config: BotConfig, message: str) -> SlackPostResult:
    """Prepend the @mention if configured and post to Slack, logging failures."""
    summary = (message.splitlines() or [""])[0][:80]
    if config.slack_mention_user_id:
        message = f"<@{config.slack_mention_user_id}>\n{message}"
    try:
        slack.post_message(config.slack_dm_channel_id, message)
    except Exception as exc:
        error = slack_error_code(exc)
        if error == "ratelimited":
            retry_after = slack_retry_after_seconds(exc)
            logger.warning("Slack rate-limited calendar bot notifications; pausing posts retry_after=%s", retry_after)
            return SlackPostResult(POST_RATE_LIMITED, retry_after_seconds=retry_after)
        if error:
            # A Slack API error code says it all; failed reminders retry every poll,
            # so a traceback each time would only flood the log.
            logger.error("Failed to post Slack message: %s", error)
        else:
            logger.exception("Failed to post Slack message")
        return SlackPostResult(POST_FAILED)
    logger.info("Slack message sent: %s", summary)
    return SlackPostResult(POST_SENT)


def slack_error_code(exc: Exception) -> str | None:
    """Return Slack's error code (e.g. 'ratelimited') from a SlackApiError, if any."""

    response = getattr(exc, "response", None)
    if response is None:
        return None
    try:
        return response.get("error")
    except Exception:
        return None


def is_slack_rate_limited(exc: Exception) -> bool:
    return slack_error_code(exc) == "ratelimited"


def slack_retry_after_seconds(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    value = None
    for key in ("Retry-After", "retry-after"):
        if key in headers:
            value = headers[key]
            break
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def record_slack_delivery_result(store: SQLiteStateStore, result: SlackPostResult, now: datetime) -> None:
    """Track Slack delivery health from every real post, writing only on transitions."""

    status = VALIDATION_OK if result.status == POST_SENT else VALIDATION_FAILED
    if store.get_slack_delivery_validation_state().status == status:
        return
    error = None if status == VALIDATION_OK else f"Slack post status: {result.status}"
    store.record_slack_delivery_validation(status, now, error)


def load_google_runtime(config: BotConfig, build_func: Any | None = None) -> GoogleRuntime:
    if build_func is None:
        from googleapiclient.discovery import build as build_func

    creds = load_google_credentials(
        SCOPES,
        credentials_path=config.google_credentials_path,
        token_path=config.google_token_path,
        headless=config.headless,
    )
    calendar_service = build_func("calendar", "v3", credentials=creds)
    return GoogleRuntime(calendar_service, CalendarSyncClient(calendar_service))


def handle_google_validation_result(
    store: SQLiteStateStore,
    slack: SlackMessenger,
    config: BotConfig,
    result: ValidationResult,
    *,
    startup: bool = False,
) -> bool:
    previous_state = store.get_google_validation_state()
    record_google_validation(store, result)
    notifier = SlackNotifier(store, slack, config, result.checked_at)

    if result.ok:
        logger.info("Google Calendar validation succeeded for calendar %s", config.calendar_id)
        if startup:
            post_result = notifier.post(render_startup_success(config))
            if post_result.status == POST_SENT:
                mark_google_validation_alerted(store, result)
        elif previous_state.status == VALIDATION_FAILED or previous_state.last_alerted_status == VALIDATION_FAILED:
            post_result = notifier.post(render_google_validation_recovery(config))
            if post_result.status == POST_SENT:
                mark_google_validation_alerted(store, result)
        return True

    logger.error(
        "Google Calendar validation failed for calendar %s: %s",
        config.calendar_id,
        result.error or "unknown error",
    )
    if startup or should_alert_google_validation(store, result):
        post_result = notifier.post(render_google_validation_failure(config, result, startup=startup))
        if post_result.status == POST_SENT:
            mark_google_validation_alerted(store, result)
    return False


def initialize_google_runtime(
    config: BotConfig,
    store: SQLiteStateStore,
    slack: SlackMessenger,
    now: datetime,
    *,
    startup: bool = False,
    build_func: Any | None = None,
) -> GoogleRuntime | None:
    try:
        runtime = load_google_runtime(config, build_func)
    except Exception as exc:
        result = ValidationResult(VALIDATION_FAILED, now, sanitize_error(exc))
        handle_google_validation_result(store, slack, config, result, startup=startup)
        return None

    result = validate_google_calendar(runtime.service, config.calendar_id, now)
    if handle_google_validation_result(store, slack, config, result, startup=startup):
        return runtime
    return None


def run_periodic_google_validation(
    runtime: GoogleRuntime,
    store: SQLiteStateStore,
    slack: SlackMessenger,
    config: BotConfig,
    now: datetime,
) -> bool:
    result = validate_google_calendar(runtime.service, config.calendar_id, now)
    return handle_google_validation_result(store, slack, config, result)


def notification_horizon_end(now: datetime, config: BotConfig) -> datetime:
    return now + timedelta(days=config.notification_horizon_days)


def is_ignored_creator(event: NormalizedEvent, config: BotConfig) -> bool:
    if not event.creator_email:
        return False
    return event.creator_email.strip().lower() in config.ignored_creator_emails


def is_declined(event: NormalizedEvent) -> bool:
    return event.self_response_status == "declined"


def is_meeting(event: NormalizedEvent) -> bool:
    return event.event_type not in NON_MEETING_EVENT_TYPES


def is_future_actionable_event(event: NormalizedEvent, config: BotConfig, now: datetime) -> bool:
    return (
        event.status != "cancelled"
        and not event.is_all_day
        and event.start is not None
        and event.start > now
        and not is_ignored_creator(event, config)
        and not is_declined(event)
        and is_meeting(event)
    )


def is_within_notification_horizon(event: NormalizedEvent, config: BotConfig, now: datetime) -> bool:
    return event.start is not None and now < event.start <= notification_horizon_end(now, config)


def is_event_eligible_for_reminders(event: NormalizedEvent, config: BotConfig, now: datetime) -> bool:
    return is_future_actionable_event(event, config, now) and is_within_notification_horizon(event, config, now)


def is_reschedule_notifiable(old_event: NormalizedEvent, event: NormalizedEvent, config: BotConfig, now: datetime) -> bool:
    if not is_future_actionable_event(old_event, config, now):
        return False
    if not is_future_actionable_event(event, config, now):
        return False
    return is_within_notification_horizon(old_event, config, now) or is_within_notification_horizon(event, config, now)


def cancellation_notification_event(
    event: NormalizedEvent,
    old_event: NormalizedEvent | None,
    config: BotConfig,
    now: datetime,
    *,
    full_sync: bool = False,
) -> tuple[NormalizedEvent | None, str | None]:
    if old_event is not None and old_event.status == "cancelled":
        return None, "already_cancelled"
    if old_event is None and full_sync:
        # A full sync replays every deletion Google still remembers. Without a
        # cached copy we cannot tell a new cancellation from one made long ago.
        return None, "uncached"

    candidate = old_event or event
    if candidate.start is None:
        return None, "missing_start"
    if candidate.is_all_day:
        return None, "all_day"
    if candidate.start <= now:
        return None, "past"
    if is_ignored_creator(candidate, config):
        return None, "ignored_creator"
    if is_declined(candidate):
        return None, "declined"
    if not is_meeting(candidate):
        return None, "not_meeting"
    if not is_within_notification_horizon(candidate, config, now):
        return None, "outside_horizon"
    return candidate, None


def record_cancelled_event_notification(
    event: NormalizedEvent,
    old_event: NormalizedEvent | None,
    notifier: SlackNotifier,
    config: BotConfig,
    now: datetime,
    cancellation_batch: CancellationBatch | None,
    *,
    full_sync: bool = False,
) -> None:
    notification_event, reason = cancellation_notification_event(event, old_event, config, now, full_sync=full_sync)
    if notification_event is None:
        logger.info("Suppressed cancellation notification event_id=%s reason=%s", event.id, reason)
        if cancellation_batch is not None:
            cancellation_batch.suppress(reason or "other")
        return

    if cancellation_batch is not None:
        cancellation_batch.add(notification_event)
        return

    notifier.post(render_slack_cancelled(notification_event))


def reconcile_event_reminders(
    store: SQLiteStateStore,
    event: NormalizedEvent,
    config: BotConfig,
    now: datetime,
    offsets_minutes: tuple[int, ...] = REMINDER_OFFSETS_MINUTES,
) -> None:
    if not is_event_eligible_for_reminders(event, config, now):
        store.cancel_reminders(event.id, now, "event is not eligible for reminders")
        return

    for offset in offsets_minutes:
        scheduled_for = event.start - timedelta(minutes=offset)
        store.upsert_reminder(event.id, offset, scheduled_for, now)


def reconcile_cached_events(store: SQLiteStateStore, config: BotConfig, now: datetime) -> None:
    for event in store.list_events():
        reconcile_event_reminders(store, event, config, now)


def handle_synced_event(
    raw_event: dict,
    store: SQLiteStateStore,
    notifier: SlackNotifier,
    config: BotConfig,
    now: datetime,
    cancellation_batch: CancellationBatch | None = None,
    *,
    full_sync: bool = False,
) -> None:
    event = safe_normalize_event(raw_event)
    if event is None:
        return

    old_event = store.get_event(event.id)

    if event.status == "cancelled":
        store.mark_event_cancelled(event, now)
        store.cancel_reminders(event.id, now, "event cancelled")
        record_cancelled_event_notification(
            event, old_event, notifier, config, now, cancellation_batch, full_sync=full_sync
        )
        return

    store.upsert_event(event, now)
    reconcile_event_reminders(store, event, config, now)

    if old_event is not None and old_event.start != event.start and is_reschedule_notifiable(old_event, event, config, now):
        notifier.post(render_slack_rescheduled(event, old_event.start))


def sync_calendar_once(
    store: SQLiteStateStore,
    sync_client: CalendarSyncClient,
    notifier: SlackNotifier,
    config: BotConfig,
    now: datetime,
) -> None:
    sync_token = store.get_sync_token()
    full_sync = not sync_token
    if sync_token:
        result = sync_client.incremental_sync(sync_token, calendar_id=config.calendar_id)
    else:
        result = sync_client.full_sync(calendar_id=config.calendar_id)

    cancellation_batch = CancellationBatch(config, now)
    try:
        for raw_event in result.events:
            event_id = raw_event.get("id")
            if not event_id:
                continue
            handle_synced_event(raw_event, store, notifier, config, now, cancellation_batch, full_sync=full_sync)
    finally:
        # Events in the batch are already stored as cancelled; if a later event
        # fails, the retried page would see them as already_cancelled, so the
        # notice has to go out now. The token is not advanced on failure.
        cancellation_batch.flush(notifier)
    store.set_sync_token(result.next_sync_token)


def process_due_reminders(store: SQLiteStateStore, notifier: SlackNotifier, config: BotConfig, now: datetime) -> None:
    due_by_event: dict[str, list[DueReminder]] = {}
    for reminder in store.due_reminders(now):
        due_by_event.setdefault(reminder.event.id, []).append(reminder)

    for reminders in due_by_event.values():
        event = reminders[0].event
        if not is_event_eligible_for_reminders(event, config, now):
            for reminder in reminders:
                store.mark_reminder_skipped(event.id, reminder.offset_minutes, "event is no longer eligible", now)
            continue

        # After downtime several offsets can be due at once; only send the one
        # closest to the start, and state the real time left.
        reminder = min(reminders, key=lambda item: item.offset_minutes)
        for stale in reminders:
            if stale is not reminder:
                store.mark_reminder_skipped(event.id, stale.offset_minutes, "superseded by a later reminder", now)

        minutes_left = max(1, math.ceil((event.start - now).total_seconds() / 60))
        message = render_slack_reminder(event, min(reminder.offset_minutes, minutes_left))
        result = notifier.post(message, deferrable=True)
        if result.status == POST_SENT:
            store.mark_reminder_sent(event.id, reminder.offset_minutes, now)
        elif result.status in {POST_RATE_LIMITED, POST_DEFERRED}:
            # Stays pending: the next poll retries once Slack's wait has passed.
            store.mark_reminder_error(event.id, reminder.offset_minutes, "Slack rate limited; will retry", now)
        else:
            store.mark_reminder_error(event.id, reminder.offset_minutes, "Slack post failed", now)


def run_cycle(
    config: BotConfig,
    store: SQLiteStateStore,
    slack: SlackMessenger,
    runtime: GoogleRuntime | None,
    loop_now: datetime,
    reconnect: ReconnectBackoff | None = None,
) -> GoogleRuntime | None:
    """Run one poll iteration and return the (possibly reset) Google runtime.

    Without a reconnect backoff, a missing runtime is retried on every call.
    """

    if runtime is None:
        if reconnect is None or reconnect.ready(loop_now):
            runtime = initialize_google_runtime(config, store, slack, loop_now)
            if reconnect is not None:
                reconnect.record(loop_now, ok=runtime is not None)
    elif should_run_periodic_validation(store, config, loop_now):
        if not run_periodic_google_validation(runtime, store, slack, config, loop_now):
            runtime = None
            if reconnect is not None:
                reconnect.record(loop_now, ok=False)

    if runtime is not None:
        try:
            sync_notifier = SlackNotifier(
                store,
                slack,
                config,
                loop_now,
                max_posts=MAX_SLACK_POSTS_PER_SYNC,
            )
            sync_calendar_once(store, runtime.sync_client, sync_notifier, config, loop_now)
        except SyncTokenExpired:
            logger.warning("Sync token expired. Clearing only the token; cached events/reminders remain in SQLite.")
            store.clear_sync_token()
        except Exception as exc:
            if not is_google_auth_error(exc):
                logger.exception("Calendar sync failed")
            else:
                # The hourly token refresh happens inside the sync call, so this is
                # where an expired or revoked token shows up while the bot runs.
                # Alert now instead of waiting for the next scheduled validation.
                result = ValidationResult(VALIDATION_FAILED, loop_now, sanitize_error(exc))
                handle_google_validation_result(store, slack, config, result)
                runtime = None
                if reconnect is not None:
                    reconnect.record(loop_now, ok=False)

    try:
        reminder_now = utc_now()
        reminder_notifier = SlackNotifier(store, slack, config, reminder_now)
        reconcile_cached_events(store, config, reminder_now)
        process_due_reminders(store, reminder_notifier, config, reminder_now)
        store.cleanup_old_state(reminder_now - timedelta(days=HISTORY_RETENTION_DAYS))
        write_heartbeat(config.heartbeat_path, utc_now())
    except Exception:
        logger.exception("Reminder processing failed")
    return runtime


def log_runtime_config(config: BotConfig) -> None:
    schedule = ",".join(item.strftime("%H:%M:%S") for item in config.validation_schedule_local_times)
    logger.info(
        "Calendar bot runtime version=%s build_ref=%s source=%s calendar_id=%s "
        "notification_horizon_days=%s db_path=%s validation_schedule=%s validation_timezone=%s",
        __version__,
        config.calendar_bot_build_ref,
        __file__,
        config.calendar_id,
        config.notification_horizon_days,
        config.calendar_bot_db_path,
        schedule,
        config.validation_timezone or "local",
    )


class StopSignal:
    """Set by SIGTERM/SIGINT (docker stop, Ctrl+C); sleeps wake up within a second."""

    def __init__(self) -> None:
        self.stopped = False

    def install(self) -> None:
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)

    def _stop(self, signum, frame) -> None:  # noqa: ARG002
        self.stopped = True
        logger.info("Received signal %s; stopping", signum)

    def sleep(self, seconds: int) -> None:
        for _ in range(seconds):
            if self.stopped:
                return
            time.sleep(1)


class StartupError(Exception):
    pass


def open_startup_resources(config: BotConfig) -> SQLiteStateStore:
    missing = missing_required_settings(config)
    if missing:
        raise StartupError("Missing required setting(s): " + "; ".join(missing))
    try:
        return SQLiteStateStore(config.calendar_bot_db_path)
    except (OSError, sqlite3.Error) as exc:
        raise StartupError(
            f"Cannot open the state database at {config.calendar_bot_db_path}: {exc}. "
            "Check that the data folder exists and is writable by the container user."
        ) from exc


def wait_after_startup_error(error: Exception, stop: StopSignal) -> int:
    # Exiting would make Docker restart the container in a loop, and log viewers
    # that follow a running container (Unraid's "Logs" window) close instantly.
    # Staying up keeps the reason on screen; the healthcheck reports unhealthy.
    logger.error("Calendar bot cannot start: %s", error)
    logger.error(
        "Fix the setting in .env (or the container's environment variables), then restart "
        "the container. The bot stays idle until then."
    )
    while not stop.stopped:
        stop.sleep(3600)
    return 1


def main() -> int:
    stop = StopSignal()
    stop.install()
    load_dotenv_file()
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

    try:
        config = load_config_from_env()
        store = open_startup_resources(config)
    except (ValueError, StartupError) as exc:
        return wait_after_startup_error(exc, stop)

    log_runtime_config(config)
    slack = SlackMessenger(config.slack_bot_token)
    started_at = utc_now()
    try:
        runtime = initialize_google_runtime(config, store, slack, started_at, startup=True)
        reconnect = ReconnectBackoff()
        if runtime is None:
            reconnect.record(started_at, ok=False)
        while not stop.stopped:
            runtime = run_cycle(config, store, slack, runtime, utc_now(), reconnect)
            stop.sleep(config.poll_seconds)
    finally:
        store.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
