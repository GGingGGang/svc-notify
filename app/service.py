from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pymysql.err import MySQLError

from app.auth import AuthClient, AuthenticationError
from app.batch import BatchClient, BatchUnavailable, TelegramTimesLimit
from app.config import Settings
from app.core import CoreClient, CoreUnavailable
from app.store import Store
from app.telegram import DeliveryResult, TelegramAdapter
from app.upcoming_cursor import RecentCursor, UpcomingCursor


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class ServiceError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(code)


class NotifyService:
    def __init__(self, settings: Settings, store: Store | None = None, auth: AuthClient | None = None,
                 core: CoreClient | None = None, telegram: TelegramAdapter | None = None,
                 batch: BatchClient | None = None) -> None:
        self.settings = settings
        self.store = store
        self.auth = auth or AuthClient(settings)
        self.core = core or CoreClient(settings)
        self.batch = batch or BatchClient(settings)
        self.telegram = telegram or TelegramAdapter(
            settings.telegram_bot_token, settings.telegram_bot_username, settings.telegram_webhook_secret,
        )
        self.metrics = None

    @property
    def storage_available(self) -> bool:
        return bool(self.store and self.store.available and getattr(self.store, "schema_ready", False))

    @property
    def telegram_available(self) -> bool:
        return bool(self.telegram.configured and self.storage_available)

    def capabilities(self) -> dict[str, Any]:
        return {"delivery_enabled": self.telegram_available, "channels": {
            "telegram": {"configured": self.telegram.configured, "available": self.telegram_available}
        }}

    def user_id(self, authorization: str | None) -> str:
        try:
            return self.auth.user_id(authorization)
        except AuthenticationError as exc:
            raise ServiceError(503 if exc.code == "auth_unavailable" else 401, exc.code) from exc

    def channels(self, user_id: str) -> dict[str, Any]:
        store = self._store()
        return {"channels": store.list_channels(user_id), "available": self.telegram_available}

    def internal_channels(self, user_id: str) -> dict[str, Any]:
        if not user_id or len(user_id) > 128:
            raise ServiceError(400, "invalid_user_id")
        if not self.storage_available:
            raise ServiceError(503, "storage_unavailable")
        if self.store.is_deleted_user(user_id):
            return {"user_id": user_id, "channels": []}
        channel = self.store.active_channel(user_id)
        return {"user_id": user_id, "channels": ([{"channel": "telegram", "verified": True, "consent": True}]
                if channel and self.telegram_available else [])}

    def connect_telegram(self, user_id: str) -> dict[str, Any]:
        if not self.telegram_available:
            raise ServiceError(503, "channel_unavailable")
        token = secrets.token_urlsafe(24)
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        channel_id = self._store().connect_telegram(user_id, hashlib.sha256(token.encode()).digest(), expires)
        return {"channel_id": channel_id, "verification_url": self.telegram.verification_url(token),
                "expires_at": expires.isoformat().replace("+00:00", "Z")}

    def consent(self, user_id: str, channel_id: str, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ServiceError(400, "invalid_consent")
        changed = self._store().set_consent(user_id, channel_id, enabled)
        if not changed:
            raise ServiceError(404, "channel_not_found")
        return {"id": channel_id, "consent": enabled,
                "consented_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z") if enabled else None}

    def disconnect(self, user_id: str, channel_id: str) -> None:
        if not self._store().disconnect(user_id, channel_id):
            raise ServiceError(404, "channel_not_found")

    def preferences(self, user_id: str) -> dict[str, Any]:
        preferences = self._store().get_preferences(user_id)
        status = self._account(user_id)
        return {**preferences, "timezone": status["timezone"]}

    def set_preferences(self, user_id: str, body: dict[str, Any]) -> dict[str, Any]:
        quiet = _quiet_input(body)
        status = self._account(user_id)
        self._store().set_preferences(user_id, *(quiet or (None, None)))
        return {"quiet_hours": body["quiet_hours"], "timezone": status["timezone"]}

    def _active_zone(self, user_id: str) -> ZoneInfo:
        account = self.auth.account_status(user_id)
        if not isinstance(account, dict) or account.get("user_id", user_id) != user_id:
            raise ValueError("invalid account")
        if account.get("active") is False:
            raise ServiceError(401, "account_inactive")
        if account.get("active") is not True:
            raise ValueError("invalid account")
        return ZoneInfo(account["timezone"])

    def preview_preferences(self, user_id: str, body: dict[str, Any]) -> dict[str, Any]:
        proposed = _quiet_input(body)
        if not _UUID.fullmatch(user_id):
            raise ServiceError(401, "unauthorized")
        if not self.settings.internal_service_token.strip() or not self.storage_available:
            raise ServiceError(503, "quiet_preview_incomplete")
        try:
            zone = self._active_zone(user_id)
            current = self._store().preferences_quiet(user_id)
            now = datetime.now(timezone.utc)
            start = now.replace(microsecond=now.microsecond // 1000 * 1000)
            end = start + timedelta(days=30)
            page = self.batch.telegram_times(user_id, _wire_date(start), _wire_date(end))
            counts = _quiet_impact(page, user_id, start, end, zone, current, proposed)
        except TelegramTimesLimit as exc:
            raise ServiceError(422, "quiet_preview_limit") from exc
        except (AuthenticationError, BatchUnavailable, KeyError, TypeError, ValueError, OverflowError,
                MySQLError, OSError, RuntimeError) as exc:
            raise ServiceError(503, "quiet_preview_incomplete") from exc
        return {"view": "quiet_impact", "from": _wire_date(start), "to": _wire_date(end), "timezone": zone.key,
                "current": None if current is None else {"start": current[0], "end": current[1]},
                "proposed": body["quiet_hours"], **counts}

    def history(self, user_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
        if "cursor" in query and (query.get("view") not in (["upcoming"], ["recent"]) or len(query["cursor"]) != 1
                                  or not query["cursor"][0]):
            raise ServiceError(400, "invalid_cursor")
        schedule_id = None
        if "schedule_id" in query:
            values = query["schedule_id"]
            if len(values) != 1 or not _UUID.fullmatch(values[0].lower()):
                raise ServiceError(400, "invalid_schedule_id")
            schedule_id = values[0].lower()
        if query.get("view") == ["recent"]:
            return self._recent(user_id, query, schedule_id)
        if "view" in query or "days" in query:
            return self._upcoming(user_id, query, schedule_id)
        now = datetime.now(timezone.utc)
        try:
            from_at = _query_date(query, "from", now - timedelta(days=30))
            to_at = _query_date(query, "to", now)
            limit = int(query.get("limit", ["100"])[0])
        except ValueError as exc:
            raise ServiceError(400, "invalid_date_range") from exc
        if from_at >= to_at or to_at - from_at > timedelta(days=30) or to_at > now + timedelta(minutes=1) or not 1 <= limit <= 100:
            raise ServiceError(400, "invalid_date_range")
        try:
            local = self._store().history(user_id, from_at, to_at, limit, schedule_id)
            remote = self.batch.reminder_history(user_id, _wire_date(from_at), _wire_date(to_at), limit, schedule_id)
        except BatchUnavailable as exc:
            raise ServiceError(503, "history_incomplete") from exc
        try:
            if schedule_id is not None:
                # Filtering a limited, mixed page here could silently hide older reminders.
                for row in (*local, *remote):
                    if (not isinstance(row, dict) or row.get("schedule_id") != schedule_id
                            or row.get("is_test") or row.get("user_id", user_id) != user_id):
                        raise ValueError("history scope mismatch")
            notifications = _merge_histories(local, remote, limit)
        except (TypeError, ValueError, KeyError) as exc:
            raise ServiceError(503, "history_incomplete") from exc
        if schedule_id is not None:
            for row in notifications:
                row["schedule_id"] = schedule_id
            return {"schedule_id": schedule_id, "notifications": notifications}
        return {"notifications": notifications}

    def _recent(self, user_id: str, query: dict[str, list[str]], schedule_id: str | None) -> dict[str, Any]:
        if set(query) - {"view", "days", "limit", "schedule_id", "cursor"}:
            raise ServiceError(400, "invalid_recent_query")
        days = _positive_param(query, "days", 30)
        limit = _positive_param(query, "limit", 100)
        if not _UUID.fullmatch(user_id):
            raise ServiceError(401, "unauthorized")
        if not self.settings.internal_service_token.strip():
            raise ServiceError(503, "history_incomplete")
        cursor = RecentCursor(self.settings.internal_service_token, user_id, schedule_id, days, limit)
        now = datetime.now(timezone.utc)
        now = now.replace(microsecond=now.microsecond // 1000 * 1000)
        end = now
        before = None
        if "cursor" in query:
            try:
                end, scheduled, dispatch = cursor.resume(query["cursor"][0], now)
            except (ValueError, OverflowError) as exc:
                raise ServiceError(400, "invalid_cursor") from exc
            before = (scheduled, dispatch)
        start = end - timedelta(days=days)
        # The public window stays fixed. Both ledgers must still honor the moving retention cutoff.
        lower = max(start, now - timedelta(days=30))
        rows = []
        has_more = False
        try:
            zone = self._active_zone(user_id)
            if before is None or before[0] >= lower:
                if not self.storage_available:
                    raise ServiceError(503, "history_incomplete")
                local = self._store().history(user_id, lower, end, limit, schedule_id, recent=True, before=before)
                position = (_wire_date(before[0]), before[1]) if before else None
                page = self.batch.recent_reminders(user_id, _wire_date(lower), _wire_date(end), limit, schedule_id,
                                                   before=position)
                rows = _recent_rows(local, page, user_id, schedule_id, lower, end, limit, before)
                has_more = page["has_more"] or len(rows) > limit
                rows = rows[:limit]
        except (AuthenticationError, BatchUnavailable, KeyError, TypeError, ValueError, OverflowError,
                MySQLError, OSError, RuntimeError) as exc:
            raise ServiceError(503, "history_incomplete") from exc
        next_cursor = None
        if has_more:
            last = rows[-1]
            next_cursor = cursor.issue(end, _parse_date(last["scheduled_at"] or last["created_at"]), last["dispatch_id"])
        result = {"view": "recent", "from": _wire_date(start), "to": _wire_date(end), "timezone": zone.key,
                  "has_more": has_more, "next_cursor": next_cursor, "notifications": rows}
        if schedule_id is not None:
            result["schedule_id"] = schedule_id
        return result

    def _upcoming(self, user_id: str, query: dict[str, list[str]], schedule_id: str | None) -> dict[str, Any]:
        if query.get("view") != ["upcoming"] or set(query) - {"view", "days", "limit", "schedule_id", "cursor"}:
            raise ServiceError(400, "invalid_upcoming_query")
        days = _positive_param(query, "days", 30)
        limit = _positive_param(query, "limit", 100)
        if not _UUID.fullmatch(user_id):
            raise ServiceError(401, "unauthorized")
        if not self.settings.internal_service_token.strip():
            raise ServiceError(503, "upcoming_incomplete")
        cursor = UpcomingCursor(self.settings.internal_service_token, user_id, schedule_id, days, limit)
        now = datetime.now(timezone.utc)
        now = now.replace(microsecond=now.microsecond // 1000 * 1000)
        start = now
        after = None
        if "cursor" in query:
            try:
                start, scheduled, dispatch = cursor.resume(query["cursor"][0], now)
            except (ValueError, OverflowError) as exc:
                raise ServiceError(400, "invalid_cursor") from exc
            if scheduled >= now:
                after = (_wire_date(scheduled), dispatch)
        end = start + timedelta(days=days)
        try:
            zone = self._active_zone(user_id)
            quiet = self._store().preferences_quiet(user_id)
            # Keep the public window fixed, but skip reminders already past when resuming.
            page = self.batch.upcoming_reminders(user_id, _wire_date(now), _wire_date(end), limit, schedule_id,
                                                 after=after)
            rows = _upcoming_rows(page, user_id, schedule_id, now, end, limit, zone, quiet, after)
            telegram_rows = [row for row in rows if row["channel"] == "telegram"]
            if telegram_rows and self.telegram_available:
                consent = self._store().verified_telegram_consent(user_id)
                for row in telegram_rows:
                    if consent is None:
                        row["delivery_hint"] = "not_connected"
                    elif not consent:
                        row["delivery_hint"] = "no_consent"
                    else:
                        row["delivery_hint"] = "quiet_hours" if row["quiet_hours_match"] else "eligible"
        except (AuthenticationError, BatchUnavailable, ZoneInfoNotFoundError, KeyError, TypeError,
                ValueError, OverflowError, OSError) as exc:
            raise ServiceError(503, "upcoming_incomplete") from exc
        next_cursor = None
        if page["has_more"]:
            next_cursor = cursor.issue(start, _parse_date(rows[-1]["scheduled_at"]), rows[-1]["dispatch_id"])
        result = {"view": "upcoming", "from": _wire_date(start), "to": _wire_date(end), "next_cursor": next_cursor,
                  "timezone": zone.key, "has_more": page["has_more"], "notifications": rows}
        if schedule_id is not None:
            result["schedule_id"] = schedule_id
        return result

    def request_test(self, user_id: str, channel_id: str, idempotency_key: str) -> dict[str, Any]:
        if not self.telegram_available:
            raise ServiceError(503, "channel_unavailable")
        account = self._account(user_id)
        if not idempotency_key or len(idempotency_key) > 128:
            raise ServiceError(400, "idempotency_key_required")
        dispatch_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"notify-test:{user_id}:{idempotency_key}"))
        try:
            state, history_id, chat_id = self._store().reserve_test(
                user_id, channel_id, dispatch_id, datetime.now(timezone.utc),
            )
        except ValueError as exc:
            if str(exc) == "test_rate_limited":
                raise ServiceError(429, "test_rate_limited") from exc
            raise ServiceError(404, "channel_not_found") from exc
        if state != "claimed":
            return {"notification_id": history_id, "status": "unknown" if state == "processing" else state}
        quiet = self._store().preferences_quiet(user_id)
        if quiet:
            try:
                timezone_name = account.get("timezone")
                if not isinstance(timezone_name, str):
                    raise ZoneInfoNotFoundError("missing timezone")
                local_now = datetime.now(timezone.utc).astimezone(ZoneInfo(timezone_name)).strftime("%H:%M")
            except (ZoneInfoNotFoundError, ValueError):
                self._store().finish_test(dispatch_id, "failed", "timezone_unavailable", None)
                raise ServiceError(503, "timezone_unavailable")
            if _in_quiet_hours(local_now, quiet[0], quiet[1]):
                self._store().finish_test(dispatch_id, "skipped", "do_not_disturb", None)
                return {"notification_id": history_id, "status": "skipped", "reason_code": "do_not_disturb"}
        result = self.telegram.send_test(chat_id)
        status = _history_status(result.status)
        self._store().finish_test(dispatch_id, status, result.reason_code, result.receipt_id)
        return {"notification_id": history_id, "status": status}

    def telegram_update(self, secret_header: str | None, body: dict[str, Any]) -> bool:
        expected = self.settings.telegram_webhook_secret
        if not expected or not secret_header or not hmac.compare_digest(secret_header, expected):
            raise ServiceError(401, "unauthorized")
        message = body.get("message") or body.get("edited_message")
        if not isinstance(message, dict):
            return False
        text = message.get("text")
        chat = message.get("chat")
        sender = message.get("from")
        update_id = body.get("update_id")
        if not isinstance(text, str) or not isinstance(chat, dict) or not isinstance(sender, dict) or not isinstance(update_id, int):
            return False
        if chat.get("type") != "private" or sender.get("id") != chat.get("id"):
            return False
        match = re.fullmatch(r"/start(?:@[A-Za-z0-9_]+)?\s+([A-Za-z0-9_-]{20,80})", text.strip())
        if not match or not isinstance(chat.get("id"), (str, int)):
            return False
        token_hash = hashlib.sha256(match.group(1).encode()).digest()
        return self._store().verify_telegram_challenge(token_hash, str(chat["id"]), update_id)

    def deliver(self, event: dict[str, Any]) -> dict[str, Any]:
        try:
            _validate_due(event)
        except ValueError:
            return _event_result(event, "permanent_failure", "invalid_event")
        scheduled_at = _parse_date(event["remind_at"])
        if self.metrics is not None:
            self.metrics.record_dispatch_lag((datetime.now(timezone.utc) - scheduled_at).total_seconds())
        if self.storage_available and self.store.is_deleted_user(event["user_id"]):
            return _event_result(event, "cancelled", "account_deleted")
        if int(event["attempt"]) > 3:
            return self._persist_result(event, None, scheduled_at, "permanent_failure", "attempt_limit")
        if event["channel"] != "telegram":
            return self._persist_result(event, None, scheduled_at, "skipped", "channel_unsupported")
        if not self.telegram_available:
            return self._persist_result(event, None, scheduled_at, "skipped", "provider_unavailable")
        store = self._store()
        channel = store.active_channel(event["user_id"])
        channel_id = channel["id"] if channel else None
        claim, prior = store.claim_dispatch(event, channel_id, scheduled_at)
        if claim == "deleted":
            return _event_result(event, "cancelled", "account_deleted")
        if claim == "in_flight":
            return {"in_flight": True}
        if prior is not None:
            self._count_completion(prior)
            return prior
        if channel is None:
            return self._persist_result(event, None, scheduled_at, "skipped", "channel_not_connected")
        try:
            account = self._account(event["user_id"])
            if account.get("active") is not True:
                return self._persist_result(event, channel_id, scheduled_at, "cancelled", "account_inactive")
            batch_snapshot = self.batch.reminder_validity(event)
            if batch_snapshot.get("valid") is not True:
                return self._persist_result(event, channel_id, scheduled_at, "cancelled", "stale_dispatch")
            validity = self.core.reminder_validity(event, revision=batch_snapshot["revision"])
            if validity.get("valid") is not True:
                return self._persist_result(event, channel_id, scheduled_at, "cancelled", "stale_schedule")
        except (AuthenticationError, CoreUnavailable, BatchUnavailable) as exc:
            code = exc.code if isinstance(exc, AuthenticationError) else (
                "batch_unavailable" if isinstance(exc, BatchUnavailable) else "core_unavailable")
            if code == "account_inactive":
                return self._persist_result(event, channel_id, scheduled_at, "cancelled", code)
            return self._persist_result(event, channel_id, scheduled_at, "retryable_failure", code)
        now = datetime.now(timezone.utc)
        age = now - scheduled_at
        if age > timedelta(minutes=30):
            return self._persist_result(event, channel_id, scheduled_at, "skipped", "grace_expired")
        if age < timedelta(0):
            return self._persist_result(event, channel_id, scheduled_at, "retryable_failure", "not_due")
        quiet = store.preferences_quiet(event["user_id"])
        if quiet:
            try:
                timezone_name = account.get("timezone")
                if not isinstance(timezone_name, str):
                    raise ZoneInfoNotFoundError("missing timezone")
                local_now = now.astimezone(ZoneInfo(timezone_name)).strftime("%H:%M")
            except (ZoneInfoNotFoundError, ValueError):
                return self._persist_result(event, channel_id, scheduled_at, "retryable_failure", "timezone_unavailable")
            if _in_quiet_hours(local_now, quiet[0], quiet[1]):
                return self._persist_result(event, channel_id, scheduled_at, "skipped", "do_not_disturb")
        try:
            latest_batch = self.batch.reminder_validity(event)
        except BatchUnavailable:
            return self._persist_result(event, channel_id, scheduled_at, "retryable_failure", "batch_unavailable")
        if latest_batch.get("valid") is not True:
            return self._persist_result(event, channel_id, scheduled_at, "cancelled", "stale_dispatch")
        if not _same_schedule_generation(batch_snapshot, latest_batch):
            return self._persist_result(event, channel_id, scheduled_at, "retryable_failure", "dispatch_changed")
        validity = {**validity, "title": validity.get("title") or latest_batch["title"]}
        latest_channel = store.active_channel(event["user_id"])
        if latest_channel is None or latest_channel["id"] != channel_id:
            return self._persist_result(event, channel_id, scheduled_at, "skipped", "consent_revoked")
        result = self.telegram.send_reminder(latest_channel["chat_id"], event, validity, self.settings.public_app_url)
        return self._persist_result(event, channel_id, scheduled_at, result.status, result.reason_code, result.receipt_id)

    def _persist_result(self, event: dict, channel_id: str | None, scheduled_at: datetime, status: str,
                        reason_code: str, receipt_id: str | None = None) -> dict[str, Any]:
        result = self._store().record_result(event, channel_id, scheduled_at, status, reason_code, receipt_id)
        self._count_completion(result)
        return result

    def _count_completion(self, result: dict[str, Any]) -> None:
        is_new = result.pop("_new_completion", False)
        metrics = self.metrics
        if is_new and metrics is not None:
            metrics.record_attempt_completion(result.get("status", "unknown"))

    def _account(self, user_id: str) -> dict[str, Any]:
        try:
            account = self.auth.account(user_id)
        except AuthenticationError as exc:
            if exc.code == "unauthorized":
                raise ServiceError(401, "account_inactive") from exc
            raise
        return account

    def _store(self) -> Store:
        if not self.store or not self.store.available:
            raise ServiceError(503, "storage_unavailable")
        return self.store


def _validate_due(event: dict[str, Any]) -> None:
    required = ("dispatch_id", "attempt", "user_id", "schedule_id", "title", "start_at", "remind_at",
                "minutes_before", "channel", "schedule_revision")
    if not isinstance(event, dict) or any(key not in event for key in required):
        raise ValueError("missing fields")
    for key in ("dispatch_id", "user_id", "schedule_id", "title", "channel"):
        if not isinstance(event[key], str) or not event[key] or len(event[key]) > (255 if key == "title" else 128):
            raise ValueError("invalid field")
    for key in ("attempt", "minutes_before", "schedule_revision"):
        if not isinstance(event[key], int) or isinstance(event[key], bool) or event[key] < 0:
            raise ValueError("invalid field")
    if event["attempt"] < 1 or event["attempt"] > 3:
        raise ValueError("invalid attempt")
    _parse_date(event["start_at"])
    _parse_date(event["remind_at"])


def _parse_date(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("invalid date")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timezone required")
    return result.astimezone(timezone.utc)


def _wire_date(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _positive_param(query: dict[str, list[str]], name: str, maximum: int) -> int:
    values = query.get(name, [str(maximum)])
    if len(values) != 1 or not re.fullmatch("[1-9][0-9]{0,2}", values[0]) or int(values[0]) > maximum:
        raise ServiceError(400, "invalid_recent_query" if query.get("view") == ["recent"] else "invalid_upcoming_query")
    return int(values[0])


def _ledger_time(value: str) -> datetime:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,3})?Z", value):
        raise ValueError("invalid ledger time")
    return _parse_date(value)


def _quiet_input(body: dict[str, Any]) -> tuple[str, str] | None:
    if not isinstance(body, dict) or set(body) != {"quiet_hours"}:
        raise ServiceError(400, "invalid_preferences")
    quiet = body["quiet_hours"]
    if quiet is None:
        return None
    if (not isinstance(quiet, dict) or set(quiet) != {"start", "end"} or quiet["start"] == quiet["end"]
            or not all(isinstance(v, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", v)
                       for v in quiet.values())):
        raise ServiceError(400, "invalid_quiet_hours")
    return quiet["start"], quiet["end"]


def _quiet_impact(page: dict[str, Any], user_id: str, start: datetime, end: datetime, zone: ZoneInfo,
                  current: tuple[str, str] | None, proposed: tuple[str, str] | None) -> dict[str, int]:
    if (not isinstance(page, dict) or set(page) != {"view", "user_id", "from", "to", "times"}
            or page["view"] != "telegram_times" or page["user_id"] != user_id
            or _ledger_time(page["from"]) != start or _ledger_time(page["to"]) != end
            or not isinstance(page.get("times"), list) or len(page["times"]) > 5000):
        raise ValueError("invalid telegram times")
    total = matched = added = removed = 0
    previous = None
    for group in page["times"]:
        if not isinstance(group, dict) or set(group) != {"scheduled_at", "count"}:
            raise ValueError("invalid time group")
        scheduled = _ledger_time(group["scheduled_at"])
        count = group["count"]
        if (not start <= scheduled < end or (previous is not None and scheduled <= previous)
                or type(count) is not int or count <= 0 or total + count > 2**53 - 1):
            raise ValueError("invalid time or count")
        previous = scheduled
        total += count
        local = scheduled.astimezone(zone).strftime("%H:%M")
        before = current is not None and _in_quiet_hours(local, *current)
        after = proposed is not None and _in_quiet_hours(local, *proposed)
        if before:
            matched += count
        if before and not after:
            removed += count
        elif after and not before:
            added += count
    return {"total": total, "current_matches": matched, "proposed_matches": matched + added - removed,
            "added": added, "removed": removed}


def _upcoming_rows(page: dict[str, Any], user_id: str, schedule_id: str | None, start: datetime,
                   end: datetime, limit: int, zone: ZoneInfo, quiet: tuple[str, str] | None,
                   after: tuple[str, str] | None) -> list[dict[str, Any]]:
    if (not isinstance(page, dict) or page.get("view") != "upcoming" or page.get("user_id") != user_id
            or ("schedule_id" in page) != (schedule_id is not None) or page.get("schedule_id") != schedule_id
            or not isinstance(page.get("has_more"), bool) or not isinstance(page.get("reminders"), list)
            or len(page["reminders"]) > limit or (page["has_more"] and len(page["reminders"]) != limit)):
        raise ValueError("invalid upcoming page")
    rows = []
    seen = set()
    previous = None
    if after is not None:
        echoed = _ledger_time(page["after_at"])
        if (_wire_date(echoed), page["after_dispatch_id"]) != after:
            raise ValueError("invalid upcoming position")
        previous = (echoed, after[1])
        seen.add(after[1])
    elif "after_at" in page or "after_dispatch_id" in page:
        raise ValueError("unexpected upcoming position")
    for item in page["reminders"]:
        if (not isinstance(item, dict) or item.get("status") != "pending"
                or item.get("channel") not in {"telegram", "push", "email"}
                or item.get("user_id", user_id) != user_id or item.get("is_test", False) is not False
                or not _UUID.fullmatch(item["schedule_id"]) or (schedule_id and item["schedule_id"] != schedule_id)
                or not _UUID.fullmatch(item["dispatch_id"]) or item["dispatch_id"] in seen):
            raise ValueError("invalid upcoming row")
        scheduled = _ledger_time(item["scheduled_at"])
        dispatch = item["dispatch_id"]
        if not start <= scheduled < end or (previous is not None and (scheduled, dispatch) <= previous):
            raise ValueError("invalid upcoming order or time")
        previous = (scheduled, dispatch)
        seen.add(dispatch)
        local_time = scheduled.astimezone(zone).strftime("%H:%M")
        rows.append({"id": dispatch, "dispatch_id": dispatch, "schedule_id": item["schedule_id"],
                     "channel": item["channel"], "status": "pending", "scheduled_at": _wire_date(scheduled),
                     "is_test": False, "quiet_hours_match": quiet is not None and _in_quiet_hours(local_time, *quiet),
                     "delivery_hint": "channel_unavailable"})
    return rows


def _recent_rows(local: list[dict[str, Any]], page: dict[str, Any], user_id: str, schedule_id: str | None,
                 start: datetime, end: datetime, limit: int, before: tuple[datetime, str] | None) -> list[dict[str, Any]]:
    if (not isinstance(page, dict) or page.get("view") != "recent" or page.get("user_id") != user_id
            or "after_at" in page or "after_dispatch_id" in page
            or ("schedule_id" in page) != (schedule_id is not None) or page.get("schedule_id") != schedule_id
            or not isinstance(page.get("has_more"), bool) or not isinstance(page.get("reminders"), list)
            or len(page["reminders"]) > limit or (page["has_more"] and len(page["reminders"]) != limit)
            or not isinstance(local, list) or len(local) > limit + 1):
        raise ValueError("invalid recent page")
    if before is not None:
        if (_ledger_time(page["before_at"]), page["before_dispatch_id"]) != before:
            raise ValueError("invalid recent position")
    elif "before_at" in page or "before_dispatch_id" in page:
        raise ValueError("unexpected recent position")

    remote = page["reminders"]
    identities = {}
    for source, is_local in ((remote, False), (local, True)):
        previous = before
        seen = {before[1]} if before else set()
        for item in source:
            if not isinstance(item, dict) or item.get("user_id", user_id) != user_id:
                raise ValueError("invalid history owner")
            dispatch = item["dispatch_id"]
            sid = item.get("schedule_id")
            test = item.get("is_test", False)
            if (not _UUID.fullmatch(dispatch) or dispatch in seen or item["channel"] not in {"telegram", "push", "email"}
                    or not isinstance(test, bool) or (test and (not is_local or schedule_id is not None))
                    or (sid is not None and not _UUID.fullmatch(sid)) or (not is_local and not sid)
                    or (schedule_id is not None and sid != schedule_id)
                    or (is_local and (not _UUID.fullmatch(item["id"]) or item["status"] not in {
                        "pending", "processing", "sent", "failed", "unknown", "skipped", "cancelled"}))
                    or type(item.get("attempt_count")) is not int or not 0 <= item["attempt_count"] <= 2**53 - 1):
                raise ValueError("invalid recent row")
            seen.add(dispatch)
            scheduled = _ledger_time(item["scheduled_at"]) if item.get("scheduled_at") is not None else None
            created = _ledger_time(item["created_at"]) if item.get("created_at") is not None else None
            instant = scheduled or created
            if instant is None or not start <= instant < end or (previous and (instant, dispatch) >= previous):
                raise ValueError("invalid recent order or time")
            previous = (instant, dispatch)
            identity = (instant, sid, item["channel"], test)
            if identities.setdefault(dispatch, identity) != identity:
                raise ValueError("conflicting dispatch identities")

    # Each source returned its ordered prefix. The first limit unique keys are complete even
    # when the two prefixes overlap. One extra local row or the batch flag proves there is more.
    merged = _merge_histories(local, remote, limit + 1)
    rows = []
    for item in merged:
        row = {key: item[key] for key in ("id", "dispatch_id", "channel", "status", "attempt_count", "is_test")}
        reason = item.get("reason_code")
        row["reason_code"] = reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", reason) else None
        for key in ("scheduled_at", "created_at"):
            row[key] = _wire_date(_parse_date(item[key])) if item.get(key) is not None else None
        sid = identities[item["dispatch_id"]][1]
        if sid and not row["is_test"]:
            row["schedule_id"] = sid
        rows.append(row)
    return rows


def _merge_histories(local: list[dict[str, Any]], remote: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    valid_batch_statuses = {"pending", "dispatching", "sent", "failed", "unknown", "skipped"}
    by_dispatch: dict[str, dict[str, Any]] = {}
    for item in remote:
        if not isinstance(item, dict):
            raise ValueError("invalid batch history row")
        dispatch_id = item.get("dispatch_id")
        channel = item.get("channel")
        status = item.get("status")
        scheduled_at = item.get("scheduled_at")
        if (not isinstance(dispatch_id, str) or not dispatch_id or not isinstance(channel, str)
                or not isinstance(status, str) or status not in valid_batch_statuses):
            raise ValueError("invalid batch history fields")
        scheduled = _wire_date(_parse_date(scheduled_at))
        created_at = item.get("created_at")
        if created_at is not None:
            created_at = _wire_date(_parse_date(created_at))
        reason = item.get("reason_code")
        if not isinstance(reason, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", reason):
            reason = None
        attempt_count = item.get("attempt_count", 0)
        if not isinstance(attempt_count, int) or isinstance(attempt_count, bool) or attempt_count < 0:
            raise ValueError("invalid batch history attempt")
        by_dispatch[dispatch_id] = {
            "id": dispatch_id, "dispatch_id": dispatch_id, "channel": channel,
            "status": "pending" if status == "dispatching" else status,
            "reason_code": reason, "attempt_count": attempt_count,
            "scheduled_at": scheduled, "created_at": created_at, "is_test": False,
        }

    for item in local:
        if not isinstance(item, dict):
            raise ValueError("invalid notify history row")
        dispatch_id = item.get("dispatch_id")
        if not isinstance(dispatch_id, str) or not dispatch_id:
            continue
        batch_row = by_dispatch.get(dispatch_id)
        if batch_row is None:
            by_dispatch[dispatch_id] = dict(item)
            continue
        local_status = item.get("status")
        batch_status = batch_row["status"]
        # The provider confirms acceptance directly; batch owns retry exhaustion
        # and the final failed state after its retry budget is spent.
        if local_status == "sent":
            merged_status = "sent"
        elif batch_status == "failed":
            merged_status = "failed"
        elif batch_status in {"unknown", "skipped", "sent"}:
            merged_status = batch_status
        elif local_status in {"unknown", "skipped", "cancelled"}:
            merged_status = local_status
        elif local_status == "failed":
            merged_status = "pending"
        else:
            merged_status = batch_status
        batch_row.update({"status": merged_status,
                          "reason_code": batch_row.get("reason_code") or item.get("reason_code"),
                          "attempt_count": max(batch_row["attempt_count"], item.get("attempt_count", 0)),
                          "created_at": item.get("created_at") or batch_row.get("created_at"),
                          "is_test": bool(item.get("is_test", False))})
        if item.get("id"):
            batch_row["id"] = item["id"]

    rows = list(by_dispatch.values())
    # Match both SQL queries so simultaneous dispatches keep their order across pages.
    rows.sort(key=lambda item: (_parse_date(item.get("scheduled_at") or item.get("created_at")),
                                item["dispatch_id"]), reverse=True)
    return rows[:limit]


def _query_date(query: dict[str, list[str]], key: str, default: datetime) -> datetime:
    value = query.get(key, [None])[0]
    return _parse_date(value) if value is not None else default


def _same_schedule_generation(first: dict[str, Any], second: dict[str, Any]) -> bool:
    if any(first.get(key) != second.get(key) for key in ("user_id", "schedule_id", "minutes_before", "channel")):
        return False
    try:
        return (_parse_date(first["start_at"]) == _parse_date(second["start_at"])
                and _parse_date(first["remind_at"]) == _parse_date(second["remind_at"]))
    except (KeyError, ValueError, TypeError):
        return False


def _in_quiet_hours(now: str, start: str, end: str) -> bool:
    return (start <= now < end) if start < end else (now >= start or now < end)


def _history_status(status: str) -> str:
    return {"accepted": "sent", "retryable_failure": "failed", "permanent_failure": "failed",
            "unknown": "unknown", "cancelled": "cancelled", "skipped": "skipped"}.get(status, "failed")


def _event_result(event: dict[str, Any], status: str, reason: str) -> dict[str, Any]:
    return {"dispatch_id": event.get("dispatch_id"), "attempt": event.get("attempt", 1), "status": status,
            "reason_code": reason, "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
