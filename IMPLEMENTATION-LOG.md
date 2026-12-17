# 구현 기록

## 기능 및 요구사항 근거

- NTF-001: Telegram `/start` one-time challenge로 수신 소유를 증명하고 목적지 직접 입력을 허용하지 않는다. webhook은 private chat 및 `from.id == chat.id`만 처리한다. `test_telegram_start_webhook_rejects_group_and_non_owner`, `test_channel_ownership_and_telegram_challenge_are_one_time`, `test_legacy_tombstone_blocks_resurrection_and_migrates_to_user_lock`.
- NTF-002/010: 미확인·미동의 채널과 취소된 동의는 보내지 않는다. 조용한 시간은 auth의 시간대를 사용하고 자정 넘는 구간을 처리한다. `test_unverified_or_unconsented_channel_is_skipped`, `test_consent_revoked_before_provider_call_is_not_sent`, `test_reminder_during_dnd_is_durable_skip`, `test_explicit_test_notification_respects_dnd`.
- NTF-003/004/005/006/007: 일정 제목/현지 시작시간/시간대/열기 경로만 전송한다. 성공 상태는 provider receipt가 있을 때만 기록한다. 응답 유실은 `unknown`으로 종결해 재전송하지 않고, 429는 retryable, 4xx는 permanent로 분리한다. `test_reminder_has_only_minimal_schedule_content`, `test_provider_acceptance_requires_receipt`, `test_lost_provider_response_is_unknown_and_not_retryable`, `test_provider_errors_are_classified_without_raw_error_text`.
- NTF-008: 사용자 일정 이력은 batch ledger와 notify provider/test 기록을 `dispatch_id`로 병합하며 30일·최대 100행으로 제한한다. batch 실패/오류는 `503 history_incomplete`로 표시하고, 부분 이력을 빈 결과처럼 응답하지 않는다. `test_history_default_range_is_valid_30_days`, `test_history_merge_deduplicates_dispatch_and_uses_batch_exhaustion`, `test_history_is_explicitly_incomplete_when_batch_unavailable`; MySQL CI에서 실제 날짜 기반 조회/retention을 수행한다.
- NTF-009: 테스트 알림은 명시 요청 및 idempotency key를 요구하고, per-user/channel 60초 DB 제한을 둔다. stale processing 30초 후 결과를 unknown으로 고정한다. `test_test_notification_is_rate_limited_per_user_channel`, `test_test_notification_in_progress_expires_to_unknown`; DND 동작은 위 service 테스트.
- NTF-011: 미설정 서비스는 liveness를 유지하고, DB/NATS readiness는 각각 확인하며 실제 provider 발송 기능은 disabled로 표시한다. 기존 일정 저장과 알림 장애를 분리한다.
- REM-003/006/007/012: core 및 batch 내부 인증 preflight로 일정 유효성 및 현재 dispatch attempt/generation을 검사한다. metadata-only 수정은 current core revision과 batch 최신 title을 반영하되 예정시각/channel 변경은 보내지 않는다. MySQL 동시 duplicate claim·delete race 및 NATS publish-failure/redelivery 통합 회귀 테스트가 CI에 있다. 로컬 mock 증거: `test_batch_preflight_checks_dispatch_attempt_and_auth`, `test_core_preflight_includes_current_revision_and_exact_remind_instant`, `test_metadata_only_title_change_uses_latest_batch_title`, `test_changed_reminder_generation_is_not_sent`.
- OPS001: `notification_attempts_total{outcome}`는 첫 durable attempt completion만 센다. `notification_dispatch_lag_seconds`는 가장 최근 처리된 due 시각의 지연을 보인다. 재발행은 별도 sent 횟수로 잡지 않는다. 프로세스 내 Prometheus 카운터는 재시작/DB commit 직후 crash에 대해 exactly-once를 보장하지 않으며, MySQL attempt ledger가 감사 원본이다. 식별자/목적지 label은 없다.

## 검사 결과

- `python -m pip install -e .` — 성공.
- 로컬 `python -m unittest discover -s tests` — 59 tests 중 49 통과, MySQL/NATS 통합 10개는 로컬 서비스 부재로 skip.
- GitHub Actions [run 40834363398 / job 123315569961](https://github.com/GGingGGang/svc-notify/actions/runs/40834363398/job/123315569961) — CI 로그에서 `Ran 59 tests` 및 `OK` 확인. MySQL 8.4 transaction/concurrency/deletion 통합 및 NATS JetStream publish-failure/redelivery 통합 경로를 포함한다.
- `python -m compileall -q app tests` 및 `git diff --check` — 성공.
- 실제 Telegram provider 또는 실제 수신자에게 전송하지 않았다. provider 경계 테스트는 mock만 사용한다.

## 구현 상태 및 운영 선행 조건

- svc-notify 코드의 현재 요구 기능 및 테스트 구현은 완료했다. Telegram provider는 이 환경에 운영 자격증명이 없어 disabled 상태이며 실제 수신자 전송은 검증하지 않았다. 구성 여부는 `/capabilities`와 `/readyz`에 반영된다.

- 운영은 `MYSQL_HOST/USER/PASSWORD/DATABASE`, TLS 검증, 32-byte URL-safe base64 `NOTIFY_ENCRYPTION_KEY`, `NATS_URL`, `INTERNAL_SERVICE_TOKEN`, auth/core/batch 내부 URL, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`, `PUBLIC_APP_URL`, `CORS_ALLOWED_ORIGINS` 설정을 요구한다.
- `GET /internal/users/{user_id}/channels`는 core가 telegram/verified/consent 여부를 확인하는 내부 API다. core의 telegram 선택지/일정 생성 검증과 배포 내부 URL/token 일치는 core 및 운영 설정 선행이다.
- 외부 Telegram webhook ingress 설정 및 운영 비밀값 생성/배포는 svc-notify 코드 범위 밖이며 실제 설정 전 provider 발송을 하지 않는다.
- ACC-009~013 / ACN-001~009 계정 이메일 인증/복구 메일은 auth 담당 구현 및 운영 SMTP 설정 선행이다.

## 후속 계약 대조 (2026-10-29)

- Core validity 계약 확인: notify는 공유 Bearer로 user_id/revision/minutes_before/channel/remind_at을 전달하며, 유효 응답의 최신 title을 실제 메시지에 사용한다. Core는 메타데이터 revision 변경은 허용하되 reminder 시각/채널/offset 변경 및 비활성 계정을 거부한다.
- Batch validity 계약 확인: dispatch_id 경로와 attempt query를 사용한다. batch 서버가 현재 generation/attempt를 확인하며, notify도 응답의 사용자·일정·채널·offset과 `remind_at`을 이벤트와 비교한다. `remind_at` 불일치는 fail-closed 처리하도록 보강하고 회귀 테스트를 추가했다. 직전 batch 재검증으로 stale generation을 차단하고 metadata-only 최신 title은 core 응답에서 가져온다.
- 계정 삭제 계약 확인: 요청의 `event_id/request_id/user_id`와 완료 ACK의 `service=notify/status=completed`가 auth 계약과 일치한다. notify는 사용자 데이터와 encrypted targets를 transaction에서 지우고 안정적 SHA-256 tombstone을 남긴 뒤 ACK를 publish하고 입력 메시지를 ACK한다. DB commit 뒤 publish 실패 시 NATS redelivery의 중복 삭제 경로가 완료 ACK를 다시 publish한다.
- CI workflow 확인: MySQL/NATS는 workflow가 띄운 localhost 서비스이며, NATS 검증은 테스트 subject/stream만 사용한다. Telegram credentials를 설정하지 않고 provider adapter는 fake/mock 경로만 테스트하므로 수신자에게 실제 전송하지 않는다. 현재 Windows 환경에는 Docker가 없어 CI 통합 경로는 현지 실행하지 못했다.
- 검증: `python -m unittest tests.test_preflight_clients` 6 tests 통과; `python -m unittest discover -s tests` 51 tests 중 41 통과, MySQL/NATS 통합 10 skip; compileall 및 git diff --check 통과.

## 서비스 수명주기 후속 수정 (2026-10-29)

- MySQL 초기 schema migration이 일시 실패해도 shutdown event까지 재시도하는 setup thread를 추가했다. 설정된 Store는 유지되며 NATS worker는 schema readiness가 올라올 때까지 연결을 시도하지 않고 기다린다.
- NATS worker는 두 durable subscription 생성 뒤에만 events readiness를 표시한다. 연결/구독/consumer 예외 시 TaskGroup이 sibling consumer를 취소하고, finally에서 readiness를 내린 뒤 연결을 닫고 재시도한다. shutdown 중 재시도 대기는 종료 event로 즉시 깨운다.
- `tests.test_nats_lifecycle`: schema retry 성공·shutdown, NATS 연결 재시도·ready 상태 해제, 두 번째 subscription 실패 시 연결 정리를 검증한다.
- 검증: lifecycle 테스트 4개 통과; 전체 55개 중 45개 통과, MySQL/NATS 통합 10개는 로컬 서비스 미구동으로 skip; compileall 및 diff check 통과.

## NTF-008 이력 통합 (2026-10-29)

- `GET /notifications`는 최대 30일·100행 범위에서 batch 사용자 전용 reminder ledger와 notify provider/test 이력을 `dispatch_id`로 합친다. Batch의 scheduling/pending 및 재시도 소진 상태와 notify의 provider 완료 상태를 보존하며 예약시각 기준 최신순으로 반환한다.
- Batch internal history 계약은 `GET /internal/users/{userId}/reminders?from&to&limit` + shared bearer, user-scoped query, `{reminders:[...]}` 및 destination/title/raw-error 비노출이다. 이력 조회 실패 또는 잘못된 batch 응답은 `503 history_incomplete`로 반환해 partial/empty 결과로 가장하지 않는다.
- `tests.test_preflight_clients`는 bearer·bounded query·batch outage를, `tests.test_service`는 30일 default, incomplete failure, dispatch dedupe 및 exhausted retry merge를 검증한다.
- 검증: 전체 59개 중 49개 통과, MySQL/NATS 통합 10개는 로컬 서비스 부재로 skip; compileall 및 diff check 통과.

## CI 회귀 수정 (2026-10-29)

- legacy `notify_deleted_users` tombstone을 감지하면 `notify_user_state.deleted_at` 마이그레이션을 시도한 쓰기 거부와 별도 commit한다. 이후 호출자가 transaction을 rollback하더라도 삭제 tombstone 변환은 보존되고 계정 데이터 재생성은 차단된다.
- NATS JetStream 통합 테스트 retention enum을 설치된 nats-py API의 `RetentionPolicy.WORK_QUEUE`로 수정했다. 테스트를 건너뛰지 않고 local CI service에 대해 실제 실행하도록 유지한다.
- 검증: 로컬에서는 59개 중 49개 통과, MySQL/NATS 통합 10개는 서비스 부재로 skip했다. 이후 위 CI 실행에서 통합 테스트를 포함한 59개 전체가 통과했다. compileall 및 diff check도 통과했다.

## NTF-008 일정별 이력 조회 (2026-12-17)

- 인증된 `GET /notifications`에 선택적 `schedule_id` 필터를 추가했다. 하이픈이 있는 UUID 하나만 받고 대소문자를 소문자로 통일한다. 빈 값·중복·형식 오류는 400이다. 기존 기간·행 제한과 발송 건별 병합 규칙, 필터 생략 시 응답은 유지한다.
- notify는 사용자·일정·테스트 제외 조건을 SQL LIMIT 전에 적용한다. batch에도 같은 필터를 전달하며, 응답 최상위와 각 행의 일정 ID를 검증한다. 이전 batch가 필터를 무시하거나 잘못된 행을 보내면 `503 history_incomplete`로 처리한다. 필터를 적용한 공개 응답에도 최상위와 각 행에 일정 ID를 포함한다. 배포 순서는 batch → notify → web이다.
- Windows에서 IANA 시간대 DB 부재로 방해 금지 및 메시지 시간 표시 테스트 3건이 실패했다. `zoneinfo`의 대체 데이터인 `tzdata`를 의존성에 추가해 재검증했다.
- 같은 시각의 알림은 두 서비스에서 모두 발송 ID 내림차순으로 정렬한다. 두 이력을 병합한 후에도 같은 기준으로 건수 제한을 적용한다.
- Windows Python 3.13 격리 의존성 경로에서 `py -3.13 -B -m unittest discover -s tests` 66개 중 55개 통과, MySQL·NATS 통합 11개 생략. 실제 MySQL의 사용자·일정 격리 및 LIMIT 순서는 CI 통합 테스트에 추가했으며 로컬에서는 SQL 바인딩을 검증했다. `git diff --check` 통과. 운영 설정과 준비 상태 판정은 변경하지 않았다.

## 예정 알림과 방해 금지 미리보기 (2026-12-18)

- 인증된 `GET /notifications?view=upcoming`은 서버 UTC 기준 현재 시각(밀리초)부터 최대 30일간의 예정 알림을 최대 100건 조회한다. 기간 끝은 제외하며 예정 시각과 발송 ID 오름차순이다. 선택적 일정 필터를 지원한다. 이력 조회의 미래 시각 제한은 유지한다.
- batch 응답에서 조회 유형·사용자·일정·건수·순서·중복·상태·시각을 확인한다. 이전 batch나 계약 오류 시 503을 반환한다. 사용자 ID, 목적지, 원문은 공개 응답에서 제외한다.
- 현재 계정 시간대로 각 예정 시각을 변환해 방해 금지 시작 포함, 종료 제외 기준으로 판정한다. MySQL TIME이 timedelta로 반환되어 오전 시간과 시작 경계가 어긋나던 문제를 저장소에서 HH:MM으로 통일해 수정했다. 조회 중 발송이나 저장이 없고 결과는 발송을 보장하지 않는다.
- Windows Python 3.13 격리 의존성 경로에서 `py -3.13 -B -m unittest discover -s tests` 76개 중 64개 통과, MySQL·NATS 통합 12개 생략. 실제 MySQL에서 자정과 한 자리 오전 시각의 저장·조회·해제 및 사용자 격리도 통합 테스트에 추가했다. PyMySQL TIME 변환기의 07:00:00 입력이 07:00으로 표시되는 것도 확인했다. `git diff --check` 통과. 운영 설정과 발송 활성화 조건은 유지했다.

## 예정 알림의 발송 가능성 표시 (2026-12-18)

- 미리보기는 `telegram`과 기존 `push`·`email`을 허용한다. 각 행의 `delivery_hint`는 채널 미지원·비활성, 연결 미확인, 동의 없음, 방해 금지, 현재 설정상 가능 순으로 판정한다. `quiet_hours_match`는 별도로 유지한다.
- Telegram을 사용할 수 있고 해당 행이 있을 때만 사용자의 검증된 연결과 동의를 SQL 한 번으로 확인한다. 목적지를 읽거나 복호화하지 않는다. 실제 전송 조건 및 운영 설정은 변경하지 않았다.
- Windows Python 3.13 격리 환경에서 `py -3.13 -B -m unittest discover -s tests` 79개 중 66개 통과, MySQL·NATS 통합 13개 생략. UTC 경계와 사용자별 조회 횟수, 비활성·혼합 채널 결과를 검증했다. MySQL 검증·동의·철회·연결 해제와 다른 사용자 격리 테스트를 CI용으로 추가했다. `git diff --check` 통과.

## 예정 알림 이어보기 (2026-12-18)

- 전체·일정별 미리보기에서 다음 페이지가 있으면 `next_cursor`를 제공하고 마지막 페이지에는 null을 반환한다. 최초 조회 범위를 유지하며 요청 시각 전에 지난 알림은 제외한다. 재조회 시 상태와 설정이 바뀔 수 있다.
- 커서는 최초 조회 후 15분간 유효하다. 사용자·필터·일수·한도·시작 시각·마지막 예정 시각과 발송 ID를 용도별 HMAC-SHA256으로 검증한다. 사용자 ID와 내부 토큰은 직렬화하지 않는다. 잘못된 커서, 이력 조회와의 혼용, 만료는 400이다. 내부 토큰 미설정과 batch의 위치 확인 누락·오류는 503이다.
- Windows Python 3.13 격리 환경에서 `py -3.13 -B -m unittest discover -s tests` 85개 중 72개 통과, MySQL·NATS 통합 13개 생략. 동시각 101건, 범위 변경·위변조·만료, 시각 경과, 누락·불일치 응답 및 로컬 HTTP 모의 batch 연동을 검증했다. `git diff --check` 통과. 배포 순서는 batch → notify → web이다.

## 방해 금지 변경 영향 미리보기 (2026-12-18)

- 사용자 인증 후 `POST /preferences/notifications/preview`에서 저장된 설정과 입력값을 비교한다. PUT과 동일한 검증을 사용하며 두 경로 모두 중복 필드와 비표준 시각을 거절한다. 활성 계정 시간대에 따라 앞으로 30일간 Telegram 예약의 총건수, 기존·변경 후 해당 건수, 새로 해당하거나 해제되는 건수를 제공한다.
- batch가 반환한 사용자·범위·그룹 순서·양의 정수·합계 안전 범위와 5,000그룹·512 KiB 한도를 확인한다. batch 422는 422로, 불완전한 결과는 503으로 응답한다. 채널 조회나 설정·이력 변경, 실제 발송은 없다.
- Windows Python 3.13 격리 환경에서 `py -3.13 -B -m unittest discover -s tests` 93개 중 80개 통과, MySQL·NATS 통합 13개 생략. DST 반복 시각·자정·경계·비활성 설정·동시각 건수·한도와 로컬 HTTP 모의 batch 연동을 검증했다. `git diff --check` 통과.

## 최근 알림 기록 이어보기 (2026-12-18)

- `GET /notifications?view=recent`에서 전체 및 일정별 기록을 조회한다. 활성 계정과 시간대를 확인하고 최초 조회 기간을 UTC 밀리초 단위로 유지한다. 각 페이지에서 실제 30일 보존 하한을 두 서비스에 적용하며, 서명 커서는 조회 유형·사용자·일정·기간·한도에 귀속되고 최초 조회 후 15분에 만료된다.
- MySQL은 사용자와 일정 조건을 적용한 뒤 한 건을 더 읽는다. batch와 같은 시각·발송 ID 내림차순으로 중복을 합치고 마지막으로 반환한 행 다음부터 이어간다. 소유자·일정·위치 확인, 정렬, 범위가 불일치하면 `503 history_incomplete`를 반환한다. 기존 이력 조회와 예정 알림 커서의 동작은 유지한다.
- Windows Python 3.13 격리 환경에서 `py -3.13 -B -m unittest discover -s tests` 102개 중 88개 통과, MySQL·NATS 통합 14개 생략. 같은 시각 280건의 세 페이지 병합, 보존 기한, 커서 혼용·변조·만료, 로컬 HTTP 모의 batch 연동을 확인했다. 실제 MySQL의 동일 시각 경계와 추가 한 건 조회는 CI 테스트에 추가했다. `git diff --check` 통과.

## MySQL 접속 설정 호환과 기동 진단 (2026-12-18)

- `MYSQL_HOST/USER/PASSWORD/DATABASE/PORT` 중 하나라도 명시하면 빈 값도 포함해 해당 계열만 선택한다. 없으면 `DB_HOST/USER/PASSWORD/NAME/PORT`를 지원한다. 포트 기본값은 3306이다. 공통 `MYSQL_TLS_MODE`와 `MYSQL_TLS_CA_FILE`은 계열을 선택하지 않는다. Kubernetes가 자동 생성하는 포트 URL은 해당 서비스의 호스트·포트와 정확히 일치하는 경우만 무시한다.
- 기본 스키마는 `notify`이며 공용 `DB_NAME`이 다른 스키마를 가리키면 기동을 거부한다. 전용 사용자 지정 스키마는 기존 `MYSQL_DATABASE` 방식으로 명시한다. TLS가 필요한 경우 세션 암호화 여부를 확인하고 DDL 전에 선택된 스키마를 검증한다.
- 누락된 키 이름, 암호화 키 형식, DB 인증·접속·권한·TLS·스키마 오류와 NATS 준비 단계를 값 없이 기록한다. 준비 상태는 기존대로 DB와 NATS를 모두 요구하며 Telegram 설정은 독립적이다.
- MySQL 8.4.13과 NATS JetStream 2.15.4로 통합 테스트 14개를 포함해 Python 3.13 테스트 115개가 통과했다. 별도의 로컬 기동 검증에서는 `DB_*`와 테스트 CA로 TLS 연결 후 `notify.*`에만 권한이 있는 계정으로 테이블을 만들었다. `REFERENCES`가 빠졌을 때 외래 키 생성 오류 1142를 재현했다.
- batch가 스트림을 준비한 후 `/readyz`가 200으로 전환되고 `delivery`가 `disabled`인 상태에서 최근 기록·예정 알림·방해 금지 비교를 확인했다. 운영 자격증명이나 외부 발송은 사용하지 않았다.
