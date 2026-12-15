## Context

Task Engine — отдельный пакет `prokop.tasks` и отдельный каталог состояния
`<профиль>/tasks/`. Реестр `orchestrator/tasks.json` и его очередь — другая подсистема
(кросс-проектный спавн `opencode`), их не трогаем. Схема `state.db` (v2) не меняется:
задачи живут в JSON-файле профиля, а не в SQLite.

0.15.0 закрывает последний пункт P2 роадмапа — Task Engine: модель/конфиг/пути
(TE-01), хранилище/журнал (TE-02), движок/runner (TE-03), CLI и проводка к ходу/гейтам
и `doctor` (TE-04), OpenSpec change, версия и доки (TE-05), приёмка/счётчики (TE-06).
Итог полного прогона — 3188 passed, 3 skipped.

## Модель задачи

Поля (`FIELDS`): `task_id, title, prompt_hash, status, priority, needs, executor,
attempts, max_attempts, review, deadline, budget, max_wall_s, acceptance, session_id,
turn_id, run_id, gate_id, pid, lease_until, started_at, finished_at, created_at,
updated_at, result_path, error, tokens_in, tokens_out, cost, api_calls, note`.
`max_wall_s` (необязательный целый > 0) — потолок хода для задачи; перекрывает
`tasks.max_wall_s` секции.

- `task_id` — `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, без `..` (id входит в имена файлов).
- Текст цели не хранится — только `prompt_hash = sha256(goal)[:16]`.
- `acceptance` — опциональное метаданное поле (критерий приёмки текстом).
- `executor` в 0.15.0 — только `"turn"`.
- `from_dict` строгий: неизвестное поле, не-dict, неверный тип/диапазон — `TaskError`.

### Статусы (9)

`created`, `planned`, `running`, `waiting`, `review`, `completed`, `failed`,
`cancelled`, `paused`. Терминальные — `completed`, `failed`, `cancelled`.

### Переходы

| Из | В (безусловно) |
|---|---|
| `created` | `planned`, `paused`, `cancelled` |
| `planned` | `running`, `paused`, `cancelled` |
| `running` | `waiting`, `review`, `completed`, `failed` |
| `waiting` | `running` |
| `review` | `completed`, `failed`, `cancelled` |
| `failed` | `planned` (retry) |
| `paused` | `created`, `planned`, `cancelled` |
| `completed` / `cancelled` | — |

Условные переходы (`validate_transition`):
- `add` без `needs` → `planned`, с `needs` → `created` (`initial_status`);
- `created → planned` — все `needs` в `completed`;
- `failed → planned` (retry) — `attempts < max_attempts` и готовые `needs`;
- `recover` зависшей `running` (аренда истекла) → `failed` (далее возможен retry).

Зависимости — DAG (`validate_dependencies`): все `needs` существуют, нет self и циклов.

## Конфигурация (`tasks`)

Секция строгая, opt-in: `enabled: false`, `max_parallel: 1` (1..3), `max_attempts: 1`
(1..10), `max_wall_s: 1800` (>0), `review: false`, `max_tasks: 1000` (>0),
`retention_days: 30` (>0), `stale_after_s: 3600` (>0). Любая ошибка формы/ключа/диапазона
— `ConfigError`; `Config.from_dict({})` не падает, `Config().to_dict()["tasks"] == {}`.
Исполнение (`run`/`resume`) требует `enabled: true`; `add`/`list`/`show` работают всегда.

## Хранилище и журнал (TE-02)

- `<профиль>/tasks/tasks.json` — реестр `{"version": 1, "seq": N, "tasks": [...]}`
  (`tasks` — список в порядке добавления, `seq` — глобальный монотонный счётчик
  событий); запись атомарная (`mkstemp` + `fsync` + `paths.replace_file`) под файловой
  блокировкой `prokop.lockfile.FileLock` (`tasks.lock`); лимит `max_tasks` проверяется
  при `add`. Битый реестр (не JSON, чужая версия, неверная структура/задача, цикл)
  перемещается в карантин `tasks.json.broken-<ts>`: при `strict=True` (по умолчанию)
  операция отклоняется `TaskStoreError`, при `strict=False` работа продолжается с
  пустым реестром. Текст цели в реестре не хранится — только `prompt_hash` и заголовок.
- `<профиль>/tasks/prompts/<task_id>.txt` — текст цели (пишется при `add`, если
  задан `goal`; в реестр и журнал не попадает).
- `<профиль>/tasks/results/<task_id>.txt` — текст результата хода; абсолютный путь
  пишется в `result_path`.
- `<профиль>/tasks/journal/<task_id>.jsonl` — append-only журнал событий задачи:
  `seq` (из реестра, растёт глобально), `ts`, `type` (`task_added`, `planned`,
  `claimed`, `completed`, `review`, `failed`, `waiting`, `resumed`, `accepted`,
  `rejected`, `paused`, `unpaused`, `cancelled`, `retried`, `recovered`),
  `task_id`, `from_status`, `to_status`, `...`; значения маскируются
  `security.redact.mask_payload`. Ошибка записи журнала best-effort: данные задачи в
  реестре сохраняются, пишется предупреждение без секретов.
- `error`/`note` в задаче и журнале маскируются и усекаются до 500 знаков; возврат
  методов — копии `Task`, не мутация внутреннего состояния.
- Ретеншн: `prune(days, now)` удаляет терминальные задачи старше `days` дней;
  активные задачи не трогаются.

## Движок (TE-03)

- `executor: "turn"` — один существующий ход агента (без нового транспорта и без
  изменения системного промпта — он байт-стабилен). Движок `TaskEngine(store,
  config: TasksConfig | dict, runner: TaskRunner, *, now_fn=None)` не зависит от
  CLI и `prokop_access`; время берётся из `now_fn` (по умолчанию UTC-сейчас).
- `TaskRunOutcome`: `status` (`done|failed|paused`), `response`, `error`,
  `session_id`, `turn_id`, `run_id`, `gate_id`, `tokens_in`, `tokens_out`, `cost`,
  `api_calls`; `TaskRunner` (Protocol): `run(task) -> TaskRunOutcome` и
  `resume(task, *, approved: bool = True, note: str = "") -> TaskRunOutcome`.
  Runner получает копию `Task` с атрибутами бюджетов: `budget`/`max_cost` (потолок
  стоимости задачи), `max_wall_s` (из секции `tasks`), `deadline`, `prompt_path`
  (`prompts/<id>.txt`); мутация копии не меняет реестр.
- `RunResult` (результат `run`/`run_next`/`resume`): `ran: bool`, `reason`
  (`None` | `"empty"` | `"limit"` | `"deadline_exceeded"`), `task`, `outcome`,
  `status`, `to_dict()` для CLI. `enabled: false` → `TaskError` для
  `run`/`run_next`/`resume`; `add`/`list`/`show` и локальные действия (`pause`,
  `cancel`, `retry`, `accept`, `reject`, `recover`, `prune`) работают всегда.
- Запуск: `run`/`run_next`/`resume` сначала вызывают `recover_stale(now)`; `run_next`
  ещё и `promote_ready`; выбор `next_task()` — приоритет desc, затем порядок
  добавления, только `planned` с готовыми `needs`. Лимит `max_parallel` по числу
  `running` до захвата: при лимите — `RunResult(ran=False, reason="limit")`, при
  пустой очереди — `reason="empty"`. Атомарный `claim` (`pid`, `lease_until = now +
  stale_after_s`, `started_at`, `attempts += 1`).
- `deadline < now`: задача занимается и сразу переводится в `failed`
  (`error="deadline_exceeded"`), runner не вызывается (`ran=False`,
  `reason="deadline_exceeded"`, `task` — итог `failed`). `attempts >= max_attempts`
  → `TaskError`.
- Исход хода: `done` → `store.complete` (`review` при `task.review`, иначе
  `completed`; `result` в `results/<id>.txt`), `failed` → `store.fail` (`error`
  маскируется и усекается до 500), `paused` → `store.mark_waiting` (`gate_id`,
  `turn_id`, `session_id`, `run_id`). Токены/стоимость/вызовы API пишутся в
  `tokens_in`, `tokens_out`, `cost`, `api_calls`; `session_id`/`turn_id`/`run_id` —
  ссылки на итог хода.
- Изоляция ошибок: исключение (или мусорный исход) runner'а не вылетает из `run`/
  `run_next`/`resume` — задача становится `failed` с `error = "Класс: сообщение"`
  (секреты маскируются, ≤500), `run_next` продолжает со следующей задачи; зависимые
  остаются `created`, пока задача не `completed`.
- Идемпотентность: одна активная аренда на задачу; повторный `run` при живой аренде
  или статус `waiting`/`review` → `TaskBusyError` (подкласс `TaskError`, у CLI код
  `3`), второй ход не запускается; терминальная задача → `TaskError`; `claim`
  конкурентно выигрывает ровно один экземпляр. После падения процесса `recover`
  переводит `running` с истёкшей арендой в `failed` (`error: interrupted`) без
  автоповтора; `retry` допустим при остатке попыток.
- `resume`: только `waiting` (иначе `TaskError`), `store.resume_to_running` (без
  роста `attempts`), `runner.resume(task, approved=..., note=...)`; исходы как у
  `run`, повторная пауза снова даёт `waiting`; лимит `max_parallel` действует и при
  `resume`.

## CLI (TE-04)

- Модуль `cli/tasks_cmd.py`, парсер и dispatch в `cli/main.py`; состояние —
  `<home профиля>/tasks/` (тот же путь у `doctor`), реестр читается `TaskStore`.
- Команды и флаги: `add "<goal>" [--id ID] [--title T] [--priority N]
  [--needs id,id] [--deadline ISO] [--max-attempts N] [--max-wall-s N]
  [--max-cost X] [--review] [--acceptance T]` (`--budget` — алиас `--max-cost`);
  `list [--status S] [--limit N]`; `show <id>`; `run <id> | --next [--provider P]
  [--model M] [--max-wall-s N]`; `resume <id> [--deny] [--note T] [--provider P]
  [--model M] [--max-wall-s N]`; `accept <id> [--note T]`; `reject <id> [--reason T]
  [--note T]`; `pause <id>`; `cancel <id> [--note T]`; `retry <id>`; `recover`;
  `prune [--days N]`. `--json` — везде. Без `--title` заголовок `Задача <id>`;
  сырой `goal` в `tasks.json`/`list`/`show` не попадает.
- JSON: `add` → `{"task", "generated_id"}`; `list` → `{"count", "tasks"}`;
  `show`/`accept`/`reject`/`pause`/`cancel`/`retry` → `{"task"}`; `recover` →
  `{"recovered", "count"}`; `prune` → `{"removed", "count"}`; `run`/`resume` →
  `{"ran", "reason", "status", "task", "outcome"}` + `gate_id`/`turn_id`/
  `session_id`/`run_id`/`question`/`command` для `waiting`, `command` для
  `review`, `error` для `failed`; при занятой аренде — `reason="busy"`.
- Коды возврата: `0` — успех (в т.ч. `run --next` при пустой очереди/лимите:
  `{"ran": false, "reason": "empty|limit"}`); `1` — ошибка пользователя/конфигурации
  (неизвестный id, дубль, плохой id, неизвестная зависимость, цикл, `max_tasks`,
  недопустимый переход, `run`/`resume` при `enabled: false`, неверные аргументы,
  битый реестр, `resume` не из `waiting`); `2` — исполнение задачи завершилось
  ошибкой (задача `failed`, в т.ч. `deadline_exceeded`); `3` — задача ожидает
  человека (`waiting` с `gate_id`, `review`) или занята живой арендой
  (`TaskBusyError`). `add`/`list`/`show` не обращаются к сети и не требуют ключа.
- Проводка без нового LLM-клиента: `CliTaskRunner` (штатный исполнитель) читает
  цель из `prompts/<id>.txt`, вызывает существующие `commands._turn_async(...,
  budgets=Budgets(run_budget_seconds=max_wall_s, cost_budget=budget), source="task")`
  и `commands.run_turn_resume(..., approved, note, budgets, source="task")`; в
  `_turn_async` и `run_turn_resume` добавлены аддитивные `budgets=None, source="cli"`.
  Шов для тестов — `Context.task_runner_factory(ctx, provider=..., model=...)`.
- `doctor`: чек `задачи` (без сети): строгий разбор секции `tasks` (битая —
  предупреждение), `enabled`, наличие/размер/число задач `tasks.json`; битый реестр —
  предупреждение `ok=False` при коде возврата `doctor` `0`, файл не перемещается.

## Границы

- `orchestrator/**` (включая `orchestrator/tasks.json`), `cron/**`, `graph/**`,
  `subagents/**`, `store/sessions.py`, `bench/**`, `prokop_access/**` не меняются.
- `state.db` v2 без изменений; новых зависимостей нет; сеть в тестах не используется;
  секреты не логируются (только `***`/редакция).
- Секция `tasks` в `Config` хранится сырым словарём (как `trace`/`hooks`/`router`),
  строгий разбор — при обращении к движку/CLI.

## Риски и решения

- **Гонки записи** — одна файловая блокировка на реестр и атомарная замена файла.
- **Двойной запуск задачи** — lease + проверка статуса и аренды под блокировкой.
- **Зависшие `running`** — TTL аренды `stale_after_s` и явный `recover`.
- **Разрастание реестра** — `max_tasks` при `add`, ретеншн терминальных задач.
- **Секреты в промпте/результате** — в реестре только `prompt_hash`; журнал и ошибки
  проходят редакцию; значения секретов в отчёты не попадают.
- **Путаница с `orchestrator`** — разные пакеты, каталоги, наборы статусов и CLI;
  в спеке зафиксировано явно.
