# mail Specification

## Purpose
TBD - created by archiving change prokop-mail-calendar. Update Purpose after archive.
## Requirements
### Requirement: Конфигурация почты (секция `mail`)

`Config` SHALL иметь поле `mail: dict[str, Any]` (по умолчанию `{}`), а
`Config.from_dict` MUST сохранять секцию `mail`: отсутствие или пустое
значение даёт `{}`, не-словарь MUST давать `ConfigError`. Функция
`mail_config_from_dict(data)` SHALL строго разбирать секцию в frozen
dataclass `MailConfig`: `None` даёт значения по умолчанию, не-словарь MUST
давать `ConfigError("секция mail должна быть словарём, ...")`, неизвестный
ключ (включая `login`, `password`, `token`) MUST давать
`ConfigError("mail.<ключ>: неизвестный ключ")`. Поля и значения по
умолчанию: `enabled=false` (bool строго), `credentials_path=null` (`null`
или непустая строка без NUL; относительный путь — от профиля),
`allow_write=false` (bool строго), `timeout_s=20.0` (конечное число
1..120), `max_list=20` (целое 1..100), `max_chars=20000` (целое
500..100000), `max_search_results=50` (целое 1..200),
`max_attachments=10` (целое 1..50), `max_attachment_bytes=10485760`
(целое 1 KiB..50 MiB), `max_message_bytes=5242880` (целое 64 KiB..50 MiB).
Bool не принимается за int, дробный float отвергается; выход за диапазон
MUST давать `ConfigError` с префиксом `mail.<key>:`. Функция
`mail_creds_path(home, cfg, env)` SHALL выбирать путь: `credentials_path`
(`expanduser`, относительный — от `home`) → переменная окружения
`MAIL_CREDS` → `<home>/secrets/mail.json`.

#### Scenario: Секция отсутствует

- **WHEN** в конфигурации нет секции `mail`
- **THEN** `Config.mail == {}`, а `mail_config_from_dict(None)` возвращает дефолты с `enabled=false`, `allow_write=false`, `imap`-лимитами по умолчанию

#### Scenario: Неизвестный ключ и секреты в конфиге

- **WHEN** в секции `mail` задан неизвестный ключ, включая `login`, `password` или `token`
- **THEN** разбор даёт `ConfigError` с текстом `mail.<ключ>: неизвестный ключ` и не содержит значения ключа

#### Scenario: Типы и диапазоны

- **WHEN** `enabled` или `allow_write` заданы не bool, `max_list` — bool/дробным числом или вне 1..100, `timeout_s` — не конечным числом или вне 1..120, `credentials_path` — пустой строкой или строкой с NUL
- **THEN** `mail_config_from_dict` даёт `ConfigError` с префиксом `mail.<key>:`

#### Scenario: Путь к файлу кредов

- **WHEN** заданы `credentials_path`, переменная `MAIL_CREDS` или ни то ни другое
- **THEN** `mail_creds_path` возвращает соответственно путь от профиля, путь из env или `<home>/secrets/mail.json`

### Requirement: Креды и аккаунты `mail.json`

Файл `mail.json` SHALL читаться в кодировке `utf-8-sig` без вывода
содержимого в ошибки. Верхний уровень MUST быть объектом только с ключами
`default` (`строка | null`) и `accounts` (непустой объект); иные ключи
MUST давать `MailUsageError` без значений, отсутствие файла или битый
JSON — `MailUsageError`. Каждый аккаунт MUST содержать непустые `login`
(строка с `@`) и `password` (непустая строка), допустимые ключи строго:
`login`, `password`, `from_name`, `password_kind`, `imap_host`,
`imap_port`, `smtp_host`, `smtp_port`, `smtp_starttls`; лишний ключ MUST
давать `MailUsageError("mail.json: accounts.<имя>.<ключ>: неизвестный
ключ")`. Дефолты полей: `from_name=""`, `password_kind="password"`,
`imap_host=mail.<домен логина>`, `imap_port=993`, `smtp_host=imap_host`,
`smtp_port=465`, `smtp_starttls=false`. `Account.public()` SHALL
возвращать поля аккаунта без `password` и `password_kind`.
`load_accounts_file(path)` SHALL возвращать `AccountsFile` (`default`,
`accounts`), `resolve_account(accounts_file, name=None)` — аккаунт по
имени, иначе `default`, иначе единственный аккаунт, иначе
`MailUsageError`; неизвестное имя MUST давать `MailUsageError`.
`account_names` возвращает имена аккаунтов, `password_scrubber` —
функцию редакции, скрывающую пароли всех аккаунтов.

#### Scenario: Загрузка и выбор аккаунта

- **WHEN** `mail.json` содержит `default: "work"` и аккаунты `work` и `home`
- **THEN** `resolve_account(file)` возвращает `work`, `resolve_account(file, "home")` — `home`, а `resolve_account(file, "nope")` даёт `MailUsageError` без пароля

#### Scenario: Лишний ключ аккаунта

- **WHEN** в `accounts.work` указан неизвестный ключ `smtp_ssl`
- **THEN** `load_accounts_file` даёт `MailUsageError` с текстом `mail.json: accounts.work.smtp_ssl: неизвестный ключ`

#### Scenario: Битый файл или недопустимый верхний уровень

- **WHEN** файла нет, JSON не разбирается или на верхнем уровне есть посторонний ключ
- **THEN** `load_accounts_file` даёт `MailUsageError` без содержимого файла и значений

#### Scenario: Публичные поля без секретов

- **WHEN** вызван `account.public()` для аккаунта с паролем
- **THEN** результат содержит `account`, `login`, `from_name`, `imap_host`, `imap_port`, `smtp_host`, `smtp_port`, `smtp_starttls` и не содержит пароля и `password_kind`

### Requirement: Сообщение, заголовки и вложения почты

Модуль `prokop.mail.message` SHALL предоставлять MUTF-7-кодирование и
декодирование папок (`encode_mutf7`/`decode_mutf7`: `&` → `&-`, base64
UTF-16BE, `,` вместо `/`, без `=`, терпимое декодирование), декодирование
RFC 2047 (`decode_header_value`), извлечение текста письма
(`extract_body_text`: `text/plain` приоритетно, иначе `text/html` через
`prokop.web.html_text.extract_text`, вложения пропускаются, charset
фолбэк utf-8), список вложений (`Attachment`, `list_attachments`).
`safe_attachment_name(name)` MUST брать basename, заменять `<>:"/\|?*` и
управляющие символы на `_`, обходить резервные имена Windows, обрезать до
120 символов и возвращать `attachment.bin` для пустого имени.
`validate_header_value(value, name)` и `validate_address_list(value)` MUST
запрещать CR/LF/NUL и давать `MailUsageError`; список адресов MUST
проверяться на наличие `@`. `build_outgoing_message(account, *, to,
subject, text, cc="", bcc="", reply_headers=None, attachments=(),
message_id=None)` SHALL собирать `EmailMessage`: `From` через
`formataddr`, `Date`, `Message-ID` на домене логина (или переданный),
`text/plain` в utf-8, MIME-вложения по `mimetypes`; при наличии
`reply_headers` MUST заполняться `In-Reply-To` и `References`.
`parse_reply_headers(raw_bytes)` SHALL возвращать кортеж `(message_id,
references, subject)` и не бросать исключение на битых байтах.

#### Scenario: Кодирование и декодирование папки

- **WHEN** в папке есть русские буквы, `&` и `,`
- **THEN** `encode_mutf7` даёт `&-` для `&` и base64 без `=` и `/`, а `decode_mutf7` возвращает исходную строку и терпит пропущенные `=` и `/`

#### Scenario: Текст письма

- **WHEN** письмо multipart содержит `text/plain` и `text/html` либо только `text/html`
- **THEN** при наличии plain возвращается его текст, иначе очищенный текст HTML без тегов `script/style`, а attachment-части пропускаются

#### Scenario: Безопасное имя вложения

- **WHEN** имя вложения содержит путь `../`, запрещённые символы, `CON` или пустое значение
- **THEN** `safe_attachment_name` возвращает basename без запрещённых символов, нерезервное имя, длину не больше 120 или `attachment.bin`

#### Scenario: Заголовки и адреса

- **WHEN** значение заголовка или адрес содержит `\r`, `\n` или NUL, либо адрес без `@`
- **THEN** валидатор даёт `MailUsageError`

#### Scenario: Исходящее письмо с ответом

- **WHEN** собрано письмо с `reply_headers` из `parse_reply_headers` и вложением
- **THEN** сообщение содержит `In-Reply-To`, `References`, `Message-ID` на домене логина и MIME-вложение с безопасным именем

### Requirement: IMAP-клиент без `\Seen`

`MailImap(account, *, timeout=20.0, ssl_context=None, factory=None)` SHALL
подключаться фабрикой по умолчанию `imaplib.IMAP4_SSL(host, port,
ssl_context=ctx, timeout=timeout)` с `ssl.create_default_context()` и
инжектируемой фабрикой в тестах; контекстный менеджер MUST выполнять
best-effort `logout`. `list_folders()` SHALL возвращать список
`[{name, raw, flags, separator}]`, где `name` декодирован из MUTF-7.
`list_messages(folder, limit, unread_only=False)` и
`search_messages(folder, criteria, limit)` MUST выбирать папку с
`readonly=True` и использовать `UID SEARCH` (`ALL`/`UNSEEN` или
критерии) и `UID FETCH` порциями по 25 с
`BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)]`, возвращая не
более `limit` сообщений новыми первыми. Критерии поиска MUST
поддерживать `FROM/TO/SUBJECT/TEXT "…"`, `SINCE/BEFORE DD-Mon-YYYY`
(месяцы — английская константа, ISO-дата проверяется), `UNSEEN`,
`FLAGGED`; кавычки, обратный слэш, CR/LF/NUL внутри аргументов MUST
отвергаться до запроса. `fetch_message(folder, uid, max_bytes)` SHALL
проверять uid по `^\d+$`, выбирать папку `readonly=True`, читать
`BODY.PEEK[]` и при размере больше лимита MUST давать
`MailRuntimeError("письмо больше лимита mail.max_message_bytes")`.
`fetch_headers(folder, uid)` MUST читать
`BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES SUBJECT)]` readonly.
`set_flag(folder, uid, flag)` SHALL ставить/снимать `\Seen`/`\Flagged`
через `UID STORE +FLAGS/-FLAGS`. `move(folder, uid, target)` MUST
переносить только указанный UID и MUST NOT вызывать папочный `EXPUNGE`:
при capability `MOVE` выполняется `UID MOVE <uid> <папка>`, иначе при
`UIDPLUS` — `UID COPY`, `UID STORE +FLAGS (\Deleted)` и `UID EXPUNGE <uid>`;
без `MOVE`/`UIDPLUS` поднимается `MailRuntimeError` до `SELECT` без мутаций.
Имя папки MUST кодироваться MUTF-7 в кавычках; `:`, кавычки, обратный
слэш, переводы строк и NUL в папке MUST отвергаться. Ошибки
`imaplib.IMAP4.error`/`OSError`/`ssl.SSLError`/`TimeoutError`/`socket.timeout`
MUST превращаться в `MailRuntimeError` с обобщённым текстом (вход — «IMAP:
не удалось войти в аккаунт <name>», без ответа сервера и пароля).

#### Scenario: Простое чтение не ставит `\Seen`

- **WHEN** вызваны `list_messages`, `search_messages`, `fetch_message` или `fetch_headers`
- **THEN** сервер получает `SELECT` с `readonly=True` и `BODY.PEEK[...]`; команда `STORE` не отправляется

#### Scenario: Поиск с русскими месяцами и проверкой дат

- **WHEN** критерии содержат `SINCE 01-Dec-2026`, `FROM "ivan@example.com"`, `UNSEEN`
- **THEN** `UID SEARCH` получает эти токены; дата `2026-13-01` или кавычка/обратный слэш/CR/LF/NUL в аргументе дают `MailUsageError` до запроса

#### Scenario: Явные операции записи

- **WHEN** вызваны `set_flag(folder, uid, "seen")` и `move(folder, uid, "Archive")` на сервере с `UIDPLUS` (или `MOVE`)
- **THEN** отправляются `SELECT` с `readonly=False`, `UID STORE +FLAGS (\Seen)` и соответственно `UID COPY`, `UID STORE +FLAGS (\Deleted)`, `UID EXPUNGE <uid>` (или `UID MOVE`); папочный `EXPUNGE` не отправляется

#### Scenario: Лимит размера письма

- **WHEN** письмо больше `max_bytes`
- **THEN** `fetch_message` даёт `MailRuntimeError` с текстом «письмо больше лимита mail.max_message_bytes»

#### Scenario: Ошибка входа без утечки

- **WHEN** сервер отклонил логин или соединение упало
- **THEN** поднимается `MailRuntimeError` с обобщённым текстом без ответа сервера и пароля

### Requirement: SMTP-отправка

Функция `send_via_smtp` SHALL отправлять письмо через
`smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx)` с
параметрами `(account, message, *, timeout, ssl_context=None,
smtp_ssl_factory=None, smtp_factory=None)` и
`login` и `send_message`, а при `smtp_starttls: true` — через
`smtplib.SMTP(host, port, timeout)` с `starttls(context=ctx)`, затем
`login` и `send_message`. TLS-контекст по умолчанию MUST быть
`ssl.create_default_context()` без отключения проверки сертификата.
Любая ошибка MUST превращаться в `MailRuntimeError("SMTP: не удалось
отправить письмо (аккаунт <name>)")` без ответа сервера, пароля и
содержимого письма; соединение MUST закрываться best-effort.

#### Scenario: Отправка через SSL

- **WHEN** `smtp_starttls: false` и фабрика вернула фейковый SMTP-клиент
- **THEN** вызываются `SMTP_SSL(host, port, timeout=..., context=...)`, `login(login, password)`, `send_message(message)` и `quit`

#### Scenario: Отправка через STARTTLS

- **WHEN** `smtp_starttls: true`
- **THEN** вызываются `SMTP(host, port, timeout=...)`, `starttls(context=...)`, `login`, `send_message`, `quit`

#### Scenario: Ошибка SMTP

- **WHEN** `login` или `send_message` подняли исключение с текстом ответа сервера
- **THEN** поднимается `MailRuntimeError` с обобщённым текстом, а пароль и ответ сервера в тексте отсутствуют

### Requirement: Сервис почты и безопасность записи

`MailService` SHALL при `enabled=false` давать
`MailUsageError("почта выключена (mail.enabled: true)")` и принимать
параметры `(config, accounts_path, *, imap_factory=None, smtp_factory=None,
workspace_root_fn=workspace_root, policy_getter=get_policy)`. Методы SHALL возвращать: `accounts()` без сети —
`{accounts:[{account, login, from_name, imap_host, imap_port, smtp_host,
smtp_port, smtp_starttls, default}], default, allow_write, count}`;
`folders(account=None)` — `{account, folders, count}`;
`list_messages(account=None, folder="INBOX", limit=None,
unread_only=False)` — `{account, folder, messages, count}`;
`search(...)` — `{account, folder, criteria, messages, count}`;
`read(uid, folder="INBOX", account=None, max_chars=None)` — `{account,
folder, uid, date, from, to, cc, subject, message_id,
attachments:[{filename, content_type, size}], text, truncated}` (без
`\Seen`); `attachments(uid, folder="INBOX", dest=".", account=None)` —
`{account, folder, uid, saved:[{filename, path, size}], skipped:[{filename,
reason}], count}`; `flag(uid, flag, folder, account=None)`, `move(uid,
target, folder, account=None)`, `send(to, subject, text, cc="", bcc="",
reply_to_uid=None, folder="INBOX", attachments=None, account=None)`.
Эффективные лимиты MUST быть `limit=min(requested or default, ceiling)` и
`max_chars=min(requested or cfg.max_chars, cfg.max_chars)`. При
`allow_write=false` методы `flag`, `move`, `send` MUST давать
`MailUsageError("почта: запись выключена (mail.allow_write: true)")` без
сети. Сохранение вложений SHALL писать только в каталог внутри
`workspace_root()` (относительно корня; запрет `..`, NUL, выхода;
`get_policy().check_path(..., mode="write")` не `DENY`; каталог
создаётся), имена — `safe_attachment_name`, при совпадении
`имя_2.ext`, без перезаписи; не более `max_attachments` и не больше
`max_attachment_bytes` на файл, лишние MUST попадать в `skipped` с
причиной. Отправка вложений SHALL принимать только существующие файлы
внутри workspace через `prokop.tools.chat_file.resolve_file` (без
секретных имён), политика `read` не `DENY`, с теми же лимитами;
превышение — `MailUsageError`. `reply_to_uid` MUST читать заголовки
readonly и заполнять `In-Reply-To`/`References`. Возврат `send` MUST
быть `{ok:true, sent:true, account, to, cc, subject, message_id,
attachments:N}`. Логи MUST содержать только
`mail: <action> account=%s folder=%s count=%d ms=%d` и предупреждения без
тела, темы, пароля, вложений; тексты ошибок MUST проходить `mask_text` и
`make_scrubber(пароли)`.

#### Scenario: Почта выключена

- **WHEN** `mail.enabled: false` и создаётся сервис или вызывается инструмент
- **THEN** поднимается `MailUsageError("почта выключена (mail.enabled: true)")`, сетевых запросов нет

#### Scenario: Запись выключена

- **WHEN** `allow_write: false` и вызваны `flag`, `move` или `send`
- **THEN** поднимается `MailUsageError("почта: запись выключена (mail.allow_write: true)")`, IMAP/SMTP не вызываются

#### Scenario: Чтение письма и обрезка

- **WHEN** `read(uid, max_chars=500)` получает письмо с текстом длиннее 500 символов
- **THEN** возвращаются заголовки, список вложений и текст ровно до 500 символов с `truncated=true`, а IMAP-выборка была readonly с `BODY.PEEK[]`

#### Scenario: Сохранение вложений в workspace

- **WHEN** `attachments(uid, dest="incoming")` при корректном workspace, вложениях с дублирующимися именами и одном слишком большом файле
- **THEN** файлы сохранены в `<workspace>/incoming`, второй получает имя `имя_2.ext`, большой файл и превышение `max_attachments` отражены в `skipped` с причиной, а `dest="../вне"` или абсолютный путь вне workspace дают `MailUsageError`

#### Scenario: Отправка с вложением и ответом

- **WHEN** `allow_write: true` и `send(..., reply_to_uid=<uid>, attachments=["doc.pdf"])` с файлом внутри workspace
- **THEN** SMTP получает письмо с `In-Reply-To`/`References` из заголовков uid, MIME-вложением и возвращается `{ok:true, sent:true, account, to, cc, subject, message_id, attachments:1}`; файл вне workspace или секретное имя дают `MailUsageError`

#### Scenario: Секреты не попадают в логи и ошибки

- **WHEN** при `caplog` выполняются успешные и ошибочные операции с паролем аккаунта
- **THEN** в логах и тексте ошибок нет пароля, логина-секрета, тела и темы письма, а в логе есть строка `mail: <action> account=... folder=... count=... ms=...`

### Requirement: Инструменты набора `mail`

Модуль `prokop.mail.tools` SHALL иметь `TOOLSET="mail"` и регистрировать
идемпотентно на импорте 9 инструментов: `mail_accounts`, `mail_folders`,
`mail_list`, `mail_search`, `mail_read`, `mail_attachments`, `mail_flag`,
`mail_move`, `mail_send`. Схемы MUST быть объектами
`{"type":"object","properties":{...},"required":[...]}` и MUST NOT
содержать массивов в `type` (GigaChat-совместимость). Обработчики
`async def handle_mail_*` SHALL выполнять блокирующую работу через
`asyncio.to_thread` и возвращать JSON-строку; любая ошибка (`MailError`
или неожиданная) MUST превращаться в JSON `{"error": "<имя инструмента>:
…"}` без исключений наружу и без секретов, неожиданная — в
`{"error": "mail_<…>: внутренняя ошибка (<Type>)"}`. Аргументы MUST
проверяться по схемам: `uid` — только цифры `^\d+$`, `subject` — не
длиннее 500 без CR/LF, `text` — не длиннее 50000, `limit` — 1..100
(`mail_list`) или 1..200 (`mail_search`), `max_chars` — 500..100000,
`flag` — `seen|unseen|flagged|unflagged`, `attachments` — массив строк.
`configure_mail_tools(config=None, accounts_path=None, service=None,
imap_factory=None, smtp_factory=None)` и `reset_mail_tools()` SHALL
подменять/сбрасывать зависимости; `load_mail_config()` MUST читать
override, иначе секцию `mail` из YAML профиля, а `ConfigError`/сбой
чтения превращать в `MailUsageError(mask_text(...))`. `mail_read` MUST NOT
ставить `\Seen`; `mail_flag`/`mail_move`/`mail_send` при `allow_write=false`
MUST возвращать JSON-ошибку о выключенной записи. Логи MUST не содержать
пароли, тело и тему письма.

#### Scenario: Регистрация и схемы

- **WHEN** модуль `prokop.mail.tools` импортирован или `register_tools()` вызван повторно
- **THEN** в реестре ровно 9 инструментов набора `mail`, их схемы не содержат массивов в `type`, а `required` соответствует контракту (`uid`, `dest`, `flag`, `to`/`subject`/`text`)

#### Scenario: Успешные вызовы через fake-сервис

- **WHEN** через `configure_mail_tools(service=fake)` вызваны `mail_accounts`, `mail_folders`, `mail_list`, `mail_search`, `mail_read`, `mail_attachments`, `mail_flag`, `mail_move`, `mail_send`
- **THEN** каждый возвращает валидный JSON с ожидаемыми полями своего контракта, а блокирующий вызов сервиса выполняется в отдельном потоке

#### Scenario: Ошибки не выходят наружу

- **WHEN** сервис поднял `MailUsageError`, `MailRuntimeError` или неожиданное исключение
- **THEN** инструмент возвращает валидный JSON `{"error": "..."}` с именем инструмента, без секретов и без исключения наружу

#### Scenario: Валидация аргументов

- **WHEN** `mail_read` получил нецифровой `uid`, `mail_send` — `subject` с `\n` или длиннее 500, `mail_flag` — неизвестный `flag`, `mail_list` — `limit` вне 1..100
- **THEN** возвращается JSON-ошибка, а сервис не вызывается

#### Scenario: Запись выключена через инструмент

- **WHEN** `mail_send`, `mail_flag` или `mail_move` вызваны при `allow_write=false`
- **THEN** возвращается JSON `{"error": "mail_send: … mail.allow_write: true …"}` (соответственно для своего инструмента)

#### Scenario: Конфиг и override

- **WHEN** `load_mail_config()` вызван с `configure_mail_tools(config=MailConfig(...))` или с битой секцией YAML
- **THEN** в первом случае возвращается override, во втором — `MailUsageError` с замаскированным текстом

### Requirement: Запрет обратного слэша в IMAP-значениях

`validate_folder_name` SHALL отклонять имя папки, содержащее обратный слэш
`\`, с `MailUsageError` (наряду с кавычками, двоеточием, CR/LF и NUL).
`build_search_criteria` / `_search_value` MUST отклонять `\` в значениях
`text`, `from_`, `to`, `subject` с `MailUsageError` до формирования токенов.
`validate_search_tokens` MUST отклонять сырые токены, содержащие `\`, с
`MailUsageError`. Во всех случаях обращение к IMAP-серверу (SELECT/UID)
MUST NOT происходить.

#### Scenario: Обратный слэш в поиске и папке

- **WHEN** в `build_search_criteria(text="a\\b")` или `validate_folder_name("Папка\\x")` передан обратный слэш
- **THEN** поднимается `MailUsageError`, IMAP-команды не отправляются

#### Scenario: Сырой токен поиска с обратным слэшем

- **WHEN** `validate_search_tokens(['SUBJECT "a\\b"'])` или `imap.search_messages("INBOX", ['SUBJECT "a\\b"'], 10)` получает токен с `\`
- **THEN** поднимается `MailUsageError` до SELECT/UID SEARCH, счётчики соединения пусты

#### Scenario: Обычные значения не затронуты

- **WHEN** значения не содержат `\` (например, `from_="ivan@example.com"`, папка «Входящие», токен `FROM "a@b.ru"`)
- **THEN** проверки проходят, критерии и MUTF-7-имя папки формируются как раньше

### Requirement: Безопасный перенос письма (MOVE/UIDPLUS)

`MailImap.move` SHALL переносить только указанный UID и не вызывать папочный `EXPUNGE`. При поддержке сервером `MOVE` (RFC 6851) метод MUST выполнять `UID MOVE <uid> <папка>` без `COPY`/`STORE`/`EXPUNGE`. Иначе при поддержке `UIDPLUS` (RFC 4315) MUST выполняться `UID COPY` → `UID STORE <uid> +FLAGS (\Deleted)` → `UID EXPUNGE <uid>` строго для этого UID. Если сервер не поддерживает ни `MOVE`, ни `UIDPLUS` (или capabilities недоступны), метод MUST поднимать `MailRuntimeError` до `SELECT` без каких-либо мутаций. При частичном отказе (`COPY` успешен, `STORE`/`UID EXPUNGE`/`MOVE` нет) метод MUST поднимать `MailRuntimeError` без fallback на папочный `EXPUNGE`. Ответ `NO`, похожий на отсутствие целевой папки, даёт `MailUsageError`; прочие `NO` (занятость/неизвестная ошибка) — `MailRuntimeError`.

#### Scenario: Сервер поддерживает MOVE
- **WHEN** capability соединения содержит `MOVE` и выполняется `move("INBOX", "5", "Archive")`
- **THEN** отправляется только `UID MOVE 5 "Archive"`, `COPY`/`STORE`/папочный `EXPUNGE` не вызываются

#### Scenario: Сервер поддерживает UIDPLUS
- **WHEN** `MOVE` отсутствует, а `UIDPLUS` есть
- **THEN** выполняются `UID COPY`, `UID STORE +FLAGS (\Deleted)`, затем `UID EXPUNGE 5`; папочный `EXPUNGE` не вызывается и соседние `\Deleted`-письма не затрагиваются

#### Scenario: Безопасных возможностей нет
- **WHEN** сервер не поддерживает ни `MOVE`, ни `UIDPLUS`
- **THEN** `move` поднимает `MailRuntimeError` до `SELECT`, не выполняя ни одной мутации

#### Scenario: Частичный отказ и классификация NO
- **WHEN** `COPY` успешен, а `STORE`/`UID EXPUNGE` вернул ошибку, либо `MOVE` вернул `NO`
- **THEN** поднимается `MailRuntimeError` (или `MailUsageError` только при явном отсутствии папки), папочный `EXPUNGE` не вызывается

