from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3

from .calendar_events import NormalizedEvent

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "2"
# Columns added after v1. Old databases get them via ALTER TABLE on startup.
EVENT_COLUMNS_ADDED_IN_V2 = ("self_response_status", "event_type")
# Used when Slack rate-limits without a Retry-After header.
DEFAULT_SLACK_RETRY_AFTER_SECONDS = 30


@dataclass(frozen=True)
class DueReminder:
    event: NormalizedEvent
    offset_minutes: int
    scheduled_for: datetime


@dataclass(frozen=True)
class SlackRateLimitState:
    suppressed_count: int
    warning_after: datetime | None
    last_rate_limited_at: datetime | None
    # Posting pauses only until here (Slack's Retry-After), not for the warning cooldown.
    blocked_until: datetime | None = None


@dataclass(frozen=True)
class GoogleValidationState:
    status: str | None
    last_checked_at: datetime | None
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error: str | None
    last_alerted_status: str | None
    last_alerted_at: datetime | None


@dataclass(frozen=True)
class SlackDeliveryValidationState:
    status: str | None
    last_checked_at: datetime | None
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error: str | None


class SQLiteStateStore:
    """SQLite-backed cache for calendar events, reminders, and sync metadata."""

    def __init__(self, path: str | Path, *, read_only: bool = False):
        self.path = Path(path)
        if read_only:
            # Used by the healthcheck: never creates, migrates, or writes the DB.
            self.conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA busy_timeout = 5000")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        # In WAL mode NORMAL only fsyncs at checkpoints. The DB cannot corrupt;
        # a power loss can only drop the last few commits.
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                title TEXT NOT NULL,
                start TEXT,
                start_utc TEXT,
                end TEXT,
                end_utc TEXT,
                is_all_day INTEGER NOT NULL,
                join_url TEXT,
                location TEXT,
                calendar_url TEXT,
                updated TEXT,
                provider TEXT,
                dial_in_uri TEXT,
                creator_email TEXT,
                self_response_status TEXT,
                event_type TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                cancelled_at TEXT
            );

            CREATE TABLE IF NOT EXISTS reminders (
                event_id TEXT NOT NULL,
                offset_minutes INTEGER NOT NULL,
                scheduled_for TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'sent', 'skipped', 'cancelled')),
                sent_at TEXT,
                skipped_at TEXT,
                cancelled_at TEXT,
                last_error TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (event_id, offset_minutes),
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_reminders_due
                ON reminders(status, scheduled_for);
            CREATE INDEX IF NOT EXISTS idx_events_start_utc
                ON events(start_utc);
            """
        )
        self._add_missing_event_columns()
        self.set_meta("schema_version", SCHEMA_VERSION)
        self.conn.commit()

    def _add_missing_event_columns(self) -> None:
        existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(events)")}
        missing = [column for column in EVENT_COLUMNS_ADDED_IN_V2 if column not in existing]
        for column in missing:
            self.conn.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
        if missing and self.get_sync_token():
            # Cached events have no RSVP/type data yet; one full sync fills it in.
            self.conn.execute("DELETE FROM meta WHERE key = 'next_sync_token'")
            logger.info("Upgraded event cache (added %s); running one full calendar sync", ", ".join(missing))

    def set_meta(self, key: str, value: str) -> None:
        # The WHERE clause skips no-op updates so unchanged values cost no disk write.
        self.conn.execute(
            """
            INSERT INTO meta (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            WHERE meta.value IS NOT excluded.value
            """,
            (key, value),
        )

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def get_sync_token(self) -> str | None:
        return self.get_meta("next_sync_token")

    def set_sync_token(self, sync_token: str) -> None:
        self.set_meta("next_sync_token", sync_token)
        self.conn.commit()

    def clear_sync_token(self) -> None:
        self.conn.execute("DELETE FROM meta WHERE key = ?", ("next_sync_token",))
        self.conn.commit()

    def get_int_meta(self, key: str, default: int = 0) -> int:
        value = self.get_meta(key)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError:
            return default

    def get_slack_rate_limit_state(self) -> SlackRateLimitState:
        return SlackRateLimitState(
            suppressed_count=self.get_int_meta("slack_rate_limit_suppressed_count"),
            warning_after=parse_dt(self.get_meta("slack_rate_limit_warning_after")),
            last_rate_limited_at=parse_dt(self.get_meta("slack_rate_limit_last_at")),
            blocked_until=parse_dt(self.get_meta("slack_rate_limit_blocked_until")),
        )

    def record_slack_rate_limit(
        self,
        when: datetime,
        cooldown_seconds: int,
        retry_after_seconds: int | None = None,
        *,
        suppressed_count: int = 1,
    ) -> None:
        retry_after = retry_after_seconds or DEFAULT_SLACK_RETRY_AFTER_SECONDS
        warning_after = when + timedelta(seconds=max(cooldown_seconds, retry_after))
        total = self.get_int_meta("slack_rate_limit_suppressed_count") + max(suppressed_count, 0)
        self.set_meta("slack_rate_limit_suppressed_count", str(total))
        self.set_meta("slack_rate_limit_blocked_until", utc_iso(when + timedelta(seconds=retry_after)))
        self.set_meta("slack_rate_limit_warning_after", utc_iso(warning_after))
        self.set_meta("slack_rate_limit_last_at", utc_iso(when))
        self.conn.commit()

    def record_suppressed_slack_notification(self, when: datetime, *, count: int = 1) -> None:
        total = self.get_int_meta("slack_rate_limit_suppressed_count") + max(count, 0)
        self.set_meta("slack_rate_limit_suppressed_count", str(total))
        self.set_meta("slack_rate_limit_last_suppressed_at", utc_iso(when))
        self.conn.commit()

    def postpone_slack_rate_limit_warning(
        self,
        when: datetime,
        cooldown_seconds: int,
        retry_after_seconds: int | None = None,
    ) -> None:
        wait_seconds = max(cooldown_seconds, retry_after_seconds or 0)
        self.set_meta("slack_rate_limit_warning_after", utc_iso(when + timedelta(seconds=wait_seconds)))
        self.conn.commit()

    def clear_slack_rate_limit_state(self) -> None:
        self.conn.executemany(
            "DELETE FROM meta WHERE key = ?",
            (
                ("slack_rate_limit_suppressed_count",),
                ("slack_rate_limit_blocked_until",),
                ("slack_rate_limit_warning_after",),
                ("slack_rate_limit_last_at",),
                ("slack_rate_limit_last_suppressed_at",),
            ),
        )
        self.conn.commit()

    def get_google_validation_state(self) -> GoogleValidationState:
        return GoogleValidationState(
            status=text_or_none(self.get_meta("google_validation_status")),
            last_checked_at=parse_dt(self.get_meta("google_validation_last_checked_at")),
            last_success_at=parse_dt(self.get_meta("google_validation_last_success_at")),
            last_failure_at=parse_dt(self.get_meta("google_validation_last_failure_at")),
            last_error=text_or_none(self.get_meta("google_validation_last_error")),
            last_alerted_status=text_or_none(self.get_meta("google_validation_last_alerted_status")),
            last_alerted_at=parse_dt(self.get_meta("google_validation_last_alerted_at")),
        )

    def record_google_validation(self, status: str, checked_at: datetime, error: str | None = None) -> None:
        self.set_meta("google_validation_status", status)
        self.set_meta("google_validation_last_checked_at", utc_iso(checked_at))
        if status == "ok":
            self.set_meta("google_validation_last_success_at", utc_iso(checked_at))
            self.set_meta("google_validation_last_error", "")
        else:
            self.set_meta("google_validation_last_failure_at", utc_iso(checked_at))
            self.set_meta("google_validation_last_error", (error or "")[:500])
        self.conn.commit()

    def mark_google_validation_alerted(self, status: str, alerted_at: datetime) -> None:
        self.set_meta("google_validation_last_alerted_status", status)
        self.set_meta("google_validation_last_alerted_at", utc_iso(alerted_at))
        self.conn.commit()

    def get_slack_delivery_validation_state(self) -> SlackDeliveryValidationState:
        return SlackDeliveryValidationState(
            status=text_or_none(self.get_meta("slack_delivery_validation_status")),
            last_checked_at=parse_dt(self.get_meta("slack_delivery_validation_last_checked_at")),
            last_success_at=parse_dt(self.get_meta("slack_delivery_validation_last_success_at")),
            last_failure_at=parse_dt(self.get_meta("slack_delivery_validation_last_failure_at")),
            last_error=text_or_none(self.get_meta("slack_delivery_validation_last_error")),
        )

    def record_slack_delivery_validation(self, status: str, checked_at: datetime, error: str | None = None) -> None:
        self.set_meta("slack_delivery_validation_status", status)
        self.set_meta("slack_delivery_validation_last_checked_at", utc_iso(checked_at))
        if status == "ok":
            self.set_meta("slack_delivery_validation_last_success_at", utc_iso(checked_at))
            self.set_meta("slack_delivery_validation_last_error", "")
        else:
            self.set_meta("slack_delivery_validation_last_failure_at", utc_iso(checked_at))
            self.set_meta("slack_delivery_validation_last_error", (error or "")[:500])
        self.conn.commit()

    def upsert_event(self, event: NormalizedEvent, seen_at: datetime) -> None:
        values = event_values(event, seen_at)
        self.conn.execute(
            """
            INSERT INTO events (
                id, status, title, start, start_utc, end, end_utc, is_all_day,
                join_url, location, calendar_url, updated, provider, dial_in_uri,
                creator_email, self_response_status, event_type,
                first_seen_at, last_seen_at, cancelled_at
            )
            VALUES (
                :id, :status, :title, :start, :start_utc, :end, :end_utc, :is_all_day,
                :join_url, :location, :calendar_url, :updated, :provider, :dial_in_uri,
                :creator_email, :self_response_status, :event_type,
                :first_seen_at, :last_seen_at, NULL
            )
            ON CONFLICT(id) DO UPDATE SET
                status = excluded.status,
                title = excluded.title,
                start = excluded.start,
                start_utc = excluded.start_utc,
                end = excluded.end,
                end_utc = excluded.end_utc,
                is_all_day = excluded.is_all_day,
                join_url = excluded.join_url,
                location = excluded.location,
                calendar_url = excluded.calendar_url,
                updated = excluded.updated,
                provider = excluded.provider,
                dial_in_uri = excluded.dial_in_uri,
                creator_email = excluded.creator_email,
                self_response_status = excluded.self_response_status,
                event_type = excluded.event_type,
                last_seen_at = excluded.last_seen_at,
                cancelled_at = NULL
            """,
            values,
        )
        self.conn.commit()

    def mark_event_cancelled(self, event: NormalizedEvent, seen_at: datetime) -> None:
        existing = self.get_event(event.id)
        if existing is None:
            self.upsert_event(event, seen_at)
        self.conn.execute(
            """
            UPDATE events
            SET status = 'cancelled',
                updated = COALESCE(?, updated),
                last_seen_at = ?,
                cancelled_at = ?
            WHERE id = ?
            """,
            (event.updated, utc_iso(seen_at), utc_iso(seen_at), event.id),
        )
        self.conn.commit()

    def get_event(self, event_id: str) -> NormalizedEvent | None:
        row = self.conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return event_from_row(row) if row else None

    def list_events(self) -> list[NormalizedEvent]:
        rows = self.conn.execute(
            """
            SELECT * FROM events
            ORDER BY start_utc IS NULL, start_utc, id
            """
        ).fetchall()
        return [event_from_row(row) for row in rows]

    def upsert_reminder(
        self,
        event_id: str,
        offset_minutes: int,
        scheduled_for: datetime,
        updated_at: datetime,
    ) -> None:
        """Create or update one reminder, writing only when something changed.

        'sent' and 'skipped' are final for a given time. They reopen only when
        the event moves so that the reminder time is in the future again.
        """

        scheduled_for_iso = utc_iso(scheduled_for)
        updated_at_iso = utc_iso(updated_at)
        row = self.conn.execute(
            """
            SELECT status, scheduled_for FROM reminders
            WHERE event_id = ? AND offset_minutes = ?
            """,
            (event_id, offset_minutes),
        ).fetchone()
        unchanged = row is not None and row["scheduled_for"] == scheduled_for_iso
        if row and row["status"] in {"sent", "skipped", "pending"} and unchanged:
            return

        if row and (row["status"] == "pending" or (row["status"] in {"sent", "skipped"} and scheduled_for <= updated_at)):
            self.conn.execute(
                """
                UPDATE reminders
                SET scheduled_for = ?, updated_at = ?
                WHERE event_id = ? AND offset_minutes = ?
                """,
                (scheduled_for_iso, updated_at_iso, event_id, offset_minutes),
            )
        else:
            self.conn.execute(
                """
                INSERT INTO reminders (
                    event_id, offset_minutes, scheduled_for, status,
                    sent_at, skipped_at, cancelled_at, last_error, updated_at
                )
                VALUES (?, ?, ?, 'pending', NULL, NULL, NULL, NULL, ?)
                ON CONFLICT(event_id, offset_minutes) DO UPDATE SET
                    scheduled_for = excluded.scheduled_for,
                    status = 'pending',
                    sent_at = NULL,
                    skipped_at = NULL,
                    cancelled_at = NULL,
                    last_error = NULL,
                    updated_at = excluded.updated_at
                """,
                (event_id, offset_minutes, scheduled_for_iso, updated_at_iso),
            )
        self.conn.commit()

    def cancel_reminders(self, event_id: str, when: datetime, reason: str) -> None:
        self.conn.execute(
            """
            UPDATE reminders
            SET status = 'cancelled',
                cancelled_at = ?,
                last_error = ?,
                updated_at = ?
            WHERE event_id = ? AND status NOT IN ('sent', 'cancelled')
            """,
            (utc_iso(when), reason, utc_iso(when), event_id),
        )
        self.conn.commit()

    def due_reminders(self, now: datetime, *, limit: int = 100) -> list[DueReminder]:
        rows = self.conn.execute(
            """
            SELECT
                reminders.offset_minutes,
                reminders.scheduled_for,
                events.*
            FROM reminders
            JOIN events ON events.id = reminders.event_id
            WHERE reminders.status = 'pending'
              AND reminders.scheduled_for <= ?
            ORDER BY reminders.scheduled_for, reminders.offset_minutes
            LIMIT ?
            """,
            (utc_iso(now), limit),
        ).fetchall()
        return [
            DueReminder(
                event=event_from_row(row),
                offset_minutes=int(row["offset_minutes"]),
                scheduled_for=parse_dt(row["scheduled_for"]),
            )
            for row in rows
        ]

    def mark_reminder_sent(self, event_id: str, offset_minutes: int, when: datetime) -> None:
        self.conn.execute(
            """
            UPDATE reminders
            SET status = 'sent',
                sent_at = ?,
                last_error = NULL,
                updated_at = ?
            WHERE event_id = ? AND offset_minutes = ?
            """,
            (utc_iso(when), utc_iso(when), event_id, offset_minutes),
        )
        self.conn.commit()

    def mark_reminder_error(self, event_id: str, offset_minutes: int, error: str, when: datetime) -> None:
        # Retries repeat every poll; skip the write when the error is unchanged.
        self.conn.execute(
            """
            UPDATE reminders
            SET last_error = ?,
                updated_at = ?
            WHERE event_id = ? AND offset_minutes = ? AND status = 'pending'
              AND last_error IS NOT ?
            """,
            (error[:500], utc_iso(when), event_id, offset_minutes, error[:500]),
        )
        self.conn.commit()

    def mark_reminder_skipped(self, event_id: str, offset_minutes: int, reason: str, when: datetime) -> None:
        self.conn.execute(
            """
            UPDATE reminders
            SET status = 'skipped',
                skipped_at = ?,
                last_error = ?,
                updated_at = ?
            WHERE event_id = ? AND offset_minutes = ? AND status = 'pending'
            """,
            (utc_iso(when), reason, utc_iso(when), event_id, offset_minutes),
        )
        self.conn.commit()

    def reminder_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT * FROM reminders
            ORDER BY event_id, offset_minutes
            """
        ).fetchall()

    def cleanup_old_state(self, cutoff: datetime) -> None:
        self.conn.execute(
            """
            DELETE FROM events
            WHERE COALESCE(start_utc, end_utc, cancelled_at, last_seen_at) < ?
            """,
            (utc_iso(cutoff),),
        )
        self.conn.commit()


def event_values(event: NormalizedEvent, seen_at: datetime) -> dict[str, object]:
    return {
        "id": event.id,
        "status": event.status,
        "title": event.title,
        "start": dt_iso(event.start),
        "start_utc": utc_iso(event.start) if event.start else None,
        "end": dt_iso(event.end),
        "end_utc": utc_iso(event.end) if event.end else None,
        "is_all_day": 1 if event.is_all_day else 0,
        "join_url": event.join_url,
        "location": event.location,
        "calendar_url": event.calendar_url,
        "updated": event.updated,
        "provider": event.provider,
        "dial_in_uri": event.dial_in_uri,
        "creator_email": event.creator_email,
        "self_response_status": event.self_response_status,
        "event_type": event.event_type,
        "first_seen_at": utc_iso(seen_at),
        "last_seen_at": utc_iso(seen_at),
    }


def event_from_row(row: sqlite3.Row) -> NormalizedEvent:
    return NormalizedEvent(
        id=row["id"],
        status=row["status"],
        title=row["title"],
        start=parse_dt(row["start"]),
        end=parse_dt(row["end"]),
        is_all_day=bool(row["is_all_day"]),
        join_url=row["join_url"],
        location=row["location"],
        calendar_url=row["calendar_url"],
        updated=row["updated"],
        provider=row["provider"],
        dial_in_uri=row["dial_in_uri"],
        creator_email=row["creator_email"],
        self_response_status=row["self_response_status"],
        event_type=row["event_type"],
    )


def dt_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError("datetime values stored in SQLite must be timezone-aware")
    return value.isoformat()


def utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("datetime values stored in SQLite must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def text_or_none(value: str | None) -> str | None:
    return value or None
