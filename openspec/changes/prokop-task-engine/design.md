## Context

Task Engine — отдельный пакет `prokop.tasks` и отдельный каталог состояния
`<профиль>/tasks/`. Реестр `orchestrator/tasks.json` и его очередь — другая подсистема
(кросс-проектный спавн `opencode`), их не трогаем. Схема `state.db` (v2) не меняется:
задачи живут в JSON-файле профиля, а не в SQLite.

Волна 1 (0.15.0) закрывает последний пункт P2 роадмапа: модель/конфиг/пути (TE-01),
OpenSpec change + версия + каркас доков (TE-05). Хранилище/журнал (TE-02), движок
(TE-03), CLI (TE-04) и сквозные тесты/счётчики (TE-06) — следующие волны этой же
версии.

## Модель задачи

Поля (`FIELDS`): `task_id, title, prompt_hash, status, priority, needs, executor,
attempts, max_attempts, review, deadline, budget, acceptance, session_id, turn_id,
run_id, gate_id, pid, lease_until, started_at, finished_at, created_at, updated_at,
result_path, error, tokens_in, tokens_out, cost, api_calls, note`.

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
  изменения системного промпта — он байт-стабилен).
- Запуск: `planned → running` (lease `pid`, `lease_until = now + stale_after_s`,
  `started_at`, `attempts += 1`); лимит `max_parallel` по числу `running`; проверка
  `deadline`/`budget`; `max_wall_s` ограничивает ход.
- Исход хода: `completed` (результат записан), `failed` (ошибка/таймаут/бюджет),
  `review` при `review: true` (результат на проверке человеком), `waiting` при паузе на
  гейте (`gate_id`), `running → waiting → running` при `resume`.
- Идемпотентность: одна активная аренда на задачу; повторный `run` при живой аренде не
  запускает второй ход (код `3`); lease продлевается на ходе; после падения процесса
  аренда истекает по `lease_until` / мёртвому `pid`, `recover` переводит `running → failed`
  (`error: lease_expired`), затем допустим `retry` при остатке попыток.
- `resume`: `waiting → running` (после ответа на гейт) и `paused → planned → running`.
- Токены/стоимость/вызовы API из итога хода пишутся в `tokens_in`, `tokens_out`,
  `cost`, `api_calls`; `session_id`/`turn_id`/`run_id` — ссылки на итог хода.

## CLI (TE-04)

`prokop tasks add|list|show|run|resume|pause|cancel|retry|recover` с `--json`.
Коды возврата: `0` — успех; `1` — ошибка пользователя/конфигурации (неизвестный id,
недопустимый переход, `run`/`resume` при `enabled: false`, неверные аргументы);
`2` — ошибка исполнения (сбой хода/записи); `3` — задача ожидает человека (гейт,
`review`) или занята активной арендой. `add`/`list`/`show` не обращаются к сети и не
требуют ключа модели.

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
