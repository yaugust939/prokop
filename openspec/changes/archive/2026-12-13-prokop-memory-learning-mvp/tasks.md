# Tasks: prokop-memory-learning-mvp

Один слот, строго последовательно: файлы этапов пересекаются
(`cli/commands.py`, `config.py`, `loop/turn.py`, `memory/*`, `skills/*`).

## 1. M-1. Wire-up: память и навыки в цикле хода (≤ 4 дня)

- [x] 1.1 `memory/factory.build_manager`: имя провайдера не задано → `file`; `builtin`/`none`/`off`
      → только встроенная; неизвестное имя → предупреждение + встроенная. Проброс `memory.options`.
      Тесты: `tests/test_memory_file.py` (дефолт, opt-out, неизвестное имя).
- [x] 1.2 `cli/commands.run_turn_once`: собрать `MemoryManager` и инструменты, передать в
      `AgentTurn` (`memory`, `tool_registry`, `tool_schemas`), `manager.shutdown()` в `finally`.
      Новая функция `tools/toolsets.build_toolbelt(config)` → `(registry, schemas)` по
      `toolsets.enabled` (по умолчанию `["core"]`) + схемы памяти из менеджера.
      Проверить все точки создания `AgentTurn` (`grep -rn "AgentTurn("`), включая `tui`.
      Тесты: новый `tests/test_turn_wiring.py` (схемы в ходу, sha256 промпта на ходах 1 и 2,
      падение памяти не роняет ход), `tests/test_cli.py`.
- [x] 1.3 Новый `skills/tools.py`: инструменты `skills_list`, `skill_view`, `skill_manage`
      поверх `SkillsAccess`; набор `skills` в `DEFAULT_TOOLSETS` и включение в `core`.
      Path traversal и `SkillError` → JSON-ошибка, не исключение. Обновить `skills/__init__.py`.
      Тесты: `tests/test_skills.py` (3 инструмента в реестре, успешный вызов, ошибка пути).
- [x] 1.4 `doctor`: показать выбранный провайдер памяти, путь файла и его размер;
      предупреждение, если `memory.provider` неизвестен. Тесты: `tests/test_cli.py`.
- [x] 1.6 Безболезненное переключение (D8): двойное чтение (встроенный + файловый, дедуп в
      пользу файлового), запись только в файл, `memory.jsonl.bak` перед первой перезаписью,
      одноразовое INFO-уведомление с маркером `memory/.enabled-notice`, тест обратимости
      (дефолт → факт читается новым процессом; `builtin` → файл не читается и не меняется;
      обратно → факты видны).
- [x] 1.5 Спеки: `memory` (провайдеры, инструменты хода), `skills` (инструменты доступа),
      `cli` (ход подключает память и инструменты), `tools` (наборы). `CHANGELOG.md` — строка.

**Приёмка M-1:** из `src` `python -m pytest tests -q` зелёный; факт, сохранённый
`memory_save`, читается новым процессом на том же `PROKOP_HOME` и виден в
`prokop memory list`; `sha256` системного промпта на ходах 1 и 2 равны; в схемах хода
присутствуют `memory_*` и `skill_*`.

## 2. M-2. Recall 2.0: индекс, гибридный поиск, полное забывание (≤ 5 дней)

- [x] 2.1 `memory/store.py`: схема `memory_fts` (FTS5 + триграммы), идемпотентная миграция
      `memory.jsonl` (второй прогон +0 строк). Тест: `tests/test_memory_index.py`.
- [x] 2.2 `memory/retrieval.py`: гибрид FTS5 + токены, дедуп, порог, бюджет блока ≤ 2000 символов;
      при индексе JSONL не читается (monkeypatch `_read`). Тест: `tests/test_memory_retrieval.py`.
- [x] 2.3 `memory/resolver.py`: дедуп по ключу, `superseded_by`, TTL; `forget` чистит
      `memory.jsonl`, `memory_fts`, `messages_fts`; разрушающий режим — флаг `--all`.
      Тесты: `tests/test_memory_forget.py`, `tests/test_store.py`.
- [x] 2.4 `paths.DATABASE_NAME` → `state.db` с миграцией из `sessions.db`; обновить `test_paths`.
- [x] 2.5 Спеки `memory`/`cli` синхронизировать; `CHANGELOG.md`.

**Приёмка M-2:** p95 prefetch ≤ 200 мс на профиле с 500 фактов; после `forget` — 0 следов
ключа в трёх хранилищах; полный прогон зелёный.

## 3. M-3. Learning Loop: nudge, кандидаты, куратор по метрикам (≤ 5 дней)

- [x] 3.1 `learning/signals.py` + `learning/nudge.py`: nudge tool-сообщением в конце хода
      (не правка промпта), вычищается скраббером, `learning.enabled` — выключатель, ошибки
      глотаются. Тесты: новый `tests/test_learning.py`, `tests/test_loop.py`.
- [x] 3.2 `learning/candidate.py`: кандидат в навык по эвристикам сложности; публикация только
      `prokop skills promote <id>`; в `<профиль>/skills/` до `promote` пусто; `promote`
      инкрементирует generation индекса. CLI `skills candidates [--json]` / `skills promote`.
- [x] 3.3 `skills/curator.py` + `skills/model.py`: счётчики `use_count`/`patch_count`/`last_used`
      инкрементируются; устаревание по метрикам, mtime — fallback; `pinned`/`builtin`/`hub`
      не трогаются; навыки без счётчиков (legacy) — 0 архивов. Тест: `tests/test_skills.py`.
- [x] 3.4 Спеки `skills`/`agent-loop`/`cli` синхронизировать; `CHANGELOG.md`; change в `archive/`.

**Приёмка M-3:** 1 кандидат и 0 автопубликаций на фикстуру; overhead финализации ≤ 20 мс;
`sha256` промпта стабилен; полный прогон зелёный.
