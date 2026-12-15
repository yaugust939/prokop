# tasks

Очередь задач профиля (Task Engine, opt-in): модель задачи и статусы, жёсткие переходы,
зависимости (DAG), строгая секция `tasks`, реестр и журнал в `<профиль>/tasks/`, движок
одного хода, lease/recover, CLI `tasks`. Отдельно от `orchestrator/tasks.json`, `cron`,
`graph` и `subagents`; схема `state.db` v2 не меняется.

## ADDED Requirements

### Requirement: Модель задачи и девять статусов

Задача SHALL описываться полями `task_id, title, prompt_hash, status, priority, needs,
executor, attempts, max_attempts, review, deadline, budget, acceptance, session_id,
turn_id, run_id, gate_id, pid, lease_until, started_at, finished_at, created_at,
updated_at, result_path, error, tokens_in, tokens_out, cost, api_calls, note`.
Статусы MUST быть из набора `created`, `planned`, `running`, `waiting`, `review`,
`completed`, `failed`, `cancelled`, `paused`; терминальными SHALL считаться
`completed`, `failed`, `cancelled`. Исполнитель в 0.15.0 MUST быть только `turn`.
`task_id` SHALL соответствовать `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` и MUST NOT содержать
`..`. Текст цели в задаче MUST NOT храниться — только `prompt_hash = sha256(goal)[:16]`.
Сериализация `to_dict`/`from_dict` SHALL быть строгой: неизвестное поле, не-словарь или
неверный тип/диапазон MUST давать `TaskError`.

#### Scenario: Запись по умолчанию
- **WHEN** создаётся задача с `task_id` и `title`
- **THEN** `status` равен `created`, `executor` равен `turn`, `needs` пуст, `attempts` равен 0, `max_attempts` равен 1

#### Scenario: Круговой разбор
- **WHEN** задача сериализована `to_dict` и разобрана `from_dict`
- **THEN** получена равная задача, а в словаре присутствуют все поля `FIELDS`

#### Scenario: Неизвестное поле
- **WHEN** в словаре задачи есть ключ вне `FIELDS`
- **THEN** `from_dict` завершается `TaskError`

#### Scenario: Недопустимый id
- **WHEN** `task_id` пуст, содержит `..`, `/`, `\`, пробел, кириллицу или длиннее 64 знаков
- **THEN** `validate_task_id` завершается `TaskError`

#### Scenario: Недопустимый исполнитель
- **WHEN** `executor` равен `graph`, `subagent` или `shell`
- **THEN** создание задачи завершается `TaskError`

#### Scenario: Хеш цели
- **WHEN** вычисляется `hash_goal` от одной и той же строки
- **THEN** результат равен 16 hex-символам sha256 и стабилен между вызовами

### Requirement: Жёсткая таблица переходов

Переходы статусов SHALL определяться таблицей `TRANSITIONS`: `created → planned |
paused | cancelled`; `planned → running | paused | cancelled`; `running → waiting |
review | completed | failed`; `waiting → running`; `review → completed | failed |
cancelled`; `failed → planned`; `paused → created | planned | cancelled`; из
`completed` и `cancelled` переходов нет. `validate_transition` MUST отклонять переход не
из таблицы, в тот же статус и в неизвестный статус с `TaskError`. Условные переходы
MUST проверяться отдельно: `created → planned` — только при готовых `needs`; `failed →
planned` (retry) — только при `attempts < max_attempts` и готовых `needs`. Новая задача
SHALL получать `planned` без `needs` и `created` с `needs`.

#### Scenario: Разрешённый переход
- **WHEN** задача в статусе `planned` переводится в `running`
- **THEN** переход разрешён

#### Scenario: Запрещённый переход
- **WHEN** задача в статусе `completed` или `cancelled` переводится в любой статус
- **THEN** `validate_transition` завершается `TaskError`, `can_transition` возвращает ложь

#### Scenario: Отмена
- **WHEN** задача в `created`, `planned`, `paused` или `review` отменяется
- **THEN** переход в `cancelled` разрешён, а из `running` и `waiting` — запрещён

#### Scenario: Ожидание зависимостей
- **WHEN** задача в `created` с `needs` переводится в `planned`, а зависимость ещё не `completed`
- **THEN** переход отклоняется `TaskError`; после `completed` зависимости переход разрешён

#### Scenario: Retry исчерпан
- **WHEN** задача в `failed` имеет `attempts >= max_attempts` и переводится в `planned`
- **THEN** переход отклоняется `TaskError`

#### Scenario: Пауза и возврат
- **WHEN** задача в `created` или `planned` ставится на паузу и затем возвращается
- **THEN** переходы `created ↔ paused` и `planned ↔ paused` разрешены

#### Scenario: Восстановление зависшей задачи
- **WHEN** задача в `running` имеет истёкшую аренду (`lease_until` в прошлом)
- **THEN** `recover` переводит её в `failed` с диагностикой в `error`

### Requirement: Зависимости образуют DAG

`validate_dependencies` SHALL проверять набор задач: каждая зависимость из `needs` MUST
существовать в наборе, задача MUST NOT зависеть от себя, циклы MUST отсутствовать.
Нарушение MUST давать `TaskError`.

#### Scenario: Корректный граф
- **WHEN** задачи `a`, `b` (`needs: [a]`), `c` (`needs: [a, b]`) проверяются вместе
- **THEN** ошибок нет

#### Scenario: Цикл
- **WHEN** `a` зависит от `c`, `b` от `a`, `c` от `b`
- **THEN** `validate_dependencies` завершается `TaskError` с указанием цикла

#### Scenario: Несуществующая зависимость
- **WHEN** задача ссылается в `needs` на id, которого нет в наборе
- **THEN** `validate_dependencies` завершается `TaskError`

### Requirement: Секция конфигурации `tasks`

Секция `tasks` SHALL быть строгой и opt-in: по умолчанию `enabled: false`,
`max_parallel: 1` (1..3), `max_attempts: 1` (1..10), `max_wall_s: 1800` (больше 0),
`review: false`, `max_tasks: 1000` (больше 0), `retention_days: 30` (больше 0),
`stale_after_s: 3600` (больше 0). Не-словарь, неизвестный ключ, неверный тип или
значение вне диапазона MUST давать `ConfigError`. В `Config` секция SHALL храниться
сырым словарём: `Config.from_dict({})` не падает, `Config().to_dict()["tasks"] == {}`.
Исполнение (`run`/`resume`) MUST требовать `tasks.enabled: true`; `add`/`list`/`show`
SHALL работать всегда.

#### Scenario: Секции нет
- **WHEN** в конфигурации профиля нет секции `tasks`
- **THEN** `Config.from_dict({})` не падает, `tasks == {}`, применяются умолчания с `enabled: false`

#### Scenario: Строгий разбор
- **WHEN** секция `tasks` — не словарь, содержит неизвестный ключ или `max_parallel: 4`
- **THEN** разбор завершается `ConfigError`

#### Scenario: Исполнение без opt-in
- **WHEN** `tasks.enabled` равен `false` и выполняется `prokop tasks run <id>` или `resume`
- **THEN** команда завершается кодом `1` с понятным сообщением и не вызывает модель

### Requirement: Каталог `<профиль>/tasks/` и изоляция от orchestrator

Состояние Task Engine SHALL жить в `<профиль>/tasks/`: реестр `tasks.json`, цели
`prompts/<task_id>.txt`, журнал `journal/<task_id>.jsonl`, результаты
`results/<task_id>.txt`, блокировка `tasks.lock`. Путь SHALL
вычисляться `prokop.paths.resolve_tasks_path(profile)` без создания каталога. Реестр
`orchestrator/tasks.json` и его очередь MUST NOT использоваться Task Engine; пакеты
`orchestrator`, `cron`, `graph`, `subagents` MUST NOT изменяться. Схема `state.db` v2
MUST оставаться неизменной; новых зависимостей MUST NOT появляться; ядро MUST NOT
ссылаться на `prokop_access`.

#### Scenario: Путь профиля
- **WHEN** запрашиваются `resolve_tasks_path()` и `resolve_tasks_path("other")`
- **THEN** пути равны `<home>/<профиль>/tasks` и различаются для разных профилей, каталог не создан

#### Scenario: Разные подсистемы
- **WHEN** добавлена задача Task Engine
- **THEN** `orchestrator/tasks.json` не создаётся и не меняется

### Requirement: Реестр и журнал задач

Реестр `<профиль>/tasks/tasks.json` SHALL иметь формат
`{"version": 1, "seq": N, "tasks": [...]}` (список задач в порядке добавления,
глобальный счётчик событий `seq`) и записываться атомарно (`mkstemp` + `fsync` +
`replace_file`) под файловой блокировкой `FileLock` (`tasks.lock`); добавление SHALL
проверять лимит `max_tasks`, уникальность id и `validate_dependencies` (DAG).
Битый реестр (не JSON, чужая версия, неверная структура/задача, цикл) MUST
перемещаться в карантин `tasks.json.broken-<ts>`: при строгой загрузке
(`strict=True`, по умолчанию) операция SHALL отклоняться `TaskError`, при
`strict=False` работа SHALL продолжаться с пустым реестром, повреждённый файл
остаётся в карантине. Текст цели `goal` MUST храниться только в
`prompts/<task_id>.txt` (в реестре — `prompt_hash`), результат — в
`results/<task_id>.txt` (`result_path`). Журнал
`<профиль>/tasks/journal/<task_id>.jsonl` SHALL быть append-only с полями `seq`
(растёт), `ts`, `type`, `task_id`, `from_status`, `to_status` и дополнительными
полями события; секреты маскируются на записи (`mask_payload`), `error`/`note`
усекаются до 500 знаков. Ошибка записи журнала MUST быть best-effort (данные задачи
в реестре не теряются, предупреждение без секретов). Методы хранилища SHALL
возвращать копии `Task`. Терминальные задачи старше `retention_days` SHALL удаляться
`prune`, активные — MUST NOT.

#### Scenario: Атомарная запись
- **WHEN** задача добавляется или обновляется
- **THEN** файл реестра заменяется целиком, временных `.tmp`-файлов не остаётся, читатель не видит частично записанный JSON

#### Scenario: Предел задач
- **WHEN** число задач равно `max_tasks` и выполняется `add`
- **THEN** добавление отклоняется с понятной ошибкой (код `1`), реестр не изменяется

#### Scenario: Карантин битого реестра
- **WHEN** `tasks.json` содержит не-JSON или неверную структуру и выполняется операция при `strict=True`
- **THEN** файл перемещён в `tasks.json.broken-<ts>`, операция отклонена `TaskError`, новый реестр не записан

#### Scenario: Нестрогий режим
- **WHEN** `tasks.json` битый и `strict=False`
- **THEN** файл в карантине, операция продолжается с пустым реестром и записывает новую задачу

#### Scenario: Конкурентный захват
- **WHEN** два экземпляра хранилища одновременно вызывают `claim` для одной `planned`-задачи
- **THEN** ровно один переводит её в `running` (`attempts += 1`), второй получает `TaskError`

#### Scenario: Секрет в журнале
- **WHEN** цель, `error` или `note` содержат секрет-канарейку
- **THEN** в `tasks.json` и `journal/<id>.jsonl` значения нет (маска `***`/`sk-***`), `goal` в реестре отсутствует, а текст цели лежит только в `prompts/<id>.txt`

#### Scenario: Сбой журнала
- **WHEN** запись `journal/<id>.jsonl` невозможна (каталог занят/недоступен)
- **THEN** операция над задачей завершается успешно, реестр сохранён, в лог пишется предупреждение без секретов

#### Scenario: Восстановление зависших
- **WHEN** `recover_stale(now)` находит `running` с `lease_until < now`
- **THEN** задача переходит в `failed` с `error="interrupted"` без автоповтора; свежие `running` и `waiting` не трогаются

#### Scenario: Ретеншн
- **WHEN** `prune(days, now)` видит терминальную задачу старше `days` дней
- **THEN** она удаляется из реестра, активные задачи остаются

### Requirement: Движок одного хода, аренда и восстановление

Движок `TaskEngine` SHALL исполнять задачу ровно одним существующим ходом агента
(`executor: "turn"`), не меняя системный промпт (байт-стабильность), через
`TaskRunner`: `run(task) -> TaskRunOutcome` и `resume(task, *, approved=True,
note="") -> TaskRunOutcome` (исход `done|failed|paused`). Runner MUST получать копию
`Task` с бюджетами `budget`/`max_cost`, `max_wall_s` (из секции `tasks`), `deadline`
и `prompt_path`. `run`/`run_next`/`resume` MUST требовать `tasks.enabled: true`
(иначе `TaskError`), сначала вызывать `recover_stale`, а `run_next` — ещё и
`promote_ready`. Запуск MUST переводить `planned → running` атомарным `claim`
(`pid`, `lease_until = now + stale_after_s`, `started_at`, `attempts += 1`), соблюдать
`max_parallel` (число `running` не больше лимита) и возвращать `RunResult`
(`ran`, `reason`, `task`, `outcome`; `reason="limit"|"empty"` без запуска runner'а).
Задача с `deadline < now` MUST переводиться в `failed` (`error="deadline_exceeded"`)
без вызова runner'а; `attempts >= max_attempts` → `TaskError`. Итог хода SHALL
переводить задачу в `completed` (результат в `results/<task_id>.txt`, путь в
`result_path`), `failed` (ошибка/таймаут/бюджет), `review` (при `review: true`) или
`waiting` (пауза на гейте, `gate_id`/`turn_id`/`session_id`/`run_id`). Исключение
или мусорный исход runner'а MUST NOT вылетать из движка: задача становится `failed`
с `error = "Класс: сообщение"` (секреты маскируются, ≤500), `run_next` продолжает
со следующей задачи. Повторный `run` при живой аренде или статус `waiting`/`review`
MUST NOT запускать второй ход (`TaskBusyError` — у CLI код `3`). `resume` SHALL
продолжать только `waiting → running` (без роста `attempts`), повторная пауза снова
даёт `waiting`; лимит `max_parallel` действует и при `resume`. `recover` SHALL
переводить `running` с истёкшей арендой в `failed` (`error="interrupted"`) без
автоповтора, после чего `retry` допустим при остатке попыток. Токены, стоимость и
число вызовов API MUST записываться в запись задачи.

#### Scenario: Успешный ход
- **WHEN** задача `planned`, `tasks.enabled: true`, ход завершён
- **THEN** статус `completed`, `result_path` указывает на файл результата, `attempts` увеличен на 1, токены и стоимость записаны

#### Scenario: Требуется проверка
- **WHEN** `review: true` и ход завершён
- **THEN** задача переходит в `review`, а не в `completed`

#### Scenario: Пауза на гейте и продолжение
- **WHEN** ход остановился на гейте подтверждения
- **THEN** задача переходит в `waiting` с `gate_id`, а `resume` после ответа продолжает ход с `waiting → running`

#### Scenario: Повторный запуск при активной аренде
- **WHEN** задача уже `running` с живой арендой и выполняется повторный `run`
- **THEN** второй ход не запускается, команда завершается кодом `3`

#### Scenario: Зависшая задача
- **WHEN** задача осталась `running`, а `lease_until` истёк
- **THEN** `recover` переводит её в `failed` (`error="interrupted"`) без автоповтора; повторный запуск возможен только через `retry` при `attempts < max_attempts`

#### Scenario: Лимит параллельности
- **WHEN** число `running` задач равно `max_parallel` и запускается ещё одна
- **THEN** `run`/`run_next`/`resume` возвращают `RunResult(ran=False, reason="limit")`, runner не вызывается, реестр не переходит в `running`

#### Scenario: Дедлайн истёк
- **WHEN** `deadline` задачи в прошлом и выполняется `run` или `run_next`
- **THEN** задача становится `failed` с `error="deadline_exceeded"`, `RunResult.reason == "deadline_exceeded"`, runner не вызывается

#### Scenario: Исключение runner'а
- **WHEN** `runner.run` или `runner.resume` поднимает исключение (в т.ч. с секретом в тексте)
- **THEN** задача становится `failed` с `error` вида `Класс: сообщение` (секреты замаскированы, ≤500), исключение не вылетает, `run_next` исполняет следующую независимую задачу

#### Scenario: Движок выключен
- **WHEN** `tasks.enabled` равен `false` и выполняется `run`, `run_next` или `resume`
- **THEN** движок поднимает `TaskError`, runner не вызывается; `add`/`list`/`show` при этом работают

#### Scenario: Бюджеты в runner
- **WHEN** задача имеет `budget` и `deadline`, а секция `tasks` — `max_wall_s`
- **THEN** runner получает копию задачи с `budget`, `max_cost`, `max_wall_s`, `deadline` и `prompt_path`

### Requirement: CLI `prokop tasks` и коды возврата

CLI SHALL предоставлять подкоманды `tasks add|list|show|run|resume|pause|cancel|retry|
recover` с флагом `--json`. `add`/`list`/`show` MUST работать без `tasks.enabled` и без
сети и ключа модели. Коды возврата: `0` — успех; `1` — ошибка пользователя или
конфигурации (неизвестный id, недопустимый переход, `run`/`resume` при `enabled: false`,
неверные аргументы); `2` — ошибка исполнения (сбой хода или записи); `3` — задача
ожидает человека (гейт, `review`) или занята активной арендой. Вывод CLI MUST NOT
содержать значений секретов.

#### Scenario: Постановка и просмотр без opt-in
- **WHEN** `tasks.enabled` равен `false` и выполняются `prokop tasks add`, `list`, `show`
- **THEN** команды работают без сети и завершаются кодом `0`

#### Scenario: Запуск при выключенном движке
- **WHEN** `tasks.enabled` равен `false` и выполняется `prokop tasks run <id>`
- **THEN** код возврата `1`, сообщение указывает включить `tasks.enabled: true`, модель не вызывается

#### Scenario: Ошибка исполнения
- **WHEN** ход завершился инфраструктурной ошибкой и задача стала `failed`
- **THEN** код возврата `2`

#### Scenario: Ожидание человека
- **WHEN** задача перешла в `waiting` (гейт) или `review`
- **THEN** код возврата `3`

#### Scenario: Машинный вывод
- **WHEN** команда `prokop tasks list --json` или `show <id> --json` выполнена с `--json`
- **THEN** вывод является валидным JSON в UTF-8 с кириллицей как есть

### Requirement: Неизменность границ 0.15.0

Task Engine MUST NOT менять `orchestrator/**`, `cron/**`, `graph/**`, `subagents/**`,
`store/sessions.py`, `bench/**`, `prokop_access/**`. Исполнители `graph`, `subagent` и
shell, демон/фоновое расписание, слияние с `cron` и MCP-инструменты задач MUST
оставаться вне 0.15.0. Тесты SHALL обходиться без сети; системный промпт MUST оставаться
байт-стабильным.

#### Scenario: Границы исполнения
- **WHEN** зарегистрирована задача с `executor`, отличным от `turn`
- **THEN** создание/разбор завершается `TaskError`

#### Scenario: Отсутствие сети
- **WHEN** прогоняются тесты Task Engine
- **THEN** сетевые вызовы и вызовы модели не выполняются
