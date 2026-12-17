# mail (delta)

Волна 0.23.0 закрывает не-блокер 0.22.0: запрет обратного слэша в
значениях IMAP-поиска, имени папки и сырых токенах.

## ADDED Requirements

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
