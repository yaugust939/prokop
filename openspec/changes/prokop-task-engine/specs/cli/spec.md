# cli (delta)

Новые подкоманды `prokop tasks ...` для очереди задач профиля (Task Engine, opt-in) и коды возврата `0/1/2/3`.

## ADDED Requirements

### Requirement: Подкоманды `tasks`

CLI SHALL предоставлять подкоманды `prokop tasks add|list|show|run|resume|pause|cancel|retry|recover`
с флагом `--json`. Команды `add`, `list`, `show` MUST работать без секции `tasks` (и при
`tasks.enabled: false`), без ключа модели и без сети. Команды `run` и `resume` MUST
требовать `tasks.enabled: true`; при выключенном движке команда завершается кодом `1`
с указанием включить секцию и MUST NOT вызывать модель. Состояние SHALL резолвиться
через `prokop.paths.resolve_tasks_path` (`<профиль>/tasks/`), а не через
`orchestrator/tasks.json`.

#### Scenario: Постановка задачи без opt-in
- **WHEN** выполняется `prokop tasks add "Собрать отчёт"` при `tasks.enabled: false`
- **THEN** задача создаётся в `<профиль>/tasks/tasks.json`, выводится её id и код возврата равен `0`

#### Scenario: Список и показ
- **WHEN** выполняется `prokop tasks list --json` или `prokop tasks show <id> --json`
- **THEN** вывод — валидный JSON (UTF-8, кириллица как есть) с задачами или одной задачей, код возврата `0`, сеть не используется

#### Scenario: Запуск без opt-in
- **WHEN** `tasks.enabled` равен `false` и выполняется `prokop tasks run <id>`
- **THEN** выводится понятное сообщение про `tasks.enabled: true`, код возврата равен `1`, модель не вызывается

#### Scenario: Неизвестная задача или запрещённый переход
- **WHEN** выполняется `prokop tasks show missing` или переход, запрещённый таблицей `TRANSITIONS`
- **THEN** выводится сообщение об ошибке, код возврата равен `1`

#### Scenario: Ошибка исполнения
- **WHEN** ход агента завершается инфраструктурной ошибкой и задача становится `failed`
- **THEN** код возврата равен `2`

#### Scenario: Ожидание человека или активная аренда
- **WHEN** задача перешла в `waiting` (гейт подтверждения) или `review`, либо аренда задачи ещё активна при повторном `run`
- **THEN** код возврата равен `3`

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
