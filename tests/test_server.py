import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from app.batch import BatchClient
from app.config import Settings
from app.metrics import Metrics
from app.server import build_server


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.metrics = Metrics()
        self.settings = Settings(http_host="127.0.0.1", http_port=0)
        self.server = build_server(self.settings, self.metrics)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def test_healthz(self) -> None:
        with urlopen(f"{self.base_url}/healthz", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"status": "ok"})

    def test_history_requires_auth_and_a_single_canonical_schedule_id(self):
        sid = "12345678-abcd-4321-abcd-0123456789ab"
        url = f"{self.base_url}/v1/notify/notifications?schedule_id="
        with self.assertRaises(HTTPError) as caught:
            urlopen(url + sid, timeout=5)
        self.assertEqual(caught.exception.code, 401)
        notify = self.server.notify
        notify.auth.user_id = Mock(return_value="owner")
        notify.store = Mock(available=True)
        notify.store.history.return_value = []
        notify.batch.reminder_history = Mock(return_value=[])
        for bad in ("", sid.replace("-", ""), "%7B" + sid + "%7D", sid + "z",
                    sid + "&schedule_id=", sid + "&schedule_id=" + sid):
            with self.subTest(bad=bad), self.assertRaises(HTTPError) as caught:
                urlopen(Request(url + bad, headers={"Authorization": "Bearer test"}), timeout=5)
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(json.load(caught.exception), {"error": "invalid_schedule_id"})
        notify.store.history.assert_not_called()
        notify.batch.reminder_history.assert_not_called()
        with urlopen(Request(url + sid.upper(), headers={"Authorization": "Bearer test"}), timeout=5) as response:
            self.assertEqual(json.load(response), {"schedule_id": sid, "notifications": []})
        notify.auth.user_id.assert_called_with("Bearer test")
        for source in (notify.store.history, notify.batch.reminder_history):
            self.assertEqual(source.call_args.args[0], "owner")
            self.assertEqual(source.call_args.args[-1], sid)
        with urlopen(Request(self.base_url + "/notifications?from=&to=&limit=",
                             headers={"Authorization": "Bearer test"}), timeout=5) as response:
            self.assertEqual(json.load(response), {"notifications": []})

    def test_internal_channel_capability_requires_service_bearer(self) -> None:
        self.server.settings = Settings(http_host="127.0.0.1", http_port=0, internal_service_token="secret")
        self.server.notify.internal_channels = lambda user_id: {"user_id": user_id, "channels": []}
        request = Request(f"{self.base_url}/internal/users/user-123/channels",
                          headers={"Authorization": "Bearer secret"})
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"user_id": "user-123", "channels": []})

        with self.assertRaises(Exception) as raised:
            urlopen(f"{self.base_url}/internal/users/user-123/channels", timeout=5)
        self.assertEqual(raised.exception.code, 401)

    def test_upcoming_requires_auth_and_preserves_blank_parameters(self):
        url = self.base_url + "/notifications?view=upcoming"
        with self.assertRaises(HTTPError) as caught:
            urlopen(url, timeout=5)
        self.assertEqual(caught.exception.code, 401)
        owner = "12345678-1234-1234-1234-123456789abc"
        notify = self.server.notify
        notify.auth.user_id = Mock(return_value=owner)
        notify.settings = Settings(internal_service_token="test-only")
        notify.auth.account_status = Mock(return_value={"active": True, "timezone": "UTC"})
        notify.store = Mock(available=True)
        notify.store.preferences_quiet.return_value = None
        notify.batch.upcoming_reminders = Mock(return_value={
            "view": "upcoming", "user_id": owner, "has_more": False, "reminders": []})
        for bad in ("&from=", "&to", "&view=", "&days=1&days=", "&limit=", "&schedule_id="):
            with self.subTest(bad=bad), self.assertRaises(HTTPError) as caught:
                urlopen(Request(url + bad, headers={"Authorization": "Bearer test"}), timeout=5)
            self.assertEqual(caught.exception.code, 400)
        notify.auth.account_status.assert_not_called()
        with urlopen(Request(url, headers={"Authorization": "Bearer test"}), timeout=5) as response:
            body = json.load(response)
            self.assertEqual(body["view"], "upcoming")
            self.assertNotIn("user_id", body)
            self.assertEqual(body["notifications"], [])
            self.assertIsNone(body["next_cursor"])

    def test_quiet_preview_loopback_ledger_and_failure_mapping(self):
        owner = "12345678-1234-1234-1234-123456789abc"
        url = self.base_url + "/v1/notify/preferences/notifications/preview"
        headers = {"Authorization": "Bearer test", "Content-Type": "application/json"}
        body = b'{"quiet_hours":null}'
        with self.assertRaises(HTTPError) as caught:
            urlopen(Request(url, data=body), timeout=5)
        self.assertEqual(caught.exception.code, 401)
        requests = []

        class Ledger(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                params = parse_qs(parts.query)
                requests.append((parts.path, params, self.headers.get("Authorization")))
                raw = json.dumps({"view": "telegram_times", "user_id": owner, "from": params["from"][0],
                                  "to": params["to"][0],
                                  "times": [{"scheduled_at": params["from"][0], "count": 6}]}).encode()
                status = self.server.status
                self.send_response(status)
                self.send_header("Content-Length", str(self.server.length or len(raw)))
                self.end_headers()
                if status == 200 and not self.server.length:
                    self.wfile.write(raw)

        ledger = ThreadingHTTPServer(("127.0.0.1", 0), Ledger)
        ledger.status, ledger.length = 200, None
        thread = threading.Thread(target=ledger.serve_forever)
        thread.start()
        self.addCleanup(ledger.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(ledger.shutdown)
        notify = self.server.notify
        notify.settings = Settings(internal_service_token="test-only", batch_url=f"http://127.0.0.1:{ledger.server_port}")
        notify.batch = BatchClient(notify.settings)
        notify.auth.user_id = Mock(return_value=owner)
        notify.auth.account_status = Mock(return_value={"active": True, "timezone": "Asia/Seoul"})
        notify.store = Mock(available=True, schema_ready=True)
        notify.store.preferences_quiet.return_value = None
        for invalid in (b"{}", b'{"quiet_hours":{"start":"24:00","end":"00:00"}}', b"[]",
                        b'{"quiet_hours":null,"quiet_hours":null}'):
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(url, data=invalid, headers=headers), timeout=5)
            self.assertEqual(caught.exception.code, 400)
        self.assertEqual(requests, [])
        with urlopen(Request(url, data=body, headers=headers), timeout=5) as response:
            result = json.load(response)
        self.assertEqual(requests, [(f"/internal/users/{owner}/reminders/telegram-times",
                                     {"from": [result["from"]], "to": [result["to"]]}, "Bearer test-only")])
        self.assertEqual(result["total"], 6)
        self.assertEqual(result["timezone"], "Asia/Seoul")
        self.assertNotIn("user_id", result)
        self.assertNotIn("times", result)
        for status, length, expected, reason in [(422, None, 422, "quiet_preview_limit"),
                                                 (503, None, 503, "quiet_preview_incomplete"),
                                                 (200, 512 * 1024 + 1, 503, "quiet_preview_incomplete")]:
            ledger.status, ledger.length = status, length
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(url, data=body, headers=headers), timeout=5)
            self.assertEqual(caught.exception.code, expected)
            self.assertEqual(json.load(caught.exception), {"error": reason})
        notify.store.set_preferences.assert_not_called()
        notify.store.verified_telegram_consent.assert_not_called()

    def test_upcoming_cursor_roundtrip_through_loopback_batch(self):
        self._cursor_roundtrip("upcoming", "after", 1)

    def test_recent_cursor_roundtrip_through_loopback_batch(self):
        self._cursor_roundtrip("recent", "before", -1)

    def _cursor_roundtrip(self, view, direction, hours):
        owner = "12345678-1234-1234-1234-123456789abc"
        sid = "12345678-1234-1234-1234-123456789def"
        first = "12345678-1234-1234-1234-000000000001"
        second = "12345678-1234-1234-1234-000000000002"
        if view == "recent":
            first, second = second, first
        at = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
        requests = []

        class Ledger(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                params = parse_qs(parts.query)
                requests.append((parts.path, params, self.headers.get("Authorization")))
                more = f"{direction}_at" not in params
                body = {"view": view, "user_id": owner, "has_more": more, "reminders": [
                    {"dispatch_id": first if more else second, "schedule_id": sid, "channel": "telegram",
                     "status": "pending", "scheduled_at": at + "Z", "attempt_count": 0}]}
                if not more:
                    body[f"{direction}_at"] = at + "Z"
                    body[f"{direction}_dispatch_id"] = first
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        ledger = ThreadingHTTPServer(("127.0.0.1", 0), Ledger)
        thread = threading.Thread(target=ledger.serve_forever)
        thread.start()
        self.addCleanup(ledger.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(ledger.shutdown)
        notify = self.server.notify
        notify.settings = Settings(internal_service_token="test-only", batch_url=f"http://127.0.0.1:{ledger.server_port}")
        notify.batch = BatchClient(notify.settings)
        notify.auth.user_id = Mock(return_value=owner)
        notify.auth.account_status = Mock(return_value={"active": True, "timezone": "UTC"})
        notify.store = Mock(available=True, schema_ready=True)
        notify.store.history.return_value = []
        notify.store.preferences_quiet.return_value = None
        url = self.base_url + f"/notifications?view={view}&limit=1"
        headers = {"Authorization": "Bearer test"}
        with urlopen(Request(url, headers=headers), timeout=5) as response:
            token = json.load(response)["next_cursor"]
        with urlopen(Request(url + "&cursor=" + token, headers=headers), timeout=5) as response:
            last = json.load(response)
        self.assertEqual(last["notifications"][0]["id"], second)
        self.assertIsNone(last["next_cursor"])
        for bad in ("/notifications?cursor=", "/notifications?cursor=" + token,
                    f"/notifications?view={view}&cursor=&cursor=" + token):
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(self.base_url + bad, headers=headers), timeout=5)
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(json.load(caught.exception), {"error": "invalid_cursor"})
        self.assertEqual(len(requests), 2)
        self.assertNotIn(f"{direction}_at", requests[0][1])
        self.assertNotIn(f"{direction}_dispatch_id", requests[0][1])
        path, params, auth = requests[1]
        self.assertEqual(path, f"/internal/users/{owner}/reminders")
        self.assertEqual(auth, "Bearer test-only")
        self.assertEqual(params["view"], [view])
        self.assertEqual(params[f"{direction}_at"], [at + ".000Z"])
        self.assertEqual(params[f"{direction}_dispatch_id"], [first])
        self.assertNotIn("cursor", params)

    def test_healthz_continues_incoming_trace_context(self) -> None:
        with patch("app.server.trace.get_tracer") as get_tracer, patch(
            "app.server.propagate.extract", wraps=__import__("opentelemetry").propagate.extract
        ) as extract:
            request = Request(f"{self.base_url}/healthz", headers={
                "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
            })
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)

        get_tracer.return_value.start_as_current_span.assert_called_once()
        kwargs = get_tracer.return_value.start_as_current_span.call_args.kwargs
        self.assertEqual(get_tracer.return_value.start_as_current_span.call_args.args[0], "GET /healthz")
        self.assertEqual(kwargs["attributes"]["http.route"], "/healthz")
        self.assertEqual(extract.call_args.args[0]["traceparent"], "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01")

    def test_readyz(self) -> None:
        self.metrics.mark_ready(True)

        try:
            urlopen(f"{self.base_url}/readyz", timeout=5)
        except Exception as exc:
            self.assertEqual(exc.code, 503)
            body = json.loads(exc.read())
        else:
            self.fail("readiness must fail when database and NATS are unavailable")
        self.assertEqual(body, {"status": "not_ready", "database": "unavailable",
                                "events": "unavailable", "delivery": "disabled"})

    def test_readyz_needs_both_database_and_events_independently_of_telegram(self):
        store = Mock(available=True, schema_ready=True)
        self.server.notify.store = store
        self.server.nats_worker = Mock(connected=True)
        url = self.base_url + "/readyz"
        with urlopen(url, timeout=5) as response:
            self.assertEqual(json.load(response), {"status": "ready", "database": "ready",
                                                   "events": "ready", "delivery": "disabled"})
        for database, events in ((True, False), (False, True)):
            self.server.nats_worker.connected = events
            store.ping.side_effect = None if database else OSError("sensitive-host.invalid")
            with self.assertRaises(HTTPError) as caught:
                urlopen(url, timeout=5)
            self.assertEqual(caught.exception.code, 503)
            self.assertEqual(json.load(caught.exception), {
                "status": "not_ready", "database": "ready" if database else "unavailable",
                "events": "ready" if events else "unavailable", "delivery": "disabled"})

    def test_metrics(self) -> None:
        self.metrics.mark_ready(True)

        with urlopen(f"{self.base_url}/metrics", timeout=5) as response:
            body = response.read().decode("utf-8")

        self.assertEqual(response.status, 200)
        self.assertIn("text/plain", response.headers["Content-Type"])
        self.assertIn('app_ready{service="svc-notify"} 1', body)
        self.assertIn('notification_delivery_enabled{service="svc-notify"} 0', body)
        self.assertIn('notification_attempts_total{service="svc-notify",outcome="accepted"} 0', body)
        self.assertIn('notification_dispatch_lag_seconds{service="svc-notify"} 0.000', body)
        self.assertNotIn("reminders_sent_total", body)
        self.assertIn("app_uptime_seconds", body)

    def test_metrics_escapes_service_label(self) -> None:
        self.server.settings = Settings(
            service_name='svc-"quoted"\\name\nnext',
            http_host="127.0.0.1",
            http_port=0,
        )
        self.metrics.mark_ready(True)

        with urlopen(f"{self.base_url}/metrics", timeout=5) as response:
            body = response.read().decode("utf-8")

        self.assertIn('service="svc-\\"quoted\\"\\\\name\\nnext"', body)


if __name__ == "__main__":
    unittest.main()
