import unittest
import base64
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

from app.config import Settings
from app.batch import BatchUnavailable
from app.service import NotifyService, ServiceError, _in_quiet_hours, _merge_histories
from app.telegram import DeliveryResult
from app.store import Store


class FakeStore:
    available = True
    schema_ready = True

    def __init__(self):
        self.deleted = False
        self.quiet = None
        self.saved = []
        self.history_range = None

    def is_deleted_user(self, _user):
        return self.deleted

    def active_channel(self, _user):
        return {"id": "channel", "chat_id": "12345"}

    def claim_dispatch(self, event, _channel_id, _scheduled_at):
        return "deleted" if self.deleted else ("claimed", None)

    def preferences_quiet(self, _user):
        return self.quiet

    def record_result(self, event, _channel_id, _scheduled, status, reason, receipt):
        result = {"dispatch_id": event["dispatch_id"], "attempt": event["attempt"], "status": status,
                  "reason_code": reason, "provider_receipt_id": receipt}
        self.saved.append(result)
        return result

    def save_terminal_without_channel(self, event, status, reason):
        return self.record_result(event, None, None, status, reason, None)

    def history(self, _user, from_at, to_at, _limit=100, schedule_id=None):
        self.history_range = (from_at, to_at)
        return []

    def reserve_test(self, _user, _channel, _dispatch, _scheduled):
        return "claimed", "notification-id", "12345"

    def finish_test(self, dispatch, status, reason, receipt):
        self.test_result = (dispatch, status, reason, receipt)


class NotifyServiceTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.auth = Mock()
        self.auth.account.return_value = {"active": True, "timezone": "UTC"}
        self.core = Mock()
        self.core.reminder_validity.return_value = {"valid": True}
        self.batch = Mock()
        self.batch.reminder_history.return_value = []
        self.telegram = Mock()
        self.telegram.configured = True
        self.telegram.send_reminder.return_value = DeliveryResult("accepted", None, "receipt")
        self.service = NotifyService(Settings(telegram_bot_token="token"), self.store, self.auth,
                                     self.core, self.telegram)
        when = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.event = {"dispatch_id": "dispatch", "attempt": 1, "user_id": "user", "schedule_id": "schedule",
                      "title": "Example", "start_at": when.isoformat(), "remind_at": when.isoformat(),
                      "minutes_before": 10, "channel": "telegram", "schedule_revision": 1}
        snapshot = {"valid": True, "dispatch_id": "dispatch", "attempt": 1, "user_id": "user",
                    "schedule_id": "schedule", "revision": 4, "start_at": self.event["start_at"],
                    "remind_at": self.event["remind_at"], "minutes_before": 10, "channel": "telegram",
                    "title": "Example"}
        self.snapshot = snapshot
        self.batch.reminder_validity.side_effect = [snapshot, snapshot]
        self.service = NotifyService(Settings(telegram_bot_token="token"), self.store, self.auth,
                                     self.core, self.telegram, self.batch)

    def test_dispatch_preflights_and_records_provider_acceptance(self):
        result = self.service.deliver(self.event)
        self.assertEqual(result["status"], "accepted")
        self.core.reminder_validity.assert_called_once_with(self.event, revision=4)
        self.assertEqual(self.batch.reminder_validity.call_count, 2)
        self.telegram.send_reminder.assert_called_once()
        self.assertEqual(self.store.saved[0]["status"], "accepted")

    def test_unverified_or_unconsented_channel_is_skipped(self):
        self.store.active_channel = lambda _user: None
        result = self.service.deliver(self.event)
        self.assertEqual((result["status"], result["reason_code"]), ("skipped", "channel_not_connected"))
        self.telegram.send_reminder.assert_not_called()

    def test_deleted_user_due_event_does_not_recreate_history(self):
        self.store.deleted = True
        result = self.service.deliver(self.event)
        self.assertEqual((result["status"], result["reason_code"]), ("cancelled", "account_deleted"))
        self.assertEqual(self.store.saved, [])

    def test_unsupported_channels_are_not_mapped_to_telegram(self):
        self.event["channel"] = "push"
        result = self.service.deliver(self.event)
        self.assertEqual((result["status"], result["reason_code"]), ("skipped", "channel_unsupported"))
        self.telegram.send_reminder.assert_not_called()

    def test_disabled_provider_replays_saved_acceptance_without_send_or_metric(self):
        self.telegram.configured = False
        self.service.metrics = Mock()
        self.store.active_channel = Mock()
        prior = {"dispatch_id": "dispatch", "attempt": 1, "status": "accepted",
                 "provider_receipt_id": "receipt", "occurred_at": "2026-12-18T01:00:00.000Z"}
        self.store.save_terminal_without_channel = Mock(return_value=dict(prior, _new_completion=False))
        self.assertEqual(self.service.deliver(self.event), prior)
        self.store.save_terminal_without_channel.assert_called_once_with(self.event, "skipped", "provider_unavailable")
        self.store.active_channel.assert_not_called()
        self.service.metrics.record_attempt_completion.assert_not_called()
        self.telegram.send_reminder.assert_not_called()
        self.assertEqual(self.store.saved, [])

    def test_disabled_provider_only_counts_new_completions(self):
        self.telegram.configured = False
        self.service.metrics = Mock()
        skip = {"dispatch_id": "dispatch", "attempt": 1, "status": "skipped", "reason_code": "provider_unavailable"}
        self.store.save_terminal_without_channel = Mock(side_effect=[
            {"in_flight": True}, dict(skip, _new_completion=True), dict(skip, _new_completion=False)])
        self.assertEqual(self.service.deliver(self.event), {"in_flight": True})
        self.assertEqual(self.service.deliver(self.event), skip)
        self.assertEqual(self.service.deliver(self.event), skip)
        self.service.metrics.record_attempt_completion.assert_called_once_with("skipped")
        self.telegram.send_reminder.assert_not_called()

    def test_store_replays_prior_attempt_before_examining_current_processing(self):
        store = Store.__new__(Store)
        store._lock_user = Mock(return_value=True)
        store.connect = MagicMock()
        cursor = store.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        row = {"user_id": "user", "schedule_id": "schedule", "channel": "telegram", "is_test": 0,
               "processing_attempt": 2, "status": "processing"}
        prior = {"attempt": 1, "status": "retryable_failure", "reason_code": "busy",
                 "occurred_at": datetime(2026, 12, 18, 1, 2, 3, 456000)}
        cursor.fetchone.side_effect = [row, prior, row, prior]
        first = store.save_terminal_without_channel(self.event, "skipped", "provider_unavailable")
        late = store.record_result(self.event, None, datetime.now(timezone.utc), "accepted", None, "late")
        self.assertEqual(first, late)
        self.assertEqual(first, {"dispatch_id": "dispatch", "attempt": 1, "status": "retryable_failure",
                                 "reason_code": "busy", "occurred_at": "2026-12-18T01:02:03.456Z",
                                 "_new_completion": False})
        self.assertTrue(all(c.args[0].startswith("SELECT") for c in cursor.execute.call_args_list))

    def test_foreign_or_test_history_cannot_reveal_the_prior_receipt(self):
        owner = {"user_id": "user", "schedule_id": "schedule", "channel": "telegram", "is_test": 0}
        for mismatch in ({"user_id": "other"}, {"schedule_id": "other"}, {"channel": "push"}, {"is_test": 1}):
            cursor = Mock()
            cursor.fetchone.return_value = {**owner, **mismatch}
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(ValueError, "dispatch_identity_mismatch"):
                Store._locked_dispatch(cursor, self.event)
            cursor.execute.assert_called_once()
            self.assertNotIn("notification_attempts", cursor.execute.call_args.args[0])

    def test_dnd_handles_midnight_wrap(self):
        self.assertTrue(_in_quiet_hours("23:30", "22:00", "07:00"))
        self.assertTrue(_in_quiet_hours("06:59", "22:00", "07:00"))
        self.assertFalse(_in_quiet_hours("07:00", "22:00", "07:00"))

    def test_history_default_range_is_valid_30_days(self):
        response = self.service.history("user", {})
        self.assertEqual(response, {"notifications": []})
        start, end = self.store.history_range
        self.assertEqual(end - start, timedelta(days=30))
        self.batch.reminder_history.assert_called_once()

    def test_history_is_explicitly_incomplete_when_batch_unavailable(self):
        self.batch.reminder_history.side_effect = BatchUnavailable("batch_unavailable")
        with self.assertRaises(ServiceError) as caught:
            self.service.history("user", {})
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "history_incomplete"))

    def test_scoped_history_merges_then_limits_with_ids_on_all_sources(self):
        sid = "12345678-abcd-4321-abcd-0123456789ab"

        def row(dispatch, day, status="pending"):
            return {"dispatch_id": dispatch, "schedule_id": sid, "channel": "telegram",
                    "status": status, "scheduled_at": f"2026-10-{day}T12:00:00Z"}

        self.store.history = Mock(return_value=[row("both", 14, "sent"), row("local", 13, "unknown")])
        self.batch.reminder_history.return_value = [row("both", 14), row("remote", 12), row("old", 11)]
        page = self.service.history("owner", {"schedule_id": [sid], "limit": ["3"]})
        self.assertEqual(page["schedule_id"], sid)
        self.assertEqual([(item["dispatch_id"], item["status"], item["schedule_id"])
                          for item in page["notifications"]],
                         [("both", "sent", sid), ("local", "unknown", sid), ("remote", "pending", sid)])

    def test_scoped_history_uses_the_same_tiebreaker_for_both_ledgers(self):
        sid = "12345678-abcd-4321-abcd-0123456789ab"
        row = {"schedule_id": sid, "channel": "telegram", "status": "sent",
               "scheduled_at": "2026-10-14T12:00:00Z"}
        self.store.history = Mock(return_value=[dict(row, dispatch_id="b")])
        self.batch.reminder_history.return_value = [dict(row, dispatch_id="a")]
        result = self.service.history("owner", {"schedule_id": [sid], "limit": ["1"]})
        self.assertEqual([item["dispatch_id"] for item in result["notifications"]], ["b"])

    def test_history_sql_binds_owner_and_schedule_before_limit(self):
        store = Mock(spec=Store)
        store.connect = MagicMock()
        cursor = store.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = []
        now = datetime.now(timezone.utc)
        Store.history(store, "owner", now - timedelta(days=1), now, 1, "schedule")
        sql, args = cursor.execute.call_args.args
        self.assertIn("h.user_id=%s AND h.schedule_id=%s AND h.is_test=0", sql.split("ORDER BY")[0])
        self.assertIn("DESC, h.dispatch_id DESC LIMIT %s", sql)
        self.assertEqual(args[:2], ("owner", "schedule"))
        self.assertEqual(args[-1], 1)

    def test_scoped_history_rejects_mixed_or_incomplete_results(self):
        sid = "12345678-abcd-4321-abcd-0123456789ab"
        query = {"schedule_id": [sid]}
        for bad in ({}, {"schedule_id": "other"}, {"schedule_id": sid, "is_test": True},
                    {"schedule_id": sid, "user_id": "other"}):
            self.batch.reminder_history.return_value = [dict(bad, dispatch_id="x", channel="telegram",
                status="pending", scheduled_at="2026-10-10T12:00:00Z")]
            with self.subTest(row=bad), self.assertRaises(ServiceError) as caught:
                self.service.history("owner", query)
            self.assertEqual((caught.exception.status, caught.exception.code), (503, "history_incomplete"))
        self.batch.reminder_history.side_effect = BatchUnavailable()
        with self.assertRaises(ServiceError) as caught:
            self.service.history("owner", query)
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "history_incomplete"))

    def test_history_merge_deduplicates_dispatch_and_uses_batch_exhaustion(self):
        scheduled = "2026-10-29T09:50:00Z"
        local = [{"id": "local-row", "dispatch_id": "dispatch", "channel": "telegram", "status": "failed",
                  "reason_code": "provider_busy", "attempt_count": 2, "scheduled_at": scheduled,
                  "created_at": "2026-10-29T09:52:00Z", "is_test": False}]
        batch = [{"dispatch_id": "dispatch", "channel": "telegram", "status": "failed",
                  "reason_code": "retry_exhausted", "attempt_count": 3, "scheduled_at": scheduled,
                  "created_at": "2026-10-29T09:50:00Z"},
                 {"dispatch_id": "pending", "channel": "telegram", "status": "dispatching",
                  "reason_code": None, "attempt_count": 0, "scheduled_at": "2026-10-29T10:00:00Z"}]
        merged = _merge_histories(local, batch, 100)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["status"], "pending")
        self.assertEqual(merged[1]["status"], "failed")
        self.assertEqual(merged[1]["id"], "local-row")
        self.assertEqual(merged[1]["reason_code"], "retry_exhausted")

    def test_metadata_only_title_change_uses_latest_batch_title(self):
        first = dict(self.snapshot)
        latest = dict(first, revision=5, title="New title")
        self.batch.reminder_validity.side_effect = [first, latest]
        self.service.deliver(self.event)
        sent_validity = self.telegram.send_reminder.call_args.args[2]
        self.assertEqual(sent_validity["title"], "New title")

    def test_changed_reminder_generation_is_not_sent(self):
        first = dict(self.snapshot)
        changed = dict(first, remind_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        self.batch.reminder_validity.side_effect = [first, changed]
        result = self.service.deliver(self.event)
        self.assertEqual((result["status"], result["reason_code"]), ("retryable_failure", "dispatch_changed"))
        self.telegram.send_reminder.assert_not_called()

    def test_consent_revoked_before_provider_call_is_not_sent(self):
        original = self.store.active_channel
        self.store.active_channel = Mock(side_effect=[original("user"), None])
        result = self.service.deliver(self.event)
        self.assertEqual((result["status"], result["reason_code"]), ("skipped", "consent_revoked"))
        self.telegram.send_reminder.assert_not_called()

    def test_explicit_test_notification_respects_dnd(self):
        self.store.preferences_quiet = lambda _user: ("00:00", "23:59")
        result = self.service.request_test("user", "channel-id", "idempotency-key")
        self.assertEqual((result["status"], result["reason_code"]), ("skipped", "do_not_disturb"))
        self.assertEqual(self.store.test_result[1:3], ("skipped", "do_not_disturb"))
        self.telegram.send_test.assert_not_called()

    def test_reminder_during_dnd_is_durable_skip(self):
        self.store.preferences_quiet = lambda _user: ("00:00", "23:59")
        result = self.service.deliver(self.event)
        self.assertEqual((result["status"], result["reason_code"]), ("skipped", "do_not_disturb"))
        self.telegram.send_reminder.assert_not_called()

    def test_telegram_start_webhook_rejects_group_and_non_owner(self):
        settings = Settings(telegram_webhook_secret="secret")
        service = NotifyService(settings, self.store, self.auth, self.core, self.telegram, self.batch)
        payload = {"update_id": 1, "message": {"text": "/start " + "x" * 24,
                   "chat": {"id": 123, "type": "group"}, "from": {"id": 123}}}
        self.assertFalse(service.telegram_update("secret", payload))
        self.store.verify_telegram_challenge = Mock(return_value=True)
        payload["message"]["chat"]["type"] = "private"
        payload["message"]["from"]["id"] = 456
        self.assertFalse(service.telegram_update("secret", payload))
        self.store.verify_telegram_challenge.assert_not_called()

    def test_destination_encryption_and_stable_deletion_tombstone(self):
        settings = Settings(encryption_key=base64.urlsafe_b64encode(b"k" * 32).decode())
        store = Store(settings)
        encrypted = store._encrypt("private-chat-id")
        self.assertNotIn(b"private-chat-id", encrypted)
        self.assertEqual(store._decrypt(encrypted), "private-chat-id")
        self.assertEqual(store._opaque_id("user-uuid"), Store._opaque_id("user-uuid"))


if __name__ == "__main__":
    unittest.main()
