## MODIFIED Requirements

### Requirement: Сервис календаря и подтверждение изменений

`CalendarService` SHALL при `enabled=false` давать `CalendarUsageError("календарь выключен (calendar.enabled: true)")` и принимать параметры `(config, creds_path, *, client=None, now_fn=None, creds_store=None)`. Методы: `calendars()` → `{calendars:[{id, name, color}], count}`; `events(calendar=None, date_from=None, date_to=None, query="", limit=None, full=False)` — даты `YYYY-MM-DD` (по умолчанию сегодня… сегодня+`default_days`, MSK), `from > to` → `CalendarUsageError`, лимит `min(limit or max_events, max_events)` с `truncated`; `full=false` без `description`, `full=true` — `description` до `max_description_chars` с `description_truncated`; при `calendar=None` ошибки отдельных календарей MUST собираться в `errors` (если упали все — ошибка), при явном календаре ошибка пробрасывается; `event_get(uid)` → `{event:{...}}` или `CalendarUsageError("событие не найдено: uid=<uid>")`; `today()`; `week(days=None)` (1..60, default_days, от сегодня до сегодня+days). `create(...)` MUST проверять `allow_write` (`CalendarUsageError("календарь: запись выключена (calendar.allow_write: true)")`), `summary` 1..500, `description` ≤20000, `location` ≤500, `url` ≤1000, `reminders` ≤5 целых 0..43200, опциональный `uid`. `update(uid, **fields)` MUST требовать `allow_write` и хотя бы одно поле, сохранять недостающие поля из текущего события в ответе и при смене `all_day` применять правила дат (all-day — даты без времени, end по умолчанию +1 день; timed — end по умолчанию +1 час). `update` MUST передавать клиенту только явно запрошенные поля (для дат — пересчитанные `start`/`end` и `all_day` при его наличии); при отсутствии `reminders` среди аргументов `VALARM` события MUST сохраняться дословно, включая нестандартные `ACTION`, `REPEAT`, `X-*` и параметры `TRIGGER`; явный `reminders` (включая пустой список) заменяет будильники простыми `DISPLAY`-напоминаниями. `delete(uid, confirm=False)` MUST требовать `allow_write` и `confirm=true`, иначе `CalendarUsageError("нужен confirm=true (удаление необратимо)")`.

#### Scenario: Календарь выключен
- **WHEN** `calendar.enabled: false`
- **THEN** создание сервиса или вызов инструмента даёт `CalendarUsageError("календарь выключен (calendar.enabled: true)")` без сети

#### Scenario: Период по умолчанию и лимит
- **WHEN** `events()` вызван без дат и лимита при `default_days=7`, `max_events=2` и найдено 5 событий
- **THEN** период — сегодня…сегодня+7 дней в MSK, возвращаются 2 события, `truncated=true`

#### Scenario: Полное описание и ошибки календарей
- **WHEN** `events(full=true)` при длинном описании и `events(calendar=None)` при сбое одного из календарей
- **THEN** описание обрезано до `max_description_chars` с `description_truncated=true`, а ошибка упавшего календаря попала в `errors`; при сбое всех календарей поднимается ошибка

#### Scenario: Запись и удаление
- **WHEN** `allow_write=false` вызваны `create`/`update`/`delete`; либо `delete(uid)` без `confirm=true` при `allow_write=true`
- **THEN** в первом случае `CalendarUsageError("календарь: запись выключена (calendar.allow_write: true)")`, во втором — `CalendarUsageError("нужен confirm=true (удаление необратимо)")`; при `confirm=true` событие удаляется и возвращается `{ok:true, deleted:true, uid, calendar}`

#### Scenario: Смена all_day при обновлении
- **WHEN** `update(uid, all_day=true, start="2026-12-17")` для timed-события без указания `end`
- **THEN** событие сохраняет прежние summary/описание/место, получает all-day даты с `end=2026-12-18` и сбрасывает время

#### Scenario: Правка заголовка сохраняет VALARM и прочие свойства
- **WHEN** `update(uid, summary="Новое")` получает событие с `VALARM` (`ACTION:EMAIL`, `REPEAT`, `X-CUSTOM-ALARM`), `ATTENDEE`, `EXDATE`, `CATEGORIES`, `X-CUSTOM`
- **THEN** в `fields` клиента присутствует только `summary`, а в ICS меняется только `SUMMARY`; `VALARM` и остальные свойства сохраняются дословно

#### Scenario: Правка времени сохраняет VALARM
- **WHEN** `update(uid, start="2026-12-17 12:00")` без `reminders`
- **THEN** пересчитываются `DTSTART`/`DTEND`, а `VALARM` и неизменённые свойства остаются прежними
