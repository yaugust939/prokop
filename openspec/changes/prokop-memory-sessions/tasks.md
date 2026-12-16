# Tasks — prokop-memory-sessions (0.19.0)

- [x] T01. **Конфиг, пути, редакция (S).** `src/prokop/memory/settings.py`
  (`SessionsConfig`, `SourcesConfig`, строгий разбор, зажим диапазонов),
  `src/prokop/memory/redact.py` (`redact_for_storage`), `src/prokop/config.py`
  (`MemoryConfig.sessions/sources`, `from_dict`), `src/prokop/paths.py`
  (`SOURCES_DB_NAME`, `sources_database_path`, `resolve_sources_path`),
  `src/tests/test_memory_sessions_config.py`. Проверка:
  `python -m pytest tests/test_memory_sessions_config.py -q` → passed;
  дефолты `enabled=false`; неверный тип → `ConfigError`;
  `redact_for_storage("token=abc user@mail.ru")` маскирует.

- [x] T02. **OpenSpec change (S).**
  `openspec/changes/prokop-memory-sessions/{proposal.md,design.md,tasks.md,specs/memory/spec.md,specs/store/spec.md,specs/gateway/spec.md,specs/cli/spec.md,.openspec.yaml}`;
  код не менять. Проверка: `openspec validate --all --strict` → valid.

- [x] T03. **Store/journal (M).** `src/prokop/store/journal.py` (`TurnJournal`:
  запись хода, suffix после history, редакция/лимиты, `ensure_session`, meta,
  `delegate→subagent`, опциональный `summary_updater`),
  `src/tests/test_store_journal.py`; `store/sessions.py` (аддитивные
  `message_meta`, `session_summaries`, FTS; `ensure_session`,
  `add_message(..., meta=None, created_at=None)`, summary/query/delete/prune;
  `SCHEMA_VERSION = 2`), `store/search.py` (FTS саммари + поиск журнала).
  НЕ трогать `memory/*`, `cli/*`. Проверка: `pytest tests/test_store_journal.py
  tests/test_store.py tests/test_search_index.py tests/test_memory_forget.py -q`
  → passed; `PRAGMA user_version == 2`; повторное открытие v2 идемпотентно.

- [x] T04. **Память источников (M).** `src/prokop/memory/sources.py`
  (`SourceStore`, `SourceMemory`: `source_key`, `observe_event`,
  `record_system_event`, `apply_chat_info`, `needs_chat_info`, `set_note`,
  `notes`, `get_source`, `list_sources`, `forget_source`, `forget_all`,
  `prune`, `render_card`), `src/tests/test_memory_sources.py`. НЕ трогать
  `memory/store.py`, `memory/file_provider.py`, `gateway/*`. Проверка: passed;
  переживает рестарт; `render_card` ≤ бюджета, редакция; `forget_source` чистит
  все 4 таблицы; без текста сообщений.

- [x] T05. **Саммари и recall (M).** `src/prokop/memory/session_summary.py`
  (`SessionSummaryData`, `summarize`, `update_session_summary`),
  `src/prokop/memory/recall.py` (`parse_time_window`, `recall`,
  `format_recall_block`, scope), `src/tests/test_memory_summary.py`,
  `src/tests/test_memory_recall.py`. НЕ трогать `store/*`, `gateway/*`, `cli/*`.
  Проверка: passed; `summarize` дважды одинаковая строка; разделы;
  `parse_time_window("что делал 3 дня назад", now, "UTC")` → сутки `now-3d`.

- [x] T06. **Gateway origin/observe (M).** `src/prokop/gateway/origin.py`
  (`TurnOrigin`, `bind_turn_origin`/`current_turn_origin`/`reset_turn_origin`,
  `origin_from_session_key`), `src/tests/test_gateway_origin.py`,
  `src/tests/test_gateway_source_memory.py`; `gateway/events.py`
  (`Author.username=None`, `SystemEvent`), `gateway/max.py` (`observe_update`,
  `username`; `normalize` НЕ менять), `gateway/telegram.py` (`username`,
  `observe_update`), `gateway/vk.py` (`observe_update=None`),
  `gateway/runtime.py` (опциональный `source_memory`, `observe_update`,
  `observe_event` до адресации, `chat_info` один раз, bind origin,
  дренаж — обновить саммари). НЕ трогать `gateway/config.py`, `auth.py`,
  `commands.py`, `engine.py`, `chat_scope.py`, `tools/toolsets.py`,
  `tools/chat_file.py`. Проверка: MAX-группа MockTransport, 2 сообщения от
  2 авторов → `sources.title`, `message_count=2`, 2 участника; `chat_info`
  ровно 1 вызов; `normalize(bot_added) is None`; `bot_added_at`/событие.

- [x] T07. **Scoped-факты (M).** `src/tests/test_memory_scoped.py`;
  `memory/store.py` (nullable `source` идемпотентным ALTER,
  `insert_record`/`migrate_jsonl`/`candidates`/`iter_active` с
  `allowed_sources`, `fingerprint_of(..., source="")`, counts),
  `memory/resolver.py` (`Record.source`, `as_mapping`, `_matches` не ломать),
  `memory/retrieval.py` (проброс). НЕ трогать `file_provider.py`,
  `factory.py`. Проверка: passed; `source="max:group:-100"` не видна в
  `allowed_sources=[None,""]`, видна при своём; `schema_version == 2`.

- [x] T08. **File provider/factory (M).** `src/tests/test_memory_provider_sessions.py`;
  `memory/file_provider.py` (`init` читает scope/session; `prefetch_parts`
  добавляет карточку источника и recall; фильтр фактов по scope; `memory_save`
  scope в gateway-чате; при `sources.enabled` инструменты
  `source_note`/`source_read`; `forget`/`forget_source`), `memory/factory.py`
  (передать `SessionsConfig`/`SourcesConfig`, пути `state.db`/`sources.db`, не
  создавать файлы при выключенных секциях). НЕ трогать `store/*`, `cli/*`,
  `gateway/*`. Проверка: passed; по умолчанию имена инструментов
  `{memory_save,memory_search,memory_forget}` и prefetch как 0.18.1; при
  enabled в группе prefetch содержит «Источник:»/«Из прошлых сессий:», не
  содержит чужую группу; `source_note` вне чата — JSON error.

- [x] T09. **CLI wiring и TUI (M).** `src/tests/test_journal_cli_wiring.py`,
  `src/tests/test_tui_journal.py`; `cli/commands.py` (`run_turn_once`: init
  памяти с session_id/home/platform/agent_context; `TurnJournal.record_turn`/
  summary updater при enabled; `_turn_async`; `_record_turn_usage(...,
  session_id=...)`; `_chat_async` `source="chat"`; `_gateway_run_turn` читает
  origin; `_build_gateway_runtime`/`gateway_run` подключают `SourceMemory` и
  закрывают), `tui/app.py` (при enabled не писать вручную, `source="tui"`;
  при disabled как было). НЕ трогать `cli/main.py`, `memory/*`, `gateway/*`.
  Проверка: passed; enabled: все источники пишут с meta, одна сессия на CLI
  turn; disabled: TUI `["user","assistant"]` и
  `test_turn_records_usage_in_store` зелёные; сломанный
  `session_store_factory` не роняет ход.

- [x] T10. **CLI команды (M).** `src/tests/test_cli_memory_sessions.py`,
  `src/tests/test_cli_sources.py`; `cli/main.py` (парсеры `sessions
  summary|recall|prune`, `memory sources list|show|note`, `memory forget
  --source/--platform/--purge`), `cli/commands.py` (`sessions_summary`,
  `sessions_recall`, `sessions_prune`, `sessions_show/list` + meta/summary,
  `memory_search` + журнал/саммари без изменения `count`, `memory_forget` +
  `--source`/`--purge`/очистка новых таблиц, `memory_sources_*`, чек `doctor`
  read-only). НЕ трогать `memory/*`, `store/*`, `gateway/*`. Проверка: passed;
  `sessions recall "что делал 3 дня назад" --json` возвращает сессию
  3-дневной давности; `memory search` видит журнал при прежнем `count`;
  `memory forget --all --json` сохраняет `removed == {jsonl,index,messages}`;
  `memory forget --source` чистит; `doctor` exit 0 и не создаёт БД.

- [x] T11. **Приёмка (тестировщик, M).** `src/tests/test_acceptance_memory_019.py`
  (все источники ходов, идемпотентность, детерминизм саммари, «3 дня назад»,
  MAX-группа через MockTransport + рестарт, изоляция групп, редакция/логи,
  лимиты, opt-in/0.18-совместимость, отсутствие сети). Код не править — при
  дефекте вернуть кодеру. Приёмка: `pytest tests -q` → **4117 passed,
  3 skipped, 0 failed** (собрано 4120; +211 к 0.18.1).

- [x] T12. **Доки и версия (M).** `docs/EVOLUTION.md` (запись 19 / 0.19.0,
  пункт 8 «Session recall…», порядок строк таблицы «Этапы»: 16, 17, 18, 18.1,
  19), `docs/PRODUCT_SPEC.md` (версия 0.19.0, новые разделы, недостающие
  блоки `learning`, `orchestrator`, `routing`, `voice`, `checkpoints`,
  `security`, `tui`, `mcp`), `docs/GUIDE.md`, `CHANGELOG.md`
  `[0.19.0] - 2026-12-17`, `README.md`, `BACKLOG.md`, `docs/ROADMAP.md`,
  `docs/PARITY.md`, версии в `src/prokop/__init__.py` и `src/pyproject.toml`
  → `0.19.0`. Код логики/тесты не трогать.

- [ ] T13. **Интегратор (S).** Синхронизация спек, архив change, bench publish,
  тег `v0.19.0`.
