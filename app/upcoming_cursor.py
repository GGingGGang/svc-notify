"""Short-lived, view-specific cursors for recent and upcoming reminders."""
from __future__ import annotations

import base64
import hmac
import re
import struct
from datetime import datetime, timedelta, timezone
from uuid import UUID


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MS = timedelta(milliseconds=1)
_POSITION = struct.Struct(">QQ16s")


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class _ReminderCursor:
    view: str

    def __init__(self, token: str, owner: str, schedule_id: str | None, days: int, limit: int):
        # Only the position is serialized. Caller identity and filters are authenticated context.
        context = f"svc-notify/{self.view}/v1:{owner}:{schedule_id or ''}:{days}:{limit}:"
        self._key = hmac.digest(token.encode(), context.encode("ascii"), "sha256")
        self._window = timedelta(days=days)

    def issue(self, anchor: datetime, scheduled: datetime, dispatch: str) -> str:
        payload = _POSITION.pack((anchor - _EPOCH) // _MS, (scheduled - _EPOCH) // _MS, UUID(dispatch).bytes)
        return _encode(payload + hmac.digest(self._key, payload, "sha256"))

    def resume(self, value: str, now: datetime) -> tuple[datetime, datetime, str]:
        # 32 bytes of position and 32 bytes of MAC, unpadded base64url.
        if not re.fullmatch(r"[A-Za-z0-9_-]{86}", value):
            raise ValueError("invalid cursor")
        raw = base64.urlsafe_b64decode(value + "==")
        payload, signature = raw[:_POSITION.size], raw[_POSITION.size:]
        if not hmac.compare_digest(signature, hmac.digest(self._key, payload, "sha256")) or _encode(raw) != value:
            raise ValueError("invalid cursor")
        anchor_ms, scheduled_ms, dispatch = _POSITION.unpack(payload)
        anchor, scheduled = _EPOCH + anchor_ms * _MS, _EPOCH + scheduled_ms * _MS
        start = anchor - self._window if self.view == "recent" else anchor
        if not anchor <= now < anchor + timedelta(minutes=15) or not start <= scheduled < start + self._window:
            raise ValueError("invalid cursor")
        return anchor, scheduled, str(UUID(bytes=dispatch))


class UpcomingCursor(_ReminderCursor):
    view = "upcoming"


class RecentCursor(_ReminderCursor):
    view = "recent"
