# Change: prokop-memory-sessions

## Why

В 0.18.1 память PROKOP — это факты и дайджесты в `memory.jsonl`/`memory.db`; история переписки живёт в `state.db`, но не связана с источником (CLI, чат, TUI, задача, гейтвей), не сводится в саммари и не поднимается в следующий ход как «что мы уже делали». В групповых чатах агент не помнит, что это за чат и кто в нём, а факты, сказанные в одной группе, могут всплыть в личке или в другой группе.

Релиз 0.19.0 «Память 3.0» добавляет три опциональных (opt-in) слоя: журнал сообщений с метаданными источника, детерминированные саммари сессий с recall и впрыском, память источников (карточка чата, участники, заметки). По умолчанию обе секции выключены, поведение 0.18.1 сохраняется байт-в-байт.

## What Changes

- **Журнал сообщений.** `run_turn_once` (единая точка для CLI turn, chat, gateway, TUI, tasks) при `memory.sessions.enabled: true` и `journal: true` пишет новые сообщения хода (`user`/`assistant`/`tool`) в `state.db` с метаданными источника в аддитивной таблице `message_meta` (та же транзакция `add_message`, схема `state.db` остаётся v2). Текст редакциируется, длины ограничены (`message_max_chars`, `tool_summary_chars`), `delegate` идёт как `source="subagent"`. Запись best-effort и не роняет ход.
- **Саммари сессий.** Без LLM, детерминированно: `memory/session_summary.py` собирает `SessionSummaryData` с фиксированными разделами (Сессия, Источник, Период, Тема, Участники, Что сделано, Открытые вопросы, Факты) в пределах `summary_max_chars=1200` и хранит в `session_summaries` + FTS5 (обычный и триграммный). Триггеры: после записи хода, `sessions summary <id> [--refresh]`, дренаж гейтвея, ленивая сборка в recall.
- **Recall и впрыск.** `memory/recall.py` разбирает временные окна (сегодня/вчера/позавчера/«N дней назад»/неделю назад/ISO-дата), ищет саммари и сообщения с учётом scope (`ALL`, `LOCAL`, `source_key`), форматирует блок «Из прошлых сессий:» в пределах `recall_budget_chars=800`. `FileMemoryProvider.prefetch_parts` добавляет карточку источника, recall и факты с фильтром scope; всё заворачивается существующим `inject_into_user_message` в `<memory-context>`, системный промпт не меняется.
- **Память источников.** Новый файл `sources.db` (`PRAGMA user_version = 1`, WAL): `sources`, `participants`, `source_events`, `source_notes`, `source_meta`. `source_key = "<platform>:<chat_type>:<chat_id>"`. Гейтвей вызывает `SourceMemory.observe_event` на каждое нормализованное событие до фильтра адресации; `chat_info` запрашивается не более одного раза на источник (группы/каналы, не чаще 24 ч, таймаут 5 с); `observe_update` даёт `bot_added`/`bot_removed`. Текст сообщений в `sources.db` не хранится. Инструменты `source_note`/`source_read` появляются только при `memory.sources.enabled: true` (имена инструментов памяти по умолчанию не меняются).
- **Scope и приватность.** При `memory.sources.enabled` факт из gateway-чата сохраняется с `source=current_source_key` (nullable `source` в `memory_records` идемпотентным `ALTER TABLE`, `schema_version` остаётся 2). Поиск/предзагрузка/кандидаты фильтруются `allowed_sources`: группа/канал/ЛС видят только свои и глобальные факты, CLI/TUI/chat — только глобальные. В логах нет секретов и текста сообщений.
- **Ретенция и забывание.** `sessions prune --days N` / `SourceStore.prune(cutoff)` по `retention_days` (0 — выкл.), авто best-effort не чаще раза в сутки. `memory forget <key>` дополняется пересборкой саммари; `memory forget --source <key|chat_id>` чистит источник, участников, события, заметки, его журнал/саммари и scoped-факты; `memory forget --all` сохраняет W2-семантику (`removed == {"jsonl","index","messages"}`, `messages.content` не удаляется) и чистит новые таблицы; `--purge` физически удаляет журнал.
- **CLI.** `sessions summary|recall|prune`, `memory sources list|show|note`, `memory forget --source/--platform/--purge`, `memory search` дополнительно ищет по журналу и саммари (не меняя `count` записей памяти), `doctor` остаётся read-only.
- **Конфигурация.** `MemoryConfig` получает `sessions: SessionsConfig` и `sources: SourcesConfig` со строгим разбором (`ConfigError` на неизвестный ключ/неверный тип, зажим диапазонов); дефолты `enabled=false`.

## Capabilities

### New Capabilities

Нет: все изменения расширяют существующие capability (`memory`, `store`, `gateway`, `cli`).

### Modified Capabilities

- `memory`: журнал/саммари/recall, память источников и scope, настройки `memory.sessions`/`memory.sources`, редакция, ретенция и забывание.
- `store`: аддитивные таблицы `message_meta`, `session_summaries` (+ FTS) и метаданные сообщений без подъёма версии схемы `state.db`; база `sources.db`; `memory_records.source`.
- `gateway`: наблюдение источника (`observe_event`/`observe_update`), `chat_info`, происхождение хода (`TurnOrigin`) для журнала.
- `cli`: подкоманды `sessions`, `memory sources`, расширение `memory forget`/`memory search`.

## Impact

- **Код:** `src/prokop/memory/{settings,redact,recall,session_summary,sources,store,resolver,retrieval,file_provider,factory}.py`, `src/prokop/store/{sessions,journal,search}.py`, `src/prokop/gateway/{origin,events,max,telegram,vk,runtime}.py`, `src/prokop/cli/{main,commands}.py`, `src/prokop/tui/app.py`, `src/prokop/config.py`, `src/prokop/paths.py`.
- **Тесты:** новые `test_memory_sessions_config.py`, `test_store_journal.py`, `test_memory_sources.py`, `test_memory_summary.py`, `test_memory_recall.py`, `test_gateway_origin.py`, `test_gateway_source_memory.py`, `test_memory_scoped.py`, `test_memory_provider_sessions.py`, `test_journal_cli_wiring.py`, `test_tui_journal.py`, `test_cli_memory_sessions.py`, `test_cli_sources.py`, `test_acceptance_memory_019.py`.
- **Документация:** `docs/EVOLUTION.md`, `docs/PRODUCT_SPEC.md`, `docs/GUIDE.md`, `CHANGELOG.md`, `README.md`, `BACKLOG.md`, `docs/ROADMAP.md`, `docs/PARITY.md`; версия `0.19.0` в `src/prokop/__init__.py` и `src/pyproject.toml` (задача T12).
- **Не трогаем:** `src/prokop/loop/system_prompt.py`, `gateway/config.py`, `gateway/auth.py`, `gateway/engine.py`, `gateway/commands.py`, `gateway/chat_scope.py`, `tools/toolsets.py`, `tools/chat_file.py`; зависимости не добавляются; тесты без сети.

## Non-Goals

- LLM-саммаризация, embeddings, rerank, семантический/векторный поиск.
- Web-UI и TUI-экраны для источников/саммари (только CLI и впрыск в ход).
- Межпрофильный обмен, синхронизация и экспорт источников.
- Отдельные сессии субагентов: в журнал родителя попадает tool-сводка `delegate` с `source="subagent"`.
- Автоматические сетевые вызовы списков участников/ролей сверх одного `chat_info` на новый источник (роли — `unknown`).
- Управление участием/модерацией, ответы голосом, медиа-источники.
- Изменение `SCHEMA_VERSION` `state.db` до v3 и `ALTER` таблицы `messages`; изменение схемы инструментов памяти по умолчанию.
