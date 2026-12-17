import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, call, patch

from pymysql.err import OperationalError

from app.auth import AuthenticationError
from app.batch import BatchUnavailable, TelegramTimesLimit
from app.config import Settings
from app.service import NotifyService, ServiceError


OWNER = "12345678-1234-1234-1234-123456789abc"
START = "2026-11-01T02:00:00.123Z"
END = "2026-12-01T02:00:00.123Z"
OFF = {"quiet_hours": None}
PROPOSED = {"quiet_hours": {"start": "01:30", "end": "07:00"}}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 1, 2, 0, 0, 123999, tzinfo=timezone.utc).astimezone(tz)


def group(at, count):
    return {"scheduled_at": at, "count": count}


def page(*times):
    return {"view": "telegram_times", "user_id": OWNER, "from": START, "to": END, "times": list(times)}


@patch("app.service.datetime", Clock)
class QuietImpactTest(unittest.TestCase):
    def setUp(self):
        self.store = Mock(available=True, schema_ready=True)
        self.store.preferences_quiet.return_value = ("22:00", "02:00")
        self.auth = Mock()
        self.auth.account_status.return_value = {"active": True, "timezone": "America/New_York"}
        self.batch = Mock()
        self.batch.telegram_times.return_value = page()
        self.telegram = Mock(configured=False)
        self.service = NotifyService(Settings(internal_service_token="test-only"), self.store, self.auth,
                                     telegram=self.telegram, batch=self.batch)

    def assert_failure(self, code=503, reason="quiet_preview_incomplete"):
        with self.assertRaises(ServiceError) as caught:
            self.service.preview_preferences(OWNER, OFF)
        self.assertEqual((caught.exception.status, caught.exception.code), (code, reason))

    def test_weighted_overnight_dst_and_half_open_boundaries_are_read_only(self):
        self.batch.telegram_times.return_value = page(
            group(START, 4),                        # 22:00, old only
            group("2026-11-01T05:30:00Z", 2),      # first 01:30
            group("2026-11-01T06:30:00.0Z", 3),    # second 01:30
            group("2026-11-01T07:00:00.00Z", 6),   # 02:00, new only
            group("2026-11-01T12:00:00Z", 8),      # 07:00, neither
            group("2026-12-01T02:00:00.122Z", 1))  # 21:00, neither
        self.assertEqual(self.service.preview_preferences(OWNER, PROPOSED), {
            "view": "quiet_impact", "from": START, "to": END, "timezone": "America/New_York",
            "current": {"start": "22:00", "end": "02:00"}, "proposed": PROPOSED["quiet_hours"],
            "total": 24, "current_matches": 9, "proposed_matches": 11, "added": 6, "removed": 4})
        self.assertEqual(self.auth.method_calls, [call.account_status(OWNER)])
        self.assertEqual(self.store.method_calls, [call.preferences_quiet(OWNER)])
        self.assertEqual(self.batch.method_calls, [call.telegram_times(OWNER, START, END)])
        self.assertEqual(self.telegram.method_calls, [])

    def test_disable_enable_empty_and_safe_maximum(self):
        self.assertEqual(self.service.preview_preferences(OWNER, OFF)["total"], 0)
        maximum = 2**53 - 1
        self.batch.telegram_times.return_value = page(group(START, maximum))
        result = self.service.preview_preferences(OWNER, OFF)
        self.assertIsNone(result["proposed"])
        self.assertEqual((result["removed"], result["proposed_matches"]), (maximum, 0))
        self.store.preferences_quiet.return_value = None
        result = self.service.preview_preferences(OWNER, {"quiet_hours": {"start": "22:00", "end": "23:00"}})
        self.assertIsNone(result["current"])
        self.assertEqual((result["added"], result["current_matches"]), (maximum, 0))

    def test_preview_and_put_reject_the_same_bad_payloads_before_access(self):
        for body in [{}, {**OFF, "extra": True}, {"quiet_hours": []}, {"quiet_hours": {"start": "01:30"}},
                     *[{"quiet_hours": {"start": start, "end": "07:00"}}
                       for start in ("1:00", "24:00", "10:60", "07:00", "0１:00", 1, None)]]:
            for action in (self.service.preview_preferences, self.service.set_preferences):
                with self.subTest(body=body), self.assertRaises(ServiceError) as caught:
                    action(OWNER, body)
                self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.auth.method_calls + self.store.method_calls + self.batch.method_calls, [])

    def test_put_still_writes_only_the_explicitly_requested_preferences(self):
        self.auth.account.return_value = {"active": True, "timezone": "UTC"}
        for body in (PROPOSED, OFF):
            self.assertEqual(self.service.set_preferences(OWNER, body), {**body, "timezone": "UTC"})
        self.assertEqual(self.store.method_calls, [call.set_preferences(OWNER, "01:30", "07:00"),
                                                   call.set_preferences(OWNER, None, None)])
        self.assertEqual(self.batch.method_calls, [])

    def test_group_limit_and_normalized_whole_second_echo(self):
        class WholeSecond(Clock):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz).replace(microsecond=0)

        groups = [group(f"2026-11-01T03:00:{i // 1000:02d}.{i % 1000:03d}Z", 2) for i in range(5001)]
        payload = {**page(*groups[:5000]), "from": "2026-11-01T02:00:00Z", "to": "2026-12-01T02:00:00Z"}
        self.batch.telegram_times.return_value = payload
        with patch("app.service.datetime", WholeSecond):
            result = self.service.preview_preferences(OWNER, OFF)
            self.assertEqual(result["from"], "2026-11-01T02:00:00.000Z")
            self.assertEqual(result["total"], 10000)
            payload["times"] = groups
            self.assert_failure()

    def test_rejects_mixed_incomplete_or_unsafe_ledger(self):
        later = "2026-11-01T03:00:00Z"
        malformed = [
            {}, None, {**page(), "user_id": "other"}, {**page(), "view": "upcoming"},
            {**page(), "from": later}, {**page(), "to": START}, {**page(), "times": {}},
            page({}), page(group(END, 1)), page(group("2026-11-01T02:00:00.122Z", 1)),
            page(group(later, 1), group(START, 2)), page(group(later, 1), group("2026-11-01T03:00:00.000Z", 1)),
            page(group(START, 2**53 - 1), group(later, 1)),
            *[page(group(START, n)) for n in (0, -1, 1.5, True, "1", None, 2**53)],
            *[page(group(t, 1)) for t in (None, later[:-1], later[:-1] + ".0001Z", "2026-11-31T03:00:00Z")],
        ]
        for i, bad in enumerate(malformed):
            with self.subTest(case=i):
                self.batch.telegram_times.return_value = bad
                self.assert_failure()

    def test_dependency_failures_and_inactive_account(self):
        self.auth.account_status.return_value = {"active": False}
        self.assert_failure(401, "account_inactive")
        self.auth.account_status.side_effect = AuthenticationError("auth_unavailable")
        self.assert_failure()
        self.auth.account_status.side_effect = None
        self.auth.account_status.return_value = {"active": True, "timezone": "Invalid/Zone"}
        self.assert_failure()
        self.auth.account_status.return_value = {"active": True, "timezone": "UTC"}
        self.store.preferences_quiet.side_effect = OperationalError()
        self.assert_failure()
        self.batch.telegram_times.assert_not_called()
        self.store.preferences_quiet.side_effect = None
        self.batch.telegram_times.side_effect = BatchUnavailable()
        self.assert_failure()
        self.batch.telegram_times.side_effect = TelegramTimesLimit()
        self.assert_failure(422, "quiet_preview_limit")
        self.service.settings = Settings()
        self.assert_failure()
