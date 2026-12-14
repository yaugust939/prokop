# cli (delta)

## ADDED Requirements

### Requirement: Подкоманды `models`

CLI SHALL предоставлять `prokop models list [--json]` (каталог моделей из секции `router`) и `prokop models route <промпт> [--tools] [--vision] [--subagent] [--tokens N] [--json]` (решение роутера: `task_kind`, `model`, `provider`, `reason`, `chain`). Обе команды MUST работать без сети и без ключей модели (`require_keys=False`). `models route` MUST быть предпросмотром: реальный дневной ledger (`CostBudget`) MUST NOT применяться (не читаться для отказа и не изменяться), бюджет показывается признаком (`budget.on_exhausted`, лимиты) и не приводит к коду 2. При ошибке конфигурации (неизвестная модель в `routes`, неверная форма секции) MUST возвращаться код 1 и сообщение `ошибка конфигурации` с именем проблемного поля.

#### Scenario: Маршрут для кода
- **WHEN** выполнено `prokop models route "напиши функцию на python" --json`
- **THEN** `task_kind == "code"`, `model` — первая модель `routes.code`, код возврата 0, сетевых запросов нет

#### Scenario: Маршрут для приветствия
- **WHEN** выполнено `prokop models route "привет" --json`
- **THEN** `task_kind == "text"`, `model` — первая модель `routes.text`

#### Scenario: Флаги меняют вид задачи
- **WHEN** переданы `--tools`, `--vision`, `--subagent` или `--tokens N`
- **THEN** `task_kind` меняется по классификатору и приоритету видов

#### Scenario: Неизвестная модель в конфиге
- **WHEN** `routes.text` ссылается на `ghost`, отсутствующую в `models`
- **THEN** код возврата 1, stderr содержит `ошибка конфигурации` и `ghost`

#### Scenario: Предпросмотр не тратит бюджет
- **WHEN** дневной ledger уже исчерпан и выполнено `prokop models route "привет" --json`
- **THEN** код возврата 0, выводится решение роутера и признак бюджета (`on_exhausted`), файл ledger не изменяется

### Requirement: Подкоманда `usage`

CLI SHALL предоставлять `prokop usage [--json]`, читающую дневной ledger `<home>/usage/cost.json` (`date`, `spent`) без обращения к сети. Отсутствие файла MUST трактоваться как нулевой расход за текущий день.

#### Scenario: Чтение ledger
- **WHEN** выполнено `prokop usage --json`
- **THEN** вывод содержит текущую дату и `spent` из ledger, код возврата 0

### Requirement: Чек `router` в `doctor`

`prokop doctor [--json]` SHALL содержать чек `router`: при выключенном роутере — `ok: true` и текст «выключен»; при включённом — валидность секции (модели, маршруты), число моделей без цены; при `ConfigError` — предупреждение с текстом ошибки. Чек MUST не обращаться к сети.

#### Scenario: Роутер выключен
- **WHEN** секция `router` отсутствует и выполнено `prokop doctor --json`
- **THEN** в `checks` есть `{"check": "router", "ok": true}` с текстом «выключен»

### Requirement: Расширение `turn --json` при включённом роутере

При включённом роутере `turn --json` SHALL добавлять `usage.cost`, `usage.cost_known`, `usage.models`, `usage.fallbacks` и верхний объект `route{task_kind, model, provider, reason}`. Базовые `usage.tokens_in`/`usage.tokens_out` MUST равняться сумме по всем моделям хода; форма прежних полей MUST NOT меняться. При выключенном роутере JSON MUST быть идентичен 0.10.0. Журнал прогонов SHALL получать события `model.route` и `model.fallback`. При `BudgetExhaustedError` CLI SHALL возвращать код 2 и текст «бюджет исчерпан».

#### Scenario: Роутер выключен
- **WHEN** `router.enabled: false`
- **THEN** JSON `turn --json` идентичен 0.10.0, лишних полей нет

#### Scenario: Роутер включён и есть fallback
- **WHEN** при включённом роутере первый кандидат ответил 429 и сработал fallback
- **THEN** в `usage.fallbacks` есть запись, `usage.models` содержит обе модели, в `runs` записаны `model.route` и `model.fallback`

#### Scenario: Бюджет исчерпан
- **WHEN** бюджет `refuse` исчерпан до вызова модели
- **THEN** код возврата 2, в выводе «бюджет исчерпан», транспорт не вызывался
