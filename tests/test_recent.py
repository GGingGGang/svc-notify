import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from app.batch import BatchUnavailable
from app.config import Settings
from app.service import NotifyService, ServiceError


OWNER = "12345678-1234-1234-1234-123456789abc"
SID = "12345678-1234-1234-1234-123456789def"
AT = "2026-10-31T22:30:00Z"
QUERY = {"view": ["recent"], "limit": ["2"]}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 1, 2, 0, 0, 123999, tzinfo=timezone.utc).astimezone(tz)


def uid(index):
    return f"12345678-1234-1234-1234-{index:012d}"


def remote(index, **fields):
    return {"dispatch_id": uid(index), "channel": "telegram", "schedule_id": SID, "status": "pending",
            "attempt_count": 1, "scheduled_at": AT, "created_at": None, **fields}


def local(index, **fields):
    return remote(index, id=uid(index + 1000), is_test=False, status="sent", **fields)


def page(*items, **fields):
    return {"view": "recent", "user_id": OWNER, "has_more": False, "reminders": list(items), **fields}


@patch("app.service.datetime", Clock)
class RecentHistoryTest(unittest.TestCase):
    def setUp(self):
        self.store = Mock(available=True, schema_ready=True)
        self.store.history.return_value = []
        self.auth = Mock()
        self.auth.account_status.return_value = {"active": True, "timezone": "Asia/Seoul"}
        self.batch = Mock()
        self.batch.recent_reminders.return_value = page()
        self.service = NotifyService(Settings(internal_service_token="test-only"), self.store, self.auth,
                                     telegram=Mock(), batch=self.batch)

    def assert_error(self, query, status=503, reason="history_incomplete", owner=OWNER):
        with self.assertRaises(ServiceError) as caught:
            self.service.history(owner, query)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, reason))

    def test_scoped_overlap_and_interleaved_ties_resume_from_merged_position(self):
        query = {**QUERY, "schedule_id": [SID.upper()]}
        self.store.history.return_value = [local(4, destination="private"), local(2)]
        self.batch.recent_reminders.return_value = page(remote(4, title="private"), remote(3), schedule_id=SID)
        first = self.service.history(OWNER, query)
        self.assertEqual(first["timezone"], "Asia/Seoul")
        self.assertEqual(first["schedule_id"], SID)
        self.assertTrue(first["has_more"])
        self.assertRegex(first["next_cursor"], r"^[A-Za-z0-9_-]{1,512}$")
        self.assertEqual(first["notifications"], [
            {**local(4), "scheduled_at": "2026-10-31T22:30:00.000Z", "reason_code": None},
            {**remote(3), "id": uid(3), "scheduled_at": "2026-10-31T22:30:00.000Z", "reason_code": None,
             "is_test": False}])
        self.store.history.return_value = [local(2)]
        self.batch.recent_reminders.return_value = page(schedule_id=SID, before_at=AT, before_dispatch_id=uid(3))
        with patch.object(Clock, "now", return_value=Clock.now() + timedelta(minutes=3)):
            last = self.service.history(OWNER, {**query, "cursor": [first["next_cursor"]]})
        self.assertEqual((last["from"], last["to"]), (first["from"], first["to"]))
        self.assertEqual(last["from"], "2026-10-02T02:00:00.123Z")
        self.assertEqual(last["to"], "2026-11-01T02:00:00.123Z")
        self.assertEqual([r["dispatch_id"] for r in last["notifications"]], [uid(2)])
        self.assertIsNone(last["next_cursor"])
        self.assertFalse(last["has_more"])
        self.store.history.assert_called_with(OWNER, datetime.fromisoformat("2026-10-02T02:03:00.123Z"),
            datetime.fromisoformat(last["to"]), 2, SID, recent=True, before=(datetime.fromisoformat(AT), uid(3)))
        self.batch.recent_reminders.assert_called_with(OWNER, "2026-10-02T02:03:00.123Z", last["to"], 2, SID,
                                                      before=("2026-10-31T22:30:00.000Z", uid(3)))

    def test_all_pages_merge_realistic_prefixes_without_gaps_or_duplicates(self):
        local_ids = set(range(1, 420, 2))
        remote_ids = set(range(1, 420, 3))

        def store_rows(*args, before, **kwargs):
            return [local(i) for i in sorted(local_ids, reverse=True) if not before or uid(i) < before[1]][:101]

        def batch_rows(*args, before):
            items = [remote(i) for i in sorted(remote_ids, reverse=True) if not before or uid(i) < before[1]]
            echo = {"before_at": AT, "before_dispatch_id": before[1]} if before else {}
            return page(*items[:100], has_more=len(items) > 100, **echo)

        self.store.history.side_effect = store_rows
        self.batch.recent_reminders.side_effect = batch_rows
        query = {"view": ["recent"]}
        ids = []
        for _ in range(3):
            result = self.service.history(OWNER, query)
            ids.extend(row["dispatch_id"] for row in result["notifications"])
            if not result["has_more"]:
                break
            query["cursor"] = [result["next_cursor"]]
        self.assertEqual(ids, [uid(i) for i in sorted(local_ids | remote_ids, reverse=True)])
        self.assertIsNone(result["next_cursor"])

    def test_local_test_record_uses_created_time_and_has_no_schedule(self):
        record = {**local(2), "is_test": True, "scheduled_at": None, "created_at": AT, "schedule_id": None}
        self.store.history.return_value = [record]
        result = self.service.history(OWNER, QUERY)
        item = result["notifications"][0]
        self.assertNotIn("schedule_id", item)
        self.assertTrue(item["is_test"])
        self.assertIsNone(item["scheduled_at"])
        self.assertEqual(item["created_at"], "2026-10-31T22:30:00.000Z")
        self.batch.recent_reminders.return_value = page(schedule_id=SID)
        self.assert_error({**QUERY, "schedule_id": [SID]})

    def test_scope_tamper_expiry_and_cross_view_rejection(self):
        self.batch.recent_reminders.return_value = page(remote(3), remote(2), has_more=True)
        token = self.service.history(OWNER, QUERY)["next_cursor"]
        self.batch.reset_mock()
        resumed = {**QUERY, "cursor": [token]}
        for altered in ({"schedule_id": [SID]}, {"days": ["29"]}, {"limit": ["1"]}, {"view": ["upcoming"]},
                        {"cursor": [token, token]}, {"cursor": [""]}, {"cursor": [token[::-1]]}):
            self.assert_error({**resumed, **altered}, 400, "invalid_cursor")
        self.assert_error(resumed, 400, "invalid_cursor", owner=SID)
        with patch.object(Clock, "now", return_value=Clock.now() + timedelta(minutes=15)):
            self.assert_error(resumed, 400, "invalid_cursor")
        self.assertEqual(self.batch.method_calls, [])
        for bad in ({"from": [""]}, {"days": ["0"]}, {"days": ["31"]}, {"limit": ["101"]},
                    {"limit": ["1", "1"]}, {"days": [""]}):
            self.assert_error({**QUERY, **bad}, 400, "invalid_recent_query")

    def test_expired_retention_position_has_no_older_page(self):
        self.batch.recent_reminders.return_value = page(remote(3), remote(2, scheduled_at="2026-10-02T02:00:00.123Z"),
                                                       has_more=True)
        token = self.service.history(OWNER, QUERY)["next_cursor"]
        with patch.object(Clock, "now", return_value=Clock.now() + timedelta(milliseconds=1)):
            last = self.service.history(OWNER, {**QUERY, "cursor": [token]})
        self.assertEqual(last["notifications"], [])
        self.assertIsNone(last["next_cursor"])
        self.batch.recent_reminders.assert_called_once()

    def test_unavailable_or_inconsistent_sources_fail_closed(self):
        for invalid in ({"reminders": []}, page(user_id=SID), page(view="upcoming"), page(schedule_id=SID),
                        page(before_at=AT), page(has_more=True), page(has_more=0), page(remote(1, is_test=True)),
                        page(remote(1, scheduled_at="2026-11-01T02:00:00.123Z")), page(remote(1, user_id=SID)),
                        page(remote(1), remote(2)), page(remote(2), remote(2)), page(remote(1, attempt_count=True))):
            self.batch.recent_reminders.return_value = invalid
            self.assert_error(QUERY)
        self.batch.recent_reminders.return_value = page(remote(2))
        self.store.history.return_value = [local(2, scheduled_at="2026-10-31T22:31:00Z")]
        self.assert_error(QUERY)
        self.batch.recent_reminders.side_effect = BatchUnavailable()
        self.assert_error(QUERY)
        self.auth.account_status.return_value = {"active": False}
        self.assert_error(QUERY, 401, "account_inactive")

    def test_resumed_page_requires_position_echo_and_exclusive_boundary(self):
        self.batch.recent_reminders.return_value = page(remote(3), remote(2), has_more=True)
        token = self.service.history(OWNER, QUERY)["next_cursor"]
        for invalid in (page(), page(before_at=AT), page(before_at=AT, before_dispatch_id=uid(1)),
                        page(before_at="2026-10-31T22:30:00.001Z", before_dispatch_id=uid(2)),
                        page(remote(2), before_at=AT, before_dispatch_id=uid(2)),
                        page(remote(3), before_at=AT, before_dispatch_id=uid(2))):
            self.batch.recent_reminders.return_value = invalid
            self.assert_error({**QUERY, "cursor": [token]})
