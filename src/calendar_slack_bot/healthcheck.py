from __future__ import annotations

from datetime import datetime, timezone
import sys

from .config import load_config_from_env
from .heartbeat import read_heartbeat
from .state_store import SQLiteStateStore
from .validation import VALIDATION_FAILED, validation_stale_after_seconds


def load_dotenv_file() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(override=False)


def main() -> int:
    load_dotenv_file()
    config = load_config_from_env()
    db_path = config.calendar_bot_db_path
    if not db_path.exists():
        print(f"SQLite state DB does not exist: {db_path}", file=sys.stderr)
        return 1

    heartbeat = read_heartbeat(config.heartbeat_path)
    if heartbeat is None:
        print(f"Heartbeat is missing: {config.heartbeat_path}", file=sys.stderr)
        return 1

    max_age_seconds = max(config.poll_seconds * 3, 180)
    age_seconds = (datetime.now(timezone.utc) - heartbeat.astimezone(timezone.utc)).total_seconds()
    if age_seconds > max_age_seconds:
        print(
            f"Heartbeat is stale: age={age_seconds:.0f}s max={max_age_seconds}s",
            file=sys.stderr,
        )
        return 1

    # Read-only: the healthcheck runs every minute and must not write the DB.
    store = SQLiteStateStore(db_path, read_only=True)
    try:
        google_validation = store.get_google_validation_state()
        slack_validation = store.get_slack_delivery_validation_state()
    finally:
        store.close()

    if google_validation.status == VALIDATION_FAILED:
        error = f": {google_validation.last_error}" if google_validation.last_error else ""
        print(f"Google Calendar validation failed{error}", file=sys.stderr)
        return 1
    if google_validation.last_checked_at is None:
        print("Google Calendar validation has not run", file=sys.stderr)
        return 1

    validation_age_seconds = (
        datetime.now(timezone.utc) - google_validation.last_checked_at.astimezone(timezone.utc)
    ).total_seconds()
    max_validation_age_seconds = validation_stale_after_seconds(config)
    if validation_age_seconds > max_validation_age_seconds:
        print(
            f"Google Calendar validation is stale: "
            f"age={validation_age_seconds:.0f}s max={max_validation_age_seconds}s",
            file=sys.stderr,
        )
        return 1

    if slack_validation.status == VALIDATION_FAILED:
        error = f": {slack_validation.last_error}" if slack_validation.last_error else ""
        print(f"Slack delivery validation failed{error}", file=sys.stderr)
        return 1

    print(f"Heartbeat ok: age={age_seconds:.0f}s; Google validation ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
