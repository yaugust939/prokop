# Change: prokop-audit-0240

## Why

Независимый аудит Prokop 0.22.0 (срез `a569231`) подтвердил семь P1 и два P2:
опасный `mail move` (папочный `EXPUNGE` удаляет чужие письма), потеря полей
события при `calendar update` и предположение о href из UID, перезапись
реестра cron пустым списком при ошибке чтения, смешение выполнения и доставки
cron без состояния запуска/outbox, тихая потеря native prompt-заданий,
красный CI/Docker из-за отсутствия extra `docs`, падение чтения журнала задач
на `NotADirectoryError`, отсутствие `tzdata`/диагностики неизвестной зоны и
ложный сигнал hygiene. Волна 0.24.0 закрывает эти пункты до пилота с записью.

## What Changes

- **Почта (`mail/imap.py`).** Безопасный `move`: `UID MOVE` (RFC 6851) при
  поддержке сервера, иначе `UID COPY` + `UID STORE +FLAGS (\Deleted)` +
  `UID EXPUNGE <uid>` (RFC 4315, UIDPLUS); без `MOVE`/`UIDPLUS` — явный отказ
  без мутаций; папочный `EXPUNGE` не вызывается никогда; частичные отказы не
  трогают чужие `\Deleted`-письма; классификация «папка не найдена» сужена.
- **Календарь (`calendar/ical`).** `update_event` патчит исходный `raw_ics`
  (или получает его GET по href), сохраняя `ATTENDEE`, `EXDATE`,
  `RECURRENCE-ID` (включая date-only override), `CATEGORIES`, `X-*`,
  `VTIMEZONE`, VALARM и другие VEVENT; неподдерживаемые поля отклоняются
  явно; `find_event` ищет через CalDAV REPORT с фильтром UID и берёт
  фактический href/etag/raw_ics; BOM и ошибки «не найден» обрабатываются
  раздельно; origin-check сохранён.
- **Планировщик (`cron/`).** `JobStoreError`: отсутствие файла — пустой
  список, повреждение/недоступность — ошибка без перезаписи; `tick()` не
  сохраняет при ошибке чтения; бэкап `jobs.json.bak`; состояния запуска
  `run_id`/`run_state`/`run_started_at`/`run_error`, claim до эффекта,
  выполнение и доставка вне блокировки, outbox `<home>/cron/outbox/<job>/<run>.json`
  с идемпотентным повтором и диагностикой `store_error`/`delivery_errors`/
  `delivery_pending`/`interrupted`/`warnings`; `validate_job` отклоняет
  prompt-only без скрипта при цели не `opencode…` и неподдерживаемые цели
  (`local`/`локально` и `opencode…` разрешены); legacy prompt-only остаются в
  очереди без сдвига `next_run`. CLI `cron add --target` и расширенный
  `cron tick`.
- **Задачи (`tasks/journal.py`).** `TaskJournal.read()` ловит `OSError` и
  возвращает `[]` с warning без секретов.
- **Память/зависимости (`memory/recall.py`, `pyproject.toml`).** `tzdata>=2024.1`
  в базовых зависимостях; неизвестный часовой пояс логирует warning и даёт
  UTC (без молчаливого переключения).
- **CI/сборка.** `tests.yml`: job `smoke` на базовом пакете и `test` с
  `src[dev,docs]`; `tests-full.yml` — `[dev,docs]`; `hygiene` сканирует только
  production-код; Dockerfile multi-stage (`test` с `[dev,docs]` + pytest,
  `runtime` без dev/docs и тестов); в `dev` добавлен `pypdf`; `requirements.txt`
  синхронизирован.
- **OpenSpec change `prokop-audit-0240`.** Delta: `mail`, `calendar`,
  `cron` (включая MODIFIED требований тикера и доставки), `tasks`, `memory`,
  `cli`.

## Capabilities

### New Capabilities

- (нет новых capability)

### Modified Capabilities

- `mail`: MODIFIED «IMAP-клиент без `\Seen`» (move через `MOVE`/`UIDPLUS`,
  запрет папочного `EXPUNGE`, запрет `\` в значениях) + ADDED «Безопасный
  перенос письма (MOVE/UIDPLUS)».
- `calendar`: MODIFIED «CalDAV-клиент» (origin-check, REPORT UID и
  фактический href, патч `raw_ics`) + ADDED требования о сохранении полей и
  поиске по фактическому href.
- `cron`: сохранность реестра, состояние запуска/outbox, валидация заданий,
  уточнение сериализации тика и доставки.
- `tasks`: устойчивое чтение журнала при ошибке ФС.
- `memory`: диагностика неизвестного часового пояса.
- `cli`: `cron add --target` и поля `cron tick`.

## Impact

- Код: `src/prokop/mail/imap.py`, `src/prokop/calendar/{caldav,ics}.py`,
  `src/prokop/cron/{store,ticker,model,delivery,__init__}.py`,
  `src/prokop/cli/{commands,main}.py`, `src/prokop/tasks/journal.py`,
  `src/prokop/memory/recall.py`, `src/pyproject.toml`, `src/requirements.txt`,
  `.github/workflows/{tests,tests-full}.yml`, `Dockerfile`.
- Тесты: `test_mail_imap.py`, `test_mail_service.py`,
  `test_calendar_{caldav,ics,service,tools}.py`, `test_cron.py`,
  `test_orchestrator_cron.py`, `test_cli.py`, `test_tasks_store.py`,
  `test_memory_recall.py` (новые сценарии сохранности и отказов).
- Зависимости: добавлен переносимый `tzdata>=2024.1`; опциональные
  `reportlab`/`python-docx` остаются extra `docs`, `pypdf` — в `dev`.

## Non-Goals

- Строго однократное выполнение внешних скриптов (остаётся at-least-once с
  видимым `interrupted` при падении между claim и фиксацией).
- Автоочистка/лимит попыток outbox, backoff недоставленных записей,
  команда миграции legacy prompt-only заданий (бэклог 0.25).
- OAuth/XOAUTH2 для IMAP, IDLE/push, новые стратегии доставки cron,
  развёртывание RRULE-серий.
- Живые интеграционные тесты IMAP/CalDAV (только mock); проверка Docker
  сборки — на CI/стенде.
