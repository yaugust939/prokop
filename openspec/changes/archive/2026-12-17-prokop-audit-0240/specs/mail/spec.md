# mail (delta)

Волна 0.24.0 закрывает P1 аудита: перенос письма не должен затрагивать чужие
письма с флагом `\Deleted`; старое требование об IMAP-клиенте обновляется
вместе с новым безопасным переносом.

## MODIFIED Requirements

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

## ADDED Requirements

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
