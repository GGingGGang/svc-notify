from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass


class ConfigurationError(ValueError):
    """Startup diagnostics containing only key names and static validation rules."""


@dataclass(frozen=True, repr=False)
class Settings:
    service_name: str = "svc-notify"
    http_host: str = "0.0.0.0"
    http_port: int = 8080
    app_version: str = "dev"
    mysql_host: str = ""
    mysql_user: str = ""
    mysql_password: str = ""
    mysql_database: str = "notify"
    auth_jwks_url: str = "http://auth.auth.svc.cluster.local:3000/.well-known/jwks.json"
    auth_introspect_url: str = "http://auth.auth.svc.cluster.local:3000/introspect"
    auth_account_status_url: str = "http://auth.auth.svc.cluster.local:3000/internal/accounts"
    jwt_issuer: str = ""
    core_url: str = "http://core.core.svc.cluster.local:8080"
    batch_url: str = "http://batch.batch.svc.cluster.local:8080"
    internal_service_token: str = ""
    nats_url: str = ""
    telegram_bot_token: str = ""
    telegram_bot_username: str = ""
    telegram_webhook_secret: str = ""
    encryption_key: str = ""
    public_app_url: str = ""
    cors_allowed_origins: str = ""
    app_env: str = "production"
    mysql_tls_mode: str = "required"
    mysql_tls_ca_file: str = ""
    mysql_port: int = 3306
    mysql_family: str = "MYSQL"

    def missing_storage_keys(self) -> list[str]:
        prefix = "DB" if self.mysql_family == "DB" else "MYSQL"
        fields = [(f"{prefix}_HOST", self.mysql_host), (f"{prefix}_USER", self.mysql_user),
                  (f"{prefix}_PASSWORD", self.mysql_password), ("NOTIFY_ENCRYPTION_KEY", self.encryption_key)]
        return [name for name, value in fields if not value.strip()]

    def validate_database(self) -> None:
        if self.mysql_tls_mode not in {"required", "disabled"} or (
                self.mysql_tls_mode == "disabled" and self.app_env != "test"):
            raise ConfigurationError("MYSQL_TLS_MODE accepts required, or disabled only with APP_ENV=test")
        if self.mysql_family == "DB" and self.mysql_database != "notify":
            raise ConfigurationError("DB_NAME must be notify for shared DB settings")
        if self.mysql_tls_ca_file and (self.mysql_tls_mode != "required" or
                                       not self.mysql_tls_ca_file.strip() or "\x00" in self.mysql_tls_ca_file):
            raise ConfigurationError("MYSQL_TLS_CA_FILE requires a path and MYSQL_TLS_MODE=required")
        if not self.mysql_database.strip() or "\x00" in self.mysql_database:
            raise ConfigurationError("MYSQL_DATABASE must identify a dedicated notification schema")
        if type(self.mysql_port) is not int or not 1 <= self.mysql_port <= 65535:
            raise ConfigurationError("database port must be between 1 and 65535")


def decode_encryption_key(value: str) -> bytes:
    error = "NOTIFY_ENCRYPTION_KEY must be URL-safe base64 for exactly 32 bytes"
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}=?", value):
        raise ValueError(error)
    padded = value.rstrip("=") + "="
    key = base64.urlsafe_b64decode(padded)
    if base64.urlsafe_b64encode(key).decode("ascii") != padded:
        raise ValueError(error)
    return key


def load_settings(env: dict[str, str] | None = None) -> Settings:
    source = dict(os.environ if env is None else env)
    # Kubernetes can inject a service URL under the same name as the numeric
    # port. Ignore only a matching Service link, never an arbitrary invalid port.
    for prefix in ("MYSQL", "DB"):
        host = source.get(f"{prefix}_SERVICE_HOST")
        port = source.get(f"{prefix}_SERVICE_PORT")
        if host and port and port.isdecimal():
            address = f"[{host}]" if ":" in host else host
            if source.get(f"{prefix}_PORT") == f"tcp://{address}:{port}":
                del source[f"{prefix}_PORT"]
    app_env = source.get("APP_ENV", "production").lower()
    mysql_tls_mode = source.get("MYSQL_TLS_MODE", "required").lower()
    # Selecting by presence (including empty values) prevents cross-family credential fallback.
    mysql_keys = {"MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DATABASE", "MYSQL_PORT"}
    db_keys = {"DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME", "DB_PORT"}
    family = "DB" if db_keys.intersection(source) and not mysql_keys.intersection(source) else "MYSQL"
    database_key = "DB_NAME" if family == "DB" else "MYSQL_DATABASE"
    port_key = f"{family}_PORT"
    settings = Settings(
        service_name=source.get("SERVICE_NAME", "svc-notify"),
        http_host=source.get("HTTP_HOST", "0.0.0.0"),
        http_port=_int_from_env(source, "HTTP_PORT", 8080),
        app_version=source.get("APP_VERSION", "dev"),
        mysql_host=source.get(f"{family}_HOST", ""),
        mysql_user=source.get(f"{family}_USER", ""),
        mysql_password=source.get(f"{family}_PASSWORD", ""),
        mysql_database=source.get(database_key, "notify"),
        mysql_port=_int_from_env(source, port_key, 3306),
        mysql_family=family,
        auth_jwks_url=source.get("AUTH_JWKS_URL", "http://auth.auth.svc.cluster.local:3000/.well-known/jwks.json"),
        auth_introspect_url=source.get("AUTH_INTROSPECT_URL", "http://auth.auth.svc.cluster.local:3000/introspect"),
        auth_account_status_url=source.get("AUTH_ACCOUNT_STATUS_URL", "http://auth.auth.svc.cluster.local:3000/internal/accounts"),
        jwt_issuer=source.get("JWT_ISSUER", ""),
        core_url=source.get("CORE_URL", "http://core.core.svc.cluster.local:8080"),
        batch_url=source.get("BATCH_INTERNAL_BASE_URL", "http://batch.batch.svc.cluster.local:8080"),
        internal_service_token=source.get("INTERNAL_SERVICE_TOKEN", ""),
        nats_url=source.get("NATS_URL", ""),
        telegram_bot_token=source.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_bot_username=source.get("TELEGRAM_BOT_USERNAME", ""),
        telegram_webhook_secret=source.get("TELEGRAM_WEBHOOK_SECRET", ""),
        encryption_key=source.get("NOTIFY_ENCRYPTION_KEY", ""),
        public_app_url=source.get("PUBLIC_APP_URL", ""),
        cors_allowed_origins=source.get("CORS_ALLOWED_ORIGINS", ""),
        app_env=app_env,
        mysql_tls_mode=mysql_tls_mode,
        mysql_tls_ca_file=source.get("MYSQL_TLS_CA_FILE", ""),
    )
    settings.validate_database()
    return settings


def _int_from_env(source: dict[str, str], key: str, default: int) -> int:
    raw = source.get(key)
    if raw is None or (key == "HTTP_PORT" and raw == ""):
        return default
    if key != "HTTP_PORT" and not re.fullmatch("[0-9]{1,5}", raw):
        raise ConfigurationError(f"{key} must be an integer")
    try:
        value = int(raw)
    except ValueError:
        raise ConfigurationError(f"{key} must be an integer") from None
    if value <= 0 or value > 65535:
        raise ConfigurationError(f"{key} must be between 1 and 65535")
    return value
