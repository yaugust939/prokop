# calendar (delta)

Волна 0.24.0 закрывает P1 аудита: обновление события сохраняет неизвестные
сериализатору поля, поиск идёт по фактическому href ресурса; старое
требование о CalDAV-клиенте обновляется вместе с этим.

## MODIFIED Requirements

### Requirement: CalDAV-клиент

`CalDavClient` SHALL принимать параметры `(config, creds, *,
http_client_factory=None, now_fn=time.time, sleep_fn=time.sleep,
retry_delays=(0.0, 1.0, 2.0))` и выполнять запросы через
`httpx.Client(timeout=config.timeout_s, follow_redirects=False)` (в тестах
`httpx.MockTransport`), с заголовками
`Authorization: OAuth <token>` и `User-Agent: prokop-calendar/0.22.0`; на
HTTP 401 MUST делать один refresh (`force=True`) и один повтор; логи —
только method/path/status. `discover_home()` SHALL использовать
сохранённый `home` или выполнять PROPFIND `/` depth 0
`current-user-principal` → PROPFIND principal depth 0 `calendar-home-set`
и сохранять `home`; абсолютный `http(s)://` href чужого origin (principal,
home, календарь, событие) MUST отклоняться
`CalendarRuntimeError("CalDAV вернул URL чужого origin")` до запроса/OAuth.
`calendars()` SHALL выполнять PROPFIND home depth 1
(`displayname`, `resourcetype`, `calendar-color`, `getctag`), принимать
207, отбирать только календари событий (resourcetype содержит `calendar`
или href содержит `/events-`), исключать `/inbox/` и `/outbox/`, и
возвращать `{id, name, color, href}`, где `id` — последний сегмент
href. `resolve_calendar(key)` MUST находить календарь по точному id,
точному имени (без регистра), подстроке, иначе давать
`CalendarUsageError("календарь не найден: …; есть: имя (id); …")`.
`fetch_events(cal, date_from, date_to, query="")` SHALL выполнять REPORT
`calendar-query` depth 1 (`getetag`, `calendar-data`, `comp-filter
VCALENDAR/VEVENT/time-range` в UTC `%Y%m%dT%H%M%SZ`), принимать 207/200,
разбирать multistatus (`href`, `etag`, `calendar-data`), обогащать
события полями `etag/calendar/calendar_id/href/raw_ics` и фильтровать
клиентски по пересечению периода (мастер RRULE не отбрасывается, если его
начало раньше периода) и подстроке `query` в summary+description+location.
`find_event(uid)` SHALL проверять uid по `^[A-Za-z0-9._@\-]{1,200}$`,
обходить календари, выполнять календарный `REPORT` `calendar-query` с
фильтром `UID` (XML-экранирование, `collation="i;octet"`), повторять по
`retry_delays`, брать из multistatus фактический `href`, `etag` и
`raw_ics` (URL из UID MUST NOT конструироваться), возвращать `None` при
ненахождении и `CalendarRuntimeError` при прочих статусах.
`create_event(cal, ...)` MUST
делать PUT `text/calendar; charset=utf-8` с `If-None-Match: *`, принимать
201/200/204, а 412 → `CalendarUsageError("событие с uid=<uid> уже
существует")`. `update_event(event, *, fields)` MUST патчить исходный
`raw_ics` (или получить его GET по href) через `update_event_ics`,
сохраняя `ATTENDEE`/`EXDATE`/`RECURRENCE-ID`/`CATEGORIES`/`X-*`/VALARM и
другие VEVENT, менять только поля белого списка (неизвестные ключи →
`CalendarUsageError`) и делать PUT href с
`If-Match: <etag>` (если есть), принимать 200/204, а 412 →
`CalendarRuntimeError("событие изменено другим клиентом (HTTP 412);
повторите чтение")`. `delete_event(event)` MUST делать DELETE href (с
`If-Match` если есть), принимать 200/204/404. Ошибки XML MUST давать
`CalendarRuntimeError("некорректный ответ CalDAV (XML)")`.

#### Scenario: Список календарей

- **WHEN** PROPFIND home вернул календарь событий `/calends/1/events-abc/`, календарь задач и `/inbox/`
- **THEN** `calendars()` возвращает только календарь событий с `id="events-abc"`, `name`, `color`, `href`, а `resolve_calendar("abc")` находит его по подстроке

#### Scenario: События за период

- **WHEN** REPORT вернул два VEVENT: один внутри периода, второй dated-мастер RRULE с началом раньше периода, и передан `query`
- **THEN** возвращаются оба подходящих события с `etag/calendar/calendar_id/href/raw_ics`, отфильтрованные по подстроке

#### Scenario: Создание, конфликт и обновление

- **WHEN** `create_event` получил 201, повторный `create_event` — 412, а `update_event` с `If-Match` — 412
- **THEN** первый успешен, повтор даёт `CalendarUsageError` о существующем uid, обновление даёт `CalendarRuntimeError` о 412-конфликте

#### Scenario: Повтор после создания и 401

- **WHEN** `find_event` не находит событие с первого REPORT, затем получает 207; либо API вернул 401
- **THEN** `find_event` повторяет REPORT по `retry_delays` и находит событие с фактическим href; при 401 выполняется один refresh токена и один повтор запроса

#### Scenario: Битый XML

- **WHEN** сервер вернул невалидный XML в ответе PROPFIND/REPORT
- **THEN** поднимается `CalendarRuntimeError("некорректный ответ CalDAV (XML)")`

## ADDED Requirements

### Requirement: Сохранение полей события при обновлении

`update_event` SHALL изменять исходный `VCALENDAR` (из `raw_ics` события или полученный GET по `href`), а не пересобирать его с нуля. Функция `update_event_ics(raw_ics, *, uid, fields, recurrence_id=None)` MUST менять только запрошенные свойства из белого списка (`summary`, `description`, `location`, `url`, `status`, `rrule`, `start`, `end`, `all_day`, `reminders`) у VEVENT с совпадающими UID и (если задан) `RECURRENCE-ID`; остальные свойства и компоненты (`ATTENDEE`, `EXDATE`, `RECURRENCE-ID`, `CATEGORIES`, `X-*`, `VTIMEZONE`, VALARM, другие VEVENT) MUST сохраняться дословно. Date-only и timed `RECURRENCE-ID` MUST нормализоваться единообразно (включая `VALUE=DATE` и `YYYY-MM-DD`), UTF-8 BOM MUST игнорироваться. Неподдерживаемый ключ `fields` MUST давать `CalendarUsageError` до сетевых запросов; отсутствующий UID/экземпляр — понятную `CalendarRuntimeError` без лишнего GET; реальная ошибка разбора `raw_ics` может приводить к GET-fallback. PUT MUST идти с `If-Match` при наличии etag; HTTP 412 MUST давать ошибку «изменено другим клиентом».

#### Scenario: Обновление summary сохраняет остальные поля
- **WHEN** `update_event` обновляет `summary` события, содержащего `ATTENDEE`, `EXDATE`, `CATEGORIES`, `X-CUSTOM`, `VALARM` и второй VEVENT
- **THEN** меняется только `SUMMARY` выбранного VEVENT, остальные свойства, компоненты и второй VEVENT сохраняются

#### Scenario: Date-only override
- **WHEN** в ICS есть мастер и override с `RECURRENCE-ID;VALUE=DATE:20261210`, а `recurrence_id="2026-12-10"`
- **THEN** обновляется именно override, мастер и прочие поля не затрагиваются; для несуществующего экземпляра — ошибка без изменения мастера

#### Scenario: Неподдерживаемое поле и нет события
- **WHEN** в `fields` передан ключ вне белого списка или в `raw_ics` нет события с указанным UID/экземпляром
- **THEN** поднимается `CalendarUsageError` без сетевых запросов либо `CalendarRuntimeError` «не найден в ICS» без лишнего GET

### Requirement: Поиск события по фактическому href

`find_event(uid)` SHALL искать событие через CalDAV `REPORT` `calendar-query` с фильтром `UID` (XML-экранирование, `collation="i;octet"`) в каждом календаре и брать из multistatus фактический `href`, `etag`, `calendar-data`/`raw_ics`; конструировать URL из UID MUST NOT. Абсолютные `href` чужого origin MUST отклоняться `CalendarRuntimeError` без запросов на чужой хост; `fetch_events`/`find_event` SHALL сохранять `raw_ics` и фактический `href` в событии (в публичный вывод сервиса `raw_ics` не попадает).

#### Scenario: Ресурс хранится не по UID.ics
- **WHEN** сервер вернул в REPORT ресурс `/calends/1/events-abc/server-id@yandex.ics` для искомого UID
- **THEN** `find_event` возвращает событие с этим фактическим `href`, `etag` и `raw_ics`; последующие update/delete работают по нему

#### Scenario: Чужой абсолютный href в REPORT
- **WHEN** REPORT вернул абсолютный `href` чужого origin
- **THEN** поднимается `CalendarRuntimeError`, запросов на чужой хост нет
