import _path  # noqa: F401
import logging
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from calendar_slack_bot.calendar_events import normalize_event
from calendar_slack_bot.config import BotConfig
from calendar_slack_bot.heartbeat import read_heartbeat
from calendar_slack_bot.main import (
    GoogleRuntime,
    ReconnectBackoff,
    SlackNotifier,
    _post,
    handle_synced_event,
    process_due_reminders,
    reconcile_cached_events,
    run_cycle,
    sync_calendar_once,
)
from calendar_slack_bot.state_store import SQLiteStateStore
from calendar_slack_bot.sync import SyncResult


class FakeSlackResponse(dict):
    def __init__(self, *args, headers=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.headers = headers or {}


class FakeRateLimitedError(Exception):
    def __init__(self, retry_after="1"):
        super().__init__("ratelimited")
        self.response = FakeSlackResponse({"error": "ratelimited"}, headers={"Retry-After": retry_after})


class FakeSlack:
    def __init__(self, fail=False, rate_limit_on=()):
        self.fail = fail
        self.rate_limit_on = set(rate_limit_on)
        self.messages = []
        self.calls = 0

    def post_message(self, channel, text):
        self.calls += 1
        if self.calls in self.rate_limit_on:
            raise FakeRateLimitedError()
        if self.fail:
            raise RuntimeError("Slack unavailable")
        self.messages.append((channel, text))
        return {"ok": True}


class FakeSyncClient:
    def __init__(self, events):
        self.events = events
        self.calls = []

    def full_sync(self, calendar_id="primary"):
        self.calls.append(("full", calendar_id))
        return SyncResult(events=list(self.events), next_sync_token="sync-1")

    def incremental_sync(self, sync_token, calendar_id="primary"):
        self.calls.append(("incremental", calendar_id, sync_token))
        return SyncResult(events=list(self.events), next_sync_token="sync-2")


def make_config(*, ignored=(), cooldown_seconds=900, horizon_days=7):
    return BotConfig(
        calendar_id="primary",
        poll_seconds=60,
        google_credentials_path=Path("credentials.json"),
        google_token_path=Path("token.json"),
        calendar_bot_db_path=Path("calendar-bot.sqlite"),
        slack_bot_token="xoxb-test",
        slack_dm_channel_id="C123",
        headless=True,
        ignored_creator_emails=frozenset(email.lower() for email in ignored),
        slack_mention_user_id=None,
        slack_rate_limit_warning_cooldown_seconds=cooldown_seconds,
        notification_horizon_days=horizon_days,
        validation_schedule_local_times=(time(6, 0), time(18, 0)),
        validation_timezone="UTC",
        calendar_bot_build_ref="test-build",
    )


def make_raw(event_id, summary, starts_at, *, creator="host@example.com"):
    return {
        "id": event_id,
        "summary": summary,
        "start": {"dateTime": starts_at.isoformat()},
        "end": {"dateTime": (starts_at + timedelta(minutes=30)).isoformat()},
        "creator": {"email": creator},
    }


def make_cancelled_raw(event_id, *, starts_at=None, summary="Cancelled", creator="host@example.com"):
    raw = {
        "id": event_id,
        "status": "cancelled",
        "summary": summary,
        "creator": {"email": creator},
    }
    if starts_at is not None:
        raw["originalStartTime"] = {"dateTime": starts_at.isoformat()}
    return raw


class MainReminderFlowTests(unittest.TestCase):
    def make_store(self, tmpdir):
        return SQLiteStateStore(Path(tmpdir) / "state.sqlite")

    def make_notifier(self, store, slack, config, now):
        return SlackNotifier(store, slack, config, now)

    def test_reconcile_sends_missed_reminder_before_event_start(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Soon", now + timedelta(minutes=10)))
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)
                process_due_reminders(store, self.make_notifier(store, FakeSlack(), config, now), config, now)

                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(rows[30]["status"], "sent")
                self.assertEqual(rows[5]["status"], "pending")
            finally:
                store.close()

    def test_slack_failure_leaves_due_reminder_pending_for_retry(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Soon", now + timedelta(minutes=10)))
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)
                process_due_reminders(store, self.make_notifier(store, FakeSlack(fail=True), config, now), config, now)

                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(rows[30]["status"], "pending")
                self.assertEqual(rows[30]["last_error"], "Slack post failed")
            finally:
                store.close()

    def test_rate_limited_reminder_stays_pending_and_is_not_counted_as_dropped(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Soon", now + timedelta(minutes=10)))
        config = make_config(cooldown_seconds=900)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)
                process_due_reminders(store, self.make_notifier(store, FakeSlack(rate_limit_on=(1,)), config, now), config, now)

                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(rows[30]["status"], "pending")
                self.assertEqual(rows[30]["last_error"], "Slack rate limited; will retry")
                self.assertEqual(store.get_slack_rate_limit_state().suppressed_count, 0)
            finally:
                store.close()

    def test_ignored_creator_does_not_create_or_send_reminders(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Ignored", now + timedelta(minutes=10), creator="HOST@example.com"))
        config = make_config(ignored=("host@example.com",))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)
                slack = FakeSlack()
                process_due_reminders(store, self.make_notifier(store, slack, config, now), config, now)

                self.assertEqual(store.reminder_rows(), [])
                self.assertEqual(slack.messages, [])
            finally:
                store.close()

    def test_event_outside_horizon_is_cached_without_reminder_rows(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Next month", now + timedelta(days=8)))
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)

                self.assertEqual(store.get_event("event-1").title, "Next month")
                self.assertEqual(store.reminder_rows(), [])
            finally:
                store.close()

    def test_custom_horizon_includes_later_event(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Eight days out", now + timedelta(days=8)))
        config = make_config(horizon_days=8)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)

                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(set(rows), {5, 30})
            finally:
                store.close()

    def test_event_entering_horizon_gets_reminder_rows(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        event = normalize_event(make_raw("event-1", "Soon enough", now + timedelta(days=8)))
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)
                self.assertEqual(store.reminder_rows(), [])

                later = now + timedelta(days=1)
                reconcile_cached_events(store, config, later)
                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(set(rows), {5, 30})
                self.assertTrue(all(row["status"] == "pending" for row in rows.values()))
            finally:
                store.close()

    def test_reschedule_updates_state_and_sends_one_notice(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        old_event = normalize_event(make_raw("event-1", "Planning", now + timedelta(hours=1)))
        new_raw = make_raw("event-1", "Planning", now + timedelta(hours=1, minutes=30))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(old_event, now)
                slack = FakeSlack()
                handle_synced_event(new_raw, store, self.make_notifier(store, slack, config, now), config, now)

                self.assertEqual(store.get_event("event-1").start.isoformat(), new_raw["start"]["dateTime"])
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("pushed back by 30 min", slack.messages[0][1])
            finally:
                store.close()

    def test_reschedule_outside_horizon_is_suppressed(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        old_event = normalize_event(make_raw("event-1", "Planning", now + timedelta(days=8)))
        new_raw = make_raw("event-1", "Planning", now + timedelta(days=9))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(old_event, now)
                slack = FakeSlack()
                handle_synced_event(new_raw, store, self.make_notifier(store, slack, config, now), config, now)

                self.assertEqual(store.get_event("event-1").start.isoformat(), new_raw["start"]["dateTime"])
                self.assertEqual(slack.messages, [])
            finally:
                store.close()

    def test_cancelled_event_within_horizon_notifies_from_old_event(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        event = normalize_event(make_raw("event-1", "Planning", now + timedelta(hours=1)))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                reconcile_cached_events(store, config, now)
                slack = FakeSlack()
                handle_synced_event({"id": "event-1", "status": "cancelled"}, store, self.make_notifier(store, slack, config, now), config, now)

                self.assertEqual(store.get_event("event-1").status, "cancelled")
                self.assertTrue(all(row["status"] == "cancelled" for row in store.reminder_rows()))
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event Deleted", slack.messages[0][1])
            finally:
                store.close()

    def test_cancelled_event_inside_custom_horizon_is_notified(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config(horizon_days=8)
        event = normalize_event(make_raw("event-1", "Future planning", now + timedelta(days=8)))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                slack = FakeSlack()
                handle_synced_event({"id": "event-1", "status": "cancelled"}, store, self.make_notifier(store, slack, config, now), config, now)

                self.assertEqual(store.get_event("event-1").status, "cancelled")
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event Deleted", slack.messages[0][1])
            finally:
                store.close()

    def test_cancelled_event_outside_horizon_is_not_notified(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        event = normalize_event(make_raw("event-1", "Future planning", now + timedelta(days=8)))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                slack = FakeSlack()
                handle_synced_event({"id": "event-1", "status": "cancelled"}, store, self.make_notifier(store, slack, config, now), config, now)

                self.assertEqual(store.get_event("event-1").status, "cancelled")
                self.assertEqual(slack.messages, [])
            finally:
                store.close()

    def test_bulk_recurring_cancellations_only_notify_within_horizon(self):
        now = datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        starts = [now + timedelta(days=1), now + timedelta(days=3), now + timedelta(days=8), now + timedelta(days=30)]

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                for index, starts_at in enumerate(starts):
                    store.upsert_event(normalize_event(make_raw(f"event-{index}", "Recurring", starts_at)), now)

                slack = FakeSlack()
                notifier = self.make_notifier(store, slack, config, now)
                for index in range(len(starts)):
                    handle_synced_event({"id": f"event-{index}", "status": "cancelled"}, store, notifier, config, now)

                self.assertEqual(len(slack.messages), 2)
                self.assertTrue(all("Event Deleted" in message for _, message in slack.messages))
                self.assertTrue(all(store.get_event(f"event-{index}").status == "cancelled" for index in range(len(starts))))
            finally:
                store.close()

    def test_cancelled_recurring_event_two_years_ahead_is_suppressed_from_original_start(self):
        now = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                slack = FakeSlack()
                sync_calendar_once(
                    store,
                    FakeSyncClient([make_cancelled_raw("future-recurring", starts_at=now + timedelta(days=730))]),
                    self.make_notifier(store, slack, config, now),
                    config,
                    now,
                )

                self.assertEqual(slack.messages, [])
                self.assertEqual(store.get_event("future-recurring").status, "cancelled")
            finally:
                store.close()

    def test_cancelled_event_without_cache_or_start_is_never_notified(self):
        now = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                slack = FakeSlack()
                sync_calendar_once(
                    store,
                    FakeSyncClient([make_cancelled_raw("unknown-cancelled")]),
                    self.make_notifier(store, slack, config, now),
                    config,
                    now,
                )

                self.assertEqual(slack.messages, [])
                self.assertEqual(store.get_event("unknown-cancelled").status, "cancelled")
            finally:
                store.close()

    def test_sync_batches_multiple_near_term_cancellations_into_one_digest(self):
        now = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("event-1", "Planning", now + timedelta(days=1))), now)
                store.upsert_event(normalize_event(make_raw("event-2", "Retro", now + timedelta(days=2))), now)
                slack = FakeSlack()

                sync_calendar_once(
                    store,
                    FakeSyncClient([
                        make_cancelled_raw("event-1"),
                        make_cancelled_raw("event-2"),
                    ]),
                    self.make_notifier(store, slack, config, now),
                    config,
                    now,
                )

                self.assertEqual(len(slack.messages), 1)
                self.assertIn("2 events deleted within the next 7 days", slack.messages[0][1])
                self.assertIn("Planning", slack.messages[0][1])
                self.assertIn("Retro", slack.messages[0][1])
            finally:
                store.close()

    def test_sync_suppresses_all_outside_horizon_cancellations_without_slack_calls(self):
        now = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                for index in range(3):
                    store.upsert_event(
                        normalize_event(make_raw(f"event-{index}", "Far future", now + timedelta(days=30 + index))),
                        now,
                    )
                slack = FakeSlack()

                sync_calendar_once(
                    store,
                    FakeSyncClient([make_cancelled_raw(f"event-{index}") for index in range(3)]),
                    self.make_notifier(store, slack, config, now),
                    config,
                    now,
                )

                self.assertEqual(slack.messages, [])
                self.assertEqual(slack.calls, 0)
            finally:
                store.close()

    def test_repeated_cancelled_event_is_not_notified_again(self):
        now = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        event = normalize_event(make_raw("event-1", "Planning", now + timedelta(hours=1)))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(event, now)
                slack = FakeSlack()
                notifier = self.make_notifier(store, slack, config, now)

                handle_synced_event(make_cancelled_raw("event-1"), store, notifier, config, now)
                handle_synced_event(make_cancelled_raw("event-1"), store, notifier, config, now + timedelta(minutes=1))

                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event Deleted", slack.messages[0][1])
            finally:
                store.close()

    def test_rate_limit_stops_current_sync_cycle_after_one_failed_post(self):
        now = datetime(2026, 7, 21, 10, 0, tzinfo=timezone.utc)
        config = make_config(cooldown_seconds=900)
        old_event = normalize_event(make_raw("rescheduled", "Planning", now + timedelta(hours=1)))
        new_event = make_raw("rescheduled", "Planning", now + timedelta(hours=2))
        cancelled_event = normalize_event(make_raw("cancelled", "Retro", now + timedelta(hours=3)))

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(old_event, now)
                store.upsert_event(cancelled_event, now)
                slack = FakeSlack(rate_limit_on=(1,))

                sync_calendar_once(
                    store,
                    FakeSyncClient([new_event, make_cancelled_raw("cancelled")]),
                    self.make_notifier(store, slack, config, now),
                    config,
                    now,
                )

                self.assertEqual(slack.calls, 1)
                self.assertEqual(slack.messages, [])
                self.assertEqual(store.get_slack_rate_limit_state().suppressed_count, 2)
            finally:
                store.close()

    def test_rate_limit_stops_current_cancellation_burst(self):
        now = datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc)
        config = make_config(cooldown_seconds=900)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                for index in range(3):
                    store.upsert_event(normalize_event(make_raw(f"event-{index}", "Recurring", now + timedelta(days=index + 1))), now)

                slack = FakeSlack(rate_limit_on=(1,))
                notifier = self.make_notifier(store, slack, config, now)
                for index in range(3):
                    handle_synced_event({"id": f"event-{index}", "status": "cancelled"}, store, notifier, config, now)

                self.assertEqual(slack.messages, [])
                self.assertEqual(slack.calls, 1)
                self.assertEqual(store.get_slack_rate_limit_state().suppressed_count, 3)
            finally:
                store.close()

    def test_rate_limit_warning_sends_after_cooldown_and_clears_state(self):
        now = datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc)
        config = make_config(cooldown_seconds=900)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.record_slack_rate_limit(now - timedelta(seconds=901), 900, suppressed_count=3)
                slack = FakeSlack()
                result = self.make_notifier(store, slack, config, now).post("Normal notification")

                self.assertEqual(result.status, "sent")
                self.assertEqual(len(slack.messages), 2)
                self.assertIn("suppressed 3 notifications", slack.messages[0][1])
                self.assertEqual(slack.messages[1][1], "Normal notification")
                self.assertEqual(store.get_slack_rate_limit_state().suppressed_count, 0)
            finally:
                store.close()

    def test_rate_limited_warning_postpones_and_suppresses_normal_message(self):
        now = datetime(2026, 7, 7, 10, 0, tzinfo=timezone.utc)
        config = make_config(cooldown_seconds=900)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.record_slack_rate_limit(now - timedelta(seconds=901), 900, suppressed_count=3)
                slack = FakeSlack(rate_limit_on=(1,))
                result = self.make_notifier(store, slack, config, now).post("Normal notification")

                self.assertEqual(result.status, "suppressed")
                self.assertEqual(slack.messages, [])
                state = store.get_slack_rate_limit_state()
                self.assertEqual(state.suppressed_count, 4)
                self.assertGreater(state.warning_after, now)
            finally:
                store.close()


class MultiCycleRegressionTests(unittest.TestCase):
    """Behavior across several poll cycles, which single-call tests cannot see."""

    def make_store(self, tmpdir):
        return SQLiteStateStore(Path(tmpdir) / "state.sqlite")

    def run_reminders(self, store, slack, config, now):
        reconcile_cached_events(store, config, now)
        process_due_reminders(store, SlackNotifier(store, slack, config, now), config, now)

    def test_rate_limited_reminder_is_delivered_once_slacks_wait_passes(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config(cooldown_seconds=900)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("event-1", "Standup", now + timedelta(minutes=29))), now)
                self.run_reminders(store, FakeSlack(rate_limit_on=(1,)), config, now)
                # Still inside Retry-After: held back without calling Slack.
                held = FakeSlack()
                self.run_reminders(store, held, config, now)
                self.assertEqual(held.calls, 0)

                slack = FakeSlack()
                self.run_reminders(store, slack, config, now + timedelta(minutes=1))
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event starting in 28m.", slack.messages[0][1])
                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(rows[30]["status"], "sent")
                self.assertEqual(store.get_slack_rate_limit_state().suppressed_count, 0)
            finally:
                store.close()

    def test_unrelated_rate_limit_does_not_silence_later_reminders(self):
        now = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
        config = make_config(cooldown_seconds=900)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                SlackNotifier(store, FakeSlack(rate_limit_on=(1,)), config, now).post("reschedule notice")
                store.upsert_event(normalize_event(make_raw("mtg", "Client call", now + timedelta(minutes=10))), now)
                slack = FakeSlack()
                self.run_reminders(store, slack, config, now + timedelta(minutes=5))

                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event starting in 5m.", slack.messages[0][1])
            finally:
                store.close()

    def test_pushed_back_event_gets_reminders_at_new_time(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        start = now + timedelta(minutes=20)
        new_start = start + timedelta(days=1)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("event-1", "1:1", start)), now)
                self.run_reminders(store, FakeSlack(), config, now)
                moved_at = now + timedelta(minutes=2)
                handle_synced_event(
                    make_raw("event-1", "1:1", new_start), store,
                    SlackNotifier(store, FakeSlack(), config, moved_at), config, moved_at,
                )

                slack = FakeSlack()
                self.run_reminders(store, slack, config, new_start - timedelta(minutes=30))

                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event starting in 30m.", slack.messages[0][1])
            finally:
                store.close()

    def test_late_cycle_sends_only_the_closest_reminder_with_real_time_left(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("event-1", "Board", now + timedelta(minutes=2))), now)
                slack = FakeSlack()
                self.run_reminders(store, slack, config, now)

                self.assertEqual(len(slack.messages), 1)
                self.assertTrue(slack.messages[0][1].startswith("Event starting in 2m."))
                rows = {row["offset_minutes"]: row for row in store.reminder_rows()}
                self.assertEqual(rows[30]["status"], "skipped")
                self.assertEqual(rows[5]["status"], "sent")
            finally:
                store.close()

    def test_successful_post_clears_failed_slack_delivery_health(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                SlackNotifier(store, FakeSlack(fail=True), config, now).post("startup")
                self.assertEqual(store.get_slack_delivery_validation_state().status, "failed")
                SlackNotifier(store, FakeSlack(), config, now).post("reminder")
                self.assertEqual(store.get_slack_delivery_validation_state().status, "ok")
            finally:
                store.close()

    def test_first_full_sync_does_not_announce_old_cancellations(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        events = [make_cancelled_raw(f"old-{i}", starts_at=now + timedelta(days=1, hours=i)) for i in range(3)]

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                slack = FakeSlack()
                sync_calendar_once(store, FakeSyncClient(events), SlackNotifier(store, slack, config, now), config, now)
                self.assertEqual(slack.messages, [])
            finally:
                store.close()

    def test_full_sync_still_announces_cancellation_of_cached_event(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("a", "A", now + timedelta(hours=3))), now)
                slack = FakeSlack()
                sync_calendar_once(
                    store, FakeSyncClient([make_cancelled_raw("a")]),
                    SlackNotifier(store, slack, config, now), config, now,
                )
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event Deleted.", slack.messages[0][1])
            finally:
                store.close()

    def test_partial_sync_failure_still_announces_batched_cancellations(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        batch = [make_cancelled_raw("a"), make_raw("b", "B", now + timedelta(hours=4))]

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("a", "A", now + timedelta(hours=3))), now)
                store.set_sync_token("token-1")
                original_upsert = store.upsert_event

                def failing_upsert(event, seen_at):
                    if event.id == "b":
                        raise RuntimeError("database is locked")
                    return original_upsert(event, seen_at)

                store.upsert_event = failing_upsert
                slack = FakeSlack()
                with self.assertRaises(RuntimeError):
                    sync_calendar_once(store, FakeSyncClient(batch), SlackNotifier(store, slack, config, now), config, now)

                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Event Deleted.", slack.messages[0][1])
                self.assertEqual(store.get_sync_token(), "token-1")
            finally:
                store.close()

    def test_post_cap_is_not_reported_as_a_slack_rate_limit(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()

        with tempfile.TemporaryDirectory() as tmpdir:
            store = self.make_store(tmpdir)
            try:
                notifier = SlackNotifier(store, FakeSlack(), config, now, max_posts=1)
                notifier.post("first")
                self.assertEqual(notifier.post("second").status, "suppressed")
                self.assertEqual(store.get_slack_rate_limit_state().suppressed_count, 0)
            finally:
                store.close()

    def test_steady_state_cycle_writes_nothing_to_the_database(self):
        now = datetime.now(timezone.utc)
        config = make_config()

        class QuietSync(FakeSyncClient):
            def incremental_sync(self, sync_token, calendar_id="primary"):
                return SyncResult(events=[], next_sync_token=sync_token)

        with tempfile.TemporaryDirectory() as tmpdir:
            config = replace(config, heartbeat_path=Path(tmpdir) / "shm" / "heartbeat")
            store = self.make_store(tmpdir)
            try:
                store.upsert_event(normalize_event(make_raw("soon", "S", now + timedelta(hours=3))), now)
                store.upsert_event(normalize_event(make_raw("far", "F", now + timedelta(days=30))), now)
                store.set_sync_token("token-1")
                # Validated "after" the test window so no scheduled validation slot fires mid-test.
                store.record_google_validation("ok", now + timedelta(minutes=10))
                runtime = GoogleRuntime(service=None, sync_client=QuietSync([]))
                run_cycle(config, store, FakeSlack(), runtime, now)
                before = store.conn.total_changes

                for minute in range(1, 4):
                    run_cycle(config, store, FakeSlack(), runtime, now + timedelta(minutes=minute))

                self.assertEqual(store.conn.total_changes, before)
                self.assertIsNotNone(read_heartbeat(config.heartbeat_path))
            finally:
                store.close()


class EventFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = SQLiteStateStore(Path(self.tmpdir.name) / "state.sqlite")
        self.now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        self.config = make_config()

    def tearDown(self):
        self.store.close()
        self.tmpdir.cleanup()

    def reminders_sent_for(self, raw):
        handle_synced_event(raw, self.store, SlackNotifier(self.store, FakeSlack(), self.config, self.now),
                            self.config, self.now)
        slack = FakeSlack()
        process_due_reminders(self.store, SlackNotifier(self.store, slack, self.config, self.now),
                              self.config, self.now)
        return len(slack.messages)

    def with_rsvp(self, event_id, status):
        raw = make_raw(event_id, "Sync", self.now + timedelta(minutes=20))
        raw["attendees"] = [
            {"email": "host@example.com", "organizer": True, "responseStatus": "accepted"},
            {"email": "me@example.com", "self": True, "responseStatus": status},
        ]
        return raw

    def test_declined_meeting_gets_no_reminder(self):
        self.assertEqual(self.reminders_sent_for(self.with_rsvp("declined", "declined")), 0)

    def test_tentative_and_unanswered_meetings_still_get_reminders(self):
        self.assertEqual(self.reminders_sent_for(self.with_rsvp("tentative", "tentative")), 1)
        self.assertEqual(self.reminders_sent_for(self.with_rsvp("unanswered", "needsAction")), 1)

    def test_non_meeting_entries_get_no_reminder(self):
        for event_type in ("workingLocation", "focusTime", "outOfOffice"):
            raw = make_raw(event_type, "Block", self.now + timedelta(minutes=20))
            raw["eventType"] = event_type
            self.assertEqual(self.reminders_sent_for(raw), 0, event_type)

    def test_declining_after_reminders_were_scheduled_cancels_them(self):
        raw = make_raw("later", "Sync", self.now + timedelta(hours=2))
        handle_synced_event(raw, self.store, SlackNotifier(self.store, FakeSlack(), self.config, self.now),
                            self.config, self.now)
        raw["attendees"] = [{"email": "me@example.com", "self": True, "responseStatus": "declined"}]
        handle_synced_event(raw, self.store, SlackNotifier(self.store, FakeSlack(), self.config, self.now),
                            self.config, self.now)
        self.assertEqual({row["status"] for row in self.store.reminder_rows()}, {"cancelled"})

    def test_cancelling_a_declined_meeting_is_not_announced(self):
        raw = self.with_rsvp("declined", "declined")
        raw["start"]["dateTime"] = (self.now + timedelta(hours=3)).isoformat()
        handle_synced_event(raw, self.store, SlackNotifier(self.store, FakeSlack(), self.config, self.now),
                            self.config, self.now)
        slack = FakeSlack()
        handle_synced_event(make_cancelled_raw("declined"), self.store,
                            SlackNotifier(self.store, slack, self.config, self.now), self.config, self.now)
        self.assertEqual(slack.messages, [])


class ReconnectBackoffTests(unittest.TestCase):
    def test_failed_google_reconnects_back_off_up_to_30_minutes(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        with tempfile.TemporaryDirectory() as tmpdir:
            config = replace(config, heartbeat_path=Path(tmpdir) / "heartbeat")
            store = SQLiteStateStore(Path(tmpdir) / "state.sqlite")
            reconnect = ReconnectBackoff()
            try:
                with patch("calendar_slack_bot.main.initialize_google_runtime", return_value=None) as init:
                    for minute in range(120):
                        run_cycle(config, store, FakeSlack(), None, now + timedelta(minutes=minute), reconnect)
                attempt_minutes = [int((call.args[3] - now).total_seconds() // 60) for call in init.call_args_list]
                self.assertEqual(attempt_minutes, [0, 5, 15, 35, 65, 95])
            finally:
                store.close()

    def test_successful_reconnect_resets_the_backoff(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        reconnect = ReconnectBackoff()
        reconnect.record(now, ok=False)
        reconnect.record(now + timedelta(minutes=5), ok=False)
        reconnect.record(now + timedelta(minutes=15), ok=True)
        self.assertTrue(reconnect.ready(now + timedelta(minutes=15)))
        reconnect.record(now + timedelta(minutes=20), ok=False)
        self.assertEqual(reconnect.next_attempt_at, now + timedelta(minutes=25))


class SlackLoggingTests(unittest.TestCase):
    def test_sent_log_shows_the_message_not_the_mention(self):
        config = replace(make_config(), slack_mention_user_id="U0123456789")
        slack = FakeSlack()
        with self.assertLogs("calendar_slack_bot.main", level="INFO") as logs:
            _post(slack, config, "Event starting in 5m.\nStandup")
        self.assertIn("Slack message sent: Event starting in 5m.", logs.output[-1])
        self.assertTrue(slack.messages[0][1].startswith("<@U0123456789>\n"))

    def test_slack_api_error_is_logged_once_without_traceback(self):
        class ChannelNotFound(Exception):
            response = {"error": "channel_not_found"}

        class FailingSlack(FakeSlack):
            def post_message(self, channel, text):
                raise ChannelNotFound("channel_not_found")

        with self.assertLogs("calendar_slack_bot.main", level="ERROR") as logs:
            result = _post(FailingSlack(), make_config(), "hello")
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(logs.records), 1)
        self.assertIsNone(logs.records[0].exc_info)
        self.assertIn("channel_not_found", logs.output[0])

    def test_repeated_failed_reminder_cycles_write_nothing_new(self):
        now = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStateStore(Path(tmpdir) / "state.sqlite")
            try:
                store.upsert_event(normalize_event(make_raw("event-1", "Soon", now + timedelta(minutes=10))), now)
                logging.disable(logging.CRITICAL)
                try:
                    reconcile_cached_events(store, config, now)
                    process_due_reminders(store, SlackNotifier(store, FakeSlack(fail=True), config, now), config, now)
                    before = store.conn.total_changes
                    later = now + timedelta(minutes=1)
                    reconcile_cached_events(store, config, later)
                    process_due_reminders(store, SlackNotifier(store, FakeSlack(fail=True), config, later), config, later)
                finally:
                    logging.disable(logging.NOTSET)
                self.assertEqual(store.conn.total_changes, before)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
