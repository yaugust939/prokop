# Design — PROKOP 0.19.0 «Память 3.0»

## Контекст

0.18.1 хранит постоянные факты/дайджесты в `memory/memory.jsonl` и индекс `memory/memory.db` (`schema_version=2`), а историю сообщений — в `state.db` (`PRAGMA user_version=2`, FTS5 `messages_fts`/`messages_fts_tri`). Связи «сообщение → источник» нет: `messages` не знает ни канала, ни чата, ни автора. Саммари сессий и recall отсутствуют; `memory_save` пишет глобальные факты без привязки к чату.

Релиз добавляет три слоя, все opt-in:

1. журнал сообщений с метаданными источника (`memory.sessions.enabled`);
2. детерминированные саммари сессий и recall с впрыском;
3. память источников (`memory.sources.enabled`) и scope фактов.

## Решения

### Схема хранения без v3

`SCHEMA_VERSION` `state.db` остаётся `2`. Новые таблицы создаются аддитивно в `_SCHEMA` через `CREATE TABLE IF NOT EXISTS`:

- `message_meta(message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE, session_id TEXT NOT NULL, source TEXT NOT NULL, channel TEXT, chat_type TEXT, chat_id TEXT, thread_id TEXT, author_id TEXT, author_name TEXT, created_at TEXT)` + индексы `idx_message_meta_session(session_id)`, `idx_message_meta_chat(channel, chat_id)`;
- `session_summaries(session_id TEXT PRIMARY KEY, source TEXT, source_key TEXT, platform TEXT, chat_type TEXT, chat_id TEXT, thread_id TEXT, summary TEXT NOT NULL, topics TEXT, participants TEXT, tools TEXT, files TEXT, links TEXT, open_questions TEXT, facts TEXT, first_at TEXT, last_at TEXT, message_count INTEGER, last_message_id INTEGER, created_at TEXT, updated_at TEXT)`;
- `session_summaries_fts USING fts5(summary, session_id UNINDEXED, source_key UNINDEXED)` и `session_summaries_fts_tri` (trigram; при недоступности — деградация без падения).

Таблица `messages` не меняется. `message_meta` пишется в той же транзакции `add_message` (новый keyword-аргумент `meta`); `add_message` получает опциональный `created_at`.

`memory/memory.db` — `schema_version` остаётся `2`: в `memory_records` добавляется nullable `source TEXT` идемпотентным `ALTER TABLE` (проверка `PRAGMA table_info`), в JSONL — опциональное `"source"`. `fingerprint_of(..., source="")` включает `source`, только если он непустой. `Record.source: Optional[str]`.

`memory/sources.db` — новый файл, `PRAGMA user_version = 1`, WAL, `busy_timeout=5000`:

- `source_meta(key TEXT PRIMARY KEY, value TEXT)`;
- `sources(source_key TEXT PRIMARY KEY, platform, chat_type, chat_id, title, username, member_count INTEGER, first_seen, last_seen, message_count INTEGER DEFAULT 0, bot_added_at, bot_removed_at, chat_info_at, created_at, updated_at)`;
- `participants(source_key, user_id, name, username, first_seen, last_seen, message_count INTEGER DEFAULT 0, role TEXT DEFAULT 'unknown', PRIMARY KEY(source_key, user_id))`;
- `source_events(id INTEGER PRIMARY KEY AUTOINCREMENT, source_key, event, user_id, detail, at)`;
- `source_notes(id INTEGER PRIMARY KEY AUTOINCREMENT, source_key, key, value, at, updated_at, UNIQUE(source_key, key))`.

`source_key = "<platform>:<chat_type>:<chat_id>"` (тред в ключ не входит). Пути: `paths.SOURCES_DB_NAME="sources.db"`, `sources_database_path(home)`, `resolve_sources_path(profile)` → `<дом профиля>/sources.db`.

### Журнал сообщений

- Роли: `user`, `assistant`, `tool` (system/reasoning не пишутся).
- Контент: `user` — оригинальный ввод (не `<memory-context>`), `redact_for_storage`, лимит `message_max_chars=20000`; `assistant` — текст + сокращённые отредактированные `tool_calls` (id/name/arguments превью); `tool` — сводка результата (одна строка, `tool_summary_chars=600`, редакция), поля `tool_name`, `tool_call_id`; для `delegate` — `source="subagent"`.
- Источники: `cli` (turn), `chat`, `tui`, `gateway`, `task`, `graph`, `subagent`; каналы: `max|telegram|vk` у gateway, `cli|local` у локальных.
- Точка записи: `run_turn_once` — единая для CLI turn, chat, gateway, TUI, tasks; включается при `memory.sessions.enabled: true` и `journal: true`. Best-effort: ошибка → WARNING без текста, ход не падает.
- Новые сообщения: suffix `result.messages` после последнего объекта из переданной `history` (по идентичности); для FakeTurn/пустых — fallback `prompt` (user) + `result.final_response` (assistant). При `resume` новый user не добавляется.
- Сессия: `SessionStore.ensure_session(session_id, source=..., model=...)` идемпотентно; `_turn_async` при включённом журнале создаёт сессию до хода и передаёт `session_id`; `_record_turn_usage` пишет usage в ту же сессию; TUI при enabled не пишет вручную (один писатель — журнал), при disabled — старое поведение; gateway — строка `sessions` с `id = session_key`.
- Gateway-метаданные: `GatewayRuntime._accept` после `normalize` и до фильтра `is_addressed` вызывает `SourceMemory.observe_event(event)` (best-effort); `Gateway._process` связывает `TurnOrigin` ContextVar вокруг `gateway.handle(event)`; `run_turn_once` читает `current_turn_origin()` (для `resume_pending` — fallback `origin_from_session_key`). Не-gateway пути: origin локально (`source`, `channel=cli|local`, `chat_type=local`).
- Поиск: существующие `messages_fts`/`messages_fts_tri`; `memory search` CLI дополнительно ищет по журналу и саммари (не меняя `count` записей памяти).
- Лимиты: `message_max_chars`, `tool_summary_chars`, `max_messages_per_session`, `retention_days` (0 — выкл.). `SessionStore.prune_journal(cutoff_iso)`, CLI `sessions prune --days N`.

### Саммари (без LLM, детерминированно)

`memory/session_summary.py`: `summarize(session, messages, meta, *, max_chars=1200) -> SessionSummaryData` — чистая, без сети/модели/часов. Разделы фиксированного порядка:

```
Сессия: <session_id>
Источник: <channel/chat_type/chat_id | source> <title, если известен>
Период: <first_at> .. <last_at>; сообщений: N
Тема: <первые 1–2 запроса user, по 160 символов>; ключевые слова: <топ-8>
Участники: <name (user_id; сообщений N), ... | —>
Что сделано: инструменты: <tool×N, ...>; файлы: <path, ...>; ссылки: <url, ...>
Открытые вопросы: <вопросы user без ответа + маркеры «TODO/не завершено/осталось/следующий шаг», ошибки инструментов | нет>
Факты: <memory_save key=value из tool_calls / значения из tool-сводок | —>
```

Тема: первые user-сообщения + частотные токены (`tokens_of`/`lexeme`, стоп-лист). Что сделано: счётчики `tool_name` + пути/URL регулярками, дедуп, ≤10/≤5. Открытые вопросы: user-сообщения с `?` без последующего assistant-ответа; маркеры; количество tool-ошибок. Факты: `memory_save` из `tool_calls` (key/value превью), редакция; ≤5. Бюджет `summary_max_chars=1200`. Хранение: upsert `session_summaries` + FTS. Триггеры: после записи хода (`TurnJournal` → `update_summary`, best-effort), `sessions summary <id> [--refresh]`, при дренаже gateway, ленивая сборка в recall.

### Recall и впрыск

`memory/recall.py`:

- `parse_time_window(query, now, tz)`: RU/EN — сегодня/today, вчера/yesterday, позавчера, «N день/дня/дней назад», «неделю назад», «N недель назад», «на прошлой неделе», ISO `YYYY-MM-DD` → локальные сутки через `timeutil.now`, перевод в UTC.
- `recall(store, query, *, scope, now, tz_name, limit=5)`: окно → саммари, пересекающие окно (или сообщения в окне + ленивое саммари); иначе FTS по `session_summaries_fts` + `messages_fts`, ранжирование совпадение+свежесть, дедуп по `session_id`. `scope`: `ALL` (CLI оператор), `LOCAL` (`source_key IS NULL` — CLI/TUI/chat), `source_key` (gateway-чат).
- `format_recall_block(hits, max_chars)` → `Из прошлых сессий:\n- YYYY-MM-DD (source_key, N сообщ.): Тема: …; Что сделано: …` (редакция, `recall_budget_chars=800`).
- Впрыск: `AgentTurn._prologue` не меняется; `FileMemoryProvider.prefetch_parts(query)` добавляет части: карточку источника (для групп/каналов; ЛС при `inject_dm: true`, `prompt_budget_chars=600`), блок прошлых сессий (`recall_budget_chars=800`), факты/дайджесты с фильтром scope. Всё заворачивается существующим `inject_into_user_message` в `<memory-context>`; промпт байт-стабилен.

### Scope и приватность

- `memory_save` при `memory.sources.enabled`: в gateway-чате — `source=current_source_key` (JSONL + `memory_records.source`); вне gateway — глобальный факт.
- `memory_search`/`prefetch`/`candidates`/`iter_active` — `allowed_sources`: группа/канал/ЛС `{None, "", current_source_key}`; CLI/TUI/chat `{None, ""}`; операторский CLI `memory search` — без фильтра. Старые вызовы без фильтра возвращают всё.
- Саммари в `prefetch`: группа/канал — только `source_key == current`; `LOCAL` — `source_key IS NULL`; ЛС — `NULL` + текущий DM.
- В `sources.db` НЕ хранится текст сообщений: только id/имя/username, счётчики, метки, события, заметки. Редакция секретов/ПДн; логи без текста сообщений и токенов.

### Память источника

- Автозаполнение из gateway (`memory.sources.enabled`): `observe_event` на каждый нормализованный `InboundEvent` в `GatewayRuntime._accept` до фильтра адресации (upsert `sources`/`participants`, `first_seen`/`last_seen`/`message_count`, `Author.username` — опционально, заполняется MAX/Telegram); `observe_update` (новый опциональный метод адаптера, `normalize` НЕ меняется): MAX `bot_added`/`bot_removed` → `SystemEvent` (chat_id, chat_type, title, member_count, at), Telegram `my_chat_member`/`chat_member` — аналогично, VK — `None`; `chat_info` один раз на источник (группа/канал; ЛС пропускается) в `_process` перед ходом, `asyncio.wait_for(..., 5s)`, best-effort, повтор не чаще 24 ч; `resume_pending` — origin из `parse_session_key`; CLI/TUI в `sources.db` не регистрируются.
- Модель: источник (`source_key`, platform, chat_type, chat_id, title, username, member_count, first_seen, last_seen, message_count, bot_added_at, bot_removed_at, chat_info_at); участник (user_id, name, username, first_seen, last_seen, message_count, role="unknown"); события; заметки.
- Инструменты агента (только при `memory.sources.enabled`, имена по умолчанию не меняются): `source_note(key, value)` — заметка о текущем чате (вне gateway — ошибка); `source_read(query?, limit?)` — карточка+участники+заметки текущего чата. Через `FileMemoryProvider.handle_tool_call`, только `current_source_key`, редакция.
- CLI: `memory sources list`, `memory sources show <source_key|chat_id> [--platform]`, `memory sources note <source_key|chat_id> <key> <value>`; `memory forget --source`; `memory forget --all [--purge]`.
- Впрыск: карточка источника + участники (топ по `last_seen`/`message_count`, ≤ `max_participants_in_prompt=10`); группы/каналы обязательно при `inject: true`, ЛС — при `inject_dm: true`.

### Ретенция и забывание

`memory.sessions.retention_days`/`memory.sources.retention_days` (0 — выкл.): `SessionStore.prune_journal(cutoff)`, `SourceStore.prune(cutoff)`, авто best-effort не чаще раза в сутки + CLI `sessions prune`. `memory forget <key>`: существующее W2 + удаление/пересборка саммари с ключом; `removed` остаётся прежним, новые поля — отдельно. `memory forget --source <source_key|chat_id> [--platform]`: чистит источник/участников/события/заметки, сообщения/`message_meta`/саммари источника, scoped-факты; при отсутствии файлов — нули без создания БД. `memory forget --all`: W2-семантика (`removed == {"jsonl","index","messages"}`, `messages.content` не удаляется) + очистка `session_summaries`/FTS, `message_meta`, `sources.db`; `--purge` дополнительно физически удаляет журнальные messages/meta/саммари.

### Конфигурация (opt-in, дефолты = 0.18.1)

```yaml
memory:
  provider: file
  options: { ... }
  sessions:
    enabled: false
    journal: true
    summaries: true
    summary_max_chars: 1200
    recall_limit: 5
    recall_budget_chars: 800
    tool_summary_chars: 600
    message_max_chars: 20000
    max_messages_per_session: 5000
    retention_days: 0
  sources:
    enabled: false
    inject: true
    inject_dm: false
    prompt_budget_chars: 600
    max_participants_in_prompt: 10
    max_sources: 500
    max_participants: 2000
    chat_info: true
    retention_days: 0
```

`Config.from_dict` принимает `memory.sessions`/`memory.sources`; строгий разбор в `memory/settings.py` (неизвестный ключ/неверный тип → `ConfigError`, значения зажимаются в диапазоны; булевы строго `bool`). Без новых ключей `enabled=false` — ни новых записей, ни новых инструментов, `tool_schemas()` прежний `{memory_save, memory_search, memory_forget}`.

Композиция редакции: `memory/redact.py::redact_for_storage(text, *, max_chars=None)` = `learning.redact.redact` (ПДн + базовая маскировка) → `security.redact.make_scrubber()` (секреты/поля) → опциональное усечение после маскировки с маркером `…`.

## Волны

| Волна | Задачи | Зависимости |
|---|---|---|
| W0 | T01 (config/paths/redact), T02 (openspec change) | — |
| W1 | T03 (store/journal), T04 (memory/sources) | T01 |
| W2 | T05 (summary+recall), T06 (gateway origin/observe) | T01, T03 / T04 |
| W3 | T07 (memory scoped), T09 (CLI wiring+TUI) | T01, T05 / T03, T05, T06 |
| W4 | T08 (file_provider/factory), T10 (CLI commands) | T04, T05, T07 / T03, T04, T05, T09 |
| W5 | T11 (тестировщик: приёмка) | T08, T10 |
| W6 | T12 (доки/версия) | T11 |
| W7 | T13 (интегратор) | T12 |

## Риски и компромиссы

- Схема `state.db` не поднимается до v3: новые таблицы только аддитивны, старые БД открываются идемпотентно; при отсутствии включённых секций файлы `sources.db` не создаются.
- Запись журнала best-effort: сбой журнала не должен ронять ход; в логах только тип ошибки без текста сообщения.
- FTS5 триграммы могут отсутствовать в сборке SQLite — деградация до обычного FTS без падения.
- Строгий конфиг: `enabled: "yes"` — ошибка, а не тихое включение; числовые значения зажимаются в диапазоны.
