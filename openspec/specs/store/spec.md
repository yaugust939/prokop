# store Specification

## Purpose
TBD - created by archiving change prokop-resilience. Update Purpose after archive.
## Requirements
### Requirement: Учёт использования модели без изменения схемы

Хранилище SHALL вести таблицу `session_model_usage` в текущей схеме (без новых колонок в 0.14) и SHALL использовать существующие методы `record_usage`/`get_usage`, которые уже вызываются из CLI-хода (`_record_turn_usage`). Схема `session_model_usage` MUST NOT меняться; `provider` и `key_id` в БД не сохраняются (они живут в трассе и `state/health.json`). В хранилище токены остаются целыми числами, как в 0.13.0; недоступные значения отдаются как `null` в сводке `usage` и трассе.

#### Scenario: Токены попадают в хранилище
- **WHEN** ход выполнил вызов модели с известными токенами
- **THEN** `record_usage` вызывается, а `get_usage` отдаёт накопленные значения для сессии

#### Scenario: Схема не меняется
- **WHEN** проверяется состав колонок `session_model_usage`
- **THEN** он совпадает с 0.13.0 (`session_id`, `model`, `task`, `tokens_in`, `tokens_out`, `calls`), новых колонок нет

### Requirement: Немедленная запись результатов инструментов

Результат вызова инструмента SHALL записываться в историю хода до следующего вызова модели, чтобы повтор вызова модели при сбое использовал уже сохранённый результат и не исполнял инструмент повторно.

#### Scenario: Повтор после сбоя модели
- **WHEN** инструмент выполнен, результат сохранён, а следующий вызов модели завершился сбоем и повторён
- **THEN** повтор использует сохранённый результат, инструмент повторно не исполняется

### Requirement: Ссылка из трассы на сообщение в истории хода

В 0.14 событие `tool_call` трассы SHALL ссылаться на сообщение через `message_id`/`message_ref` — позицию (индекс) сообщения в истории `AgentTurn.messages` на момент записи события. Стабильный идентификатор записи `SessionStore` в 0.14 MUST NOT вводиться (схема хранилища и контракт записи сообщений не меняются); ограничение зафиксировано явно.

#### Scenario: Поиск результата по ссылке в истории хода
- **WHEN** событие `tool_call` содержит `message_ref`
- **THEN** по этому индексу результат инструмента находится в списке сообщений хода, переданном в `TurnResult.messages` (в памяти хода); прямой ссылки на строку `SessionStore` нет

### Requirement: Метаданные журнала сообщений в state.db

`state.db` SHALL оставаться `SCHEMA_VERSION = 2`; схема MUST быть аддитивной: таблица `message_meta(message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE, session_id TEXT NOT NULL, source TEXT NOT NULL, channel TEXT, chat_type TEXT, chat_id TEXT, thread_id TEXT, author_id TEXT, author_name TEXT, created_at TEXT)` с индексами `idx_message_meta_session(session_id)` и `idx_message_meta_chat(channel, chat_id)` создаётся через `CREATE TABLE IF NOT EXISTS`. Таблица `messages` MUST NOT меняться (`ALTER` запрещён). `message_meta` SHALL писаться в той же транзакции, что и `add_message` (новый keyword-аргумент `meta`); `add_message` SHALL принимать опциональный `created_at`. Повторное открытие существующей v2-базы MUST быть идемпотентным.

#### Scenario: Версия схемы не меняется
- **WHEN** хранилище открыто после обновления до 0.19.0
- **THEN** `PRAGMA user_version == 2`, таблицы `message_meta`/`session_summaries`/FTS созданы, колонки `messages` прежние

#### Scenario: Метаданные пишутся атомарно с сообщением
- **WHEN** `add_message` вызван с `meta`
- **THEN** строка `message_meta` появляется вместе с сообщением; при сбое транзакции не сохраняется ни то, ни другое

#### Scenario: Повторное открытие v2
- **WHEN** существующая база 0.18.1 открывается повторно
- **THEN** открытие идёт без ошибок, данные сохранены

### Requirement: Хранение саммари сессий и FTS

`state.db` SHALL хранить саммари сессий в таблице `session_summaries(session_id TEXT PRIMARY KEY, source, source_key, platform, chat_type, chat_id, thread_id, summary TEXT NOT NULL, topics, participants, tools, files, links, open_questions, facts, first_at, last_at, message_count, last_message_id, created_at, updated_at)` и полнотекстовые индексы `session_summaries_fts USING fts5(summary, session_id UNINDEXED, source_key UNINDEXED)` и триграммный `session_summaries_fts_tri`. При недоступности триграммного индекса MUST происходить деградация без падения. Upsert саммари MUST обновлять FTS; поиск FTS MUST поддерживать фильтр по `source_key`.

#### Scenario: Саммари ищется FTS
- **WHEN** саммари сохранено upsert'ом
- **THEN** поиск по `session_summaries_fts` находит его, повторный upsert не создаёт дубль

#### Scenario: Триграммы недоступны
- **WHEN** сборка SQLite не поддерживает trigram
- **THEN** хранилище открывается и поиск работает по обычному FTS5

### Requirement: База памяти источников sources.db

Память источников SHALL храниться в отдельном файле `sources.db` в домашнем каталоге профиля (`paths.SOURCES_DB_NAME = "sources.db"`, `sources_database_path(home)`, `resolve_sources_path(profile)` → `<дом профиля>/sources.db`), с `PRAGMA user_version = 1`, WAL и `busy_timeout=5000`. Таблицы: `source_meta(key TEXT PRIMARY KEY, value TEXT)`; `sources(source_key TEXT PRIMARY KEY, platform, chat_type, chat_id, title, username, member_count INTEGER, first_seen, last_seen, message_count INTEGER DEFAULT 0, bot_added_at, bot_removed_at, chat_info_at, created_at, updated_at)`; `participants(source_key, user_id, name, username, first_seen, last_seen, message_count INTEGER DEFAULT 0, role TEXT DEFAULT 'unknown', PRIMARY KEY(source_key, user_id))`; `source_events(id INTEGER PRIMARY KEY AUTOINCREMENT, source_key, event, user_id, detail, at)`; `source_notes(id INTEGER PRIMARY KEY AUTOINCREMENT, source_key, key, value, at, updated_at, UNIQUE(source_key, key))`. Текст сообщений MUST NOT храниться в `sources.db`; значения редакциируются. Файл MUST NOT создаваться при `memory.sources.enabled: false`.

#### Scenario: Схема sources.db
- **WHEN** `SourceStore` открывает новый файл
- **THEN** `PRAGMA user_version == 1`, все пять таблиц на месте, режим WAL

#### Scenario: Файл не создаётся без включения
- **WHEN** `memory.sources.enabled: false` и память источника не используется
- **THEN** `sources.db` на диске не появляется

### Requirement: Привязка фактов памяти к источнику

`memory/memory.db` SHALL оставаться `schema_version = 2`: в `memory_records` добавляется nullable-колонка `source TEXT` идемпотентным `ALTER TABLE` с проверкой `PRAGMA table_info`, в JSONL — опциональное поле `"source"`. `Record.source` SHALL быть `Optional[str]`. `fingerprint_of(..., source="")` MUST включать `source` только если он непустой. Выборки `insert_record`/`migrate_jsonl`/`candidates`/`iter_active` SHALL принимать `allowed_sources`; старые записи без `source` MUST оставаться глобальными и совместимыми.

#### Scenario: Повторная миграция ничего не ломает
- **WHEN** база 0.18.1 без колонки `source` открывается дважды
- **THEN** колонка добавляется один раз, `schema_version` остаётся 2, старые записи читаются

#### Scenario: Фильтр по источнику
- **WHEN** запись сохранена с `source="max:group:-100"`
- **THEN** она не видна при `allowed_sources=[None, ""]` и видна при `allowed_sources=[None, "", "max:group:-100"]`

### Requirement: Очистка журнала, саммари и источников

Хранилище SHALL предоставлять методы очистки: `SessionStore.prune_journal(cutoff_iso)` (удаляет журнальные сообщения с `message_meta` и саммари старше cutoff, перестраивает FTS), удаление саммари/метаданных по источнику и полную очистку новых таблиц, `SourceStore.prune(cutoff)` и `forget_source`/`forget_all`. Операции забывания MUST NOT создавать отсутствующие базы файлов профиля и MUST возвращать нулевые счётчики для пустого профиля.

#### Scenario: Прунинг журнала
- **WHEN** выполнен `sessions prune --days N` и есть старые журнальные сообщения
- **THEN** старые сообщения/мета/саммари удалены, FTS перестроен, свежие на месте

#### Scenario: Забывание в пустом профиле
- **WHEN** забывание источника или `--all` выполнено в профиле без `state.db`/`sources.db`
- **THEN** возвращаются нули, новые файлы БД не создаются

