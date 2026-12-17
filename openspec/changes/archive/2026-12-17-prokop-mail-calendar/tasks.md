# Tasks — prokop-mail-calendar (0.22.0)

- [x] T01. **OpenSpec change (S).** `openspec/changes/prokop-mail-calendar/`:
  `.openspec.yaml` (`schema: spec-driven`, `created: 2026-12-17`),
  `proposal.md`, `design.md`, `tasks.md` (T01–T08), дельты
  `specs/mail/spec.md`, `specs/calendar/spec.md`, `specs/tools/spec.md`,
  `specs/cli/spec.md` — только `## ADDED Requirements`, сценарии
  WHEN/THEN, без дублей имён требований. Проверка:
  `openspec validate --all --strict` — valid.

- [x] T02. **Пакет `src/prokop/mail/` (L).** `__init__.py`, `config.py`
  (`MAIL_KEYS`, `MailConfig`, строгий `mail_config_from_dict`,
  `mail_creds_path`), `accounts.py` (`Account`, `AccountsFile`,
  `load_accounts_file`, `resolve_account`, `account_names`,
  `password_scrubber`), `message.py` (MUTF-7, RFC 2047, текст/HTML,
  `Attachment`/`list_attachments`, `safe_attachment_name`,
  `validate_header_value`, `validate_address_list`,
  `build_outgoing_message`, `parse_reply_headers`), `imap.py` (`MailImap`:
  чтение без `\Seen`, поиск, заголовки, флаги, перемещение; инжектируемая
  фабрика), `smtp.py` (`send_via_smtp`), `service.py` (`MailService`:
  лимиты, `allow_write`, вложения внутри workspace, редакция логов/ошибок),
  `tools.py` (`TOOLSET="mail"`, 9 инструментов, `configure_mail_tools`/
  `reset_mail_tools`, `load_mail_config`, `register_tools`). Тесты:
  `test_mail_config.py`, `test_mail_accounts.py`, `test_mail_message.py`,
  `test_mail_imap.py`, `test_mail_service.py`, `test_mail_tools.py` (без
  сети, фейковые фабрики). Не трогать `config.py`, `toolsets.py`,
  `cli/**`, `calendar/**`.

- [x] T03. **Пакет `src/prokop/calendar/` (L).** `__init__.py`,
  `config.py` (`CALENDAR_KEYS`, `CalendarConfig`,
  `calendar_config_from_dict`, `calendar_creds_path`), `creds.py`
  (`CredentialsStore`: `load`, `validate`, `token`, `update_home`,
  `scrubber`, атомарная запись под `FileLock`), `ics.py` (`MSK`,
  `parse_dt`, `fmt_local`, `fold_line`, `escape_text`/`unescape_text`,
  `build_event_ics`, `parse_ics_events`, `next_uid`), `caldav.py`
  (`CalDavClient`: `discover_home`, `calendars`, `resolve_calendar`,
  `fetch_events`, `find_event`, `create_event`, `update_event`,
  `delete_event`), `service.py` (`CalendarService`: `calendars`, `events`,
  `event_get`, `today`, `week`, `create`, `update`, `delete`), `tools.py`
  (`TOOLSET="calendar"`, 8 инструментов). Тесты:
  `test_calendar_config.py`, `test_calendar_creds.py`,
  `test_calendar_ics.py`, `test_calendar_caldav.py`,
  `test_calendar_service.py`, `test_calendar_tools.py`. Не трогать
  `config.py`, `toolsets.py`, `cli/**`, `mail/**`.

- [x] T04. **Навыки (S).** `docs/skills/mail/SKILL.md`,
  `docs/skills/calendar/SKILL.md` (frontmatter как
  `docs/skills/documents/SKILL.md`: `name`, `description`,
  `metadata.prokop.origin: template`; разделы «Когда вызывать», «Как
  вызывать», «Безопасность», примеры JSON);
  `src/tests/test_skill_templates_mail_calendar.py`.

- [x] T05. **Конфиг и тулсеты (M).** `src/prokop/config.py`:
  `_parse_mail`, `_parse_calendar` после `_parse_ocr`, поля `Config.mail` и
  `Config.calendar`, проброс `ConfigError` на не-словарь, отсутствие
  секций → `{}`. `src/prokop/tools/toolsets.py`: регистраторы
  `prokop.mail.tools`/`prokop.calendar.tools` и тулсеты `mail` (9 имён)/
  `calendar` (8 имён) после `ocr` до `subagents`; авторитетные ветки в
  `build_toolbelt` после `web` до `subagents`; хвост
  `web → ocr → mail → calendar → subagents`.
  `src/tests/test_toolsets_mail_calendar.py`. Не трогать пакеты/CLI.

- [x] T06. **`doctor` (M).** `src/prokop/cli/commands.py`: `_mail_check(ctx,
  config)`, `_calendar_check(ctx, config)` по образцу `_web_check`;
  `add("почта", ...)`, `add("календарь", ...)` после `add("документы",
  ...)`; без сети и значений секретов; `src/tests/test_cli_doctor_mail_calendar.py`.

- [x] T07. **CLI (M).** `src/prokop/cli/mail_cmd.py`,
  `src/prokop/cli/calendar_cmd.py`, точечно `src/prokop/cli/main.py`
  (парсер/диспетчер после блока `ocr`), фабрики `build_mail_service`/
  `build_calendar_service`; команды `prokop mail …` и `prokop calendar …`
  (коды 0/1/2, `--json`, stderr без секретов);
  `src/tests/test_cli_mail.py`, `test_cli_calendar.py`.

- [x] T08. **Версия и доки 0.22.0 (S, позже отдельная волна).**
  `src/prokop/__init__.py` и `src/pyproject.toml` → `0.22.0`; раздел
  `CHANGELOG.md` (`[0.22.0]`, включая предупреждение MAX-бота про
  `allow_all` + `allow_write`); `docs/GUIDE.md`, `README.md`,
  `docs/PRODUCT_SPEC.md`, `docs/EVOLUTION.md`, `docs/ROADMAP.md`,
  `docs/PARITY.md`, `docs/FAQ.md`, `BACKLOG.md`; актуальные счётчики
  тестов.
