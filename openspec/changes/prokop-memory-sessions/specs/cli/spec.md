# cli (delta)

CLI 0.19.0: команды сессий и источников, расширение `memory forget` и
`memory search`, read-only проверка `doctor`.

## ADDED Requirements

### Requirement: Подкоманда sessions

CLI SHALL предоставлять `prokop sessions summary <id> [--refresh]`, `prokop sessions recall <запрос> [--json] [--limit N]` и `prokop sessions prune --days N` (а также просмотр сессий с метаданными и саммари). Команды MUST быть локальными, MUST NOT требовать ключа модели и MUST поддерживать `--json`. `sessions recall "что делал 3 дня назад" --json` SHALL возвращать сессию трёхдневной давности и MUST NOT возвращать сегодняшнюю. `sessions prune --days N` SHALL удалять журнальные сообщения, метаданные и саммари старше N дней и перестраивать FTS. Без данных команды MUST завершаться с кодом `0` и пустым/нулевым результатом.

#### Scenario: Recall трёхдневной давности
- **WHEN** выполнено `prokop sessions recall "что делал 3 дня назад" --json` при наличии сессии трёхдневной давности
- **THEN** в JSON есть эта сессия, сегодняшней нет, код возврата `0`

#### Scenario: Сводка сессии
- **WHEN** выполнено `prokop sessions summary <id>` для существующей сессии
- **THEN** выводится саммари с фиксированными разделами; `--refresh` пересобирает его

#### Scenario: Прунинг по сроку
- **WHEN** выполнено `prokop sessions prune --days 1` и есть старые журнальные сообщения
- **THEN** старые удалены, свежие остались, FTS перестроен

### Requirement: Подкоманда memory sources

CLI SHALL предоставлять `prokop memory sources list [--json]`, `prokop memory sources show <source_key|chat_id> [--platform P] [--json]` и `prokop memory sources note <source_key|chat_id> <key> <value> [--platform P] [--json]`. Команды MUST работать без ключа модели и MUST NOT создавать БД при отсутствии данных. `show` SHALL показывать карточку источника, участников и заметки (с редакцией); `note` SHALL сохранять заметку с редакцией значения. Неизвестный источник MUST давать ошибку использования с кодом `1` без создания файлов.

#### Scenario: Показ источника
- **WHEN** выполнено `prokop memory sources show <source_key> --json`
- **THEN** JSON содержит карточку источника, участников и заметки

#### Scenario: Заметка из CLI
- **WHEN** выполнено `prokop memory sources note <chat_id> тема "важный чат"`
- **THEN** заметка сохранена для источника и видна в `show`

#### Scenario: Пустой профиль
- **WHEN** `sources.db` отсутствует и выполнено `prokop memory sources list --json`
- **THEN** код `0`, пустой список, файл БД не создан

### Requirement: Расширение memory forget для источников и журнала

CLI SHALL поддерживать `prokop memory forget <key>` (прежняя W2-семантика + удаление/пересборка саммари с ключом; `removed` прежней формы, новые поля отдельно), `prokop memory forget --source <source_key|chat_id> [--platform P]` (чистит источник, участников, события, заметки, сообщения/`message_meta`/саммари источника и scoped-факты) и `prokop memory forget --all [--purge]`. `--all` MUST сохранять W2-семантику: `removed == {"jsonl","index","messages"}`, `messages.content` не удаляется; дополнительно очищаются `session_summaries`/FTS, `message_meta` и `sources.db`. `--purge` SHALL физически удалять журнальные `messages`/`message_meta`/саммари. При отсутствии файлов MUST возвращаться нули без создания БД. Без ключа, `--source` и `--all` команда MUST завершаться ошибкой использования (код `1`).

#### Scenario: Забывание источника
- **WHEN** выполнено `prokop memory forget --source max:group:-100 --json`
- **THEN** источник и связанные данные удалены, отчёт содержит счётчики, код `0`

#### Scenario: --all сохраняет контракт W2
- **WHEN** выполнено `prokop memory forget --all --json`
- **THEN** `removed == {"jsonl","index","messages"}`, текст `messages.content` не удалён, новые таблицы очищены

#### Scenario: --purge удаляет журнал
- **WHEN** выполнено `prokop memory forget --all --purge --json`
- **THEN** журнальные сообщения, `message_meta` и саммари физически удалены

### Requirement: Поиск memory search по журналу и саммари

`prokop memory search <запрос> [--json]` SHALL дополнительно искать по журналу сообщений и саммари сессий, не меняя число записей памяти в выводе: поле `count` MUST оставаться числом записей памяти, найденных по памяти, а результаты журнала/саммари MUST отдаваться отдельными полями (например, `journal_count >= 1` и список совпадений). Поиск MUST проходить без ключа модели и MUST учитывать редакцию.

#### Scenario: Журнал найден при прежнем count
- **WHEN** запрос совпадает с сообщением журнала и не совпадает с фактами памяти
- **THEN** `--json` содержит `count == 0` (как в 0.18.1) и `journal_count >= 1` с совпадениями журнала

#### Scenario: Факты памяти не сломаны
- **WHEN** запрос совпадает с фактом памяти
- **THEN** `count` и список фактов такие же, как в 0.18.1

### Requirement: Read-only проверка doctor для памяти 3.0

`prokop doctor` SHALL показывать состояние новых хранилищ (`state.db`/`sources.db`, версии схем) без изменения файлов: отсутствующие `sources.db` и новые таблицы MUST NOT создаваться проверкой. Команда MUST завершаться с кодом `0` и при выключенных секциях, и при включённых.

#### Scenario: doctor не создаёт БД
- **WHEN** в пустом профиле выполнено `prokop doctor`
- **THEN** код `0`, `sources.db` не создан, `state.db` не создан проверкой
