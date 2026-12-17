"""Real MySQL transaction tests; enabled in CI with NOTIFY_MYSQL_TEST=1."""
import base64
import hashlib
import os
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from app.config import Settings
from app.service import NotifyService
from app.store import Store


@unittest.skipUnless(os.getenv("NOTIFY_MYSQL_TEST") == "1", "requires the MySQL CI service")
class MySQLStoreIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = Store(Settings(
            mysql_host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            mysql_port=int(os.getenv("MYSQL_PORT", "3306")),
            mysql_user=os.getenv("MYSQL_USER", "root"),
            mysql_password=os.getenv("MYSQL_PASSWORD", "test"),
            mysql_database=os.getenv("MYSQL_DATABASE", "notify"),
            mysql_tls_mode="disabled",
            app_env="test",
            encryption_key=base64.urlsafe_b64encode(b"i" * 32).decode(),
        ))
        cls.store.ensure_schema()

    def event(self, user_id, dispatch_id=None):
        now = datetime.now(timezone.utc) - timedelta(minutes=1)
        return {"dispatch_id": dispatch_id or str(uuid.uuid4()), "attempt": 1, "user_id": user_id,
                "schedule_id": str(uuid.uuid4()), "title": "integration", "start_at": now.isoformat(),
                "remind_at": now.isoformat(), "minutes_before": 10, "channel": "telegram",
                "schedule_revision": 1}

    def test_schema_initialization_is_repeatable(self):
        self.store.ensure_schema()
        self.assertTrue(self.store.ping())

    def test_quiet_hours_round_trip_preserves_padded_times_and_can_be_cleared(self):
        owner, other = str(uuid.uuid4()), str(uuid.uuid4())
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        self.assertIsNone(self.store.preferences_quiet(owner))
        for start, end in (("22:00", "07:05"), ("00:00", "09:00"), ("08:01", "23:59")):
            self.store.set_preferences(owner, start, end)
            self.assertEqual(self.store.preferences_quiet(owner), (start, end))
            self.assertEqual(self.store.get_preferences(owner), {"quiet_hours": {"start": start, "end": end}})
            self.assertIsNone(self.store.preferences_quiet(other))
        self.store.set_preferences(owner, None, None)
        self.assertEqual(self.store.get_preferences(owner), {"quiet_hours": None})

    def test_recent_keyset_breaks_timestamp_ties_and_reads_one_extra(self):
        owner, sid = str(uuid.uuid4()), str(uuid.uuid4())
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        end = datetime.now(timezone.utc).replace(microsecond=0)
        at = end - timedelta(minutes=10)
        start = end - timedelta(days=1)
        ids = sorted([str(uuid.uuid4()) for _ in range(5)], reverse=True)
        with self.store.connect() as conn, conn.cursor() as cursor:
            for dispatch, scheduled in zip(ids, [at, at, at, start, end]):
                cursor.execute(
                    "INSERT INTO notification_history(id,dispatch_id,user_id,schedule_id,channel,status,scheduled_at) "
                    "VALUES(%s,%s,%s,%s,'telegram','sent',%s)",
                    (str(uuid.uuid4()), dispatch, owner, sid, scheduled.replace(tzinfo=None)),
                )
            conn.commit()
        first = self.store.history(owner, start, end, 2, sid, recent=True)
        self.assertEqual([r["dispatch_id"] for r in first], ids[:3])
        last = self.store.history(owner, start, end, 2, sid, recent=True, before=(at, ids[1]))
        self.assertEqual([r["dispatch_id"] for r in last], ids[2:4])

    def test_scoped_history_filters_owner_schedule_and_tests_before_limit(self):
        owner, other, sid, target = (str(uuid.uuid4()) for _ in range(4))
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        self.addCleanup(self.store.delete_user, other, str(uuid.uuid4()))
        now = datetime.now(timezone.utc)
        with self.store.connect() as conn, conn.cursor() as cursor:
            for minutes, (user, schedule, test) in enumerate([
                    (other, sid, 0), (owner, str(uuid.uuid4()), 0), (owner, sid, 1), (owner, sid, 0)], 1):
                cursor.execute(
                    "INSERT INTO notification_history(id,dispatch_id,user_id,schedule_id,channel,status,scheduled_at,is_test) "
                    "VALUES(%s,%s,%s,%s,'telegram','sent',%s,%s)",
                    (str(uuid.uuid4()), target if minutes == 4 else str(uuid.uuid4()), user, schedule,
                     (now - timedelta(minutes=minutes)).replace(tzinfo=None), test),
                )
            conn.commit()
        start = now - timedelta(hours=1)
        rows = self.store.history(owner, start, now, 1, sid)
        self.assertEqual([(r["dispatch_id"], r["schedule_id"]) for r in rows], [(target, sid)])
        all_rows = self.store.history(owner, start, now)
        self.assertEqual(len(all_rows), 3)
        self.assertTrue(any(row["is_test"] for row in all_rows))
        self.assertTrue(all("schedule_id" not in row for row in all_rows))

    def test_legacy_tombstone_blocks_resurrection_and_migrates_to_user_lock(self):
        user_id = str(uuid.uuid4())
        fingerprint = self.store._opaque_id(user_id)
        with self.store.connect() as conn, conn.cursor() as cursor:
            cursor.execute("INSERT INTO notify_deleted_users(user_fingerprint) VALUES(%s)", (fingerprint,))
            conn.commit()
        self.assertTrue(self.store.is_deleted_user(user_id))
        with self.assertRaisesRegex(ValueError, "account_deleted"):
            self.store.connect_telegram(user_id, hashlib.sha256(uuid.uuid4().bytes).digest(),
                                        datetime.now(timezone.utc) + timedelta(minutes=15))
        with self.store.connect() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT deleted_at FROM notify_user_state WHERE user_fingerprint=%s", (fingerprint,))
            self.assertIsNotNone(cursor.fetchone()["deleted_at"])

    def test_channel_ownership_and_telegram_challenge_are_one_time(self):
        user_id = str(uuid.uuid4())
        other_user = str(uuid.uuid4())
        token_hash = hashlib.sha256(uuid.uuid4().bytes).digest()
        expiry = datetime.now(timezone.utc) + timedelta(minutes=15)
        channel_id = self.store.connect_telegram(user_id, token_hash, expiry)
        other_channel = self.store.connect_telegram(other_user, hashlib.sha256(uuid.uuid4().bytes).digest(), expiry)
        update_id = uuid.uuid4().int % 1_000_000_000_000
        self.assertTrue(self.store.verify_telegram_challenge(token_hash, str(uuid.uuid4().int), update_id))
        self.assertFalse(self.store.verify_telegram_challenge(token_hash, str(uuid.uuid4().int), update_id + 1))
        self.assertEqual([item["id"] for item in self.store.list_channels(user_id)], [channel_id])
        self.assertEqual([item["id"] for item in self.store.list_channels(other_user)], [other_channel])
        self.assertTrue(self.store.list_channels(user_id)[0]["verified"])
        self.assertFalse(self.store.list_channels(user_id)[0]["consent"])
        self.store.delete_user(user_id, str(uuid.uuid4()))
        self.store.delete_user(other_user, str(uuid.uuid4()))

    def test_preview_consent_tracks_verified_owner_revocation_and_disconnect(self):
        owner, other = str(uuid.uuid4()), str(uuid.uuid4())
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        token = hashlib.sha256(uuid.uuid4().bytes).digest()
        channel = self.store.connect_telegram(owner, token, datetime.now(timezone.utc) + timedelta(minutes=5))
        self.assertIsNone(self.store.verified_telegram_consent(owner))
        self.assertTrue(self.store.verify_telegram_challenge(token, str(uuid.uuid4().int), uuid.uuid4().int % 10**12))
        self.assertIs(self.store.verified_telegram_consent(owner), False)
        self.assertTrue(self.store.set_consent(owner, channel, True))
        self.assertIs(self.store.verified_telegram_consent(owner), True)
        self.assertIsNone(self.store.verified_telegram_consent(other))
        self.assertTrue(self.store.set_consent(owner, channel, False))
        self.assertIs(self.store.verified_telegram_consent(owner), False)
        self.assertTrue(self.store.disconnect(owner, channel))
        self.assertIsNone(self.store.verified_telegram_consent(owner))

    def test_test_notification_in_progress_expires_to_unknown(self):
        user_id = str(uuid.uuid4())
        channel_id = str(uuid.uuid4())
        dispatch_id = str(uuid.uuid4())
        scheduled_at = datetime.now(timezone.utc)
        with self.store.connect() as conn, conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO notify_channels(id,user_id,channel,destination_ciphertext,verified_at,consent_at) "
                "VALUES(%s,%s,'telegram',%s,UTC_TIMESTAMP(3),UTC_TIMESTAMP(3))",
                (channel_id, user_id, b"test-encrypted"),
            )
            cursor.execute(
                "INSERT INTO notification_history(id,dispatch_id,user_id,channel_id,channel,status,scheduled_at,is_test,"
                "attempt_count,processing_attempt,processing_started_at) "
                "VALUES(%s,%s,%s,%s,'telegram','processing',%s,1,1,1,UTC_TIMESTAMP(3)-INTERVAL 31 SECOND)",
                (str(uuid.uuid4()), dispatch_id, user_id, channel_id, scheduled_at.replace(tzinfo=None)),
            )
            conn.commit()
        result = self.store.reserve_test(user_id, channel_id, dispatch_id, scheduled_at)
        self.assertEqual((result[0], result[2]), ("unknown", None))
        self.store.delete_user(user_id, str(uuid.uuid4()))

    def test_test_notification_is_rate_limited_per_user_channel(self):
        user_id = str(uuid.uuid4())
        token_hash = hashlib.sha256(uuid.uuid4().bytes).digest()
        channel_id = self.store.connect_telegram(user_id, token_hash, datetime.now(timezone.utc) + timedelta(minutes=15))
        self.assertTrue(self.store.verify_telegram_challenge(token_hash, str(uuid.uuid4().int), uuid.uuid4().int % 1_000_000_000_000))
        self.assertTrue(self.store.set_consent(user_id, channel_id, True))
        now = datetime.now(timezone.utc)
        first_dispatch = str(uuid.uuid4())
        state, _, _ = self.store.reserve_test(user_id, channel_id, first_dispatch, now)
        self.assertEqual(state, "claimed")
        self.store.finish_test(first_dispatch, "sent", None, "fake-receipt")
        with self.assertRaisesRegex(ValueError, "test_rate_limited"):
            self.store.reserve_test(user_id, channel_id, str(uuid.uuid4()), now)
        self.store.delete_user(user_id, str(uuid.uuid4()))

    def test_concurrent_duplicate_attempt_has_single_claimant(self):
        user_id = str(uuid.uuid4())
        event = self.event(user_id)
        barrier = threading.Barrier(2)
        results = []

        def claim():
            barrier.wait()
            results.append(self.store.claim_dispatch(event, "channel", datetime.now(timezone.utc)))

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertCountEqual([result[0] for result in results], ["claimed", "in_flight"])
        self.store.delete_user(user_id, str(uuid.uuid4()))

    def test_delete_racing_with_dispatch_prevents_late_user_data(self):
        user_id = str(uuid.uuid4())
        event = self.event(user_id)
        barrier = threading.Barrier(2)
        outcomes = []

        def claim():
            barrier.wait()
            outcomes.append(self.store.claim_dispatch(event, None, datetime.now(timezone.utc))[0])

        def delete():
            barrier.wait()
            self.store.delete_user(user_id, "delete-" + str(uuid.uuid4()))

        threads = [threading.Thread(target=claim), threading.Thread(target=delete)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(self.store.is_deleted_user(user_id))
        self.assertEqual(self.store.claim_dispatch(event, None, datetime.now(timezone.utc))[0], "deleted")
        with self.store.connect() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS total FROM notification_history WHERE user_id=%s", (user_id,))
            self.assertEqual(cursor.fetchone()["total"], 0)

    def test_duplicate_result_completion_is_durable_once(self):
        user_id = str(uuid.uuid4())
        event = self.event(user_id)
        schedule = datetime.now(timezone.utc)
        barrier = threading.Barrier(2)
        results = []

        def save():
            barrier.wait()
            results.append(self.store.record_result(event, None, schedule, "accepted", None, "receipt"))

        threads = [threading.Thread(target=save) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sum(bool(result["_new_completion"]) for result in results), 1)
        self.store.delete_user(user_id, str(uuid.uuid4()))

    def _dispatch_state(self, event):
        with self.store.connect() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT * FROM notification_history WHERE dispatch_id=%s", (event["dispatch_id"],))
            history = cursor.fetchone()
            cursor.execute("SELECT * FROM notification_attempts WHERE dispatch_id=%s ORDER BY attempt",
                           (event["dispatch_id"],))
            return history, list(cursor.fetchall())

    def test_redelivery_after_provider_disabled_replays_original_acceptance(self):
        owner = str(uuid.uuid4())
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        event = self.event(owner)
        scheduled = datetime.fromisoformat(event["remind_at"])
        self.assertEqual(self.store.claim_dispatch(event, None, scheduled), ("claimed", None))
        accepted = self.store.record_result(event, None, scheduled, "accepted", None, "original-receipt")
        self.assertTrue(accepted.pop("_new_completion"))
        initial = self._dispatch_state(event)
        self.assertEqual(initial[0]["status"], "sent")
        self.assertEqual(initial[0]["provider_receipt_id"], "original-receipt")
        self.assertEqual(initial[1][0]["provider_receipt_id"], "original-receipt")
        telegram = Mock(configured=False)
        service = NotifyService(Settings(), self.store, auth=Mock(), batch=Mock(), core=Mock(), telegram=telegram)
        service.metrics = Mock()
        for configured in (False, True):
            telegram.configured = configured
            self.assertEqual(service.deliver(event), accepted)
        telegram.send_reminder.assert_not_called()
        service.metrics.record_attempt_completion.assert_not_called()
        late = self.store.record_result(event, None, scheduled, "skipped", "provider_unavailable", "late")
        self.assertFalse(late.pop("_new_completion"))
        self.assertEqual(late, accepted)
        self.assertEqual(self._dispatch_state(event), initial)

    def test_old_attempt_replay_cannot_regress_newer_processing_or_success(self):
        owner = str(uuid.uuid4())
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        first = self.event(owner)
        second = dict(first, attempt=2)
        scheduled = datetime.fromisoformat(first["remind_at"])
        failed = self.store.record_result(first, None, scheduled, "retryable_failure", "busy", None)
        failed["_new_completion"] = False
        self.assertEqual(self.store.claim_dispatch(second, None, scheduled), ("claimed", None))
        self.assertEqual(self.store.save_terminal_without_channel(second, "skipped", "provider_unavailable"),
                         {"in_flight": True})
        self.assertEqual(self.store.save_terminal_without_channel(first, "skipped", "provider_unavailable"), failed)
        self.assertEqual(self._dispatch_state(second)[0]["status"], "processing")
        self.store.record_result(second, None, scheduled, "accepted", None, "second-receipt")
        accepted = self._dispatch_state(second)
        self.assertEqual(accepted[0]["attempt_count"], 2)
        self.assertEqual(accepted[0]["provider_receipt_id"], "second-receipt")
        self.assertEqual(self.store.save_terminal_without_channel(first, "skipped", "provider_unavailable"), failed)
        self.assertEqual(self._dispatch_state(second), accepted)

    def test_disabled_replay_preserves_interrupted_attempt_and_deletion(self):
        owner = str(uuid.uuid4())
        event = self.event(owner)
        scheduled = datetime.fromisoformat(event["remind_at"])
        self.store.claim_dispatch(event, None, scheduled)
        with self.store.connect() as conn, conn.cursor() as cursor:
            cursor.execute("UPDATE notification_history SET processing_started_at=UTC_TIMESTAMP(3)-INTERVAL 31 SECOND "
                           "WHERE dispatch_id=%s", (event["dispatch_id"],))
            conn.commit()
        stale = self.store.save_terminal_without_channel(event, "skipped", "provider_unavailable")
        self.assertEqual((stale["status"], stale["reason_code"]), ("unknown", "worker_interrupted"))
        self.assertTrue(stale["occurred_at"])
        self.assertTrue(stale["_new_completion"])
        stale["_new_completion"] = False
        self.assertEqual(self.store.save_terminal_without_channel(event, "skipped", "provider_unavailable"), stale)
        self.store.delete_user(owner, str(uuid.uuid4()))
        deleted = self.store.save_terminal_without_channel(event, "skipped", "provider_unavailable")
        self.assertEqual(deleted["reason_code"], "account_deleted")
        self.assertFalse(deleted["_new_completion"])
        self.assertEqual(self._dispatch_state(event), (None, []))

    def test_conflicting_dispatch_owner_cannot_replay_or_change_receipt(self):
        owner, other = str(uuid.uuid4()), str(uuid.uuid4())
        self.addCleanup(self.store.delete_user, owner, str(uuid.uuid4()))
        self.addCleanup(self.store.delete_user, other, str(uuid.uuid4()))
        event = self.event(owner)
        scheduled = datetime.fromisoformat(event["remind_at"])
        self.store.record_result(event, None, scheduled, "accepted", None, "private-receipt")
        initial = self._dispatch_state(event)
        foreign = dict(event, user_id=other)
        with self.assertRaisesRegex(ValueError, "^dispatch_identity_mismatch$"):
            self.store.claim_dispatch(foreign, None, scheduled)
        with self.assertRaisesRegex(ValueError, "^dispatch_identity_mismatch$"):
            self.store.save_terminal_without_channel(foreign, "skipped", "provider_unavailable")
        with self.assertRaisesRegex(ValueError, "^dispatch_identity_mismatch$"):
            self.store.record_result(foreign, None, scheduled, "skipped", "provider_unavailable", None)
        self.assertEqual(self._dispatch_state(event), initial)


if __name__ == "__main__":
    unittest.main()
