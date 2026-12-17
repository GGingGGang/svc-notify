import base64
import ssl
import threading
import unittest
from unittest.mock import Mock, patch

from pymysql.err import OperationalError

from app.config import Settings, load_settings
from app.main import _configured_store, _log_event_setup, _retry_schema
from app.nats_worker import NatsWorker
from app.store import SchemaMismatch, Store


KEY = base64.urlsafe_b64encode(b"z" * 32).decode("ascii")
SHARED = {"DB_HOST": "sensitive-host.invalid", "DB_USER": "sensitive-user",
          "DB_PASSWORD": "sensitive-password", "DB_PORT": "3311", "DB_NAME": "notify",
          "NOTIFY_ENCRYPTION_KEY": KEY}


class StorageSetupTest(unittest.TestCase):
    @patch("app.store.pymysql.connect")
    @patch("app.store.ssl.create_default_context")
    def test_ca_error_is_private_and_never_retries_without_tls(self, context, connect):
        context.side_effect = FileNotFoundError("sensitive-path")
        store = Store(load_settings({**SHARED, "MYSQL_TLS_CA_FILE": "sensitive-path"}))
        with self.assertRaises(ssl.SSLError) as caught:
            store.connect()
        self.assertNotIn("sensitive", str(caught.exception))
        context.assert_called_once_with(cafile="sensitive-path")
        connect.assert_not_called()

    @patch("app.store.pymysql.connect")
    def test_shared_connection_forwards_settings_and_checks_tls_and_schema_before_ddl(self, connect):
        store = Store(load_settings(SHARED))
        conn = connect.return_value
        conn.__enter__.return_value = conn
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [{"Value": "TLS_TEST"}, {"selected_schema": "notify"}]
        store.ensure_schema()
        self.assertTrue(store.schema_ready)
        args = connect.call_args.kwargs
        for field, key in [("host", "DB_HOST"), ("user", "DB_USER"), ("password", "DB_PASSWORD"),
                           ("database", "DB_NAME")]:
            self.assertEqual(args[field], SHARED[key])
        self.assertEqual(args["port"], 3311)
        self.assertFalse(args["ssl_disabled"])
        self.assertTrue(args["ssl"].check_hostname)
        self.assertEqual(args["ssl"].verify_mode, ssl.CERT_REQUIRED)
        sql = [c.args[0] for c in cursor.execute.call_args_list]
        self.assertIn("Ssl_cipher", sql[0])
        self.assertEqual(sql[2], "SELECT DATABASE() AS selected_schema")
        self.assertTrue(sql[3].startswith("CREATE TABLE"))

    @patch("app.store.pymysql.connect")
    def test_disabled_tls_test_mode_and_legacy_custom_schema(self, connect):
        store = Store(load_settings({**SHARED, "MYSQL_HOST": "legacy.invalid", "MYSQL_USER": "legacy",
                                     "MYSQL_PASSWORD": "legacy-pass", "MYSQL_DATABASE": "custom_notify",
                                     "MYSQL_PORT": "3309", "APP_ENV": "test", "MYSQL_TLS_MODE": "disabled"}))
        store.connect()
        args = connect.call_args.kwargs
        self.assertEqual((args["database"], args["port"], args["host"]), ("custom_notify", 3309, "legacy.invalid"))
        self.assertTrue(args["ssl_disabled"])
        self.assertIsNone(args["ssl"])

    @patch("app.store.pymysql.connect")
    def test_no_ddl_on_mismatched_schema_or_missing_tls(self, connect):
        store = Store(load_settings(SHARED))
        conn = connect.return_value
        conn.__enter__.return_value = conn
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"Value": ""}
        with self.assertRaises(ssl.SSLError):
            store.ensure_schema()
        conn.close.assert_called_once()
        cursor.fetchone.side_effect = [{"Value": "TLS_TEST"}, {"selected_schema": "other"}]
        with self.assertRaises(SchemaMismatch):
            store.ensure_schema()
        self.assertFalse(store.schema_ready)
        self.assertFalse(any("CREATE" in call.args[0] for call in cursor.execute.call_args_list))
        conn.commit.assert_not_called()

    @patch("app.store.pymysql.connect")
    def test_missing_configuration_and_key_validation_never_connect_or_log_values(self, connect):
        stripped = load_settings({**SHARED, "NOTIFY_ENCRYPTION_KEY": KEY.rstrip("=")})
        self.assertTrue(_configured_store(stripped).available)
        with self.assertLogs(level="WARNING") as messages:
            for value in (KEY + "!", KEY + "=", KEY[:-3], "sensitive-key", KEY + "\n", " "):
                settings = load_settings({**SHARED, "NOTIFY_ENCRYPTION_KEY": value})
                self.assertIsNone(_configured_store(settings))
            partial = load_settings({**SHARED, "MYSQL_USER": "sensitive-user"})
            self.assertIsNone(_configured_store(partial))
            _log_event_setup(partial, None)
        output = "\n".join(messages.output)
        self.assertIn("invalid NOTIFY_ENCRYPTION_KEY", output)
        self.assertIn("missing MYSQL_HOST, MYSQL_PASSWORD", output)
        self.assertIn("NATS unavailable, missing NATS_URL, INTERNAL_SERVICE_TOKEN", output)
        self.assertNotIn(KEY, output)
        self.assertNotIn("sensitive", output)
        connect.assert_not_called()

    def test_retry_categories_omit_database_errors_and_connection_strings(self):
        private = "mysql://sensitive-user:sensitive-password@sensitive-host.invalid:3311/notify"
        wrapped = OperationalError(2003, private)
        wrapped.original_exception = ssl.SSLCertVerificationError(private)
        for exc, category in [(wrapped, "tls"), (OperationalError(1045, private), "authentication"),
                              (OperationalError(1044, private), "permissions"), (OSError(private), "connection"),
                              (OperationalError(1142, "REFERENCES command denied " + private), "permissions"),
                              (OperationalError(1049, private), "schema_missing"),
                              (RuntimeError(private), "schema_initialization")]:
            store = Mock(schema_ready=False)
            stop = threading.Event()

            def fail():
                stop.set()
                raise exc

            store.ensure_schema.side_effect = fail
            with self.assertLogs(level="WARNING") as messages:
                _retry_schema(stop, store, 0)
            output = "\n".join(messages.output)
            self.assertIn(category, output)
            self.assertNotIn("sensitive", output)


class EventSetupTest(unittest.IsolatedAsyncioTestCase):
    async def test_nats_callback_suppresses_raw_transport_details(self):
        private = "nats://sensitive-user:sensitive-password@sensitive-host.invalid"
        settings = Settings(nats_url=private, internal_service_token="sensitive-token")
        worker = NatsWorker(settings, Mock(), Mock(available=True, schema_ready=True))

        async def fail_connect(*args, **kwargs):
            await kwargs["error_cb"](OSError(private))
            worker._stop.set()
            raise OSError(private)

        with self.assertLogs(level="INFO") as messages, patch("app.nats_worker.nats.connect", fail_connect):
            _log_event_setup(settings, None)
            _log_event_setup(settings, worker.store)
            await worker._run()
        output = "\n".join(messages.output)
        self.assertIn("NATS waiting for database readiness", output)
        self.assertIn("NATS connecting", output)
        self.assertIn("NATS transport error", output)
        self.assertIn("NATS connection unavailable", output)
        self.assertNotIn("sensitive", output + repr(settings))
        self.assertFalse(worker.connected)
