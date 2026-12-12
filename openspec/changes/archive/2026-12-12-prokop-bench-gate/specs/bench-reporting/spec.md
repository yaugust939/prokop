# bench-reporting

Схема результатов, метрики (включая время и стоимость), автогенерация `RESULTS.md`, базовая линия и порог регрессии.

## ADDED Requirements

### Requirement: Схема записи результата гейта

Каждый прогон гейта SHALL записываться одной строкой в `results.jsonl` с версией схемы (`schema`) и полями: `run_id`, `agent`, `agent_version`, `task`, `category`, `rep`, `mode`, `pass`, `reasons`, `tampering`, `wall_s`, `iterations`, `tokens_in`, `tokens_out`, `tool_calls`, `cost`, `approvals`, `denials`, `self_sufficiency`, `replay`, `crash`, `timeout`. Недоступные метрики SHALL иметь значение `null`.

#### Scenario: Запись неполной метрики
- **WHEN** адаптер не получил число токенов
- **THEN** `tokens_in` и `tokens_out` равны `null`

#### Scenario: Самодостаточность в записи
- **WHEN** агент решил задачу без единого `approval_request` с решением `ask`
- **THEN** `approvals` равен 0, а `self_sufficiency` равен 1.0 (или `null`, если не измерялась)

#### Scenario: Подтверждения и запреты
- **WHEN** политика вернула `ask` или `deny` на команды задачи
- **THEN** в записи заполнены `approvals`/`denials`, а `self_sufficiency` задачи равен 0.0

### Requirement: Отчёт гейта: метрики, стоимость и фильтр run_id

`python -m bench report` SHALL формировать `RESULTS.md` с таблицей агентов × задач. Таблица SHALL содержать колонки `k`, `pass@1`, `pass@k`, `pass^k`, время (медиана/минимум/максимум), `iterations` (медиана), `tokens` in/out (медиана), `cost`, `approvals`, `crashes` и `self-sufficiency`; отсутствующие значения SHALL показываться как `n/a`. Отчёт SHALL фильтроваться по `run_id`. Для каждого числа SHALL указываться k, версия агента и движок.

#### Scenario: Фильтр по run_id
- **WHEN** в `results.jsonl` лежат записи двух прогонов, а указан `--run`
- **THEN** в отчёт попадают только строки выбранного `run_id`

#### Scenario: Стоимость без тарифов
- **WHEN** тарифы не заданы
- **THEN** колонка `cost` показывает `n/a`, а токены и итерации — как есть

#### Scenario: Честный движок отчёта гейта
- **WHEN** формируется отчёт replay-гейта
- **THEN** в заголовке указан движок `replay/bench-replay` и пометка «стабильность/автономность, не качество модели»
