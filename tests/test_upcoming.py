import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

from app.auth import AuthenticationError
from app.batch import BatchUnavailable
from app.config import Settings
from app.service import NotifyService, ServiceError
from app.store import Store


OWNER = "12345678-1234-1234-1234-123456789abc"
SID = "12345678-1234-1234-1234-123456789def"
FIRST = "12345678-1234-1234-1234-000000000001"
SECOND = "12345678-1234-1234-1234-000000000002"
QUERY = {"view": ["upcoming"]}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 1, 2, 0, 0, 123999, tzinfo=timezone.utc).astimezone(tz)


def row(at="2026-11-01T02:00:00.123Z", dispatch=FIRST, **fields):
    return {"dispatch_id": dispatch, "schedule_id": SID, "channel": "push",
            "status": "pending", "scheduled_at": at, **fields}


def page(*rows, **fields):
    return {"view": "upcoming", "user_id": OWNER, "has_more": False, "reminders": list(rows), **fields}


@patch("app.service.datetime", Clock)
class UpcomingTest(unittest.TestCase):
    def setUp(self):
        self.store = Mock(available=True, schema_ready=True)
        self.store.preferences_quiet.return_value = None
        self.batch = Mock()
        self.auth = Mock()
        self.auth.account_status.return_value = {"active": True, "timezone": "America/New_York"}
        self.telegram = Mock(configured=False)
        self.service = NotifyService(Settings(internal_service_token="test-only"), self.store, self.auth,
                                     telegram=self.telegram, batch=self.batch)

    def test_scoped_preview_is_read_only_minimal_and_checks_local_boundaries(self):
        self.store.preferences_quiet.return_value = ("22:00", "07:00")
        self.batch.upcoming_reminders.return_value = page(
            row(title="private", destination="private", user_id=OWNER, reason_code="private"),
            row("2026-11-01T12:00:00Z", SECOND, channel="email"), schedule_id=SID, has_more=True)
        result = self.service.history(OWNER, {**QUERY, "days": ["1"], "limit": ["2"], "schedule_id": [SID.upper()]})
        self.batch.upcoming_reminders.assert_called_once_with(
            OWNER, "2026-11-01T02:00:00.123Z", "2026-11-02T02:00:00.123Z", 2, SID, after=None)
        self.assertRegex(result.pop("next_cursor"), r"^[A-Za-z0-9_-]{1,512}$")
        self.assertEqual(result, {
            "view": "upcoming", "from": "2026-11-01T02:00:00.123Z", "to": "2026-11-02T02:00:00.123Z",
            "has_more": True, "timezone": "America/New_York", "schedule_id": SID,
            "notifications": [{**row(), "id": FIRST, "is_test": False, "quiet_hours_match": True,
                               "delivery_hint": "channel_unavailable"},
                              {**row("2026-11-01T12:00:00.000Z", SECOND, channel="email"),
                               "id": SECOND, "is_test": False, "quiet_hours_match": False,
                               "delivery_hint": "channel_unavailable"}]})
        self.auth.account_status.assert_called_once_with(OWNER)
        self.store.preferences_quiet.assert_called_once_with(OWNER)
        self.assertEqual(len(self.store.method_calls), 1)
        self.assertEqual(self.telegram.method_calls, [])

    def test_telegram_hint_uses_one_owner_lookup_and_preserves_utc_quiet_boundaries(self):
        self.telegram.configured = True
        self.auth.account_status.return_value = {"active": True, "timezone": "UTC"}
        self.store.preferences_quiet.return_value = ("02:00", "03:00")
        self.batch.upcoming_reminders.return_value = page(
            row(channel="telegram", delivery_hint="eligible", destination="private"),
            row("2026-11-01T03:00:00Z", SECOND, channel="telegram"),
            row("2026-11-02T02:00:00.122Z", OWNER, channel="email"), schedule_id=SID)
        for consent, hints in [(None, ["not_connected"] * 2), (False, ["no_consent"] * 2),
                               (True, ["quiet_hours", "eligible"])]:
            with self.subTest(consent=consent):
                self.store.verified_telegram_consent.reset_mock()
                self.store.verified_telegram_consent.return_value = consent
                result = self.service.history(OWNER, {**QUERY, "days": ["1"], "schedule_id": [SID]})
                rows = result["notifications"]
                self.assertEqual([r["delivery_hint"] for r in rows], hints + ["channel_unavailable"])
                self.assertEqual([r["quiet_hours_match"] for r in rows], [True, False, True])
                self.assertEqual(rows[0], {**row(channel="telegram"), "id": FIRST, "is_test": False,
                                           "quiet_hours_match": True, "delivery_hint": hints[0]})
                self.store.verified_telegram_consent.assert_called_once_with(OWNER)
        self.store.active_channel.assert_not_called()
        self.store.list_channels.assert_not_called()
        self.assertEqual(self.telegram.method_calls, [])

    def test_no_channel_lookup_for_empty_legacy_or_disabled_preview(self):
        self.store.preferences_quiet.return_value = ("22:00", "07:00")
        for configured, ready, response in [(True, True, page()), (True, True, page(row())),
                                             (False, True, page(row(channel="telegram"))),
                                             (True, False, page(row(channel="telegram")))]:
            self.telegram.configured = configured
            self.store.schema_ready = ready
            self.batch.upcoming_reminders.return_value = response
            rows = self.service.history(OWNER, QUERY)["notifications"]
            self.assertEqual(len(rows), len(response["reminders"]))
            for item in rows:
                self.assertEqual(item["delivery_hint"], "channel_unavailable")
                self.assertTrue(item["quiet_hours_match"])
        self.store.verified_telegram_consent.assert_not_called()
        self.assertEqual(self.telegram.method_calls, [])

    def test_dst_repeated_local_hour_and_disabled_quiet_hours(self):
        self.batch.upcoming_reminders.return_value = page(row("2026-11-01T05:30:00Z"),
                                                          row("2026-11-01T06:30:00Z", SECOND))
        for quiet, expected in [(("01:30", "01:45"), True), (None, False)]:
            self.store.preferences_quiet.return_value = quiet
            result = self.service.history(OWNER, QUERY)
            self.assertEqual([item["quiet_hours_match"] for item in result["notifications"]], [expected, expected])
            self.assertNotIn("schedule_id", result)
            self.batch.upcoming_reminders.assert_called_with(
                OWNER, "2026-11-01T02:00:00.123Z", "2026-12-01T02:00:00.123Z", 100, None, after=None)

    def test_scoped_cursor_preserves_window_and_advances_equal_time_dispatches(self):
        query = {**QUERY, "limit": ["1"], "schedule_id": [SID]}
        at = "2026-11-01T03:00:00Z"
        self.batch.upcoming_reminders.return_value = page(row(at), schedule_id=SID, has_more=True)
        first = self.service.history(OWNER, query)
        self.batch.upcoming_reminders.return_value = page(row(at, SECOND), schedule_id=SID,
                                                         after_at=at, after_dispatch_id=FIRST)
        with patch.object(Clock, "now", return_value=Clock.now() + timedelta(minutes=10)):
            last = self.service.history(OWNER, {**query, "cursor": [first["next_cursor"]]})
        self.batch.upcoming_reminders.assert_called_with(
            OWNER, "2026-11-01T02:10:00.123Z", first["to"], 1, SID, after=("2026-11-01T03:00:00.000Z", FIRST))
        for field in ("from", "to", "schedule_id"):
            self.assertEqual(last[field], first[field])
        self.assertEqual(last["notifications"][0]["id"], SECOND)
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_cursor"])

    def test_default_limit_resumes_at_101st_reminder_without_losing_ties(self):
        reminders = [row(dispatch=f"12345678-1234-1234-1234-{i:012d}") for i in range(1, 102)]
        self.batch.upcoming_reminders.return_value = page(*reminders[:100], has_more=True)
        first = self.service.history(OWNER, QUERY)
        self.assertEqual(len(first["notifications"]), 100)
        self.batch.upcoming_reminders.return_value = page(
            reminders[-1], after_at=reminders[99]["scheduled_at"], after_dispatch_id=reminders[99]["dispatch_id"])
        last = self.service.history(OWNER, {**QUERY, "cursor": [first["next_cursor"]]})
        self.assertEqual([r["dispatch_id"] for r in first["notifications"] + last["notifications"]],
                         [r["dispatch_id"] for r in reminders])
        self.assertIsNone(last["next_cursor"])

    def test_past_position_advances_lower_bound_without_extending_cursor_expiry(self):
        query = {**QUERY, "limit": ["1"]}
        self.batch.upcoming_reminders.return_value = page(row(), has_more=True)
        first = self.service.history(OWNER, query)
        query["cursor"] = [first["next_cursor"]]
        with patch.object(Clock, "now", return_value=Clock.now() + timedelta(minutes=14)):
            with self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, query)
            self.assertEqual(caught.exception.status, 503)
            self.batch.upcoming_reminders.return_value = page(row("2026-11-01T02:14:00.123Z", SECOND), has_more=True)
            second = self.service.history(OWNER, query)
            self.batch.upcoming_reminders.assert_called_with(
                OWNER, "2026-11-01T02:14:00.123Z", first["to"], 1, None, after=None)
        query["cursor"] = [second["next_cursor"]]
        with patch.object(Clock, "now", return_value=Clock.now() + timedelta(minutes=15)):
            with self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, query)
        self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid_cursor"))

    def test_cursor_rejects_tampering_scope_changes_and_legacy_history(self):
        self.batch.upcoming_reminders.return_value = page(row(), has_more=True)
        query = {**QUERY, "limit": ["1"]}
        token = self.service.history(OWNER, query)["next_cursor"]
        self.batch.reset_mock()
        self.auth.reset_mock()
        self.assertNotIn(OWNER, token)
        self.assertNotIn("test-only", token)
        changed = token[:64] + ("A" if token[64] != "A" else "B") + token[65:]
        bad = [(OWNER, {**query, "cursor": values}) for values in (
            [""], [token, token], ["x" * 513], [token + "="], [changed], [token[::-1]])]
        resumed = {**query, "cursor": [token]}
        bad.extend([(SID, resumed), (OWNER, {**resumed, "schedule_id": [SID]}),
                    (OWNER, {**resumed, "days": ["29"]}), (OWNER, {**resumed, "limit": ["2"]}),
                    (OWNER, {"cursor": [token]})])
        for user, params in bad:
            with self.subTest(user=user, params=params), self.assertRaises(ServiceError) as caught:
                self.service.history(user, params)
            self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid_cursor"))
        self.assertEqual(self.batch.method_calls, [])
        self.assertEqual(self.auth.method_calls, [])
        self.service.settings = Settings()
        with self.assertRaises(ServiceError) as caught:
            self.service.history(OWNER, QUERY)
        self.assertEqual(caught.exception.status, 503)

    def test_cursor_requires_matching_echo_and_strict_forward_order(self):
        query = {**QUERY, "limit": ["1"]}
        at = "2026-11-01T04:00:00Z"
        self.batch.upcoming_reminders.return_value = page(row(at, SECOND), has_more=True)
        query["cursor"] = [self.service.history(OWNER, query)["next_cursor"]]
        echo = {"after_at": at, "after_dispatch_id": SECOND}
        for bad in (page(), page(after_at=at), page(after_at=at, after_dispatch_id=FIRST),
                    page(after_at="2026-11-01T04:00:00.001Z", after_dispatch_id=SECOND),
                    page(row(at), **echo), page(row(at, SECOND), **echo), page(row(), **echo),
                    page(user_id=SID, **echo)):
            self.batch.upcoming_reminders.return_value = bad
            with self.subTest(page=bad), self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, query)
            self.assertEqual((caught.exception.status, caught.exception.code), (503, "upcoming_incomplete"))

    def test_invalid_query_never_fetches(self):
        for key, values in {"days": ["", "0", "31", "+1", "1.0", "01"],
                            "limit": ["", "0", "101", "1_0"], "view": ["", "other"],
                            "from": [""], "to": ["2026-11-02T00:00:00Z"], "schedule_id": ["", "bad"]}.items():
            for args in [[v] for v in values] + [["1", "1"]]:
                with self.subTest(key=key, args=args), self.assertRaises(ServiceError) as caught:
                    self.service.history(OWNER, {**QUERY, key: args})
                self.assertEqual(caught.exception.status, 400)
        for bad in ({"days": ["1"]}, {"to": ["2026-11-01T02:02:00Z"]}):
            with self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, bad)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.auth.method_calls, [])
        self.assertEqual(self.batch.method_calls, [])

    def test_rejects_old_mixed_unordered_or_invalid_pages(self):
        invalid = [
            {"reminders": []}, page(view="history"), page(user_id=SID), page(has_more=1), page(has_more=True),
            page(schedule_id=SID), page(row(user_id=SID)), page(row(is_test=True)), page(row(status="sent")),
            page(row(channel="private")), page(row(schedule_id="bad")), page(row(dispatch="bad")),
            page(row("2026-11-01T02:00:00.122Z")), page(row("2026-12-01T02:00:00.123Z")),
            page(row("2026-11-01T03:00:00")), page(row(), row("2026-11-01T04:00:00Z")),
            page(row(dispatch=SECOND), row()), page(row("2026-11-01T04:00:00Z"), row(dispatch=SECOND)),
        ]
        for bad in invalid:
            self.batch.upcoming_reminders.return_value = bad
            with self.subTest(bad=bad), self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, QUERY)
            self.assertEqual((caught.exception.status, caught.exception.code), (503, "upcoming_incomplete"))
        for bad in (page(), page(schedule_id=OWNER), page(row(schedule_id=OWNER), schedule_id=SID)):
            self.batch.upcoming_reminders.return_value = bad
            with self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, {**QUERY, "schedule_id": [SID]})
            self.assertEqual(caught.exception.status, 503)

    def test_unavailable_dependencies_do_not_return_empty_success(self):
        self.batch.upcoming_reminders.return_value = page()
        self.assertEqual(self.service.history(OWNER, QUERY)["notifications"], [])
        self.store.available = False
        with self.assertRaises(ServiceError) as caught:
            self.service.history(OWNER, QUERY)
        self.assertEqual(caught.exception.status, 503)
        self.store.available = True
        for status, code in [({"active": False}, 401), ({"active": True, "timezone": "Invalid/Zone"}, 503),
                             ({"active": True, "user_id": SID, "timezone": "UTC"}, 503)]:
            self.auth.account_status.return_value = status
            with self.assertRaises(ServiceError) as caught:
                self.service.history(OWNER, QUERY)
            self.assertEqual(caught.exception.status, code)
        self.auth.account_status.return_value = {"active": True, "timezone": "UTC"}
        self.batch.upcoming_reminders.side_effect = BatchUnavailable()
        with self.assertRaises(ServiceError) as caught:
            self.service.history(OWNER, QUERY)
        self.assertEqual(caught.exception.status, 503)
        self.auth.account_status.side_effect = AuthenticationError("auth_unavailable")
        with self.assertRaises(ServiceError) as caught:
            self.service.history(OWNER, QUERY)
        self.assertEqual(caught.exception.status, 503)

    def test_tied_schedules_require_dispatch_order_and_respect_page_limit(self):
        self.batch.upcoming_reminders.return_value = page(row(), row(dispatch=SECOND))
        result = self.service.history(OWNER, {**QUERY, "limit": ["2"]})
        self.assertEqual([entry["id"] for entry in result["notifications"]], [FIRST, SECOND])
        with self.assertRaises(ServiceError) as caught:
            self.service.history(OWNER, {**QUERY, "limit": ["1"]})
        self.assertEqual(caught.exception.status, 503)

    def test_mysql_time_values_use_two_digit_hours_and_minute_precision(self):
        store = Store.__new__(Store)
        store.connect = MagicMock()
        cursor = store.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"quiet_start": timedelta(hours=22), "quiet_end": timedelta(hours=7, minutes=5)}
        self.assertEqual(store.preferences_quiet(OWNER), ("22:00", "07:05"))
        self.assertEqual(store.get_preferences(OWNER), {"quiet_hours": {"start": "22:00", "end": "07:05"}})
