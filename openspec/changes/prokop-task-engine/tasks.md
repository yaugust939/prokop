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

- [x] TE-02 `src/prokop/tasks/store.py` + `journal.py`: реестр
  `<профиль>/tasks/tasks.json` (`{"version": 1, "seq": N, "tasks": [...]}`, атомарная
  запись `mkstemp`+`fsync`+`replace_file` под `prokop.lockfile.FileLock`
  `tasks.lock`), карантин битого реестра `tasks.json.broken-<ts>` (`strict=True` —
  `TaskStoreError`, `strict=False` — пустой реестр), `add/get/list/claim/complete/
  fail/mark_waiting/resume_to_running/accept/reject/pause/resume_paused/cancel/retry/
  promote_ready/recover_stale/prune`, лимит `max_tasks`, DAG-проверка, продвижение
  зависимых `created→planned` в транзакции `complete`/`accept`, `prompts/<id>.txt`,
  `results/<id>.txt`, журнал `journal/<id>.jsonl` (`seq, ts, type, task_id,
  from_status, to_status`, `mask_payload`, best-effort запись), `error`/`note` ≤500 с
  маской; тесты `tests/test_tasks_store.py` (43 теста: атомарность, блокировка,
  конкурентный claim, карантин, переходы, канарейка, журнал, recover/prune) — факт:
  целевой прогон 154 passed (`test_tasks_store.py` 43 + model/config 111), полный
  прогон 3122 passed, 3 skipped, 0 failed.

## 3. Движок — TE-03

- [x] TE-03 `src/prokop/tasks/engine.py`: `TaskRunOutcome` (`status` `done|failed|paused`,
  `response`, `error`, `session_id`, `turn_id`, `run_id`, `gate_id`, токены, `cost`,
  `api_calls`), `TaskRunner` (Protocol: `run(task)`, `resume(task, *, approved=True,
  note="")`), `TaskEngine(store, config, runner, *, now_fn=None)` с `add/list/show/
  next_task/run/run_next/resume/pause/cancel/retry/accept/reject/recover/prune` и
  `RunResult` (`ran`, `reason` `limit|empty|deadline_exceeded`, `task`, `outcome`);
  `enabled: false` → `TaskError` для `run`/`run_next`/`resume`; `recover_stale` перед
  запуском; лимит `max_parallel`; `deadline < now` → `failed`/`deadline_exceeded` без
  runner'а; атомарный `claim` с арендой `now + stale_after_s` и `TaskBusyError` на
  живой аренде/`waiting`/`review`; изоляция исключений runner'а (`failed`, маска,
  ≤500, `run_next` продолжает); бюджеты в копии задачи (`budget`/`max_cost`,
  `max_wall_s`, `deadline`, `prompt_path`); `resume` только из `waiting`; тесты
  `tests/test_tasks_engine.py` (37 тестов на момент TE-03 + 1 тест на per-task
  `max_wall_s` в TE-04; фейковый runner и часы, без сети) — факт: на TE-03 целевой
  прогон 191 passed, полный 3159 passed, 3 skipped, 0 failed; итог 0.15.0 — 3188
  passed, 3 skipped (TE-06).

## 4. CLI — TE-04

- [x] TE-04 `src/prokop/cli/tasks_cmd.py` + `main.py` + `commands.py`: подкоманды
  `tasks add|list|show|run|resume|accept|reject|pause|cancel|retry|recover|prune`
  (`--json`, текстовый вывод, коды `0/1/2/3`); `add`/`list`/`show` без `tasks.enabled`
  и без сети; `run`/`run --next`/`resume` при выключенной секции — код `1` без вызова
  runner'а; ошибки валидации/переходов — `1`, реестр не изменён; `failed`/дедлайн —
  `2`; `waiting`/`review`/занятая аренда — `3` (JSON с `gate_id`/`turn_id`/`session_id`/
  `question`/`command` или `reason="busy"`); пустая очередь/лимит `run --next` — `0`
  (`{"ran": false, "reason": "empty|limit"}`); штатный `CliTaskRunner` — через
  существующие `_turn_async`/`run_turn_resume` (`budgets`, `source="task"`, шов
  `Context.task_runner_factory`); `tasks.max_wall_s`/`Task.max_wall_s` и `budget`
  доходят до хода; `doctor` чек `задачи` (секция, реестр, битый — предупреждение,
  код `0`, без карантина); `Task.max_wall_s` добавлено в модель/store/engine
  (для `--max-wall-s`); тесты `tests/test_cli_tasks.py` (28 тестов) — факт: целевой
  прогон 220 passed (cli_tasks/cli/graph/gates_runs/engine/store), полный прогон
  3188 passed, 3 skipped, 0 failed.

## 5. Финальная приёмка — TE-06

- [x] TE-06 Приёмка 0.15.0: полный `pytest tests -q` — **3188 passed, 3 skipped,
  0 failed** (собрано 3191; Windows); `test_version.py`/`test_core_isolation.py` —
  2 passed; `python -m prokop.cli.main --version` → `prokop 0.15.0`; `pytest bench/tests
  -q` — 105 passed; `python -m bench gate --agent fake,prokop --compare-baseline` —
  PASS (tasks_all_pass 9/8.0, self_sufficiency 1.0/0.8, crashes 0, tampering 0,
  rows 54/54, baseline ok); `openspec validate --all --strict` — 32 passed, 0 failed;
  счётчики 3188/3/3191 обновлены в `README.md`/`CHANGELOG.md`/`docs/GUIDE.md`/
  `docs/PRODUCT_SPEC.md`/`docs/PARITY.md`/`docs/FAQ.md`/`docs/EVOLUTION.md`/
  `docs/ROADMAP.md`/`BACKLOG.md`, `CHANGELOG.md [0.15.0]` финализирован (ограничения
  явно), `LICENSE` — `Copyright (c) 2026 Andrey Vishniakov (yaugust939)`;
  `git grep` личных путей по `src/prokop src/tests` пуст, `git diff --check` чист.
  Change НЕ архивирован (остаётся в `openspec/changes/prokop-task-engine/`), тег не
  ставился.

## Non-goals (0.15.0)

- Исполнители `graph`/`subagent`/shell, демон/расписание, слияние с `cron` и
  `orchestrator/tasks.json`, изменения `state.db`, новые зависимости, MCP/TUI-инструменты
  задач, машинная проверка `acceptance` — вне 0.15.0.
