# svc-notify

Notification service for verified Telegram channels and reminder dispatch. With no MySQL, encryption key, NATS, or Telegram credentials configured, the process still serves `/healthz`, reports `/readyz` as unavailable, and reports Telegram delivery as disabled through `/capabilities`. It does not send messages in that state.

## Planned 2026.12.18.2

Redelivery of the same dispatch attempt returns its recorded outcome, receipt and timestamp even if the provider has since been disabled. Replays do not send a second message or count another completion.

## Planned 2026.12.18.1

This release accepts the shared `DB_*` settings, diagnoses database and event readiness separately, and adds paginated history and quiet hours previews. Keep the same encryption key across upgrades. The new views require the matching batch APIs. During a rolling upgrade, notify returns a retryable 503 if the ledger cannot be verified.

## Local development

Run with Python 3.13+:

```bash
python -m pip install -e .
python -m app.main
```

The user API is mounted at `/v1/notify` by the gateway (the service also accepts the unprefixed paths locally):

- `GET /channels`, `POST /channels/telegram/connect`, `PATCH /channels/{id}/consent`, `DELETE /channels/{id}` manage a Telegram channel. Ownership is proved by completing the returned `t.me` `/start` link through the configured Telegram webhook; a chat ID submitted by the user is never accepted.
- `GET` and `PUT /preferences/notifications` manage quiet hours in the account's authoritative timezone. `POST /preferences/notifications/preview` compares the current and proposed settings without saving.
- `GET /notifications` returns the caller's merged 30-day history of scheduled reminders and notify attempts, bounded to 100 rows. It uses batch's user-scoped reminder ledger plus notify provider/test records; if batch history is unavailable, it returns `503 history_incomplete` rather than an empty partial history. `POST /notifications/test` requires an `Idempotency-Key` and is rate-limited to one request per channel per minute.
- `GET /capabilities` reports configured provider availability. `GET /healthz`, `/readyz`, and `/metrics` are service endpoints.

### MySQL configuration

Use one complete family of connection settings. Selection depends on the presence of keys, including empty values.

| Priority | Required keys | Optional keys |
| --- | --- | --- |
| 1 | `MYSQL_HOST`, `MYSQL_USER`, `MYSQL_PASSWORD` | `MYSQL_DATABASE`, `MYSQL_PORT` |
| 2 | `DB_HOST`, `DB_USER`, `DB_PASSWORD` | `DB_NAME`, `DB_PORT` |

Any first-row key selects that entire row, even a port or schema alone. No credentials or overrides are borrowed from the other row. When both rows are absent, diagnostics list the first-row requirements. Omitted ports default to 3306. An explicit port must be a decimal integer from 1 to 65535. Supply a host name or address separately from its port. A Kubernetes service link such as `MYSQL_PORT=tcp://<address>:<port>` is ignored only when it matches the accompanying `MYSQL_SERVICE_HOST` and `MYSQL_SERVICE_PORT`. This rule also applies to `DB_PORT`.

The default schema is `notify`. For the second row, omit `DB_NAME` or set it to exactly `notify`. A different value fails validation before connection to prevent initialization in a sibling service's database. For a custom dedicated schema, use the complete first row with explicit `MYSQL_DATABASE`. Verify this choice carefully. Startup checks the selected schema and runs the packaged table creation statements. Provision the schema separately and restrict the service identity to `CREATE`, `REFERENCES`, `SELECT`, `INSERT`, `UPDATE` and `DELETE` within that schema only. `REFERENCES` is required to create the foreign key from Telegram challenges to channels. Missing this grant can cause MySQL error 1142 even after a successful login. Startup replays `CREATE TABLE IF NOT EXISTS` on each restart.

`MYSQL_TLS_MODE` applies to either family and does not select one. It defaults to `required`, with certificate and hostname verification and a negotiated session cipher check. For a private issuer, mount a trusted PEM CA bundle read-only and set `MYSQL_TLS_CA_FILE` to its path. Choose a host name included in the server certificate. The setting affects only MySQL and works with either family. Only `APP_ENV=test` allows `disabled`. Both families require a stable `NOTIFY_ENCRYPTION_KEY` containing exactly 32 bytes encoded as canonical URL-safe base64, with or without final padding. Replacing that key without migrating existing destinations can make them unreadable.

### Read-only readiness checks

1. Inspect the running service's `GET /healthz` and `GET /readyz` through an authorized internal route. HTTP 200 on readiness requires both a ready database with a successful ping and connected event subscriptions. The `delivery` field is independent. `GET /capabilities` reports Telegram availability without sending a test message.
2. Check only the names of injected keys and their configuration references. Include any automatically injected port variables. Avoid printing environment values, secret contents, connection strings or host names. Missing storage keys or an invalid encryption key leave storage unavailable. Invalid explicit ports, TLS modes and schema settings stop startup.
3. Inspect startup diagnostics. For `connection`, check routing and port configuration. For `tls`, check certificate trust, identity and server TLS support. For `authentication` or `permissions`, ask the database administrator to verify the selected identity and schema-scoped grants. For `schema_missing`, `schema_mismatch` or `schema_initialization`, verify dedicated schema provisioning and migration status. Do not restart the service as a read-only probe because startup performs DDL.
4. Check `NATS_URL` and `INTERNAL_SERVICE_TOKEN` references separately. NATS waits for database setup and reports subscription readiness only after both reminder and account-cleanup subscriptions succeed. If database setup is ready but events remain unavailable, check access to `APP_REMINDERS` and `ACCOUNT_LIFECYCLE` and their consumers.

### Other runtime settings

The service also reads `AUTH_JWKS_URL`, `AUTH_INTROSPECT_URL`, `AUTH_ACCOUNT_STATUS_URL`, `JWT_ISSUER`, `CORE_URL`, `BATCH_INTERNAL_BASE_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`, `PUBLIC_APP_URL`, `CORS_ALLOWED_ORIGINS`, `HTTP_HOST` and `HTTP_PORT`. Telegram channel connect and explicit test delivery require the bot token, username, webhook secret, initialized MySQL and encryption key. Scheduled reminder consumption additionally requires NATS and `INTERNAL_SERVICE_TOKEN`. Before delivery, notify checks the current batch dispatch generation, core's authoritative schedule validity and batch generation again. Metadata-only edits can update the title without creating another dispatch. The internal channel capability endpoint is `/internal/users/{user_id}/channels` and requires the service bearer token. It returns only verified, consented channels without destinations. The Telegram webhook accepts only private chats where sender and chat IDs match.

The history endpoint uses the same internal token to fetch `/internal/users/{user_id}/reminders` from batch with RFC3339 `from`/`to` and `limit` parameters. Batch and notify rows merge on `dispatch_id`. Provider acceptance/test outcomes come from notify, while batch reports pending schedules and final retry exhaustion. No titles, destinations, or raw provider errors are exposed in history.

To see one schedule, send a user bearer token with `GET /notifications?schedule_id=12345678-abcd-4321-abcd-0123456789ab&limit=20`. The optional filter accepts one hyphenated UUID in either case. Blank, repeated or malformed values return `400 invalid_schedule_id`. The same 30-day range and 100-row maximum apply. Both services filter by owner and schedule before limiting results. Test deliveries are excluded. The response echoes the lowercase `schedule_id` alongside `notifications` and on every row, even if only one service recorded the dispatch. A successful empty page still echoes the filter. Omitting the filter keeps the existing response and includes test deliveries.

Roll out batch before notify, then the web client. The scoped internal request passes the same `schedule_id` to batch. Missing scope confirmation from an older batch, mismatched rows or batch unavailability produce `503 history_incomplete`. No schema migration is needed.

Python's `zoneinfo` uses the packaged `tzdata` fallback on systems without an IANA timezone database, including Windows.

### Recent history pagination

Use a user bearer token for `GET /notifications?view=recent&days=30&limit=100`. The optional `schedule_id` filter excludes tests. Days default to 30 and accept 1 through 30. Page size defaults to 100 and accepts 1 through 100. The server sets `from` and `to`. Supplying these or other unknown parameters returns 400. Omitting the view retains the existing history API.

Each response contains `view` set to `recent`, UTC `from` and `to` at millisecond precision, the active account's `timezone`, `has_more`, `next_cursor`, optional `schedule_id` and `notifications`. Rows carry `id`, `dispatch_id`, `channel`, `status`, nullable `reason_code`, `attempt_count`, nullable `scheduled_at` and `created_at`, and `is_test`. Schedule-linked rows include `schedule_id`. The view merges duplicate dispatches and sorts newest first using the scheduled time or, if absent, the creation time. Ties use descending dispatch ID.

While `has_more` is true, repeat the same request with `&cursor=<next_cursor>`. The last page returns `next_cursor` as null. The signed cursor expires 15 minutes after the initial request. It is scoped to the caller, view, days, limit and optional schedule. Invalid, expired or mismatched cursors return `400 invalid_cursor`. The public window remains fixed at the initial `[from, to)`. Both sources exclude records older than 30 days at each request. Delivery outcomes can change between pages.

Deploy batch support for `view=recent` before notify. Both sources apply the same exclusive `before_at` and `before_dispatch_id` position from the last merged row. Notify checks batch's view, owner, schedule scope, position echo and ordering. Missing or inconsistent results return `503 history_incomplete`. No notify schema migration is required.

### Quiet hours impact

Send a user bearer token to `POST /preferences/notifications/preview` with the same JSON body as the preferences PUT. Use `{"quiet_hours":{"start":"22:00","end":"07:00"}}` or `{"quiet_hours":null}` to preview turning quiet hours off. Both endpoints require distinct times in 24-hour ASCII `HH:MM` format and reject extra or duplicate fields.

The service compares pending Telegram reminders over the next 30 × 24 hours, including the current UTC millisecond and excluding the end. It converts each scheduled instant into the account timezone before comparing local times. The start is inclusive and the end is exclusive, including overnight intervals and repeated hours during daylight saving changes.

The response includes `view` set to `quiet_impact`, UTC `from` and `to`, `timezone`, and `current` and `proposed` as time pairs or null. Counts include all reminders sharing an instant. `total` counts all Telegram reminders in the window. `current_matches` and `proposed_matches` count reminders within each interval. `added` counts reminders newly inside quiet hours and `removed` counts reminders leaving them. These counts are independent of channel connection, consent and provider availability. Preview neither saves preferences nor sends messages.

Deploy the batch endpoint `GET /internal/users/{userId}/reminders/telegram-times?from=...&to=...` before notify. The internal bearer request accepts up to 5,000 strictly increasing time groups and 512 KiB. A batch 422 returns `422 quiet_preview_limit`. Unavailable dependencies or inconsistent results return `503 quiet_preview_incomplete`. The preview never returns partial totals.

### Upcoming reminder preview

Use a user bearer token for `GET /notifications?view=upcoming&days=30&limit=100`. Optionally add one `schedule_id` with the same UUID syntax as history. Omitted `days` and `limit` default to 30 and 100. Valid values are decimal integers without leading zeros, from 1 to 30 days and 1 to 100 rows. Empty, repeated or unknown parameters and combinations with `from` or `to` return 400. Omit both `view` and `days` for history.

The server takes UTC time at millisecond precision and requests pending reminders from batch for `[from, to)`, spanning the requested number of 24-hour periods. Results are earliest first with dispatch ID as the tie breaker. The response contains `view`, `from`, `to`, account `timezone`, `has_more`, `next_cursor`, optional `schedule_id` and `notifications`. Each row contains `id` (equal to `dispatch_id`), `dispatch_id`, `schedule_id`, `channel` (`telegram` or legacy `push` and `email`), `status` (pending), UTC `scheduled_at`, `is_test` (false), `quiet_hours_match` and `delivery_hint`.

When `has_more` is true, repeat the same request with `&cursor=<next_cursor>`. The last page returns `has_more: false` and `next_cursor: null`. Treat the cursor as opaque. It is URL-safe and at most 512 characters. A purpose-specific HMAC-SHA256 derived from the runtime internal token binds it to the caller, schedule filter, days, limit, original window and last returned position. Changing these filters, tampering, duplicate or blank cursors, history requests with a cursor, and expiry 15 minutes after the first page return `400 invalid_cursor`. Restart without a cursor after expiry.

All pages retain the original public `from` and `to`. Each request reads current data and skips reminders that have already passed. Schedules, consent and quiet hours can change between pages. Refresh from the first page to see changes before the last position.

The preview compares each scheduled instant in the account timezone with current quiet hours, including the start and excluding the end. Overnight intervals and daylight saving time changes use the local clock at each instant. Disabled quiet hours yield false. The independent boolean `quiet_hours_match` remains visible even if delivery is unavailable.

The first applicable condition determines each `delivery_hint`.

| Hint | Current condition |
| --- | --- |
| `channel_unavailable` | Legacy push/email reminder or Telegram unavailable |
| `not_connected` | No connected, verified Telegram destination |
| `no_consent` | Verified Telegram destination without consent |
| `quiet_hours` | Verified and consented, with the scheduled time inside quiet hours |
| `eligible` | Verified and consented, outside quiet hours |

This read-only snapshot checks Telegram consent once per page when Telegram is available and the page includes a Telegram reminder. It never retrieves the destination, contacts Telegram, enables channels, writes data or initiates delivery. `eligible` does not guarantee delivery. Dispatch still checks the current schedule, account, channel and quiet hours when the reminder becomes due.

The internal batch request uses `view=upcoming`, UTC `from` and `to`, `limit`, and the optional schedule filter. On resume, the internal lower bound advances to the current millisecond. When the last position is still in range, batch must echo the pair `after_at` and `after_dispatch_id` and return rows strictly after that position. Otherwise both fields are omitted. Notify checks the returned view, owner, filter, page size, ordering and row data before responding. Deploy batch before notify and the web client. A missing internal token, a missing required echo or an inconsistent page returns `503 upcoming_incomplete`. Account status and notification storage must be available even for an empty page.

Tracing is off by default. To enable OTLP gRPC tracing, set `OTEL_TRACES_EXPORTER=otlp` and configure `OTEL_EXPORTER_OTLP_ENDPOINT` (default `http://localhost:4317`).

Run unit and mock-provider tests (no real recipient is contacted):

```bash
python -m unittest discover -s tests
```

The GitHub Actions workflow starts MySQL and a local JetStream server and enables schema creation as a limited database user, the real database transaction/concurrency and NATS publish-failure regression tests. Set `NOTIFY_MYSQL_TEST=1` and `NOTIFY_NATS_TEST=1` only when those local services are available.
