import _path  # noqa: F401
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from calendar_slack_bot.config import BotConfig
from calendar_slack_bot.state_store import SQLiteStateStore
from calendar_slack_bot.validation import (
    VALIDATION_FAILED,
    VALIDATION_OK,
    ValidationResult,
    max_schedule_gap_seconds,
    should_run_periodic_validation,
    validate_google_calendar,
    validation_stale_after_seconds,
)


class FakeRequest:
    def __init__(self, response=None, exc=None):
        self.response = response or {}
        self.exc = exc

    def execute(self):
        if self.exc:
            raise self.exc
        return self.response


class FakeEvents:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return FakeRequest(self.response, self.exc)


class FakeService:
    def __init__(self, response=None, exc=None):
        self.fake_events = FakeEvents(response, exc)

    def events(self):
        return self.fake_events


class FakeResp:
    status = 401
    reason = "Unauthorized"


class FakeHttpError(Exception):
    resp = FakeResp()


def make_config():
    return BotConfig(
        calendar_id="primary",
        poll_seconds=60,
        google_credentials_path=Path("credentials.json"),
        google_token_path=Path("token.json"),
        calendar_bot_db_path=Path("calendar-bot.sqlite"),
        slack_bot_token="xoxb-test",
        slack_dm_channel_id="C123",
        headless=True,
        ignored_creator_emails=frozenset(),
        slack_mention_user_id=None,
        slack_rate_limit_warning_cooldown_seconds=900,
        notification_horizon_days=7,
        validation_schedule_local_times=(time(6, 0), time(18, 0)),
        validation_timezone="UTC",
        calendar_bot_build_ref="test-build",
    )


class ValidationTests(unittest.TestCase):
    def test_google_validation_uses_lightweight_events_probe(self):
        now = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        service = FakeService(response={"kind": "calendar#events"})

        result = validate_google_calendar(service, "primary", now)

        self.assertEqual(result.status, VALIDATION_OK)
        self.assertEqual(service.fake_events.calls, [{
            "calendarId": "primary",
            "maxResults": 1,
            "singleEvents": True,
            "showDeleted": False,
            "fields": "kind",
        }])

    def test_google_validation_sanitizes_http_failure(self):
        now = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        result = validate_google_calendar(FakeService(exc=FakeHttpError("bad token")), "primary", now)

        self.assertEqual(result, ValidationResult(VALIDATION_FAILED, now, "HTTP 401 Unauthorized"))

    def test_periodic_validation_runs_after_each_local_schedule_slot(self):
        config = make_config()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStateStore(Path(tmpdir) / "state.sqlite")
            try:
                self.assertTrue(should_run_periodic_validation(store, config, datetime(2026, 7, 8, 5, 0, tzinfo=timezone.utc)))

                store.record_google_validation(VALIDATION_OK, datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc))
                self.assertFalse(should_run_periodic_validation(store, config, datetime(2026, 7, 8, 17, 0, tzinfo=timezone.utc)))
                self.assertTrue(should_run_periodic_validation(store, config, datetime(2026, 7, 8, 18, 1, tzinfo=timezone.utc)))
            finally:
                store.close()

    def test_stale_threshold_matches_longest_schedule_gap_plus_healthcheck_grace(self):
        config = make_config()
        self.assertEqual(max_schedule_gap_seconds(config.validation_schedule_local_times), 12 * 60 * 60)
        self.assertEqual(validation_stale_after_seconds(config), 12 * 60 * 60 + 180)


if __name__ == "__main__":
    unittest.main()
