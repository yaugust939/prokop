# Tasks: prokop-w4-context-index

Ссылки: `proposal.md`, `design.md` (D1–D8). Раунд W4 — T0–T5, релиз — T6.

## 0. Change (T0)

- [x] 0.1 `openspec/changes/prokop-w4-context-index/`: `.openspec.yaml`, `proposal.md`, `design.md`, `tasks.md`
- [x] 0.2 Дельты: `specs/memory/spec.md` (инкрементальная индексация, надгробия забытого), `specs/agent-loop/spec.md` (сжатие контекста)
- [x] 0.3 `openspec validate prokop-w4-context-index --strict` → valid

## 1. Надгробия и индекс (T1)

- [x] 1.1 `store/tombstones.py`: DDL `forgotten_terms`, `record_term`, `record_all`, `load`, `suppresses`
- [x] 1.2 Нормализация терма через `fold`/`lexeme`/`tokens_of` из `prokop.memory.store` (импорт отложенный — иначе цикл `store.search → memory.__init__ → resolver → store.search`)
- [x] 1.3 `search.create_fts_tables` — только DDL (2 FTS + `forgotten_terms`), операторы по одному через `execute`
- [x] 1.4 `search.ensure_fts` — DDL + починка пустого индекса (контракт сохранён)
- [x] 1.5 `search.rebuild_fts` — фильтр надгробий, оба индекса в одной транзакции без `executescript`
- [x] 1.6 `search.index_message` — `create_fts_tables`, `DELETE` по `(session_id, position)`, `INSERT` если не подавлено, без `ensure_fts`, параметр `message_id`
- [x] 1.7 `tests/test_search_index.py`: идемпотентность, надгробия при `rebuild_fts` и на пути починки, граница `message_cutoff`

## 2. Индексация на записи сообщения (T2)

- [x] 2.1 `store/sessions.py`: `__init__` один раз вызывает `ensure_fts` (флаг `_fts_ready`), на сообщение — только проверка флага
- [x] 2.2 `store/sessions.py`: `add_message` в `BEGIN IMMEDIATE` — `INSERT messages` → `index_message(..., message_id=cur.lastrowid)` → счётчики сессии → `COMMIT`; при исключении `ROLLBACK` и `raise`
- [x] 2.3 `executescript` внутри транзакции не вызывается (DDL переведён на построчные `execute`)
- [x] 2.4 `mark_compacted`, `store/search.py` (API), `store/portability.py`, `tui/app.py` не тронуты
- [x] 2.5 `tests/test_store.py`: `add 'альфа' → search находит`; `add 'бета' → search находит без перестройки`; `COUNT(messages_fts) == 2`; откат при сбое индексации; починка при переоткрытии
- [x] 2.6 Приёмка: `pytest tests/test_store.py tests/test_search_index.py -q` → 31 passed; сквозная `add 'альфа' → 1, add 'бета' → 1, count == 2`

## 3. Надгробия при забывании (T3)

- [x] 3.1 `memory/resolver.py`: после `_forget_messages` — `record_term(fold(normalize_key(key)), cutoff)`; для `all=True` — `record_all(cutoff)`
- [x] 3.2 Надгробие пишется только если `state.db` существует (база не создаётся побочно)
- [x] 3.3 Упоминания «W4» убраны из докстрок `forget` и модуля
- [x] 3.4 `tests/test_memory_forget.py`: `forget → search_messages == [] → ensure_fts → == []`; повторный `forget → (0,0,0)` и одна строка надгробия; `--all` + сообщение, добавленное после, находится; `forget('город')` не глушит другие слова и основы
- [x] 3.5 Приёмка: `pytest tests/test_memory_forget.py -q` → 19 passed; `pytest tests/test_cli.py -k forget -q` → 3 passed

## 4. Сжатие контекста (T4)

- [x] 4.1 `loop/compressor.py`: граница головы не режет пару `assistant.tool_calls → tool`
- [x] 4.2 `loop/compressor.py`: `tail_count = n - middle_end` после сдвига, без дублей
- [x] 4.3 `loop/compressor.py`: `SUMMARY_PREFIX`, `MAX_COMPRESSION_ATTEMPTS`, сигнатура `compress_context` сохранены; дефолт попыток в `turn.py` — ссылка на `MAX_COMPRESSION_ATTEMPTS` (второго литерала нет)
- [x] 4.4 `loop/turn.py`: параметры `compress_after_messages`/`compress_head`/`compress_tail`/`compress_max_attempts`/`summarizer`
- [x] 4.5 `loop/turn.py`: `_maybe_compress()` в начале итерации до `_call_model`; триггер 60 / попытки < 3 / непустой план
- [x] 4.6 `loop/turn.py`: после сжатия `len(new) < len(old)`; исключение → warning и ход на несжатой истории
- [x] 4.7 `loop/turn.py`: `system_prompt_state` не трогается, сжатая история уходит в `_api_messages`
- [x] 4.8 `tests/test_turn_compression.py`, дополнение `tests/test_loop.py`
- [x] 4.9 Приёмка: `59 → нет сводки`, `60 → ровно 1`, пары не разрезаны, sha256 промпта стабилен

## 5. Спеки и CHANGELOG (T5)

- [x] 5.1 `openspec/specs/memory/spec.md`: «Инкрементальная индексация сообщений», «Надгробия забытого»; снята фраза «надгробия — следующий этап» из «Полного забывания»
- [x] 5.2 `openspec/specs/agent-loop/spec.md`: «Сжатие контекста» (порог 60, head 2/tail 8, пары, `[CONTEXT SUMMARY]: `, промпт не меняется, сбой не роняет ход)
- [x] 5.3 `CHANGELOG.md`: запись W4 в `[Unreleased] → Добавлено`
- [x] 5.4 `openspec/changes/prokop-w4-context-index/**` не менялся на этом шаге
- [x] 5.5 Приёмка: `openspec validate --all --strict` rc0; `pytest tests -q` → 962 passed

## 6. Релиз (T6)

- [x] 6.1 `src/pyproject.toml` и `src/prokop/__init__.py` → `0.2.0`
- [x] 6.2 `CHANGELOG.md`: пустой `[Unreleased]`, секция `0.2.0 - 2026-12-13` без потерь (W4, W3, W2 recall и ранее накопленное)
- [x] 6.3 Change перенесён в `openspec/changes/archive/2026-12-13-prokop-w4-context-index` (дельты уже в main-спеках, архив не переприменяется)
- [x] 6.4 Приёмка: `prokop.__version__ = 0.2.0`, `tests/test_version.py` passed, `pytest tests -q` → 962 passed, `openspec validate --all --strict` rc0

## 7. Вне раунда

- [ ] 7.1 Конфиг-выключатель сжатия (секция `loop.context` или аналог в `config.py`) — сейчас только параметры `AgentTurn`
- [ ] 7.2 Выравнивание удаления строк индекса сообщений по основам (сегодня `forget` ищет триграммами и цепляет подстроки)
- [ ] 7.3 Провайдер суммаризации из конфигурации и CLI-флаг порога сжатия
