# calendar (delta)

Волна 0.24.0 закрывает P1 аудита: обновление события сохраняет неизвестные
сериализатору поля, поиск идёт по фактическому href ресурса.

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
