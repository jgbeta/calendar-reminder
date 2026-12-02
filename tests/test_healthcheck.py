import _path  # noqa: F401
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from calendar_slack_bot import healthcheck
from calendar_slack_bot.heartbeat import write_heartbeat
from calendar_slack_bot.state_store import SQLiteStateStore


class HealthcheckTests(unittest.TestCase):
    def run_healthcheck(self, tmpdir, *, google=("ok", None), slack=("ok", None), heartbeat_age=timedelta(0)):
        db_path = Path(tmpdir) / "state.sqlite"
        heartbeat_path = Path(tmpdir) / "shm" / "heartbeat"
        now = datetime.now(timezone.utc)
        store = SQLiteStateStore(db_path)
        try:
            store.record_google_validation(google[0], now, google[1])
            store.record_slack_delivery_validation(slack[0], now, slack[1])
        finally:
            store.close()
        if heartbeat_age is not None:
            write_heartbeat(heartbeat_path, now - heartbeat_age)

        with patch.dict(os.environ, {
            "CALENDAR_BOT_DB_PATH": str(db_path),
            "CALENDAR_BOT_HEARTBEAT_PATH": str(heartbeat_path),
            "POLL_SECONDS": "60",
            "VALIDATION_SCHEDULE_LOCAL_TIMES": "06:00,18:00",
            "VALIDATION_TIMEZONE": "UTC",
        }, clear=True):
            return healthcheck.main()

    def test_healthcheck_passes_with_fresh_heartbeat_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self.run_healthcheck(tmpdir), 0)

    def test_healthcheck_fails_when_heartbeat_missing_or_stale(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self.run_healthcheck(tmpdir, heartbeat_age=None), 1)
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self.run_healthcheck(tmpdir, heartbeat_age=timedelta(minutes=10)), 1)

    def test_healthcheck_fails_when_google_validation_failed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self.run_healthcheck(tmpdir, google=("failed", "HTTP 401 Unauthorized")), 1)

    def test_healthcheck_fails_when_slack_delivery_validation_failed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self.run_healthcheck(tmpdir, slack=("failed", "Slack post status: failed")), 1)

    def test_healthcheck_does_not_modify_the_database(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.run_healthcheck(tmpdir)
            db_path = Path(tmpdir) / "state.sqlite"
            before = db_path.read_bytes()
            with patch.dict(os.environ, {
                "CALENDAR_BOT_DB_PATH": str(db_path),
                "CALENDAR_BOT_HEARTBEAT_PATH": str(Path(tmpdir) / "shm" / "heartbeat"),
                "VALIDATION_TIMEZONE": "UTC",
            }, clear=True):
                healthcheck.main()
            self.assertEqual(db_path.read_bytes(), before)
            # SQLite may create the WAL sidecar to read, but must not write frames into it.
            wal = Path(str(db_path) + "-wal")
            self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)


if __name__ == "__main__":
    unittest.main()
