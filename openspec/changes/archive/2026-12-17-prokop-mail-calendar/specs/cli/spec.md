# cli (delta)

Волна 0.22.0 добавляет команды `prokop mail …` и `prokop calendar …`,
коды возврата 0/1/2, `--json` и чеки `doctor` для почты и календаря.

## ADDED Requirements

### Requirement: Команды `prokop mail` и `prokop calendar`

CLI SHALL поддерживать подкоманды почты `prokop mail accounts [--json]`,
`prokop mail folders [--account NAME] [--json]`, `prokop mail list
[--account NAME] [--folder INBOX] [--limit N] [--unread] [--json]`,
`prokop mail search [--account NAME] [--folder INBOX] [--text Q]
[--from A] [--to A] [--subject S] [--since YYYY-MM-DD] [--before
YYYY-MM-DD] [--unread] [--flagged] [--limit N] [--json]`, `prokop mail
read UID [--account NAME] [--folder INBOX] [--max-chars N] [--json]`,
`prokop mail flag UID {seen|unseen|flagged|unflagged} [--account NAME]
[--folder INBOX] [--json]`, `prokop mail send --to ADDR [--cc ADDR]
[--bcc ADDR] --subject S (--text T | --text-file FILE) [--attach PATH ...]
[--reply-to-uid UID] [--folder INBOX] [--account NAME] [--json]`, а также
подкоманды календаря `prokop calendar list [--json]`, `prokop calendar
events [--calendar C] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--query Q]
[--limit N] [--full] [--json]`, `prokop calendar today [--json]`,
`prokop calendar week [--days N] [--json]`, `prokop calendar create
--calendar C --summary S --start DT [--end DT] [--all-day]
[--description D] [--location L] [--url U] [--rrule R] [--remind MIN ...]
[--uid UID] [--json]`, `prokop calendar update UID [--summary S]
[--start DT] [--end DT] [--all-day|--no-all-day] [--description D]
[--location L] [--url U] [--rrule R] [--remind MIN ...] [--json]`,
`prokop calendar delete UID --confirm [--json]`. Команды `mail move` и
`mail attachments` в 0.22.0 MUST отсутствовать. Модули
`cli/mail_cmd.py` и `cli/calendar_cmd.py` SHALL следовать образцу
`docs_cmd.py`; в `cli/main.py` блоки парсера и диспетчера добавляются
точечно после блока `ocr`. Конфигурация SHALL читаться через
`ctx.config_loader(ctx.home)`, путь кредов — через `mail_creds_path(ctx.home,
cfg, ctx.env)` / `calendar_creds_path(...)`; фабрики
`build_mail_service(ctx, cfg)` и `build_calendar_service(ctx, cfg)` MUST
быть доступны для подмены в тестах. Флаг `--json` MUST печатать
`Result.data` как валидный UTF-8 JSON с кириллицей без экранирования.
Коды возврата MUST быть: `0` — успех; `1` — выключено, неверные
аргументы, `ConfigError`, ошибка кредов/неизвестный аккаунт/календарь,
read-only отказ, отсутствие `confirm`, не найдено; `2` — сеть, IMAP,
SMTP, CalDAV, HTTP. Ошибки MUST выводиться в stderr как `ошибка: …` или
`ошибка конфигурации: …` без паролей, токенов и содержимого писем.
Человеческий вывод: списки — по строке; события — `start–end · summary ·
[календарь]`; создание/правка — `OK · создано/обновлено · <когда> ·
<summary> · [<календарь>] · uid=<uid>`; удаление — `OK · удалено ·
<summary> (<календарь>)`. `--text-file` SHALL читать файл только внутри
workspace с политикой `read`, `--attach` — по правилам вложений
`mail_send` (workspace, не секретное имя, лимиты).

#### Scenario: Почта выключена

- **WHEN** выполнено `prokop mail list` при `mail.enabled: false`
- **THEN** код возврата `1`, stderr содержит `почта выключена`, сетевых запросов нет

#### Scenario: JSON-вывод списка писем

- **WHEN** выполнено `prokop mail list --json` при включённой почте и валидных кредах
- **THEN** stdout — валидный JSON с `account`, `folder`, `messages`, `count`, кириллица не экранирована, код возврата `0`

#### Scenario: Коды ошибок почты и календаря

- **WHEN** сервис поднял `MailUsageError`/`CalendarUsageError` либо `MailRuntimeError`/`CalendarRuntimeError`
- **THEN** в первом случае код возврата `1`, во втором — `2`, текст в stderr без секретов

#### Scenario: Отправка письма с файлом

- **WHEN** выполнено `prokop mail send --to a@b.ru --subject S --text-file body.txt --attach doc.pdf` при `allow_write: true` и файлах внутри workspace
- **THEN** письмо отправлено, без `--json` печатается `OK · отправлено …`, с `--json` — JSON с `ok=true`, `sent=true`, `message_id`, `attachments`; `--text-file` вне workspace или `--attach` с секретным именем дают код `1`

#### Scenario: Календарь: создание и удаление

- **WHEN** выполнено `prokop calendar create --calendar work --summary Встреча --start "2026-12-17 10:00" --json` при `calendar.enabled: true` и `allow_write: true`, затем `prokop calendar delete <uid> --confirm`
- **THEN** создание возвращает `{ok:true, event:{…}}` и код `0`, удаление без `--confirm` — код `1`, с `--confirm` — `{ok:true, deleted:true, uid, calendar}` и код `0`; без `allow_write` — код `1` с сообщением о выключенной записи

### Requirement: Чеки почты и календаря в `doctor`

`prokop doctor` SHALL добавлять после чека `документы` чеки `почта` и
`календарь` (`_mail_check(ctx, config)`, `_calendar_check(ctx, config)`
по образцу `_web_check`), без обращения к сети и без вывода значений
секретов. При `mail.enabled: false` чек MUST возвращать
`(True, "выключен (mail.enabled: false)")`; при `calendar.enabled: false`
— `(True, "выключен (calendar.enabled: false)")`. При включённом флаге
чек MUST строго разбирать секцию (ошибка → `(False, "предупреждение:
секция mail некорректна: …")` / `… calendar некорректна: …`), проверять
файл кредов: для почты — наличие файла, число аккаунтов и `default`
(только имена и количество, без паролей и логинов-секретов); для
календаря — наличие файла, наличие `refresh_token`, состояние
`access_token` по `expires_at`, `allow_write`, `base_url`. Отсутствие
файла кредов MUST давать предупреждение с кодом `0`, но не падение.

#### Scenario: Выключенные контуры

- **WHEN** выполнено `prokop doctor --json` без секций `mail` и `calendar`
- **THEN** в `checks` есть `{"check": "почта", "ok": true}` с текстом «выключен (mail.enabled: false)» и `{"check": "календарь", "ok": true}` с текстом «выключен (calendar.enabled: false)», секретов нет

#### Scenario: Включённая почта без файла кредов

- **WHEN** `mail.enabled: true`, файл кредов отсутствует
- **THEN** чек `почта` — предупреждение о файле кредов с кодом `0`, сетевых запросов нет, значения секретов не печатаются

#### Scenario: Включённый календарь с файлом кредов

- **WHEN** `calendar.enabled: true` и `yandex_calendar.json` содержит `refresh_token`, истёкший `access_token`, `allow_write: false` и `base_url`
- **THEN** чек `календарь` показывает наличие `refresh_token`, состояние `access_token`, `allow_write` и `base_url` без значений токенов, код возврата `0`

#### Scenario: Битая секция

- **WHEN** секция `mail` или `calendar` не проходит строгий разбор
- **THEN** соответствующий чек содержит `предупреждение: секция mail некорректна: …` (или `calendar`) с кодом `0`, без секретов
