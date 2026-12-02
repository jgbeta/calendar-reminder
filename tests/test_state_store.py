import _path  # noqa: F401
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from calendar_slack_bot.calendar_events import normalize_event
from calendar_slack_bot.heartbeat import read_heartbeat, write_heartbeat
from calendar_slack_bot.state_store import SQLiteStateStore


class SQLiteStateStoreTests(unittest.TestCase):
    def make_store(self, tmpdir):
        return SQLiteStateStore(Path(tmpdir) / "state.sqlite")

    def test_upsert_event_preserves_local_start_and_due_reminder(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event({
            "id": "event-1",
            "summary": "Soon",
            "start": {"dateTime": "2026-06-02T10:10:00+00:00"},
            "end": {"dateTime": "2026-06-02T10:40:00+00:00"},
            "creator": {"email": "host@example.com"},
        })

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                store.upsert_reminder(event.id, 30, event.start - timedelta(minutes=30), now)

                saved = store.get_event(event.id)
                self.assertEqual(saved.start.isoformat(), "2026-06-02T10:10:00+00:00")
                due = store.due_reminders(now)
                self.assertEqual(len(due), 1)
                self.assertEqual(due[0].event.id, "event-1")
                self.assertEqual(due[0].offset_minutes, 30)
            finally:
                store.close()

    def test_sent_reminder_is_not_reopened_by_reconcile(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event({
            "id": "event-1",
            "summary": "Later",
            "start": {"dateTime": "2026-06-02T11:00:00+00:00"},
            "end": {"dateTime": "2026-06-02T11:30:00+00:00"},
        })

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                store.upsert_reminder(event.id, 30, event.start - timedelta(minutes=30), now)
                store.mark_reminder_sent(event.id, 30, now)
                store.upsert_reminder(event.id, 30, event.start - timedelta(minutes=30), now)

                rows = store.reminder_rows()
                self.assertEqual(rows[0]["status"], "sent")
            finally:
                store.close()

    def test_sent_reminder_reopens_when_event_moves_to_a_future_time(self):
        now = datetime(2026, 6, 2, 10, 35, tzinfo=timezone.utc)
        sent_at = datetime(2026, 6, 2, 10, 30, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event({
                    "id": "event-1",
                    "start": {"dateTime": "2026-06-02T11:00:00+00:00"},
                }), now)
                store.upsert_reminder("event-1", 30, sent_at, sent_at)
                store.mark_reminder_sent("event-1", 30, sent_at)

                # Moved 5 minutes earlier: new reminder time is in the past, keep it sent.
                store.upsert_reminder("event-1", 30, sent_at - timedelta(minutes=5), now)
                self.assertEqual(store.reminder_rows()[0]["status"], "sent")

                # Pushed to tomorrow: the reminder must fire again.
                store.upsert_reminder("event-1", 30, sent_at + timedelta(days=1), now)
                self.assertEqual(store.reminder_rows()[0]["status"], "pending")
            finally:
                store.close()

    def test_unchanged_reconcile_does_not_write(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event({"id": "event-1", "start": {"dateTime": "2026-06-02T11:00:00+00:00"}})

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                store.upsert_reminder(event.id, 30, event.start - timedelta(minutes=30), now)
                store.set_sync_token("token-1")
                store.cancel_reminders("event-2", now, "missing")
                before = store.conn.total_changes

                store.upsert_reminder(event.id, 30, event.start - timedelta(minutes=30), now + timedelta(minutes=1))
                store.set_sync_token("token-1")
                store.cleanup_old_state(now - timedelta(days=7))

                self.assertEqual(store.conn.total_changes, before)
            finally:
                store.close()

    def test_v1_database_gains_event_columns_and_resyncs_once(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "state.sqlite"
            store = SQLiteStateStore(db_path)
            store.upsert_event(normalize_event({
                "id": "event-1",
                "summary": "Kept",
                "start": {"dateTime": "2026-06-02T11:00:00+00:00"},
            }), now)
            store.set_sync_token("sync-1")
            store.close()
            # Recreate the v1 layout, before the RSVP/type columns existed.
            conn = sqlite3.connect(db_path)
            conn.execute("ALTER TABLE events DROP COLUMN self_response_status")
            conn.execute("ALTER TABLE events DROP COLUMN event_type")
            conn.commit()
            conn.close()

            store = SQLiteStateStore(db_path)
            try:
                self.assertIsNone(store.get_sync_token())
                self.assertEqual(store.get_event("event-1").title, "Kept")
                store.set_sync_token("sync-2")
            finally:
                store.close()
            store = SQLiteStateStore(db_path)
            try:
                self.assertEqual(store.get_sync_token(), "sync-2")
            finally:
                store.close()

    def test_event_rsvp_and_type_round_trip(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event({
                    "id": "event-1",
                    "start": {"dateTime": "2026-06-02T11:00:00+00:00"},
                    "eventType": "focusTime",
                    "attendees": [{"email": "me@example.com", "self": True, "responseStatus": "declined"}],
                }), now)
                event = store.get_event("event-1")
                self.assertEqual(event.self_response_status, "declined")
                self.assertEqual(event.event_type, "focusTime")
            finally:
                store.close()

    def test_repeated_reminder_error_does_not_rewrite_row(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event({
                    "id": "event-1",
                    "start": {"dateTime": "2026-06-02T10:10:00+00:00"},
                }), now)
                store.upsert_reminder("event-1", 5, now + timedelta(minutes=5), now)
                store.mark_reminder_error("event-1", 5, "Slack post failed", now)
                before = store.conn.total_changes
                store.mark_reminder_error("event-1", 5, "Slack post failed", now + timedelta(minutes=1))
                self.assertEqual(store.conn.total_changes, before)
            finally:
                store.close()

    def test_cleanup_removes_events_older_than_a_week(self):
        now = datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc)
        old_event = normalize_event({
            "id": "old",
            "summary": "Old",
            "start": {"dateTime": "2026-06-01T10:00:00+00:00"},
            "end": {"dateTime": "2026-06-01T10:30:00+00:00"},
        })
        new_event = normalize_event({
            "id": "new",
            "summary": "New",
            "start": {"dateTime": "2026-06-09T10:00:00+00:00"},
            "end": {"dateTime": "2026-06-09T10:30:00+00:00"},
        })

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(old_event, now)
                store.upsert_event(new_event, now)
                store.cleanup_old_state(now - timedelta(days=7))

                self.assertIsNone(store.get_event("old"))
                self.assertIsNotNone(store.get_event("new"))
            finally:
                store.close()


    def test_clearing_sync_token_preserves_cached_events_and_reminders(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event({
            "id": "event-1",
            "summary": "Cached",
            "start": {"dateTime": "2026-06-02T11:00:00+00:00"},
            "end": {"dateTime": "2026-06-02T11:30:00+00:00"},
        })

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.set_sync_token("sync-1")
                store.upsert_event(event, now)
                store.upsert_reminder(event.id, 30, event.start - timedelta(minutes=30), now)
                store.clear_sync_token()

                self.assertIsNone(store.get_sync_token())
                self.assertEqual(store.get_event("event-1").title, "Cached")
                self.assertEqual(store.reminder_rows()[0]["status"], "pending")
            finally:
                store.close()

    def test_heartbeat_round_trips_through_file(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "shm" / "heartbeat"
            self.assertIsNone(read_heartbeat(path))
            write_heartbeat(path, now)
            self.assertEqual(read_heartbeat(path), now)

    def test_read_only_store_does_not_write(self):
        now = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            writer = self.make_store(tmpdir)
            try:
                writer.record_google_validation("ok", now)
                reader = SQLiteStateStore(Path(tmpdir) / "state.sqlite", read_only=True)
                try:
                    self.assertEqual(reader.get_google_validation_state().status, "ok")
                    with self.assertRaises(sqlite3.OperationalError):
                        reader.set_meta("x", "y")
                finally:
                    reader.close()
            finally:
                writer.close()

    def test_validation_state_round_trips(self):
        now = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.record_google_validation("failed", now, "HTTP 401 Unauthorized")
                store.mark_google_validation_alerted("failed", now)
                store.record_slack_delivery_validation("ok", now)

                google = store.get_google_validation_state()
                slack = store.get_slack_delivery_validation_state()
                self.assertEqual(google.status, "failed")
                self.assertEqual(google.last_checked_at, now)
                self.assertEqual(google.last_error, "HTTP 401 Unauthorized")
                self.assertEqual(google.last_alerted_status, "failed")
                self.assertEqual(slack.status, "ok")
                self.assertEqual(slack.last_success_at, now)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
