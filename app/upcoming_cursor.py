"""Short-lived keyset cursor for the upcoming reminder view."""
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


class UpcomingCursor:
    def __init__(self, token: str, owner: str, schedule_id: str | None, days: int, limit: int):
        # Only the position is serialized. Caller identity and filters are authenticated context.
        context = f"svc-notify/upcoming/v1:{owner}:{schedule_id or ''}:{days}:{limit}:"
        self._key = hmac.digest(token.encode(), context.encode("ascii"), "sha256")
        self._window = timedelta(days=days)

    def issue(self, start: datetime, scheduled: datetime, dispatch: str) -> str:
        payload = _POSITION.pack((start - _EPOCH) // _MS, (scheduled - _EPOCH) // _MS, UUID(dispatch).bytes)
        return _encode(payload + hmac.digest(self._key, payload, "sha256"))

    def resume(self, value: str, now: datetime) -> tuple[datetime, datetime, str]:
        # 32 bytes of position and 32 bytes of MAC, unpadded base64url.
        if not re.fullmatch(r"[A-Za-z0-9_-]{86}", value):
            raise ValueError("invalid cursor")
        raw = base64.urlsafe_b64decode(value + "==")
        payload, signature = raw[:_POSITION.size], raw[_POSITION.size:]
        if not hmac.compare_digest(signature, hmac.digest(self._key, payload, "sha256")) or _encode(raw) != value:
            raise ValueError("invalid cursor")
        start_ms, scheduled_ms, dispatch = _POSITION.unpack(payload)
        start, scheduled = _EPOCH + start_ms * _MS, _EPOCH + scheduled_ms * _MS
        if not start <= now < start + timedelta(minutes=15) or not start <= scheduled < start + self._window:
            raise ValueError("invalid cursor")
        return start, scheduled, str(UUID(bytes=dispatch))
