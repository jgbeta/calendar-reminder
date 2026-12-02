"""Slack alerts when the Google token stops working.

Runs the real google-auth / googleapiclient stack. Only Google's OAuth token
endpoint is faked, answering the way it does for an expired or revoked refresh
token, so no test talks to the network.
"""

import _path  # noqa: F401
import json
import logging
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from calendar_slack_bot import main as m
from calendar_slack_bot.sync import CalendarSyncClient, SyncResult
from calendar_slack_bot.validation import ValidationResult, is_google_auth_error
from test_main_reminders import FakeSlack, make_config

try:
    import google.auth.transport.requests as google_requests_transport
    import google_auth_httplib2
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.errors import HttpError
    import httplib2
except ImportError:  # pragma: no cover - Google libraries not installed
    google_requests_transport = None


class TokenEndpointResponse:
    status = 400
    headers = {"content-type": "application/json"}
    data = json.dumps({"error": "invalid_grant", "error_description": "Token has been expired or revoked."}).encode()


def invalid_grant(self, url, method="GET", body=None, headers=None, **kwargs):
    if "oauth2.googleapis.com/token" not in url:
        raise AssertionError(f"unexpected network call to {url}")
    return TokenEndpointResponse()


class QuietSyncClient:
    def __init__(self, service):
        self.service = service

    def incremental_sync(self, sync_token, calendar_id="primary"):
        # Real refresh path: an expired token is refreshed before any API request.
        self.service._http.credentials.before_request(self.service._http._request, "GET", "https://x", {})
        return SyncResult(events=[], next_sync_token=sync_token)

    def full_sync(self, calendar_id="primary"):
        return self.incremental_sync("sync-1", calendar_id)


def token_json(expiry):
    return json.dumps({
        "token": "ya29.access",
        "refresh_token": "1//refresh",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "client.apps.googleusercontent.com",
        "client_secret": "secret",
        "scopes": ["https://www.googleapis.com/auth/calendar.readonly"],
        "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })


@unittest.skipIf(google_requests_transport is None, "Google client libraries are not installed")
class GoogleTokenExpiryTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.now = datetime.now(timezone.utc)
        self.config = replace(make_config(), google_token_path=self.tmp / "token.json",
                              heartbeat_path=self.tmp / "heartbeat")
        self.store = m.SQLiteStateStore(self.tmp / "state.sqlite")
        self.addCleanup(self.store.close)
        for transport in (google_requests_transport.Request, google_auth_httplib2.Request):
            patcher = mock.patch.object(transport, "__call__", invalid_grant)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Calendar API calls go through httplib2; none may leave the machine.
        self.network_calls = []

        def no_network(http, uri, *args, **kwargs):
            self.network_calls.append(uri)
            raise AssertionError(f"unexpected network call to {uri}")

        patcher = mock.patch.object(httplib2.Http, "request", no_network)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(self.network_calls, []))
        # After a successful reconnect the next sync must not reach Google either.
        patcher = mock.patch.object(m, "CalendarSyncClient", QuietSyncClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_token(self, expiry):
        self.config.google_token_path.write_text(token_json(expiry), encoding="utf-8")

    def start_with_working_token(self, slack):
        self.write_token(self.now + timedelta(minutes=50))
        ok = ValidationResult("ok", self.now)
        with mock.patch.object(m, "validate_google_calendar", return_value=ok):
            runtime = m.initialize_google_runtime(self.config, self.store, slack, self.now, startup=True)
        self.store.set_sync_token("sync-1")
        # Pretend the scheduled validation already ran, so a 06:00/18:00 slot
        # inside the test window cannot add an extra check.
        self.store.record_google_validation("ok", self.now + timedelta(hours=3))
        slack.messages.clear()
        return runtime

    def expire_access_token(self, runtime):
        """An hour later: the access token expires, in memory and in token.json."""
        expired = self.now - timedelta(minutes=1)
        runtime.service._http.credentials.expiry = expired.replace(tzinfo=None)
        self.write_token(expired)

    def test_startup_with_dead_token_alerts_with_fix_instructions(self):
        self.write_token(self.now - timedelta(hours=2))
        slack = FakeSlack()

        runtime = m.initialize_google_runtime(self.config, self.store, slack, self.now, startup=True)

        self.assertIsNone(runtime)
        self.assertEqual(len(slack.messages), 1)
        message = slack.messages[0][1]
        self.assertIn("Google Calendar credentials are not working", message)
        self.assertIn("invalid_grant: Token has been expired or revoked.", message)
        self.assertNotIn("{'error'", message)
        self.assertIn("bootstrap_google_token.py", message)
        self.assertEqual(self.store.get_google_validation_state().status, "failed")

    def test_token_dying_while_running_alerts_once_on_the_next_sync(self):
        slack = FakeSlack()
        runtime = self.start_with_working_token(slack)
        # The production sync client: events().list() through googleapiclient.
        runtime = m.GoogleRuntime(runtime.service, CalendarSyncClient(runtime.service))
        self.expire_access_token(runtime)
        reconnect = m.ReconnectBackoff()

        for minute in range(60, 100):
            runtime = m.run_cycle(self.config, self.store, slack, runtime,
                                  self.now + timedelta(minutes=minute), reconnect)

        self.assertEqual(len(slack.messages), 1, slack.messages)
        self.assertIn("Calendar bot validation failed", slack.messages[0][1])
        self.assertIn("bootstrap_google_token.py", slack.messages[0][1])
        self.assertIsNone(runtime)
        # The healthcheck reads this status, so the container also turns unhealthy.
        self.assertEqual(self.store.get_google_validation_state().status, "failed")

    def test_new_token_is_picked_up_and_recovery_is_announced(self):
        slack = FakeSlack()
        runtime = self.start_with_working_token(slack)
        self.expire_access_token(runtime)
        reconnect = m.ReconnectBackoff()
        failed_at = self.now + timedelta(hours=1)
        runtime = m.run_cycle(self.config, self.store, slack, runtime, failed_at, reconnect)
        self.assertIsNone(runtime)

        # The user copies a fresh token.json onto the server.
        self.write_token(self.now + timedelta(hours=2))
        slack.messages.clear()
        ok = ValidationResult("ok", failed_at)
        with mock.patch.object(m, "validate_google_calendar", return_value=ok):
            runtime = m.run_cycle(self.config, self.store, slack, None, failed_at + timedelta(minutes=5), reconnect)

        self.assertIsNotNone(runtime)
        self.assertEqual(len(slack.messages), 1)
        self.assertIn("Google Calendar validation recovered", slack.messages[0][1])

    def test_only_credential_errors_count_as_auth_failures(self):
        def http_error(status):
            return HttpError(httplib2.Response({"status": status}), b"{}")

        self.assertTrue(is_google_auth_error(RefreshError("invalid_grant: Token has been expired or revoked.")))
        self.assertTrue(is_google_auth_error(http_error(401)))
        self.assertFalse(is_google_auth_error(http_error(500)))
        self.assertFalse(is_google_auth_error(http_error(403)))
        self.assertFalse(is_google_auth_error(TransportError("connection reset")))
        self.assertFalse(is_google_auth_error(ConnectionError("network down")))


if __name__ == "__main__":
    unittest.main()
