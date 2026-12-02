import _path  # noqa: F401
import os
from datetime import time
from unittest import TestCase
from unittest.mock import patch

from calendar_slack_bot.config import load_config_from_env


class ConfigTests(TestCase):
    def test_notification_horizon_defaults_to_seven_days(self):
        with patch.dict(os.environ, {}, clear=True):
            config = load_config_from_env()
        self.assertEqual(config.notification_horizon_days, 7)

    def test_invalid_integer_settings_fail_with_clear_message(self):
        for env, message in (
            ({"POLL_SECONDS": "0"}, "POLL_SECONDS must be at least 10"),
            ({"POLL_SECONDS": "sixty"}, "POLL_SECONDS must be an integer"),
            ({"NOTIFICATION_HORIZON_DAYS": "-1"}, "NOTIFICATION_HORIZON_DAYS must be at least 1"),
        ):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, message):
                    load_config_from_env()

    def test_heartbeat_path_comes_from_env(self):
        with patch.dict(os.environ, {"CALENDAR_BOT_HEARTBEAT_PATH": "/dev/shm/x.heartbeat"}, clear=True):
            config = load_config_from_env()
        self.assertEqual(str(config.heartbeat_path), "/dev/shm/x.heartbeat")

    def test_notification_horizon_comes_from_env(self):
        with patch.dict(os.environ, {"NOTIFICATION_HORIZON_DAYS": "14"}, clear=True):
            config = load_config_from_env()
        self.assertEqual(config.notification_horizon_days, 14)

    def test_validation_schedule_defaults_to_6am_and_6pm(self):
        with patch.dict(os.environ, {}, clear=True):
            config = load_config_from_env()
        self.assertEqual(config.validation_schedule_local_times, (time(6, 0), time(18, 0)))

    def test_validation_schedule_and_timezone_come_from_env(self):
        with patch.dict(
            os.environ,
            {
                "VALIDATION_SCHEDULE_LOCAL_TIMES": "05:30,17:45",
                "VALIDATION_TIMEZONE": "America/Bogota",
            },
            clear=True,
        ):
            config = load_config_from_env()
        self.assertEqual(config.validation_schedule_local_times, (time(5, 30), time(17, 45)))
        self.assertEqual(config.validation_timezone, "America/Bogota")

    def test_build_ref_defaults_to_local_and_comes_from_env(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_config_from_env().calendar_bot_build_ref, "local")
        with patch.dict(os.environ, {"CALENDAR_BOT_BUILD_REF": "abc123"}, clear=True):
            self.assertEqual(load_config_from_env().calendar_bot_build_ref, "abc123")


if __name__ == "__main__":
    import unittest
    unittest.main()
