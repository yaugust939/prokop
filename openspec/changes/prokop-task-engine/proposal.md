## Why

У prokop есть планировщик (`cron`), делегирование (`subagents`), граф шагов (`graph`) и
кросс-проектная диспетчеризация (`orchestrator`), но нет собственной очереди задач с
жизненным циклом: «задача → зависимости → исполнитель → результат». Последний пункт
роадмапа P2 (0.15.0) — Task Engine: долгоживущая запись задачи в профиле, жёсткая
модель статусов и переходов, идемпотентное исполнение одним ходом агента (opt-in),
журнал действий, восстановление после зависших аренд.

## What Changes

- Новый пакет `src/prokop/tasks/` (отдельный от `orchestrator`):
  - `model.py` — `Task`, 9 статусов (`created`/`planned`/`running`/`waiting`/`review`/
    `completed`/`failed`/`cancelled`/`paused`), терминальные статусы, жёсткая таблица
    переходов `TRANSITIONS`, `FIELDS`, `TaskError`, `validate_task_id`,
    `validate_dependencies` (DAG), `hash_goal`, строгая сериализация `to_dict`/`from_dict`.
  - `config.py` — секция `tasks` (opt-in `enabled: false`, `max_parallel`, `max_attempts`,
    `max_wall_s`, `review`, `max_tasks`, `retention_days`, `stale_after_s`), строгий разбор
    с `ConfigError`.
  - `store.py` (TE-02) — реестр `<профиль>/tasks/tasks.json` (атомарная запись под
    файловой блокировкой) и журнал `<профиль>/tasks/journal/<task_id>.jsonl`.
  - `engine.py` (TE-03) — исполнение задачи одним ходом (`executor: "turn"`), lease,
    идемпотентность, `recover` зависших `running`, бюджеты/дедлайн, результат в
    `<профиль>/tasks/results/<task_id>.txt`.
- `paths.py`: `TASKS_DIR = "tasks"`, `resolve_tasks_path(profile)`; `config.py`: поле
  `Config.tasks` и `_parse_tasks`.
- CLI `prokop tasks add|list|show|run|resume|pause|cancel|retry|recover` (TE-04):
  `add`/`list`/`show` работают всегда, `run`/`resume` требуют `tasks.enabled: true`;
  коды возврата `0` — успех, `1` — ошибка пользователя/конфигурации, `2` — ошибка
  исполнения, `3` — задача ожидает человека/занята активной арендой.
- Версия пакета — 0.15.0 (`pyproject.toml`, `prokop.__version__`), документация и
  `CHANGELOG.md` (каркас; счётчики тестов финализируются в TE-06).

## Capabilities

### New Capabilities

- `tasks`: очередь задач профиля — модель и статусы, переходы, зависимости (DAG),
  строгая секция `tasks`, реестр и журнал, движок одного хода, lease/recover,
  CLI `tasks`, границы с `orchestrator`/`cron`/`graph`/`subagents`.

### Modified Capabilities

- `cli`: новые подкоманды `prokop tasks ...`, коды возврата `0/1/2/3`.

## Impact

- Новые файлы в `src/prokop/tasks/` и `src/tests/test_tasks_*.py`; правки
  `src/prokop/paths.py`, `src/prokop/config.py`, `src/prokop/cli/*` (TE-04),
  `src/pyproject.toml`, `src/prokop/__init__.py` (версия 0.15.0).
- Новый каталог состояния профиля `<профиль>/tasks/` (`tasks.json`, `journal/`,
  `results/`); создаётся только при работе с задачами.
- Схема `state.db` (v2) не меняется; новых зависимостей нет; сеть в тестах не
  используется; ядро не ссылается на `prokop_access`; системный промпт байт-стабилен;
  секреты маскируются в журнале и ошибках.
- Не трогаются: `orchestrator/**` (включая `orchestrator/tasks.json` и его очередь),
  `cron/**`, `graph/**`, `subagents/**`, `store/sessions.py`, `bench/**`,
  `prokop_access/**`.

## Non-goals (0.15.0)

- Исполнители `graph`/`subagent`/shell — только `executor: "turn"` (один существующий ход).
- Демон, фоновый планировщик, автоматический запуск по расписанию или слияние с `cron`.
- Перенос/замещение очереди `orchestrator/tasks.json`; интеграция с оркестратором.
- Изменение схемы `state.db`, новые зависимости, MCP-инструменты задач.
- Retry-политики провайдера, стриминг, параллельное исполнение больше `max_parallel` (1..3)
  процессов внутри одного CLI-вызова.
