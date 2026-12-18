# calendar Specification

## Purpose
TBD - created by archiving change prokop-mail-calendar. Update Purpose after archive.
## Requirements
### Requirement: Конфигурация календаря (секция `calendar`)

`Config` SHALL иметь поле `calendar: dict[str, Any]` (по умолчанию `{}`),
а `Config.from_dict` MUST сохранять секцию `calendar`: отсутствие даёт
`{}`, не-словарь MUST давать `ConfigError`. Функция
`calendar_config_from_dict(data)` SHALL строго разбирать секцию в frozen
dataclass `CalendarConfig`: `None` → дефолты, не-словарь → `ConfigError
("секция calendar должна быть словарём, ...")`, неизвестный ключ →
`ConfigError("calendar.<ключ>: неизвестный ключ")`. Поля и дефолты:
`enabled=false` (bool строго), `provider="yandex"` (`yandex` |
`yandex_calendar`, канонизируется в `yandex`, иное → `ConfigError`),
`credentials_path=null` (`null` или непустая строка без NUL),
`allow_write=false` (bool строго), `base_url="https://caldav.yandex.ru"`
(http/https, хост, без userinfo, хвостовой `/` снимается),
`token_url="https://oauth.yandex.ru/token"` (http/https, хост, без
userinfo), `timeout_s=20.0` (1..120), `default_days=7` (1..60),
`max_events=100` (1..500), `max_description_chars=4000` (200..20000).
Bool не принимается за int, дробный float отвергается; выход за диапазон
MUST давать `ConfigError` с префиксом `calendar.<key>:`. Функция
`calendar_creds_path(home, cfg, env)` SHALL выбирать путь:
`credentials_path` (`expanduser`, относительный — от `home`) → env
`YANDEX_CALENDAR_CREDS` → `<home>/secrets/yandex_calendar.json`.

#### Scenario: Секция отсутствует и провайдер

- **WHEN** секция `calendar` отсутствует или задан `provider: yandex_calendar`
- **THEN** дефолты с `enabled=false`, `provider="yandex"`, `base_url="https://caldav.yandex.ru"`; `provider: google` даёт `ConfigError`

#### Scenario: Неизвестный ключ и секреты

- **WHEN** в секции `calendar` задан неизвестный ключ, включая `refresh_token`, `client_secret`, `token`
- **THEN** разбор даёт `ConfigError` с текстом `calendar.<ключ>: неизвестный ключ`

#### Scenario: URL и диапазоны

- **WHEN** `base_url`/`token_url` содержит userinfo или не http/https, а `max_events`/`default_days`/`timeout_s` вне диапазона или неверного типа
- **THEN** `calendar_config_from_dict` даёт `ConfigError` с префиксом `calendar.<key>:`, хвостовой `/` допустимого `base_url` снимается

#### Scenario: Путь к файлу кредов

- **WHEN** заданы `credentials_path`, env `YANDEX_CALENDAR_CREDS` или ничего
- **THEN** `calendar_creds_path` возвращает путь от профиля, путь из env или `<home>/secrets/yandex_calendar.json`

### Requirement: Креды Яндекс.Календаря и обновление токена

Файл `yandex_calendar.json` SHALL читаться в `utf-8-sig` и обязан
содержать непустые строки `refresh_token`, `client_id`, `client_secret`,
строку `access_token` (может быть пустой) и целое `expires_at`
(unix-секунды, допустим `0`); опциональные и прочие ключи (включая `home`,
`redirect_uri`) MUST сохраняться при перезаписи. `CredentialsStore(path, *,
now_fn=time.time, lock_factory=FileLock)` SHALL предоставлять `load()`
(валидация формы, ошибки → `CalendarUsageError` без значений секретов),
`validate`, `token(force=False, *, http_client, config) -> str` и
`update_home(home)`, `scrubber()`. `token()` MUST возвращать текущий
`access_token`, если он непуст и `expires_at > now + 120`; иначе —
отправлять `POST token_url` формой `grant_type=refresh_token`,
`refresh_token`, `client_id`, `client_secret`, `timeout`; при HTTP 200
MUST требовать непустой `access_token`, сохранять прежний `refresh_token`
при отсутствии нового и ставить `expires_at=now + expires_in`; при
400/401 — `CalendarUsageError("Yandex OAuth: refresh_token отклонён, нужна
повторная авторизация")`; при прочих HTTP/сети — `CalendarRuntimeError
("Yandex OAuth refresh: HTTP <status>")` без тела и токенов. Запись
кредов MUST быть атомарной (`mkstemp` в каталоге + `os.replace`) под
`prokop.lockfile.FileLock` на `<creds>.lock`, chmod 600 best-effort на
POSIX, без оставшихся временных файлов. `scrubber()` MUST скрывать
`access_token`, `refresh_token`, `client_secret`. Токены MUST NOT
логироваться.

#### Scenario: Действующий access_token

- **WHEN** `access_token` непуст и `expires_at > now + 120`
- **THEN** `token()` возвращает его без HTTP-запроса

#### Scenario: Refresh и атомарная запись

- **WHEN** токен истёк и OAuth вернул 200 с `access_token` и `expires_in`
- **THEN** выполняется POST с формой `grant_type=refresh_token`, файл перезаписан атомарно под `FileLock` с сохранением `refresh_token` и прочих ключей, временных файлов не осталось

#### Scenario: Отказ refresh_token

- **WHEN** OAuth вернул 400 или 401
- **THEN** поднимается `CalendarUsageError("Yandex OAuth: refresh_token отклонён, нужна повторная авторизация")` без тела ответа и значений секретов

#### Scenario: Битые креды и секреты в редакции

- **WHEN** файл отсутствует, не JSON, без обязательного поля или с неверным типом `expires_at`, либо вызван `scrubber()(строка с токеном)`
- **THEN** `load()` даёт `CalendarUsageError` без значений, а `scrubber()` заменяет `access_token`, `refresh_token` и `client_secret` на `***`

### Requirement: ICS — разбор и сборка событий

Модуль `prokop.calendar.ics` (stdlib) SHALL предоставлять `MSK =
UTC+3`, `parse_dt(value, default_time="00:00")` (`YYYY-MM-DD`,
`YYYY-MM-DD HH:MM`, ISO с `T`/`Z`/смещением; naive → MSK; ошибка →
`CalendarUsageError`), `fmt_local(dt)`, `fold_line(line)` (строки не
длиннее 75 октетов UTF-8 с продолжением `\r\n `), `escape_text`/
`unescape_text` (`\\`, `\,`, `\;`, `\n`). `build_event_ics(*, uid,
summary, start, end=None, all_day=False, description="", location="",
url="", rrule="", reminders=(), status="") -> str` MUST выдавать CRLF,
`VERSION:2.0`, `PRODID:-//PROKOP//yandex-calendar//RU`, `CALSCALE:GREGORIAN`,
`VEVENT`: timed — `DTSTART/DTEND:<UTC>Z` (end по умолчанию +1 час),
all-day — `DTSTART;VALUE=DATE:YYYYMMDD`/`DTEND;VALUE=DATE:YYYYMMDD` (end по
умолчанию +1 день, исключающая дата) и `X-MICROSOFT-CDO-ALLDAYEVENT:1`,
`UID`, `DTSTAMP` (UTC now), `SUMMARY`, опциональные `DESCRIPTION`,
`LOCATION`, `URL`, `STATUS`, `RRULE` (шаблон `^[A-Z0-9=;,+\-]{1,200}$`,
иначе `CalendarUsageError`), `VALARM` на каждое напоминание в минутах:
`ACTION:DISPLAY`, `TRIGGER:-PT{N}M` (`0` → `PT0S`),
`DESCRIPTION:<summary>`. `parse_ics_events(text) -> list[dict]` SHALL
разворачивать складки, поддерживать несколько `VEVENT`, свойства
`NAME;PARAMS:VALUE`, `VALUE=DATE`, `Z`→UTC→MSK, карту TZID (Europe/Moscow
+3, Калининград +2, Самара +4, Екатеринбург +5, Омск +6, Красноярск +7,
Иркутск +8, Якутск +9, Владивосток +10, Магадан +11, Камчатка +12;
неизвестный TZID → MSK) и возвращать поля `{uid, summary, start, end,
all_day, location, description, status, url, rrule, reminders,
recurrence_id}`; напоминания из `VALARM`/`TRIGGER` — в минутах до начала
по убыванию; битый ICS MUST NOT бросать исключение. `next_uid()` SHALL
возвращать `<uuid4 hex>@prokop.local`.

#### Scenario: Timed-событие

- **WHEN** `build_event_ics` получает начало `2026-12-17 10:00` (MSK), summary «Встреча» и описание с запятой
- **THEN** ICS содержит `DTSTART:20261217T070000Z`, `DTEND:20261217T080000Z`, экранированную запятую и CRLF, а `parse_ics_events` возвращает событие в MSK с тем же временем

#### Scenario: Событие на весь день и напоминания

- **WHEN** `all_day=true`, дата `2026-12-17`, напоминания `(0, 15)`
- **THEN** ICS содержит `DTSTART;VALUE=DATE:20261217`, `DTEND;VALUE=DATE:20261218`, `X-MICROSOFT-CDO-ALLDAYEVENT:1`, `TRIGGER:PT0S` и `TRIGGER:-PT15M`, а разбор возвращает `all_day=true` и напоминания `[15, 0]`

#### Scenario: Несколько событий, TZID и складки

- **WHEN** ICS содержит два `VEVENT`, TZID `Asia/Vladivostok` и строку длиннее 75 октетов со складкой
- **THEN** разбор возвращает два события, время владивостокского переведено в MSK (+10 → +3), а складка развёрнута

#### Scenario: Битый ICS и неверная дата

- **WHEN** передан мусор вместо ICS или `parse_dt("2026-13-40")`
- **THEN** `parse_ics_events` возвращает пустой список без исключения, а `parse_dt` даёт `CalendarUsageError`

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

### Requirement: Инструменты набора `calendar`

Модуль `prokop.calendar.tools` SHALL иметь `TOOLSET="calendar"` и
регистрировать идемпотентно на импорте 8 инструментов: `cal_calendars`,
`cal_events`, `cal_event_get`, `cal_today`, `cal_week`, `cal_create`,
`cal_update`, `cal_delete`. Схемы MUST быть объектами
`{"type":"object","properties":{...},"required":[...]}` без массивов в
`type` (GigaChat-совместимость). Обработчики `async def handle_cal_*`
SHALL выполнять блокирующую работу через `asyncio.to_thread`, превращать
любую ошибку в JSON `{"error": "<имя инструмента>: …"}` без исключений
наружу и секретов, а неожиданную — в `{"error": "cal_<…>: внутренняя
ошибка (<Type>)"}`. Аргументы MUST проверяться по схемам: `query` ≤200,
`limit` 1..500, `reminders` — массив не более 5 целых 0..43200,
`cal_update` — хотя бы одно поле, `cal_delete` — `confirm` по умолчанию
`false`. Ответы: `cal_calendars` → `{calendars, count}`; `cal_events`,
`cal_today`, `cal_week` → `{date_from, date_to, events, count, truncated,
errors}`; `cal_event_get` → `{event:{...}}`; `cal_create`/`cal_update` →
`{ok:true, event:{...}}`; `cal_delete` → `{ok:true, deleted:true, uid,
calendar}`. Без `allow_write` `cal_create`/`cal_update`/`cal_delete`
MUST возвращать JSON-ошибку; `cal_delete` без `confirm=true` — также
ошибку. `configure_calendar_tools(config=None, creds_path=None,
service=None, client=None)` и `reset_calendar_tools()` SHALL подменять/
сбрасывать зависимости; `load_calendar_config()` MUST читать override,
иначе секцию `calendar` профиля. Логи MUST содержать только
action/count/ms, без токенов и описаний событий.

#### Scenario: Регистрация и схемы

- **WHEN** модуль `prokop.calendar.tools` импортирован или `register_tools()` вызван повторно
- **THEN** в реестре ровно 8 инструментов набора `calendar`, схемы без массивов в `type`, `required` соответствует контракту (`uid` у get/update/delete, `calendar`/`summary`/`start` у create, `uid`/`calendar` у delete)

#### Scenario: Успешные вызовы через fake-сервис

- **WHEN** через `configure_calendar_tools(service=fake)` вызваны все 8 инструментов
- **THEN** каждый возвращает валидный JSON своего контракта, а блокирующий вызов выполняется через `asyncio.to_thread`

#### Scenario: Ошибки и read-only

- **WHEN** сервис поднял `CalendarUsageError`/`CalendarRuntimeError`/неожиданное исключение, либо `cal_create`/`cal_update`/`cal_delete` вызваны при `allow_write=false`, либо `cal_delete` без `confirm=true`
- **THEN** возвращается валидный JSON `{"error": "..."}` с именем инструмента, без секретов и исключений наружу

#### Scenario: Токены и описания не в логах

- **WHEN** при `caplog` выполняются операции календаря с токеном и описанием события
- **THEN** в логах есть только action/count/ms, без токенов и текста описаний

### Requirement: Origin-check абсолютных href CalDAV

`CalDavClient` SHALL принимать абсолютный `http(s)://` URL из ответа сервера
(principal, home, календарь, событие, путь создания/обновления/удаления)
только если его origin (scheme, host, port; порт по умолчанию 80/443)
совпадает с origin `calendar.base_url`. При несовпадении или некорректном
URL MUST подниматься `CalendarRuntimeError` с текстом
«CalDAV вернул URL чужого origin» до создания HTTP-клиента, получения
OAuth-токена и отправки запроса/заголовка `Authorization`; в сеть не должно
уйти ни одного запроса на чужой хост. Относительные `href` MUST
склеиваться с `base_url` как раньше. `calendars()` MUST отклонять ответ
PROPFIND, в котором `href` календаря является абсолютным URL чужого
origin, тем же исключением.

#### Scenario: Чужой абсолютный href в запросе

- **WHEN** клиент получает путь `https://evil.example/calends/1/events.ics` (или `http://caldav.example/...`, другой порт, поддомен-обманка)
- **THEN** поднимается `CalendarRuntimeError` «чужого origin», MockTransport не получает ни одного запроса, токен не используется

#### Scenario: Чужой href в списке календарей

- **WHEN** PROPFIND календарей вернул `<d:href>https://evil.example/calends/1/events-bad/</d:href>` с типом календаря
- **THEN** `calendars()` поднимает `CalendarRuntimeError`, единственный запрос ушёл на хост `calendar.base_url`, запросов на чужой хост нет

#### Scenario: Свой origin разрешён

- **WHEN** абсолютный URL совпадает по scheme/host/port с `calendar.base_url`
- **THEN** запрос выполняется с `Authorization: OAuth <token>` как для относительного пути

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

