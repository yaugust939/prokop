# Design: prokop-mail-calendar

## Context

PROKOP 0.21.0 умеет веб, документы, OCR, чат и субагентов, но не имеет
доступа к почте и календарю. Почта нужна агенту для чтения писем и
отправки ответов с вложениями; календарь Яндекса — для просмотра встреч и
(по явному разрешению) создания, правки и удаления событий. Оба контура
должны быть opt-in, не тянуть новых зависимостей, не хранить секреты в
конфиге и не ставить `\Seen` при простом чтении.

## Goals / Non-Goals

**Goals**

1. Строгие секции `mail` и `calendar` с дефолтом `enabled=false`
   (поведение 0.21.0 сохраняется).
2. Пакет `prokop.mail`: IMAP/SMTP stdlib, чтение без `\Seen`, вложения
   только внутри workspace, `allow_write` для записи, лимиты, логи без
   секретов/тела/темы.
3. Пакет `prokop.calendar`: CalDAV/ICS на `httpx`, refresh токена с
   атомарной записью под `FileLock`, `allow_write` и `confirm=true` на
   удаление.
4. Инструменты `mail` (9) и `calendar` (8) с GigaChat-совместимыми
   схемами (без `"type": [...]`), JSON-ошибками `{"error": ...}` и
   блокирующей работой в `asyncio.to_thread`.
5. Тулсеты, CLI `prokop mail`/`prokop calendar`, чеки `doctor`, навыки и
   OpenSpec change `prokop-mail-calendar`; тесты без сети.

**Non-Goals**

- Другие почтовые и календарные провайдеры.
- Хранение секретов в `Config`; запись без `allow_write`; удаление события
  без `confirm=true`.
- Новые зависимости Python.
- Версия/доки/CHANGELOG (T08).

## Decisions

### D1. Секции `mail` и `calendar` — сырые словари в `Config`, строгий разбор в пакетах

`Config` получает поля `mail: dict[str, Any]` и `calendar: dict[str, Any]`
(отсутствие → `{}`, не-словарь → `ConfigError`), как `web`/`ocr`.
Строгий разбор — `mail_config_from_dict` и `calendar_config_from_dict`
(`frozen` dataclass): `None` → дефолты; неизвестный ключ (включая
`login`/`password`/`token`) → `ConfigError("<секция>.<ключ>: неизвестный
ключ")`; bool строго bool, int строго целое (bool/дробный float
отвергаются), float конечный; диапазоны; `credentials_path` — `null` или
непустая строка без NUL; URL — `urlsplit` (http/https, хост, без
userinfo); `provider` вне допустимых → `ConfigError`.

### D2. Креды вне конфига

`mail.json` совместим с `~/.config/opencode/secrets/mail.json`:
верхний уровень только `default` и непустой `accounts`; аккаунт —
`login` (с `@`), `password` и опциональные `from_name`,
`password_kind`, `imap_host`, `imap_port`, `smtp_host`, `smtp_port`,
`smtp_starttls`. Дефолты: `imap_host=mail.<домен>`, `imap_port=993`,
`smtp_host=imap_host`, `smtp_port=465`, `smtp_starttls=false`.
`yandex_calendar.json` хранит `refresh_token`, `client_id`, `client_secret`,
`access_token`, `expires_at` и сохраняет прочие ключи при перезаписи.
Путь: `credentials_path` (expanduser, относительный от профиля) → env
`MAIL_CREDS`/`YANDEX_CALENDAR_CREDS` → `<profile>/secrets/<файл>`.
Обновление кредов календаря — `mkstemp` в каталоге + `os.replace` под
`prokop.lockfile.FileLock` на `<creds>.lock`, chmod 600 best-effort.

### D3. Почта: чтение без `\Seen`, вложения в workspace, запись по флагу

`MailImap` работает через `imaplib.IMAP4_SSL` с инжектируемой фабрикой
(тесты — фейковый объект, без сети). Чтение списка/поиска/письма/заголовков
идёт с `SELECT readonly=True` и `BODY.PEEK[]`/`BODY.PEEK[HEADER.FIELDS
(...)]`, поэтому `\Seen` не ставится. Папки кодируются MUTF-7 и
заключаются в кавычки; `:`/кавычки/CR/LF/NUL запрещены. Поиск принимает
`FROM/TO/SUBJECT/TEXT "…"` (кавычки/CR/LF/NUL внутри запрещены),
`SINCE/BEFORE DD-Mon-YYYY` (ISO проверяется, английские месяцы —
константа), `UNSEEN`, `FLAGGED`. `send_via_smtp` использует
`SMTP_SSL` (или `SMTP`+STARTTLS при `smtp_starttls`), TLS-контекст
`ssl.create_default_context()` без отключения проверки. Ошибки сети/IMAP/
SMTP → `MailRuntimeError` с обобщённым текстом (без ответа сервера и
паролей); ошибки использования → `MailUsageError`.

`MailService` проверяет `enabled` и `allow_write`: при `allow_write=false`
`flag`/`move`/`send` возвращают `MailUsageError("почта: запись выключена
(mail.allow_write: true)")`. Вложения при сохранении пишутся только в
каталог внутри `workspace_root()` (без `..`/NUL/выхода, политика `write`
не `DENY`, имена `safe_attachment_name`, коллизии `_2`, без
перезаписи); при отправке — только существующие файлы внутри workspace
через `chat_file.resolve_file` (не секретные имена, политика `read` не
`DENY`), с лимитами `max_attachments`/`max_attachment_bytes`. Лимиты:
`limit=min(requested or default, ceiling)`, `max_chars=min(requested or
cfg.max_chars, cfg.max_chars)`. `reply_to_uid` читает заголовки readonly и
заполняет `In-Reply-To`/`References`. Логи — только
`mail: <action> account=%s folder=%s count=%d ms=%d` и предупреждения без
тела/темы/пароля/вложений; тексты ошибок проходят `mask_text` +
`make_scrubber(пароли)`.

### D4. Календарь: ICS и CalDAV

`ics.py` — stdlib: `MSK = UTC+3`, `parse_dt` (`YYYY-MM-DD`, `YYYY-MM-DD
HH:MM`, ISO с `T`/`Z`/смещением, naive → MSK), `fold_line` (≤75 октетов
UTF-8, продолжение `\r\n `), `escape_text`/`unescape_text`,
`build_event_ics` (CRLF, `VERSION:2.0`, `PRODID:-//PROKOP//yandex-calendar//RU`,
timed `DTSTART/DTEND:<UTC>Z`, all-day `VALUE=DATE` + end по умолчанию +1
день и `X-MICROSOFT-CDO-ALLDAYEVENT:1`, `RRULE` по шаблону, `VALARM` с
`TRIGGER:-PT{N}M`, `0 → PT0S`), `parse_ics_events` (складки, несколько
`VEVENT`, `NAME;PARAMS:VALUE`, `VALUE=DATE`, `Z`/TZID-карта регионов РФ,
неизвестный TZID → MSK, битый ICS не бросает исключение), `next_uid()` →
`<hex>@prokop.local`.

`CalDavClient` использует `httpx.Client(timeout=..., follow_redirects=False)`
(в тестах `MockTransport`), `Authorization: OAuth <token>`,
`User-Agent: prokop-calendar/0.22.0`; на 401 — один refresh (`force=True`)
и один повтор; PROPFIND/REPORT/PUT/DELETE с разбором XML через
`xml.etree.ElementTree`; `find_event` повторяет GET по `retry_delays`
(задержка Яндекса после создания); 412 на создании → `CalendarUsageError`
(«событие с uid=<uid> уже существует»), на обновлении →
`CalendarRuntimeError` (412-конфликт). Логи только method/path/status,
без токенов и описаний событий.

### D5. Сервис календаря и инструменты

`CalendarService` проверяет `enabled`, `allow_write` (create/update/delete)
и `confirm=true` на удаление; даты — `YYYY-MM-DD` в MSK, по умолчанию
сегодня…сегодня+`default_days`; `events` с `calendar=None` собирает
ошибки отдельных календарей в `errors` (если упали все — ошибка), лимит
`min(limit or max_events, max_events)` с `truncated`; `full=true` отдаёт
`description` до `max_description_chars` с `description_truncated`.

Инструменты обоих наборов имеют схемы `{"type":"object","properties":{…},
"required":[…]} ` без массивов в `type` (GigaChat-совместимость),
обработчики `async def handle_*` вызывают блокирующую работу через
`asyncio.to_thread`, любую ошибку превращают в JSON `{"error":
"<имя инструмента>: …"}`, исключения наружу не выходят; регистрация
идемпотентна на импорте; `configure_*_tools`/`reset_*_tools` подменяют
зависимости для тестов.

### D6. Тулсеты и авторитетные флаги

`TOOL_REGISTRARS` получает `("prokop.mail.tools","register_tools")` и
`("prokop.calendar.tools","register_tools")` перед `subagents`.
`DEFAULT_TOOLSETS` получает `mail` (9 имён) и `calendar` (8 имён) без
`includes`, в `DEFAULT_ENABLED` не входят. `build_toolbelt` строго
разбирает секции (ConfigError пробрасывается), после блока `web`, до
`subagents`: включённый флаг добавляет набор в конец `enabled` (если не в
`disabled`, не уже в `enabled`, нет `all`/`*`); выключенный — принудительно
в `disabled`, даже при `all`/`*` и явном `enabled: [mail]`. Хвост:
`web → ocr → mail → calendar → subagents` (`delegate` последний).

### D7. CLI и `doctor`

`cli/mail_cmd.py` и `cli/calendar_cmd.py` по образцу `docs_cmd.py`; в
`cli/main.py` точечные блоки парсера/диспетчера после блока `ocr`.
Фабрики `build_mail_service(ctx,cfg)`/`build_calendar_service(ctx,cfg)`
(тесты monkeypatch). Коды: `0` успех; `1` выключено/аргументы/ConfigError/
креды/неизвестный аккаунт/календарь/read-only/нет confirm/не найдено;
`2` сеть/IMAP/SMTP/CalDAV/HTTP. Ошибки — stderr (`ошибка: …` / `ошибка
конфигурации: …`), без секретов. `doctor`: `_mail_check`/`_calendar_check`
по образцу `_web_check`, без сети и значений секретов; выключено →
`(True, "выключен (mail.enabled: false)")` / `(True, "выключен
(calendar.enabled: false)")`.

### D8. Безопасность MAX-бота

`allow_all: true` + `allow_write: true` означает, что любой отправитель
может слать письма и создавать события. В GUIDE/CHANGELOG (T08) явно
отражается: либо `allow_write: false`, либо `allowed: ["7165150"]` /
`allowed_chats`. Секреты — только в файлах кредов/env; в логах, ошибках,
JSON и `doctor` пароли/токены отсутствуют (`mask_text` +
`make_scrubber`, caplog-тесты).

## Risks / Trade-offs

- Внешние сервисы (IMAP/SMTP/CalDAV) недоступны в тестах: контракт
  проверяется фейковыми фабриками и `httpx.MockTransport`; лайв-проверка —
  на интеграторе.
- Различия IMAP-серверов (MUTF-7, кодировки заголовков, формат FETCH):
  парсеры терпимые, ошибки сводятся к обобщённым `MailRuntimeError`.
- Поиск не-ASCII в IMAP зависит от сервера; ошибки кодировки превращаются
  в `MailRuntimeError`, а не в исключение цикла.
- MAX-бот с `allow_all: true` и `allow_write: true` опасен: отражено в
  документации и дефолтах (`allow_write: false`).

## Migration Plan

1. Выкатить 0.22.0 с выключенными секциями (`mail.enabled: false`,
   `calendar.enabled: false`) — поведение 0.21.0 не меняется.
2. Включить `mail.enabled: true`, положить `mail.json` в
   `<профиль>/secrets/`, проверить `prokop mail accounts` и
   `prokop mail list`; при необходимости включить `mail.allow_write`.
3. Включить `calendar.enabled: true`, положить `yandex_calendar.json`,
   проверить `prokop calendar list`; удаление — только с `--confirm`.
4. Откат: `enabled: false` или `git revert` ветки.

## Open Questions

- Нужен ли отдельный лимит на размер папки/поиска сверх `max_search_results`.
- Достаточно ли одного refresh-повтора при 401 в CalDAV или нужен
  повторный discovery home.
- Нужна ли команда `prokop mail move`/`attachments` в следующей версии
  (в 0.22.0 CLI их нет).
