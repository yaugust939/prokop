# Design: prokop-audit-0240

## Context

Аудит 0.22.0 (`a569231`) показал, что ядро функционально богато, но гарантии
эксплуатации отстают: запись в почту/календарь может затронуть чужие данные,
cron теряет реестр и смешивает выполнение с доставкой, CI не ставит extra
`docs` и потому красный, журнал задач падает на POSIX-ошибке, Windows без
`tzdata` не находит зону. Волна 0.24.0 адресно закрывает эти P1/P2.

## Goals / Non-Goals

**Goals**

1. Fail-closed запись: `mail move` не удаляет чужие письма; `calendar update`
   не теряет поля; cron не перезаписывает реестр при ошибке чтения и не
   теряет native prompt-задания молча.
2. Видимая диагностика: `store_error`, `delivery_errors`, `delivery_pending`,
   `interrupted`, `warnings`, warning для неизвестной зоны.
3. Зелёная сборка: CI ставит `src[dev,docs]`, Docker делит test/runtime,
   hygiene не ловит тестовые фикстуры, `tzdata` в зависимостях.
4. Тесты без сети и OpenSpec change `prokop-audit-0240`.

**Non-Goals**

- Exactly-once для внешних скриптов, автоочистка outbox/лимит попыток,
  миграция legacy-заданий.
- Новые стратегии доставки, OAuth IMAP, живые интеграционные тесты.

## Decisions

### D1. Mail move: MOVE / UIDPLUS или отказ

`parse_capabilities()` парсит ответ `capability()` (bytes/str/list/None/ошибки).
В `move()` сначала проверяются capability: `MOVE` → `conn.uid("MOVE", uid,
quote_folder(target))`; иначе `UIDPLUS` → `UID COPY` + `UID STORE +FLAGS
(\Deleted)` + `conn.uid("EXPUNGE", uid)`; иначе `MailUsageError` до `SELECT`.
Папочный `conn.expunge()` удалён из кода. Частичные ошибки после COPY/STORE
поднимают `MailRuntimeError`, не вызывая папочный expunge. `_is_missing_folder_response`
классифицирует только явные признаки отсутствия папки, чтобы `Mailbox is busy`
/ `Unknown error` не становились «папка не найдена» и не маскировали
`MailRuntimeError`.

### D2. Calendar: патч исходного ICS и REPORT по UID

`ics.update_event_ics(raw_ics, *, uid, fields, recurrence_id=None)` работает со
строками исходного VCALENDAR (учитывает склейки RFC 5545 и BOM), находит
VEVENT по UID и (если задан) нормализованному RECURRENCE-ID (date-only
`YYYY-MM-DD` и date-time), меняет только ключи из белого списка
(`summary`, `description`, `location`, `url`, `status`, `rrule`, `start`,
`end`, `all_day`, `reminders`), остальные свойства/компоненты сохраняет
дословно; неизвестный ключ → `CalendarUsageError`. `fetch_events`/`find_event`
возвращают `raw_ics` и фактический `href`; `find_event` использует CalDAV
REPORT `calendar-query` с `<c:prop-filter name="UID">` и XML-экранированием,
origin-check абсолютных href сохранён. `update_event` патчит `raw_ics` или
делает GET по href; «событие/экземпляр не найден» и ошибка разбора различаются;
PUT идёт с `If-Match`, 412 обрабатывается.

### D3. Cron: store fail-closed, состояния запуска, outbox

`JobStore.load()`: нет файла → `[]`; не-файл/недоступность/битый JSON/форма →
`JobStoreError` (только класс ошибки). `save()` пишет временный файл, делает
бэкап валидного `jobs.json` в `jobs.json.bak` и `os.replace`; `upsert`/`remove`
не сохраняют при ошибке чтения. `Job` получает обратно совместимые поля
`run_id`, `run_state` (`idle`/`running`/`done`/`failed`), `run_started_at`,
`run_error`. `Ticker.tick()`: под блокировкой claim due-заданий (run_id,
running, `_advance`, save) → выполнение/постановка ВНЕ блокировки →
финализация под блокировкой (перечитывает актуальный реестр по run_id, чтобы
не потерять параллельный `add`, пишет outbox-файл результата и статус) →
доставка ВНЕ блокировки с повтором из outbox. Записи `running` после падения
помечаются `interrupted`/`failed` без автоповтора. Ошибка доставки не отменяет
факт выполнения (`executed`), видна в `delivery_errors`/`delivery_pending`.
`LocalDelivery` идемпотентна по `run_id`. `validate_job`: prompt-only без
script разрешён только с целью `opencode…`; допустимые цели — `локально`/
`local` и `opencode…`; остальные отклоняются. Legacy prompt-only в тикере не
сдвигают `next_run`, попадают в `deferred_agent` и `warnings`.

### D4. Журнал задач и память

`TaskJournal.read()` ловит `OSError` (NotADirectoryError/PermissionError) и
возвращает `[]`, логируя только имя файла и класс ошибки. `_resolve_tz` в
`memory/recall.py` при неизвестной зоне логирует warning с именем зоны и
возвращает UTC; `tzdata>=2024.1` добавлен в базовые зависимости, чтобы
Windows и `python:slim` имели IANA-базу.

### D5. CI, Docker, hygiene

`tests.yml`: job `smoke` (ubuntu, 3.12, `pip install -e src`, импорт и
`prokop --help`) и job `test` (3.11–3.13, `pip install -e "src[dev,docs]"`,
pytest); `tests-full.yml` — `[dev,docs]` на 3 ОС; `specs` сохранён.
`hygiene` грепает только `src/prokop` и `src/prokop_access`. Dockerfile:
стадия `test` ставит `[dev,docs]` и прогоняет тесты; финальная `runtime`
ставит базовый пакет `pip install ./src`, не содержит dev/docs и удаляет
исходники; зависимость от `test` через маркер. `dev` включает `pypdf` для
PDF-тестов; `requirements.txt` дополнен `tzdata`.

## Risks / Trade-offs

- Cron остаётся at-least-once: падение между эффектом и фиксацией не
  откатывает внешний эффект, но запуск виден как `interrupted` и не
  повторяется молча.
- Outbox без TTL/лимита попыток и legacy prompt-only задания требуют
  отдельного прохода (0.25); это видимые, а не молчаливые состояния.
- `move` на серверах без MOVE/UIDPLUS теперь всегда отказ — осознанный
  fail-closed; живой CalDAV REPORT с UID-фильтром проверяется на стенде.
- Docker build локально не запускался (нет docker); проверка — на CI/стенде.

## Migration Plan

1. Выкатить 0.24.0; старые `jobs.json` читаются с `run_state="idle"`,
   API store сохраняет форму, но битый файл даёт `JobStoreError` вместо `[]`.
2. На LXC обновить код и перезапустить гейтвей; почта/календарь остаются
   read-only до отдельного решения владельца.
3. Откат: предыдущий тег `v0.23.0` / `git revert`.

## Open Questions

- Нужны ли TTL/лимит попыток outbox и команда миграции legacy prompt-заданий
  в 0.25.
- Нужна ли стратегия доставки в каналы/адреса или достаточно `локально`/
  `opencode` до появления платформенного воркера.
