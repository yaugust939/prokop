# Change: prokop-mail-calendar

## Why

Агенту нужны почта и календарь как штатные opt-in контуры: прочитать
письма, найти сообщение, сохранить или отправить вложение, посмотреть
встречи и (по явному разрешению) создать или изменить событие. Сейчас для
этого нет ни инструментов, ни CLI: внешние интеграции либо требуют
сторонних зависимостей, либо не проходят по безопасности (пароли в
конфиге, запись без разрешения, `\Seen` от простого чтения).

Почта работает через stdlib `imaplib`/`smtplib`/`email`/`ssl`, календарь
Яндекса — через уже имеющийся `httpx` и CalDAV/ICS (`xml.etree`). Новых
зависимостей нет. По умолчанию оба контура выключены (`mail.enabled:
false`, `calendar.enabled: false`): поведение 0.21.0 сохраняется
байт-в-байт.

## What Changes

- **Новый пакет `prokop.mail`.** Строгая секция `mail` (`MailConfig`,
  `mail_config_from_dict`), креды `mail.json` (`Account`,
  `load_accounts_file`, `resolve_account`), работа с письмом (`message.py`:
  MUTF-7, RFC 2047, текст/HTML, вложения, безопасные имена, заголовки),
  IMAP-клиент `MailImap` (чтение без `\Seen`: `SELECT readonly` +
  `BODY.PEEK[]`, поиск, флаги, перемещение), SMTP-отправка `send_via_smtp`,
  сервис `MailService` (лимиты, `allow_write`, вложения только внутри
  workspace, редакция секретов в логах/ошибках) и инструменты набора `mail`
  (`mail_accounts`, `mail_folders`, `mail_list`, `mail_search`,
  `mail_read`, `mail_attachments`, `mail_flag`, `mail_move`, `mail_send`).
- **Новый пакет `prokop.calendar`.** Строгая секция `calendar`
  (`CalendarConfig`), креды `yandex_calendar.json` с атомарным обновлением
  токена (`refresh_token` grant, `FileLock`), ICS (`parse_dt`, `build_event_ics`,
  `parse_ics_events`, `fold_line`), CalDAV-клиент (`discover_home`,
  `calendars`, `fetch_events`, `find_event`, `create_event`, `update_event`,
  `delete_event`), сервис `CalendarService` (`allow_write`, `confirm=true`
  на удаление, лимиты) и инструменты набора `calendar` (`cal_calendars`,
  `cal_events`, `cal_event_get`, `cal_today`, `cal_week`, `cal_create`,
  `cal_update`, `cal_delete`).
- **`Config` (`config.py`).** Поля `mail: dict` и `calendar: dict`;
  `Config.from_dict` сохраняет секции (отсутствие → `{}`, не-словарь →
  `ConfigError`).
- **Тулсеты (`tools/toolsets.py`).** `TOOL_REGISTRARS` дополняется
  `prokop.mail.tools` и `prokop.calendar.tools` перед `subagents`;
  `DEFAULT_TOOLSETS` — наборы `mail` (9 имён) и `calendar` (8 имён) без
  `includes`, не в `DEFAULT_ENABLED`. `build_toolbelt` строго разбирает
  секции и применяет авторитетные флаги `mail.enabled`/`calendar.enabled`
  (выключен — принудительно в `disabled`, включая `all`/`*`); порядок хвоста:
  `web → ocr → mail → calendar → subagents`.
- **CLI (`cli/mail_cmd.py`, `cli/calendar_cmd.py`, `cli/main.py`,
  `cli/commands.py`).** Команды `prokop mail …` и `prokop calendar …` с
  `--json`, кодами 0/1/2; чеки `почта`/`календарь` в `doctor` без сети и
  без значений секретов.
- **Навыки.** `docs/skills/mail/SKILL.md` и
  `docs/skills/calendar/SKILL.md` (шаблон, «Когда вызывать», «Как
  вызывать», «Безопасность»).
- **OpenSpec change `prokop-mail-calendar`.** Capabilities `mail`,
  `calendar` (новые), дельты `tools`, `cli` — только `## ADDED
  Requirements`.

## Capabilities

### New Capabilities

- `mail`: конфигурация секции `mail`, креды `mail.json`, IMAP/SMTP-операции,
  чтение без `\Seen`, `allow_write`, вложения внутри workspace, лимиты,
  ошибки/логи и инструменты набора `mail`.
- `calendar`: конфигурация секции `calendar`, креды `yandex_calendar.json`
  и refresh токена, ICS, CalDAV, `allow_write`/`confirm`, лимиты и
  инструменты набора `calendar`.

### Modified Capabilities

- `tools`: тулсеты `mail`/`calendar`, авторитетные флаги, порядок тулбелта,
  дефолтный тулбелт прежний.
- `cli`: команды `prokop mail`/`prokop calendar`, коды 0/1/2, `--json`,
  чеки `doctor` для почты и календаря.

## Impact

- Код: новые пакеты `src/prokop/mail/` и `src/prokop/calendar/`,
  `src/prokop/config.py`, `src/prokop/tools/toolsets.py`,
  `src/prokop/cli/{main,commands,mail_cmd,calendar_cmd}.py`,
  `docs/skills/{mail,calendar}/SKILL.md`.
- Тесты: новые `tests/test_mail_*.py`, `tests/test_calendar_*.py`,
  `tests/test_toolsets_mail_calendar.py`, `tests/test_cli_mail.py`,
  `tests/test_cli_calendar.py`, `tests/test_cli_doctor_mail_calendar.py`,
  `tests/test_skill_templates_mail_calendar.py`.
- Зависимости не добавляются: stdlib `imaplib`/`smtplib`/`email`/`ssl`/
  `xml.etree.ElementTree`/`base64` + имеющийся `httpx`.
- Версия/доки/CHANGELOG — следующая волна (T08).
- При `mail.enabled=false` и `calendar.enabled=false` поведение 0.21.0
  сохраняется: тулбелт по умолчанию — `["skills_list", "skill_view",
  "skill_manage"]`.

## Non-Goals

- Хранение паролей и токенов в конфигурации профиля (только отдельные
  файлы кредов/env).
- Поддержка почтовых провайдеров помимо IMAP/SMTP и календарей помимо
  Яндекс.Календаря (CalDAV).
- Отправка писем и создание/удаление событий без явного `allow_write`;
  удаление события без `confirm=true`.
- `prokop mail move`/`attachments` и другие команды вне перечня 0.22.0.
- Изменение версии, документации и CHANGELOG в волнах T01–T02.
