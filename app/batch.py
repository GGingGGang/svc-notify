from __future__ import annotations

import json
from datetime import datetime, timezone
from http.client import HTTPException
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app.config import Settings
from app.json_validation import unique_fields


class BatchUnavailable(Exception):
    pass


class TelegramTimesLimit(Exception):
    pass


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BatchClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def telegram_times(self, user_id: str, from_at: str, to_at: str) -> dict[str, Any]:
        if not self.settings.internal_service_token.strip():
            raise BatchUnavailable("batch_unavailable")
        user = urllib.parse.quote(user_id, safe="")
        query = urllib.parse.urlencode({"from": from_at, "to": to_at})
        url = f"{self.settings.batch_url.rstrip('/')}/internal/users/{user}/reminders/telegram-times?{query}"
        request = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.settings.internal_service_token}",
            "Accept": "application/json",
        })
        max_bytes = 512 * 1024
        try:
            with urllib.request.build_opener(_RejectRedirects()).open(request, timeout=2) as response:
                if response.status != 200 or int(response.headers.get("Content-Length", 0)) > max_bytes:
                    raise BatchUnavailable("batch_contract_mismatch")
                payload = response.read(max_bytes + 1)
                if len(payload) > max_bytes or int(response.headers.get("Content-Length", len(payload))) != len(payload):
                    raise BatchUnavailable("batch_contract_mismatch")
                return json.loads(payload, object_pairs_hook=unique_fields)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 422:
                raise TelegramTimesLimit() from exc
            raise BatchUnavailable("batch_unavailable") from exc
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            raise BatchUnavailable("batch_unavailable") from exc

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
        body = self._reminders(user_id, from_at, to_at, limit, schedule_id)
        return body["reminders"]

    def upcoming_reminders(self, user_id: str, from_at: str, to_at: str, limit: int,
                           schedule_id: str | None, *, after: tuple[str, str] | None = None) -> dict[str, Any]:
        return self._reminders(user_id, from_at, to_at, limit, schedule_id, view="upcoming", position=after)

    def recent_reminders(self, user_id: str, from_at: str, to_at: str, limit: int,
                         schedule_id: str | None, *, before: tuple[str, str] | None = None) -> dict[str, Any]:
        return self._reminders(user_id, from_at, to_at, limit, schedule_id, view="recent", position=before)

    def _reminders(self, user_id: str, from_at: str, to_at: str, limit: int, schedule_id: str | None,
                   *, view: str | None = None, position: tuple[str, str] | None = None) -> dict[str, Any]:
        if not self.settings.internal_service_token:
            raise BatchUnavailable("batch_unavailable")
        user = urllib.parse.quote(str(user_id), safe="")
        params = {"from": from_at, "to": to_at, "limit": str(limit)}
        if view:
            params["view"] = view
            if position is not None:
                direction = "before" if view == "recent" else "after"
                params[f"{direction}_at"], params[f"{direction}_dispatch_id"] = position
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
                body = json.loads(payload, object_pairs_hook=unique_fields)
                if response.status != 200 or not isinstance(body, dict) or not isinstance(body.get("reminders"), list):
                    raise BatchUnavailable("batch_unavailable")
                if schedule_id is not None and body.get("schedule_id") != schedule_id:
                    raise BatchUnavailable("batch_contract_mismatch")
                return body
        except urllib.error.HTTPError as exc:
            raise BatchUnavailable("batch_unavailable") from exc
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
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
