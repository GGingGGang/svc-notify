from __future__ import annotations

import json
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app.config import Settings


class BatchUnavailable(Exception):
    pass


class BatchClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def reminder_validity(self, event: dict[str, Any]) -> dict[str, Any]:
        if not self.settings.internal_service_token:
            raise BatchUnavailable("batch_unavailable")
        dispatch_id = urllib.parse.quote(str(event["dispatch_id"]), safe="")
        query = urllib.parse.urlencode({"attempt": event["attempt"]})
        url = (f"{self.settings.batch_url.rstrip('/')}/internal/reminders/{dispatch_id}/validity?{query}")
        request = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.settings.internal_service_token}",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                body = json.loads(response.read(8192))
                if response.status != 200 or not isinstance(body, dict) or not isinstance(body.get("valid"), bool):
                    raise BatchUnavailable("batch_unavailable")
                if body["valid"] and not _matches_due(body, event):
                    raise BatchUnavailable("batch_contract_mismatch")
                return body
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"valid": False}
            raise BatchUnavailable("batch_unavailable") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            raise BatchUnavailable("batch_unavailable") from exc

    def reminder_history(self, user_id: str, from_at: str, to_at: str, limit: int = 100,
                         schedule_id: str | None = None) -> list[dict[str, Any]]:
        body = self._reminders(user_id, from_at, to_at, limit, schedule_id, upcoming=False)
        return body["reminders"]

    def upcoming_reminders(self, user_id: str, from_at: str, to_at: str, limit: int,
                           schedule_id: str | None, *, after: tuple[str, str] | None = None) -> dict[str, Any]:
        return self._reminders(user_id, from_at, to_at, limit, schedule_id, upcoming=True, after=after)

    def _reminders(self, user_id: str, from_at: str, to_at: str, limit: int, schedule_id: str | None,
                   *, upcoming: bool, after: tuple[str, str] | None = None) -> dict[str, Any]:
        if not self.settings.internal_service_token:
            raise BatchUnavailable("batch_unavailable")
        user = urllib.parse.quote(str(user_id), safe="")
        params = {"from": from_at, "to": to_at, "limit": str(limit)}
        if upcoming:
            params["view"] = "upcoming"
            if after is not None:
                params["after_at"], params["after_dispatch_id"] = after
        if schedule_id is not None:
            params["schedule_id"] = schedule_id
        query = urllib.parse.urlencode(params)
        url = f"{self.settings.batch_url.rstrip('/')}/internal/users/{user}/reminders?{query}"
        request = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.settings.internal_service_token}",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                payload = response.read(65537)
                if len(payload) > 65536:
                    raise BatchUnavailable("batch_contract_mismatch")
                body = json.loads(payload)
                if response.status != 200 or not isinstance(body, dict) or not isinstance(body.get("reminders"), list):
                    raise BatchUnavailable("batch_unavailable")
                if schedule_id is not None and body.get("schedule_id") != schedule_id:
                    raise BatchUnavailable("batch_contract_mismatch")
                return body
        except urllib.error.HTTPError as exc:
            raise BatchUnavailable("batch_unavailable") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            raise BatchUnavailable("batch_unavailable") from exc


def _matches_due(snapshot: dict[str, Any], event: dict[str, Any]) -> bool:
    matches = (
        snapshot.get("dispatch_id", event["dispatch_id"]) == event["dispatch_id"]
        and snapshot.get("user_id") == event["user_id"]
        and snapshot.get("schedule_id") == event["schedule_id"]
        and snapshot.get("minutes_before") == event["minutes_before"]
        and snapshot.get("channel") == event["channel"]
        and isinstance(snapshot.get("revision"), int)
        and isinstance(snapshot.get("title"), str)
        and bool(snapshot["title"])
        and isinstance(snapshot.get("start_at"), str)
        and isinstance(snapshot.get("remind_at"), str)
    )
    if not matches:
        return False
    try:
        _instant(snapshot["start_at"])
        # The batch endpoint proves this dispatch generation and attempt are
        # current. Also bind its canonical reminder instant to the delivered
        # event so a stale/misrouted envelope cannot pass on shape alone.
        if _instant(snapshot["remind_at"]) != _instant(event["remind_at"]):
            return False
    except ValueError:
        return False
    return True


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone required")
    return parsed.astimezone(timezone.utc)
