import _path  # noqa: F401
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from calendar_slack_bot.config import BotConfig
from calendar_slack_bot.main import handle_google_validation_result
from calendar_slack_bot.state_store import SQLiteStateStore
from calendar_slack_bot.validation import VALIDATION_FAILED, VALIDATION_OK, ValidationResult


class FakeSlack:
    def __init__(self):
        self.messages = []

    def post_message(self, channel, text):
        self.messages.append((channel, text))
        return {"ok": True}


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


class MainValidationTests(unittest.TestCase):
    def test_startup_success_posts_validation_message_and_records_slack_delivery(self):
        now = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStateStore(Path(tmpdir) / "state.sqlite")
            try:
                slack = FakeSlack()
                ok = handle_google_validation_result(
                    store,
                    slack,
                    config,
                    ValidationResult(VALIDATION_OK, now),
                    startup=True,
                )

                self.assertTrue(ok)
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Calendar bot started", slack.messages[0][1])
                self.assertIn("build `test-build`", slack.messages[0][1])
                self.assertIn("Notification horizon: 7 days", slack.messages[0][1])
                self.assertEqual(store.get_google_validation_state().status, VALIDATION_OK)
                self.assertEqual(store.get_slack_delivery_validation_state().status, VALIDATION_OK)
            finally:
                store.close()

    def test_repeated_google_failures_only_alert_once_until_recovery(self):
        now = datetime(2026, 7, 8, 10, 0, tzinfo=timezone.utc)
        config = make_config()
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStateStore(Path(tmpdir) / "state.sqlite")
            try:
                slack = FakeSlack()

                first = handle_google_validation_result(
                    store,
                    slack,
                    config,
                    ValidationResult(VALIDATION_FAILED, now, "HTTP 401 Unauthorized"),
                )
                second = handle_google_validation_result(
                    store,
                    slack,
                    config,
                    ValidationResult(VALIDATION_FAILED, now + timedelta(minutes=1), "HTTP 401 Unauthorized"),
                )

                self.assertFalse(first)
                self.assertFalse(second)
                self.assertEqual(len(slack.messages), 1)
                self.assertIn("Google Calendar credentials are not working", slack.messages[0][1])

                recovered = handle_google_validation_result(
                    store,
                    slack,
                    config,
                    ValidationResult(VALIDATION_OK, now + timedelta(minutes=2)),
                )
                still_ok = handle_google_validation_result(
                    store,
                    slack,
                    config,
                    ValidationResult(VALIDATION_OK, now + timedelta(minutes=3)),
                )

                self.assertTrue(recovered)
                self.assertTrue(still_ok)
                self.assertEqual(len(slack.messages), 2)
                self.assertIn("validation recovered", slack.messages[1][1])
                self.assertEqual(store.get_google_validation_state().last_alerted_status, VALIDATION_OK)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
