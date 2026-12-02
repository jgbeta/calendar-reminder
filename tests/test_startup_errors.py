"""A misconfigured container stays up and explains itself instead of crash-looping."""

import _path  # noqa: F401
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from calendar_slack_bot import main as m


class StartupErrorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = {
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_DM_CHANNEL_ID": "D123",
            "CALENDAR_BOT_DB_PATH": str(self.tmp / "data" / "state.sqlite"),
            "CALENDAR_BOT_HEARTBEAT_PATH": str(self.tmp / "heartbeat"),
        }
        # Never read the developer's real .env, never touch the process signal handlers.
        for target, attr in ((m, "load_dotenv_file"), (m.StopSignal, "install")):
            patcher = mock.patch.object(target, attr)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, **overrides):
        env = {k: v for k, v in {**self.env, **overrides}.items() if v is not None}
        idle_calls = []

        def idle(stop, seconds):
            idle_calls.append(seconds)
            stop.stopped = True  # simulate `docker stop` while idling

        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(m.StopSignal, "sleep", idle), \
                mock.patch.object(m, "SlackMessenger") as messenger, \
                mock.patch.object(m, "initialize_google_runtime") as google, \
                self.assertLogs(m.logger, "ERROR") as logs:
            code = m.main()
        messenger.assert_not_called()
        google.assert_not_called()
        self.assertEqual(idle_calls, [3600], "bot should idle, not exit")
        self.assertEqual(code, 1)
        return "\n".join(logs.output)

    def test_missing_slack_settings_are_all_reported_without_a_traceback(self):
        output = self.run_main(SLACK_BOT_TOKEN=None, SLACK_DM_CHANNEL_ID=None)

        self.assertIn("Calendar bot cannot start: Missing required setting(s): SLACK_BOT_TOKEN", output)
        self.assertIn("SLACK_DM_CHANNEL_ID", output)
        self.assertIn("restart the container", output)
        self.assertNotIn("Traceback", output)

    def test_invalid_number_is_reported(self):
        output = self.run_main(POLL_SECONDS="sixty")
        self.assertIn("POLL_SECONDS must be an integer, got 'sixty'", output)

    def test_unreadable_token_file_is_reported(self):
        missing = self.tmp / "no-such-secret"
        output = self.run_main(SLACK_BOT_TOKEN=None, SLACK_BOT_TOKEN_FILE=str(missing))
        self.assertIn(f"SLACK_BOT_TOKEN_FILE could not be read (No such file or directory): {missing}", output)

    def test_unwritable_data_folder_is_reported(self):
        (self.tmp / "not-a-folder").write_text("x")
        output = self.run_main(CALENDAR_BOT_DB_PATH=str(self.tmp / "not-a-folder" / "state.sqlite"))
        self.assertIn("Cannot open the state database at", output)
        self.assertIn("writable by the container user", output)


class StopSignalTests(unittest.TestCase):
    def test_sleep_wakes_up_once_stopped(self):
        stop = m.StopSignal()
        slept = []

        def fake_sleep(seconds):
            slept.append(seconds)
            if len(slept) == 2:
                stop.stopped = True

        with mock.patch.object(m.time, "sleep", fake_sleep):
            stop.sleep(3600)
        self.assertEqual(slept, [1, 1])


if __name__ == "__main__":
    unittest.main()
