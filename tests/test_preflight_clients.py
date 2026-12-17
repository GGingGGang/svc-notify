import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from app.batch import BatchClient, BatchUnavailable
from app.config import Settings
from app.core import CoreClient


class Response:
    status = 200

    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.payload


class PreflightClientTest(unittest.TestCase):
    def setUp(self):
        self.event = {"dispatch_id": "d-1", "attempt": 2, "user_id": "u-1", "schedule_id": "s-1",
                      "schedule_revision": 3, "minutes_before": 10, "channel": "telegram",
                      "start_at": "2026-10-29T10:00:00Z", "remind_at": "2026-10-29T09:50:00Z",
                      "title": "Reminder"}
        self.settings = Settings(internal_service_token="service-secret", batch_url="http://batch.test",
                                 core_url="http://core.test")

    @patch("app.batch.urllib.request.urlopen")
    def test_batch_preflight_checks_dispatch_attempt_and_auth(self, urlopen):
        urlopen.return_value = Response({"valid": True, "user_id": "u-1", "schedule_id": "s-1",
                                         "revision": 4, "start_at": self.event["start_at"],
                                         "remind_at": self.event["remind_at"], "minutes_before": 10,
                                         "channel": "telegram", "title": "New title"})
        snapshot = BatchClient(self.settings).reminder_validity(self.event)
        request = urlopen.call_args.args[0]
        self.assertIn("/internal/reminders/d-1/validity?attempt=2", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer service-secret")
        self.assertEqual(snapshot["title"], "New title")

    @patch("app.batch.urllib.request.urlopen")
    def test_batch_mismatched_owner_fails_closed(self, urlopen):
        urlopen.return_value = Response({"valid": True, "user_id": "other", "schedule_id": "s-1",
                                         "revision": 4, "start_at": self.event["start_at"],
                                         "remind_at": self.event["remind_at"], "minutes_before": 10,
                                         "channel": "telegram", "title": "Reminder"})
        with self.assertRaises(BatchUnavailable):
            BatchClient(self.settings).reminder_validity(self.event)

    @patch("app.batch.urllib.request.urlopen")
    def test_batch_mismatched_reminder_instant_fails_closed(self, urlopen):
        urlopen.return_value = Response({"valid": True, "user_id": "u-1", "schedule_id": "s-1",
                                         "revision": 4, "start_at": self.event["start_at"],
                                         "remind_at": "2026-10-29T09:51:00Z", "minutes_before": 10,
                                         "channel": "telegram", "title": "Reminder"})
        with self.assertRaises(BatchUnavailable):
            BatchClient(self.settings).reminder_validity(self.event)

    @patch("app.batch.urllib.request.urlopen", side_effect=HTTPError("http://batch.test", 401, "unauthorized", {}, None))
    def test_batch_internal_auth_error_is_retryable_unavailable(self, _urlopen):
        with self.assertRaises(BatchUnavailable):
            BatchClient(self.settings).reminder_validity(self.event)

    @patch("app.batch.urllib.request.urlopen")
    def test_batch_history_uses_user_scope_bounded_query_and_internal_auth(self, urlopen):
        urlopen.return_value = Response({"reminders": []})
        rows = BatchClient(self.settings).reminder_history("user/one", "2026-10-01T00:00:00Z",
                                                           "2026-10-29T00:00:00Z", 100)
        request = urlopen.call_args.args[0]
        self.assertEqual(rows, [])
        self.assertIn("/internal/users/user%2Fone/reminders?", request.full_url)
        self.assertIn("limit=100", request.full_url)
        self.assertNotIn("schedule_id", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer service-secret")

    @patch("app.batch.urllib.request.urlopen")
    def test_upcoming_uses_authenticated_user_ledger_and_preserves_page(self, urlopen):
        sid = "12345678-abcd-4321-abcd-0123456789ab"
        owner = "12345678-abcd-4321-abcd-0123456789ac"
        page = {"view": "upcoming", "user_id": owner, "schedule_id": sid, "has_more": False, "reminders": []}
        urlopen.return_value = Response(page)
        args = (owner, "2026-10-01T00:00:00.000Z", "2026-10-02T00:00:00.000Z", 15, sid)
        self.assertEqual(BatchClient(self.settings).upcoming_reminders(*args), page)
        request = urlopen.call_args.args[0]
        self.assertIn(f"/internal/users/{owner}/reminders?", request.full_url)
        self.assertIn("view=upcoming", request.full_url)
        self.assertIn("schedule_id=" + sid, request.full_url)
        self.assertIn("limit=15", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer service-secret")
        with self.assertRaises(BatchUnavailable):
            BatchClient(Settings()).upcoming_reminders(*args)
        urlopen.assert_called_once()

    @patch("app.batch.urllib.request.urlopen")
    def test_history_requires_scope_confirmation_even_for_empty_pages(self, urlopen):
        sid = "12345678-abcd-4321-abcd-0123456789ab"
        client = BatchClient(self.settings)
        args = ("user", "2026-10-01T00:00:00Z", "2026-10-29T00:00:00Z", 2, sid)
        for body in ({"reminders": []}, {"schedule_id": "other", "reminders": []}):
            urlopen.return_value = Response(body)
            with self.assertRaises(BatchUnavailable):
                client.reminder_history(*args)
        urlopen.return_value = Response({"schedule_id": sid, "reminders": []})
        self.assertEqual(client.reminder_history(*args), [])
        request = urlopen.call_args.args[0]
        self.assertIn("schedule_id=" + sid, request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer service-secret")

    @patch("app.batch.urllib.request.urlopen", side_effect=HTTPError("http://batch.test", 503, "unavailable", {}, None))
    def test_batch_history_failure_is_not_empty_success(self, _urlopen):
        with self.assertRaises(BatchUnavailable):
            BatchClient(self.settings).reminder_history("u", "2026-10-01T00:00:00Z", "2026-10-29T00:00:00Z")

    @patch("app.core.urllib.request.urlopen")
    def test_core_preflight_includes_current_revision_and_exact_remind_instant(self, urlopen):
        urlopen.return_value = Response({"valid": True, "title": "Current title"})
        CoreClient(self.settings).reminder_validity(self.event, revision=4)
        request = urlopen.call_args.args[0]
        self.assertIn("revision=4", request.full_url)
        self.assertIn("remind_at=2026-10-29T09%3A50%3A00Z", request.full_url)

    @patch("app.core.urllib.request.urlopen", side_effect=HTTPError("http://core.test", 403, "forbidden", {}, None))
    def test_core_internal_auth_error_is_retryable_unavailable(self, _urlopen):
        from app.core import CoreUnavailable
        with self.assertRaises(CoreUnavailable):
            CoreClient(self.settings).reminder_validity(self.event, revision=4)


if __name__ == "__main__":
    unittest.main()
