# cli (delta)

Волна 0.24.0 расширяет CLI планировщика: `cron add --target` и
диагностические поля `cron tick`.

## ADDED Requirements

### Requirement: Cron CLI — цель доставки и диагностика тика

`prokop cron add` SHALL принимать обратно совместимый аргумент `--target` (по умолчанию `локально`), передавать его в `Job.delivery_target` и валидировать через `validate_job`; неподдерживаемая цель или prompt-only без скрипта при не-opencode цели MUST давать ошибку CLI (код 1) без создания задания. `prokop cron tick` SHALL возвращать в `--json` (и текстовой сводке) поля `store_error`, `delivery_errors`, `delivery_pending`, `interrupted`, `warnings` наряду с прежними `executed`/`quiet`/`errors`/`expired`/`deferred_agent`/`queued_orchestrate`/`orchestrated`; при ошибке магазина тик MUST не менять `jobs.json` и отражать `store_error` в результате.

#### Scenario: cron add с целью opencode
- **WHEN** выполнено `prokop cron add --name N --schedule "30м" --prompt P --target opencode`
- **THEN** задание создано с `delivery_target="opencode"`, в JSON есть `id/name/schedule/next_run/target`

#### Scenario: cron add с prompt без --target
- **WHEN** выполнено `prokop cron add --name N --schedule "30м" --prompt P` без `--target`
- **THEN** команда возвращает ошибку (нужен скрипт или цель `opencode…`), задание не создаётся

#### Scenario: cron tick при битом реестре
- **WHEN** `jobs.json` повреждён и выполнен `prokop cron tick --json`
- **THEN** результат содержит непустой `store_error`, файл `jobs.json` не изменён
