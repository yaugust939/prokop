## ADDED Requirements

### Requirement: Ticker исполняет задания с target "opencode"

Планировщик prokop SHALL поддерживать delivery-target `"opencode"` для заданий: когда задание наступает по расписанию, Ticker ВМЕСТО вызова `AgentTurn` ставит задачу в реестр `orchestrator/tasks.json` (статус `queued`) и поднимает detached-воркер `python -m prokop.orchestrator.worker --task <id>`, а не удерживает headless-сессию внутри тика — тик не должен блокироваться на минуты и не должен зависеть от открытой консоли. Промпт задания MAY содержать тег `#project:<alias>` — тогда задача выполняется в конкретном проекте, иначе в проекте `global`.

#### Scenario: Задание с target opencode исполняется через воркер

- **WHEN** наступило время задания с `delivery_target: "opencode"` и промптом, содержащим `#project:kladez`
- **THEN** Ticker создаёт задачу в `tasks.json` для проекта `kladez` и запускает воркер, а сам тик завершается сразу

#### Scenario: Задание без проекта исполняется глобально

- **WHEN** наступило время задания с target `"opencode"` без тега `#project`
- **THEN** задача ставится для проекта `global` с агентом `prokop`

### Requirement: Результаты заданий сохраняются и репортятся

Результат исполнения задания с target `"opencode"` SHALL сохраняться в `orchestrator/logs/<task_id>.ndjson` (события сессии и итоговая строка воркера) И в `~/.prokop/cron/outputs/<job_id>/<stamp>.txt` (механизм `LocalDelivery`), а статус задачи SHALL передаваться в отчётность трекера (`off`/`file`/`mcp`).

#### Scenario: Результат задания записан и отмечен в трекере

- **WHEN** задание с target `"opencode"` успешно выполнено
- **THEN** в `orchestrator/logs/` есть NDJSON-лог задачи, статус `done`, а строка трекера закрыта

### Requirement: Ticker запускается без открытой сессии opencode

Планировщик SHALL иметь механизм запуска tick'а, независимый от активной сессии opencode: либо вызов `agent_run_ticker` из оркестратора (каждые 10–15 минут), либо триггер планировщика ОС (Windows Task Scheduler / `cron`), вызывающий tick напрямую (например `python -c "from prokop.cron.ticker import ..."`).

#### Scenario: Задание исполняется при закрытой сессии opencode

- **WHEN** сессия opencode не открыта, но планировщик ОС запускает tick
- **THEN** наступившие задания с target `"opencode"` ставятся в очередь и исполняются воркером без участия TUI
