## 1. Волна 1 — модель, конфиг, пути, OpenSpec, версия

- [x] TE-01 Модель задачи `src/prokop/tasks/model.py` (`Task`, 9 статусов, `TERMINAL`,
  `TRANSITIONS`, `FIELDS`, `TaskError`, `validate_task_id`, `validate_dependencies` DAG,
  `hash_goal`, строгая сериализация `to_dict`/`from_dict`), секция `tasks` в
  `src/prokop/tasks/config.py` (`TasksConfig`, `tasks_config_from_dict`, строгий разбор и
  диапазоны), `paths.TASKS_DIR`/`resolve_tasks_path`, `Config.tasks`/`_parse_tasks`;
  тесты `src/tests/test_tasks_config.py`, `src/tests/test_tasks_model.py`, правка
  `src/tests/test_paths.py` — факт: 127 passed в целевом прогоне
  (`test_tasks_config.py test_tasks_model.py test_paths.py test_version.py
  test_core_isolation.py`), полный прогон 3079 passed, 3 skipped.
- [x] TE-05 OpenSpec change `prokop-task-engine` (proposal/design/tasks, дельты
  `specs/tasks/spec.md` и `specs/cli/spec.md`), версия 0.15.0 (`pyproject.toml`,
  `prokop.__init__`), каркас доков (`CHANGELOG.md`, `docs/GUIDE.md`,
  `docs/EVOLUTION.md`, `docs/PRODUCT_SPEC.md`, `docs/ROADMAP.md`, `docs/PARITY.md`,
  `BACKLOG.md`, `README.md`); TE-02/03/04/06 открыты — факт: `openspec validate
  prokop-task-engine --strict` и `openspec validate --all --strict` без ошибок.

## 2. Хранилище и журнал — TE-02

- [ ] TE-02 `src/prokop/tasks/store.py` + `journal.py`: реестр
  `<профиль>/tasks/tasks.json` (атомарная запись `tmp`+`os.replace` под файловой
  блокировкой `tasks.lock`, `add/get/list/update/remove`, лимит `max_tasks`, ретеншн
  `retention_days`), журнал `<профиль>/tasks/journal/<task_id>.jsonl` (append-only,
  редакция секретов), результаты `<профиль>/tasks/results/<task_id>.txt`, проверки
  `validate_dependencies` при `add`, `TaskError` на битом файле/недопустимом id;
  тесты `tests/test_tasks_store.py` (без сети, без модели).

## 3. Движок — TE-03

- [ ] TE-03 `src/prokop/tasks/engine.py`: `run`/`resume` только при `tasks.enabled: true`
  и `executor: "turn"`; переходы по `TRANSITIONS`/`validate_transition`; lease
  (`pid`, `lease_until`, `stale_after_s`) и `recover` `running(stale) → failed`;
  идемпотентность (повторный `run` при живой аренде не запускает второй ход);
  `max_parallel` (1..3), `max_wall_s`, `max_attempts`, `deadline`, `budget`, `review`;
  запись `session_id`/`turn_id`/`run_id`/`gate_id`, токенов, стоимости, `api_calls`,
  `result_path`; тесты `tests/test_tasks_engine.py` с фейковым ходом (без сети).

## 4. CLI — TE-04

- [ ] TE-04 CLI `prokop tasks add|list|show|run|resume|pause|cancel|retry|recover`
  (`--json`, текстовый вывод, коды `0/1/2/3`); `add`/`list`/`show` работают без
  `tasks.enabled` и без сети; `run`/`resume` при выключенной секции — код `1` с
  понятным сообщением; ошибки переходов — код `1`; сбой исполнения — код `2`;
  ожидание гейта/`review`/занятая аренда — код `3`; секреты не выводятся; тесты
  `tests/test_cli_tasks.py`.

## 5. Финальная приёмка — TE-06

- [ ] TE-06 Сквозные сценарии (add → needs → run → result → retry/cancel/pause/recover),
  регрессия полного набора (`pytest tests -q`, 0 failed), актуализация счётчиков тестов
  в `CHANGELOG.md`/`README.md`/`docs/PRODUCT_SPEC.md`/`docs/PARITY.md`, `openspec
  validate --all --strict`, архив change `prokop-task-engine`.

## Non-goals (0.15.0)

- [ ] Исполнители `graph`/`subagent`/shell, демон/расписание, слияние с `cron` и
  `orchestrator/tasks.json`, изменения `state.db`, новые зависимости, MCP-инструменты
  задач — вне 0.15.0.
