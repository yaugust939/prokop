# Tasks: prokop-w4-context-index

Ссылки: `proposal.md`, `design.md` (D1–D6). Границы раунда W4 — T0, T1, T4.

## 0. Change (T0)

- [x] 0.1 `openspec/changes/prokop-w4-context-index/`: `.openspec.yaml`, `proposal.md`, `design.md`, `tasks.md`
- [x] 0.2 Дельты: `specs/memory/spec.md` (инкрементальная индексация, надгробия забытого), `specs/agent-loop/spec.md` (сжатие контекста)
- [x] 0.3 `openspec validate prokop-w4-context-index --strict` → valid

## 1. Надгробия и индекс (T1)

- [x] 1.1 `store/tombstones.py`: DDL `forgotten_terms`, `record_term`, `record_all`, `load`, `suppresses`
- [x] 1.2 Нормализация терма через `fold`/`lexeme`/`tokens_of` из `prokop.memory.store` (импорт, без цикла)
- [x] 1.3 `search.create_fts_tables` — только DDL (2 FTS + `forgotten_terms`)
- [x] 1.4 `search.ensure_fts` — DDL + починка пустого индекса (контракт сохранён)
- [x] 1.5 `search.rebuild_fts` — фильтр надгробий, оба индекса в одной транзакции без `executescript`
- [x] 1.6 `search.index_message` — `create_fts_tables`, `DELETE` по `(session_id, position)`, `INSERT` если не подавлено, без `ensure_fts`
- [x] 1.7 `tests/test_search_index.py`: идемпотентность, надгробия при `rebuild_fts`, граница `message_cutoff`

## 2. Сжатие контекста (T4)

- [x] 2.1 `loop/compressor.py`: граница головы не режет пару `assistant.tool_calls → tool`
- [x] 2.2 `loop/compressor.py`: `tail_count = n - middle_end` после сдвига, без дублей
- [x] 2.3 `loop/compressor.py`: `SUMMARY_PREFIX`, `MAX_COMPRESSION_ATTEMPTS`, сигнатура `compress_context` сохранены
- [x] 2.4 `loop/turn.py`: параметры `compress_after_messages`/`compress_head`/`compress_tail`/`compress_max_attempts`/`summarizer`
- [x] 2.5 `loop/turn.py`: `_maybe_compress()` в начале итерации до `_call_model`; триггер 60 / попытки < 3 / непустой план
- [x] 2.6 `loop/turn.py`: после сжатия `len(new) < len(old)`; исключение → warning и ход на несжатой истории
- [x] 2.7 `loop/turn.py`: `system_prompt_state` не трогается, сжатая история уходит в `_api_messages`
- [x] 2.8 `tests/test_turn_compression.py`, дополнение `tests/test_loop.py`

## 3. Приёмка

- [x] 3.1 `python -m pytest tests -q` → не меньше 922, 0 failed
- [x] 3.2 `python -m pytest tests/test_search_index.py tests/test_loop.py tests/test_turn_compression.py tests/test_turn_wiring.py -q` → зелёный (в т.ч. sha256 системного промпта)
- [x] 3.3 `openspec validate --all --strict` → rc 0

## 4. Вне раунда (не делать здесь)

- [ ] 4.1 T2: `store/sessions.py` — вызов `index_message` на пути записи сообщения
- [ ] 4.2 T3: `memory/resolver.py` — `record_term`/`record_all` при `forget`
- [ ] 4.3 Провайдер суммаризации из конфигурации и CLI-флаг порога сжатия
