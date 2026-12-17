import json
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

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
