# cli (delta)

Новые подкоманды `prokop tasks ...` для очереди задач профиля (Task Engine, opt-in) и коды возврата `0/1/2/3`.

## ADDED Requirements

### Requirement: Подкоманды `tasks`

CLI SHALL предоставлять подкоманды `prokop tasks add|list|show|run|resume|accept|reject|
pause|cancel|retry|recover|prune` с флагом `--json`. Флаги: `add "<goal>" [--id ID]
[--title T] [--priority N] [--needs id,id] [--deadline ISO] [--max-attempts N]
[--max-wall-s N] [--max-cost X] [--review] [--acceptance T]`; `list [--status S] [--limit N]`;
`show <id>`; `run <id> | --next [--provider P] [--model M] [--max-wall-s N]`;
`resume <id> [--deny] [--note T] [--provider P] [--model M] [--max-wall-s N]`;
`accept <id> [--note T]`; `reject <id> [--reason T] [--note T]`; `pause <id>`;
`cancel <id> [--note T]`; `retry <id>`; `recover`; `prune [--days N]`. Команды `add`,
`list`, `show` MUST работать без секции `tasks` (и при `tasks.enabled: false`), без ключа
модели и без сети. Команды `run`, `run --next` и `resume` MUST требовать
`tasks.enabled: true`; при выключенном движке команда завершается кодом `1` с указанием
включить секцию и MUST NOT вызывать модель и runner. Состояние SHALL резолвиться от
домашнего каталога профиля (`<home профиля>/tasks/`, тот же путь у `doctor`), а не
через `orchestrator/tasks.json`. Сырой `goal` MUST NOT попадать в `list`/`show`/`tasks.json`
(только в `prompts/<id>.txt`); без `--title` заголовок — `Задача <id>`.

JSON-формы: `add` → `{"task": {...}, "generated_id": bool}`; `list` →
`{"count": N, "tasks": [...]}`; `show`/`accept`/`reject`/`pause`/`cancel`/`retry` →
`{"task": {...}}`; `recover` → `{"recovered": [...], "count": N}`; `prune` →
`{"removed": [...], "count": N}`; `run`/`resume` → `{"ran", "reason", "status", "task",
"outcome"}` (+ `gate_id`, `turn_id`, `session_id`, `run_id`, `question`, `command` для
`waiting`; `command` для `review`; `error` для `failed`). Штатный исполнитель
(`Context.task_runner_factory` — ``None``) SHALL выполнять ход через существующие
`_turn_async` (`source="task"`, `Budgets`) и `run_turn_resume`, без нового LLM-клиента.

#### Scenario: Постановка задачи без opt-in
- **WHEN** выполняется `prokop tasks add "Собрать отчёт"` при `tasks.enabled: false`
- **THEN** задача создаётся в `<профиль>/tasks/tasks.json`, выводится её id и код возврата равен `0`

#### Scenario: Список и показ
- **WHEN** выполняется `prokop tasks list --json` или `prokop tasks show <id> --json`
- **THEN** вывод — валидный JSON (UTF-8, кириллица как есть) с задачами или одной задачей, код возврата `0`, сеть не используется

#### Scenario: Запуск без opt-in
- **WHEN** `tasks.enabled` равен `false` и выполняется `prokop tasks run <id>`, `run --next` или `resume <id>`
- **THEN** выводится понятное сообщение про `tasks.enabled: true`, код возврата равен `1`, модель и runner не вызываются

#### Scenario: Неизвестная задача, дубль, зависимости или запрещённый переход
- **WHEN** выполняется `prokop tasks show missing`, `add` с дублем/плохим id/неизвестной зависимостью/циклом или переход, запрещённый таблицей `TRANSITIONS`
- **THEN** выводится сообщение об ошибке, код возврата равен `1`, реестр не изменён

#### Scenario: Ошибка исполнения
- **WHEN** ход агента завершается ошибкой (в т.ч. `deadline_exceeded`) и задача становится `failed`
- **THEN** код возврата равен `2`, в JSON `status="failed"` и `error`

#### Scenario: Ожидание человека или активная аренда
- **WHEN** задача перешла в `waiting` (гейт подтверждения) или `review`, либо аренда задачи ещё активна при повторном `run`
- **THEN** код возврата равен `3`; для `waiting` в JSON есть `gate_id`, `turn_id`, `session_id`, `question` и `command` (`prokop tasks resume <id>`), для `review` — `command` (`prokop tasks accept <id>`), при занятой аренде — `reason="busy"`

#### Scenario: Пустая очередь и лимит параллельности
- **WHEN** выполняется `prokop tasks run --next` при пустой очереди или `run`/`run --next` при исчерпанном `max_parallel`
- **THEN** код возврата равен `0`, JSON `{"ran": false, "reason": "empty"|"limit"}`, runner не вызывается

#### Scenario: Зависимости через CLI
- **WHEN** `prokop tasks run b` для `b` в статусе `created` (ждёт `a`), затем `run a`, затем `run --next`
- **THEN** первый вызов — код `1` (b остаётся `created`), после `run a` задача `b` становится `planned`, `run --next` исполняет `b`

#### Scenario: Штатный ход и гейт через CLI
- **WHEN** `tasks.enabled: true`, `gates.enabled: true` и `prokop tasks run <id>` останавливается на гейте
- **THEN** код возврата `3`, задача `waiting` с `gate_id`/`turn_id`/`session_id`, а `prokop tasks resume <id> [--deny] [--note]` продолжает существующий ход через `run_turn_resume` и переводит задачу в `completed`

#### Scenario: doctor проверяет задачи
- **WHEN** выполняется `prokop doctor [--json]`
- **THEN** чек `задачи` показывает `enabled`, путь/размер/число задач реестра; битая секция `tasks` или битый `tasks.json` — предупреждение (`ok=false`), код возврата `doctor` равен `0`, файл реестра не перемещается

#### Scenario: Секреты не выводятся
- **WHEN** текст ошибки или журнала содержит секрет
- **THEN** в выводе CLI и файлах журнала значение заменено на `***`

## MODIFIED Requirements

### Requirement: Локальные команды автономны

Команды инспекции и диагностики SHALL работать без ключа модели и без доступа к сети: `sessions`,
`skills`, `providers` (включая `health`), `trace show|export`, `config`, `doctor`, `cron`, а также
`tasks add|list|show` (локальные операции очереди задач). Обращение к сети MUST происходить только
в командах хода агента, в `doctor --live`, который SHALL предупреждать о расходе токенов, и в
`tasks run|resume` при `tasks.enabled: true`.

#### Scenario: Инспекция без ключа
- **WHEN** ключ модели не задан и выполняется локальная команда, включая `prokop tasks list`
- **THEN** команда завершается успешно с кодом `0`
