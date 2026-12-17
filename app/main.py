from __future__ import annotations

import json
import logging
import signal
import ssl
import sys
import threading
from datetime import datetime, timezone

from app.config import ConfigurationError, Settings, decode_encryption_key, load_settings
from app.metrics import Metrics
from app.server import build_server
from app.service import NotifyService
from app.store import SchemaMismatch, Store
from app.tracing import configure_tracing, shutdown_tracing
from app.nats_worker import NatsWorker


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "msg": record.getMessage(),
            "service": "notify",
        })


def main() -> None:
    logging.basicConfig(level=logging.INFO, handlers=[logging.StreamHandler(sys.stdout)])
    logging.getLogger().handlers[0].setFormatter(JsonFormatter())
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        logging.error("configuration invalid (%s)", exc)
        raise SystemExit(1) from None
    shutdown_requested = threading.Event()

    def request_shutdown(signum: int, _frame: object) -> None:
        logging.info("received signal %s, shutting down", signum)
        shutdown_requested.set()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    run_service(settings, shutdown_requested)


def _database_failure(exc: Exception) -> str:
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    if isinstance(exc, SchemaMismatch):
        return "schema_mismatch"
    if code in {2026, 3159} or any(isinstance(error, ssl.SSLError) for error in (
            exc, getattr(exc, "original_exception", None), exc.__cause__, exc.__context__)):
        return "tls"
    if code in {1045, 1698, 2059, 2061}:
        return "authentication"
    if code in {1044, 1142, 1143, 1227}:
        return "permissions"
    if code == 1049:
        return "schema_missing"
    if code in {2002, 2003, 2005, 2006, 2013} or isinstance(exc, OSError):
        return "connection"
    return "schema_initialization"


def _configured_store(settings: Settings) -> Store | None:
    missing = settings.missing_storage_keys()
    if missing:
        logging.warning("database unavailable, missing %s", ", ".join(missing))
    if settings.encryption_key.strip():
        try:
            decode_encryption_key(settings.encryption_key)
        except ValueError:
            logging.warning("database unavailable, invalid NOTIFY_ENCRYPTION_KEY (expected 32 bytes URL-safe base64)")
            return None
    if missing:
        return None
    try:
        return Store(settings)
    except Exception:
        logging.warning("database unavailable (storage_initialization)")
        return None


def _log_event_setup(settings: Settings, store: Store | None) -> None:
    missing = [key for key, value in (("NATS_URL", settings.nats_url),
                                      ("INTERNAL_SERVICE_TOKEN", settings.internal_service_token)) if not value.strip()]
    if missing:
        logging.warning("NATS unavailable, missing %s", ", ".join(missing))
    elif not store or not store.schema_ready:
        logging.warning("NATS waiting for database readiness")
    else:
        logging.info("NATS connecting")


def run_service(settings: Settings, shutdown_requested: threading.Event) -> None:
    tracer_provider = configure_tracing(settings.service_name, settings.app_version)
    metrics = Metrics()
    store = _configured_store(settings)
    schema_retry_thread = None
    if store is not None:
        try:
            store.ensure_schema()
            logging.info("database schema ready")
        except Exception as exc:
            logging.warning("database unavailable (%s)", _database_failure(exc))
            schema_retry_thread = threading.Thread(
                target=_retry_schema, args=(shutdown_requested, store),
                name="notify-schema-retry", daemon=True,
            )
            schema_retry_thread.start()
    service = NotifyService(settings, store=store)
    service.metrics = metrics
    worker = NatsWorker(settings, service, store) if store else None
    _log_event_setup(settings, store)
    if worker:
        worker.start()
    cleanup_thread = threading.Thread(target=_run_retention, args=(shutdown_requested, store),
                                      name="notify-retention", daemon=True)
    cleanup_thread.start()
    server = build_server(settings, metrics, service)
    server.nats_worker = worker
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="http-server")

    metrics.mark_ready(True)
    logging.info("notification HTTP server listening")
    server_thread.start()
    try:
        shutdown_requested.wait()
    finally:
        metrics.mark_ready(False)
        if worker:
            worker.stop()
        if schema_retry_thread:
            schema_retry_thread.join(timeout=5)
        cleanup_thread.join(timeout=2)
        server.shutdown()
        server_thread.join(timeout=15)
        server.server_close()
        shutdown_tracing(tracer_provider)


def _run_retention(shutdown_requested: threading.Event, store: Store | None) -> None:
    while not shutdown_requested.wait(3600):
        if not store or not store.available or not store.schema_ready:
            continue
        try:
            store.cleanup()
        except Exception as exc:
            logging.warning("notification retention cleanup failed (%s)", type(exc).__name__)


def _retry_schema(shutdown_requested: threading.Event, store: Store, retry_seconds: float = 2) -> None:
    previous = None
    while not shutdown_requested.is_set() and not store.schema_ready:
        try:
            store.ensure_schema()
            logging.info("database schema ready after retry")
        except Exception as exc:
            reason = _database_failure(exc)
            if reason != previous:
                logging.warning("database schema retry failed (%s)", reason)
                previous = reason
            shutdown_requested.wait(retry_seconds)



if __name__ == "__main__":
    main()
