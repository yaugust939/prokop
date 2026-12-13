# Change: prokop-memory-learning-mvp

## Why

Внешнее ревью 25.11.2026 (разбор — `docs/ANALYSIS_2026-11-25_external_review.md`) верно
называет главный разрыв с Hermes: агент не накапливает опыт. Но приоритет в ревью
инвертирован: **память, навыки, раскрытие инструментов и компрессия контекста уже
написаны и не подключены к циклу хода**.

Факты аудита (`main`, sha `3677639`):

- `cli/commands.py:190` создаёт `AgentTurn` без `memory`, `tool_registry` и `tool_schemas`;
  `memory/factory.py:84 build_manager` не вызывается нигде → работает только встроенная
  память в пределах процесса, факты теряются при рестарте;
- `skills/access.SkillsAccess` и `skills/curator.Curator` вызываются только из тестов;
  наборы `core/coding/safe` пусты (`tools/toolsets.py:37-48`), зарегистрированы лишь
  `checkpoint` и `computer_use`;
- `tools/disclosure.apply_disclosure` вызывается только в `tests/test_tools.py:145`;
- `loop/compressor.compress_context` импортирован в `loop/turn.py:18` и не вызывается;
- `store/sessions.add_message` не пополняет FTS5 — поиск видит только перестроенный индекс;
- `memory/file_provider.forget` чистит только `memory.jsonl`, не дайджесты и не индексы.

Поэтому change закрывает разрыв в порядке «сначала включить написанное, потом улучшать»:
M-1 wire-up → M-2 recall 2.0 → M-3 learning loop.

## What Changes

- **M-1. Память и навыки включены в ход.** `run_turn_once` собирает `MemoryManager`
  через `build_manager` и передаёт в `AgentTurn` менеджер памяти, реестр инструментов и
  схемы. Провайдер памяти по умолчанию — файловый (`memory.provider` не задан);
  `builtin`/`none` оставляют только встроенную память. Навыки получают инструменты
  (`skills_list`, `skill_view`, `skill_manage`) в наборе `skills`.
- **M-2. Recall 2.0.** Индекс памяти в SQLite+FTS5 с идемпотентной миграцией JSONL,
  гибридный retrieval (FTS5/триграммы + токены) с бюджетом блока, дедупликация и
  `superseded_by`, TTL, полное забывание (факты + дайджесты + индексы).
- **M-3. Learning Loop.** Nudge в конце хода tool-сообщением (не правка системного
  промпта), кандидаты в навыки по эвристикам сложности с публикацией только через
  `prokop skills promote`, куратор по метрикам использования с mtime как fallback.

**Решено владельцем 25.11.2026:** навыки — только кандидат + явный `promote`;
автопубликация запрещена. Файловая память включается по умолчанию (иначе `memory_save`
не переживает процесс и learning loop бессмыслен), откат — одной строкой
`memory.provider: builtin`; переключение без потерь описано в `design.md` D8.

## Non-goals

- Vector search / embeddings / rerank — после M-2, отдельным решением (зависимость и стоимость).
- Docker/SSH backends, новые gateway-адаптеры, model router, Task Engine — очередь после MVP.
- Пять типов памяти как отдельные подсистемы и Knowledge Graph — отклонено: это типизированные
  записи одного store, граф не нужен ни MVP, ни обозримому этапу.
- Benchmark Suite 2.0 с нуля — дублирует `prokop-bench-v2` (H1–H6, L1–L5).

## Capabilities

### Modified Capabilities

- `memory`: провайдер по умолчанию — файловый; забывание полное; (M-2) индекс, гибридный
  retrieval, дедуп/TTL.
- `skills`: инструменты доступа к навыкам; счётчики использования; (M-3) кандидаты и
  куратор по метрикам.
- `cli`: ход подключает память и инструменты; `skills candidates|promote`.
- `tools`: набор `skills`, наполнение `core`; раскрытие инструментов подключено к ходу.
- `agent-loop`: (M-3) пост-обработка финализации — без правки промпта и без вызовов модели.

## Impact

- **Код:** `cli/commands.py`, `config.py`, `memory/factory.py`, `loop/turn.py`,
  новый `skills/tools.py`; далее (M-2/M-3) `memory/store.py`, `memory/retrieval.py`,
  `memory/resolver.py`, `learning/*`, `skills/curator.py`, `store/sessions.py`.
- **Данные:** дефолтный профиль начинает писать `<профиль>/memory/memory.jsonl`;
  `paths.DATABASE_NAME` меняется `sessions.db` → `state.db` в M-2 (миграция идемпотентна).
- **Конфиг:** `memory.provider` (пусто → `file`, `builtin`/`none` → только встроенная),
  `memory.options.*`, `learning.enabled`.
- **Поведение агента:** в схемах хода появляются `memory_*` и `skill_*` (~+400 токенов/ход);
  системный промпт не меняется (sha256 проверяется тестом).
- **Зависимости:** новых нет (stdlib, `httpx`, `PyYAML`).
